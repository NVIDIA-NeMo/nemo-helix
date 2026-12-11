# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``GET …/agent-evaluate/sandbox-profiles/{profile}/network``: a taskset's network under one profile."""

from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from harbor.models.task.config import TaskConfig
from nemo_evals.api.fields import TaskRef
from nemo_evals.api.service.sandbox_network_service import task_sandbox_network
from nemo_evals.api.task_definitions.harbor import HarborTaskDefinition
from nemo_evals.api.v2.sandbox_profiles import get_sandbox_platform, router
from nemo_evals.config import EvaluatorConfig, HarborTaskJobsConfig, get_config
from nemo_evals.entities import TaskEntity, TaskRevisionEntity, TasksetEntity, TasksetRevisionEntity
from nemo_evals.harbor.remote.profile import SandboxSelection
from nemo_evals.harbor.remote.sandbox_policy import resolve_sandbox_policy
from nemo_evals.revisions import publish_revision
from nemo_helix_plugin.dependencies import get_request_authorizer
from nemo_helix_plugin.entity_client import get_entity_client

API = "api.nemo.svc.cluster.local"
PATH = "/apis/evals/v2/workspaces/default/agent-evaluate/sandbox-profiles/{profile}/network"
TASKS = {
    "open": {},
    "offline": {"environment": {"network_mode": "no-network"}},
    "wiki": {"environment": {"network_mode": "allowlist", "allowed_hosts": ["en.wikipedia.org"]}},
    "pypi": {"environment": {"network_mode": "allowlist", "allowed_hosts": ["pypi.org", "en.wikipedia.org"]}},
    "quiet-agent": {"agent": {"network_mode": "no-network"}},
}


def harbor(**profile: object) -> HarborTaskJobsConfig:
    """``harbor-web`` opens the API and Wikipedia; ``harbor-standard`` only the API."""
    return HarborTaskJobsConfig.model_validate(
        {
            "sandbox_profiles": {
                "harbor-standard": {"egress_allow": [API], "agent_channel": [API]},
                "harbor-web": {
                    "egress_allow": [API, "*.wikipedia.org"],
                    "agent_channel": [API],
                    "agent_setup_egress": ["pypi.org"],
                    **profile,
                },
            }
        }
    )


@pytest.fixture
async def taskset(entity_store):
    """A stored taskset ``default/modes`` with one task per network mode, in ``TASKS`` order."""
    refs = []
    for name, config in TASKS.items():
        definition = HarborTaskDefinition.model_validate(
            {
                "kind": "harbor",
                "native_task_id": name,
                "instruction": "Solve the task.",
                "source": {"fileset_ref": f"default/harbor-tasks#{name}/task_archive", "files_hash": "a" * 64},
                "harbor_hash": {"digest": "b" * 64, "harbor_version": "0.20.0"},
                "config": config,
            }
        )
        task = await entity_store.create(TaskEntity(name=name, workspace="default", spec=definition))
        revision, _, _ = await publish_revision(entity_store, entity_store, task, TaskRevisionEntity)
        refs.append(TaskRef(f"default/{name}#{revision.content_hash}"))
    head = await entity_store.create(TasksetEntity(name="modes", workspace="default", tasks=refs))
    revision, head, _ = await publish_revision(entity_store, entity_store, head, TasksetRevisionEntity)
    return revision


@pytest.fixture
def authorize():
    return AsyncMock()


@pytest.fixture
def preview(entity_store, sandbox_platform, authorize):
    """GET the preview for a profile and taskset against the in-memory store."""

    async def get(
        profile: str = "harbor-web",
        taskset: str | None = "default/modes",
        *,
        config: HarborTaskJobsConfig | None = None,
        runs_off: bool = False,
        path: str = PATH,
    ) -> httpx.Response:
        evals = EvaluatorConfig()
        runs = evals.runs.model_copy(update={"harbor": None if runs_off else config or harbor()})
        app = FastAPI()
        app.include_router(router, prefix="/apis/evals/v2/workspaces/{workspace}")
        app.dependency_overrides[get_config] = lambda: evals.model_copy(update={"runs": runs})
        app.dependency_overrides[get_sandbox_platform] = lambda: sandbox_platform
        app.dependency_overrides[get_entity_client] = lambda: entity_store
        app.dependency_overrides[get_request_authorizer] = lambda: authorize
        params = {} if taskset is None else {"taskset": taskset}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.get(path.format(profile=profile), params=params)

    return get


def by_task(response: httpx.Response) -> dict[str, dict]:
    return {task["task"].split("/")[1]: task for task in response.json()["tasks"]}


def hosts(task: dict) -> dict[str, list[str]]:
    return {phase["phase"]: phase["allowed_hosts"] for phase in task["phases"]}


async def test_each_task_gets_the_profile_combined_with_its_own_mode(preview, taskset):
    response = await preview()
    assert response.status_code == 200
    body = response.json()
    assert body["profile"] == "harbor-web"
    assert body["taskset"] == f"default/modes#{taskset.content_hash}"
    assert [task["task"] for task in body["tasks"]] == [f"default/{name}" for name in TASKS]
    assert [task["task_index"] for task in body["tasks"]] == list(range(len(TASKS)))

    tasks = by_task(response)
    everywhere = ["environment", "agent", "verifier"]
    # public: the profile's egress_allow.
    assert hosts(tasks["open"]) == dict.fromkeys(everywhere, [API, "*.wikipedia.org"])
    # no-network: the agent channel only.
    assert hosts(tasks["offline"]) == dict.fromkeys(everywhere, [API])
    # allowlist: the task's hosts plus the agent channel.
    assert hosts(tasks["wiki"]) == dict.fromkeys(everywhere, ["en.wikipedia.org", API])
    # Only the agent's run is closed.
    assert hosts(tasks["quiet-agent"]) == {
        "environment": [API, "*.wikipedia.org"],
        "agent": [API],
        "verifier": [API, "*.wikipedia.org"],
    }
    assert {phase["network_mode"] for phase in tasks["wiki"]["phases"]} == {"allowlist"}
    assert all(phase["step"] is None for task in tasks.values() for phase in task["phases"])


async def test_an_allowlist_host_the_profile_does_not_cover_is_reported_as_a_refusal(preview, taskset):
    tasks = by_task(await preview())
    assert tasks["pypi"]["refused"] is True
    assert {tuple(phase["uncovered_hosts"]) for phase in tasks["pypi"]["phases"]} == {("pypi.org",)}
    for name in ("open", "offline", "wiki", "quiet-agent"):
        assert tasks[name]["refused"] is False
        assert all(phase["uncovered_hosts"] == [] for phase in tasks[name]["phases"])


async def test_a_narrower_profile_refuses_more_tasks(preview, taskset):
    tasks = by_task(await preview("harbor-standard"))
    assert [name for name, task in tasks.items() if task["refused"]] == ["wiki", "pypi"]
    assert hosts(tasks["open"])["agent"] == [API]


async def test_setup_hosts_and_verification_are_reported_once(preview, taskset):
    body = (await preview()).json()
    assert body["egress_verification"] == "strict" and body["enforced"] is True
    assert body["agent_setup_hosts"] == ["pypi.org"]


async def test_verification_off_is_not_enforced_and_opens_no_setup_hosts(preview, taskset):
    body = (await preview(config=harbor(egress_verification="off"))).json()
    assert body["egress_verification"] == "off" and body["enforced"] is False
    assert body["agent_setup_hosts"] == []


async def test_the_hosts_are_the_ones_the_frozen_policy_gives(preview, taskset, sandbox_platform):
    """The route reports what the shared merge functions give submit's frozen policy for each task."""
    policy = resolve_sandbox_policy(harbor(), sandbox_platform, SandboxSelection(profile="harbor-web"))
    body = (await preview()).json()
    for index, (name, config) in enumerate(TASKS.items()):
        expected = task_sandbox_network(f"default/{name}", index, TaskConfig.model_validate(config), policy)
        assert body["tasks"][index] == expected.model_dump(mode="json")


async def test_a_revision_tag_or_digest_selects_the_taskset_revision(preview, taskset):
    response = await preview(taskset=f"default/modes#{taskset.content_hash}")
    assert response.status_code == 200
    assert response.json()["taskset"] == f"default/modes#{taskset.content_hash}"


async def test_the_taskset_and_each_task_are_authorized_as_the_caller(preview, taskset, authorize):
    await preview()
    asked = [call.args for call in authorize.await_args_list]
    assert asked[0] == ("GET", "/apis/evals/v2/workspaces/default/tasksets/modes")
    assert asked[1:] == [("GET", f"/apis/evals/v2/workspaces/default/tasks/{name}") for name in TASKS]


async def test_a_caller_who_cannot_read_the_taskset_gets_403_and_no_hosts(preview, taskset, authorize):
    authorize.side_effect = HTTPException(status_code=403, detail="Access to taskset member denied")
    response = await preview()
    assert response.status_code == 403
    assert API not in response.text


async def test_an_unknown_profile_is_a_404_naming_the_profiles(preview, taskset):
    response = await preview("harbor-nope")
    assert response.status_code == 404
    assert "harbor-standard, harbor-web" in response.json()["detail"]


async def test_an_unknown_taskset_is_a_422(preview, taskset):
    assert (await preview(taskset="default/missing")).status_code == 422


async def test_the_taskset_is_required(preview, taskset):
    assert (await preview(taskset=None)).status_code == 422


async def test_taskset_runs_off_is_a_422(preview, taskset):
    response = await preview(runs_off=True)
    assert response.status_code == 422
    assert "aren't configured" in response.json()["detail"]


async def test_the_cross_workspace_path_is_refused(preview, taskset):
    response = await preview(path=PATH.replace("/default/", "/-/"))
    assert response.status_code == 400


def test_a_separate_verifiers_startup_hosts_count_toward_the_refusal(sandbox_platform):
    """The verifier phase is closed, but its sandbox starts with an allowlist the profile doesn't cover."""
    policy = resolve_sandbox_policy(harbor(), sandbox_platform, SandboxSelection(profile="harbor-web"))
    verifier = {
        "network_mode": "no-network",
        "environment": {"network_mode": "allowlist", "allowed_hosts": ["pypi.org"]},
    }
    network = task_sandbox_network("default/checked", 0, TaskConfig.model_validate({"verifier": verifier}), policy)

    assert network.refused is True
    assert [(phase.phase, phase.uncovered_hosts) for phase in network.phases] == [
        ("environment", []),
        ("agent", []),
        ("verifier_environment", ["pypi.org"]),
        ("verifier", []),
    ]
    assert network.phases[2].allowed_hosts == ["pypi.org", API]


async def test_a_member_the_caller_cannot_read_is_refused_before_it_is_resolved(preview, entity_store, authorize):
    """The member doesn't resolve, which would be a 422 naming it; the caller is refused first and learns nothing."""
    hidden = TaskRef("secret/hidden#" + "c" * 64)
    head = await entity_store.create(TasksetEntity(name="mixed", workspace="default", tasks=[hidden]))
    await publish_revision(entity_store, entity_store, head, TasksetRevisionEntity)

    async def deny_secret(method: str, path: str) -> None:
        if "/workspaces/secret/" in path:
            raise HTTPException(status_code=403, detail="Forbidden")

    authorize.side_effect = deny_secret
    response = await preview(taskset="default/mixed")

    assert response.status_code == 403
    assert "hidden" not in response.text
    assert [call.args[1] for call in authorize.await_args_list] == [
        "/apis/evals/v2/workspaces/default/tasksets/mixed",
        "/apis/evals/v2/workspaces/secret/tasks/hidden",
    ]
