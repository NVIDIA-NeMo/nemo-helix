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
    return {sandbox["sandbox"]: sandbox["allowed_hosts"] for sandbox in task["sandboxes"]}


def reasons(task: dict) -> list[str]:
    return [refusal["reason"] for refusal in task["refusals"]]


async def test_each_task_gets_the_profile_combined_with_its_own_mode(preview, taskset):
    response = await preview()
    assert response.status_code == 200
    body = response.json()
    assert body["profile"] == "harbor-web"
    assert body["taskset"] == f"default/modes#{taskset.content_hash}"
    assert [task["task"] for task in body["tasks"]] == [f"default/{name}" for name in TASKS]
    assert [task["task_index"] for task in body["tasks"]] == list(range(len(TASKS)))

    tasks = by_task(response)
    # public: the profile's egress_allow.
    assert hosts(tasks["open"]) == {"agent": [API, "*.wikipedia.org"]}
    # no-network: the agent channel only.
    assert hosts(tasks["offline"]) == {"agent": [API]}
    # allowlist: the task's hosts plus the agent channel.
    assert hosts(tasks["wiki"]) == {"agent": ["en.wikipedia.org", API]}
    assert [sandbox["network_mode"] for sandbox in tasks["wiki"]["sandboxes"]] == ["allowlist"]
    # One sandbox each, with no steps: none of these tasks has a separate verifier.
    assert all(len(task["sandboxes"]) == 1 and task["sandboxes"][0]["steps"] == [] for task in tasks.values())


async def test_an_allowlist_host_the_profile_does_not_cover_is_reported_as_a_refusal(preview, taskset):
    tasks = by_task(await preview())
    assert tasks["pypi"]["refused"] is True
    assert tasks["pypi"]["sandboxes"][0]["uncovered_hosts"] == ["pypi.org"]
    (refusal,) = tasks["pypi"]["refusals"]
    assert (refusal["reason"], refusal["role"], refusal["step"]) == ("uncovered_hosts", "agent", None)
    assert refusal["detail"] == "the agent sandbox asks for hosts the profile doesn't cover: pypi.org"
    for name in ("open", "offline", "wiki"):
        assert tasks[name]["refused"] is False and tasks[name]["refusals"] == []
        assert all(sandbox["uncovered_hosts"] == [] for sandbox in tasks[name]["sandboxes"])


async def test_a_phase_that_asks_its_sandbox_to_change_network_is_reported_as_a_refusal(preview, taskset):
    """The agent's run is closed in task.toml, but its sandbox starts public and can't change afterwards."""
    task = by_task(await preview())["quiet-agent"]
    assert task["refused"] is True
    # The sandbox is listed with the one network it keeps, not with a second one for the agent's run.
    assert hosts(task) == {"agent": [API, "*.wikipedia.org"]}
    (refusal,) = task["refusals"]
    assert (refusal["reason"], refusal["role"], refusal["step"]) == ("unsupported_network_change", "agent", None)
    assert "agent phase asks for network no-network" in refusal["detail"]
    assert "agent sandbox it runs in starts with public" in refusal["detail"]


async def test_a_narrower_profile_refuses_more_tasks(preview, taskset):
    tasks = by_task(await preview("harbor-standard"))
    assert [name for name, task in tasks.items() if task["refused"]] == ["wiki", "pypi", "quiet-agent"]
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


async def test_a_profile_on_a_sandbox_backend_is_a_422_naming_the_backend(preview, taskset):
    """The preview describes OpenSandbox's rules, which a backend's sandboxes don't follow."""
    config = HarborTaskJobsConfig.model_validate(
        {"sandbox_profiles": {"harbor-standard": {}, "managed": {"backend": "test-backend"}}}
    )
    response = await preview("managed", config=config)
    assert response.status_code == 422
    assert "'test-backend' sandbox backend" in response.json()["detail"]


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


def network(sandbox_platform, task: dict, profile: str = "harbor-web"):
    policy = resolve_sandbox_policy(harbor(), sandbox_platform, SandboxSelection(profile=profile))
    return task_sandbox_network("default/checked", 0, TaskConfig.model_validate(task), policy)


def test_a_separate_verifier_with_a_baseline_of_its_own_is_a_second_sandbox(sandbox_platform):
    """A verifier sandbox may start with a different network than the agent's: that is not a change."""
    verifier = {"environment": {"network_mode": "allowlist", "allowed_hosts": ["en.wikipedia.org"]}}
    result = network(sandbox_platform, {"verifier": verifier})

    assert result.refused is False and result.refusals == []
    assert [(sandbox.sandbox, sandbox.network_mode, sandbox.allowed_hosts) for sandbox in result.sandboxes] == [
        ("agent", "public", [API, "*.wikipedia.org"]),
        ("verifier", "allowlist", ["en.wikipedia.org", API]),
    ]


def test_a_separate_verifiers_startup_hosts_count_toward_the_refusal(sandbox_platform):
    """Its sandbox starts with an allowlist the profile doesn't cover, and its phase asks to change it."""
    verifier = {
        "network_mode": "no-network",
        "environment": {"network_mode": "allowlist", "allowed_hosts": ["pypi.org"]},
    }
    result = network(sandbox_platform, {"verifier": verifier})

    assert result.refused is True
    assert result.sandboxes[1].uncovered_hosts == ["pypi.org"]
    assert [(refusal.reason, refusal.role) for refusal in result.refusals] == [
        ("uncovered_hosts", "verifier"),
        ("unsupported_network_change", "verifier"),
    ]
    assert "verifier sandbox it runs in starts with allowlist (pypi.org)" in result.refusals[1].detail


def test_an_override_that_asks_for_uncovered_hosts_reports_both_reasons(sandbox_platform):
    """Harbor rejects the override's hosts before it rejects the change, so fixing one must not hide the other."""
    agent = {"network_mode": "allowlist", "allowed_hosts": ["pypi.org", "en.wikipedia.org"]}
    result = network(sandbox_platform, {"agent": agent})

    assert [(refusal.reason, refusal.role, refusal.step) for refusal in result.refusals] == [
        ("uncovered_hosts", "agent", None),
        ("unsupported_network_change", "agent", None),
    ]
    assert result.refusals[0].detail == "the agent phase asks for hosts the profile doesn't cover: pypi.org"
    # The sandbox itself starts public, so it has no uncovered hosts of its own.
    assert [sandbox.uncovered_hosts for sandbox in result.sandboxes] == [[]]


def test_an_override_whose_hosts_are_covered_reports_the_change_only(sandbox_platform):
    agent = {"network_mode": "allowlist", "allowed_hosts": ["en.wikipedia.org"]}
    result = network(sandbox_platform, {"agent": agent})
    assert [refusal.reason for refusal in result.refusals] == ["unsupported_network_change"]


def test_a_shared_verifiers_override_is_refused(sandbox_platform):
    result = network(sandbox_platform, {"verifier": {"network_mode": "no-network"}})
    assert [(refusal.reason, refusal.role) for refusal in result.refusals] == [
        ("unsupported_network_change", "verifier")
    ]
    assert "agent sandbox it runs in starts with public" in result.refusals[0].detail
    assert [sandbox.sandbox for sandbox in result.sandboxes] == ["agent"]


def test_a_multi_step_override_names_the_step_and_shared_verifier_networks_name_every_step(sandbox_platform):
    separate = {"environment": {"network_mode": "no-network"}}
    task = {
        "steps": [
            {"name": "build", "verifier": separate},
            {"name": "solve", "verifier": separate, "agent": {"network_mode": "no-network"}},
            {"name": "report"},
        ]
    }
    result = network(sandbox_platform, task)

    assert [(sandbox.sandbox, sandbox.steps, sandbox.allowed_hosts) for sandbox in result.sandboxes] == [
        ("agent", [], [API, "*.wikipedia.org"]),
        ("verifier", ["build", "solve"], [API]),
    ]
    (refusal,) = result.refusals
    assert (refusal.reason, refusal.step, refusal.role) == ("unsupported_network_change", "solve", "agent")
    assert refusal.detail.startswith("step solve: the agent phase asks for network no-network")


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


async def test_a_member_that_no_longer_exists_is_a_422(preview, entity_store):
    """A member deleted after the taskset was published is reported like any other unresolvable source."""
    gone = TaskRef("default/gone#" + "c" * 64)
    head = await entity_store.create(TasksetEntity(name="stale", workspace="default", tasks=[gone]))
    await publish_revision(entity_store, entity_store, head, TasksetRevisionEntity)

    response = await preview(taskset="default/stale")

    assert response.status_code == 422


async def test_the_taskset_is_read_once(preview, taskset, entity_store, monkeypatch):
    """The pinned revision and its members come from one read, so a delete in between can't split them."""
    reads: list[str] = []
    get = entity_store.get

    async def counting_get(entity_type, *args, **kwargs):
        reads.append(entity_type.__name__)
        return await get(entity_type, *args, **kwargs)

    monkeypatch.setattr(entity_store, "get", counting_get)
    assert (await preview()).status_code == 200
    assert reads.count("TasksetEntity") == 1


def _delete(entity_store, *entity_types) -> None:
    for key in [key for key, entity in entity_store.entities.items() if isinstance(entity, entity_types)]:
        del entity_store.entities[key]


def _on_first_task_read(entity_store, monkeypatch, action) -> None:
    """Run ``action`` once, just before the first member task is read: after the taskset read and the
    member authorizations, which is where a concurrent delete can land."""
    get = entity_store.get
    done: list[bool] = []

    async def racing_get(entity_type, *args, **kwargs):
        if entity_type is TaskEntity and not done:
            done.append(True)
            action()
        return await get(entity_type, *args, **kwargs)

    monkeypatch.setattr(entity_store, "get", racing_get)


async def test_a_taskset_deleted_after_it_was_read_still_previews_its_pinned_members(
    preview, taskset, entity_store, monkeypatch
):
    """The members come from the one taskset read, so deleting the taskset afterwards changes nothing."""
    _on_first_task_read(entity_store, monkeypatch, lambda: _delete(entity_store, TasksetEntity, TasksetRevisionEntity))

    response = await preview()

    assert response.status_code == 200
    assert response.json()["taskset"] == f"default/modes#{taskset.content_hash}"
    assert [task["task"] for task in response.json()["tasks"]] == [f"default/{name}" for name in TASKS]


async def test_a_member_deleted_after_it_was_authorized_is_a_422(preview, taskset, entity_store, monkeypatch):
    _on_first_task_read(entity_store, monkeypatch, lambda: _delete(entity_store, TaskEntity, TaskRevisionEntity))

    response = await preview()

    assert response.status_code == 422


def test_a_profile_that_allows_task_egress_extension_leaves_no_host_uncovered(sandbox_platform):
    task = {"environment": {"network_mode": "allowlist", "allowed_hosts": ["pypi.org"]}}
    assert network(sandbox_platform, task).sandboxes[0].uncovered_hosts == ["pypi.org"]

    data = harbor().model_dump()
    data["sandbox_profiles"]["harbor-web"]["allow_task_egress_extension"] = True
    policy = resolve_sandbox_policy(
        HarborTaskJobsConfig.model_validate(data), sandbox_platform, SandboxSelection(profile="harbor-web")
    )
    result = task_sandbox_network("default/checked", 0, TaskConfig.model_validate(task), policy)

    assert policy.allow_task_egress_extension is True
    assert result.refused is False
    assert result.sandboxes[0].uncovered_hosts == [] and "pypi.org" in result.sandboxes[0].allowed_hosts
