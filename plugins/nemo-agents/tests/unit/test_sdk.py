# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from nemo_agents_plugin.entities import (
    AgentEnvironmentInline,
    ComputeResources,
    ComputeSpecInline,
    EnvironmentSpecInline,
)
from nemo_agents_plugin.sdk import AgentsResource, AsyncAgentsResource, agents_sdk_resources
from nemo_agents_plugin.session_protocol import SESSION_ID_HEADER
from nemo_helix_plugin.agents.types import FilesetSkillSource, ReferenceConfig
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient

_Handler = Callable[[httpx.Request], httpx.Response]


def _read_json(req: httpx.Request) -> dict[str, Any]:
    body = json.loads(req.read())
    assert isinstance(body, dict)
    return body


def _client(
    handler: _Handler,
    *,
    workspace: str | None = "team-a",
    default_headers: Mapping[str, str] | None = None,
) -> NemoClient:
    return NemoClient(
        base_url="https://test",
        workspace=workspace,
        default_headers=default_headers,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _async_client(handler: _Handler, *, workspace: str | None = "team-a") -> AsyncNemoClient:
    return AsyncNemoClient(
        base_url="https://test",
        workspace=workspace,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def test_register_resolves_default_model_placeholder_before_post() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["path"] = req.url.path
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "calc"})

    client = AgentsResource(_client(handler))
    config = {"llms": {"llm": {"_type": "openai", "model_name": "${NEMO_DEFAULT_MODEL}"}}}

    with patch("nemo_agents_plugin.utils.get_default_model", return_value="team-a/nemotron"):
        result = client.register(name="calc", config=config, config_format="nat-workflow-v1")

    assert result == {"name": "calc"}
    assert captured["path"] == "/apis/agents/v2/workspaces/team-a/agents"
    assert captured["body"]["config_format"] == "nat-workflow-v1"
    assert captured["body"]["config"]["llms"]["llm"]["model_name"] == "team-a/nemotron"
    assert config["llms"]["llm"]["model_name"] == "${NEMO_DEFAULT_MODEL}"


@pytest.mark.parametrize("typed", [False, True])
def test_register_forwards_references_without_config(typed: bool) -> None:
    reference = {"fileset": "team-a/agent-source", "container_image": "nvcr.io/my-org/agent:1.0"}

    def handler(req: httpx.Request) -> httpx.Response:
        body = _read_json(req)
        assert body == {"name": "calc", "reference": reference}
        return httpx.Response(201, json=body)

    client = AgentsResource(_client(handler))
    result = client.register(name="calc", reference=ReferenceConfig.model_validate(reference) if typed else reference)

    assert result["reference"] == reference


def test_register_rejects_unresolved_default_model_placeholder() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("should not POST unresolved agent config")

    client = AgentsResource(_client(handler))
    config = {"llms": {"llm": {"_type": "openai", "model_name": "$NEMO_DEFAULT_MODEL"}}}

    with (
        patch("nemo_agents_plugin.utils.get_default_model", return_value=None),
        pytest.raises(ValueError, match="NEMO_DEFAULT_MODEL"),
    ):
        client.register(name="calc", config=config)


def test_register_rejects_conflicting_formats() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("should not POST conflicting config formats")

    client = AgentsResource(_client(handler))
    with pytest.raises(ValueError, match="config_format must match config.config_format"):
        client.register(name="calc", config={"config_format": "nemo-agents-spec-v1"}, config_format="nat-workflow-v1")


def test_agents_resource_uses_default_workspace_when_platform_workspace_is_unset() -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        if req.url.path.endswith("/agents"):
            assert _read_json(req) == {"name": "calc"}
        return httpx.Response(201, json={"name": "calc"})

    resource = AgentsResource(_client(handler, workspace=None))

    resource.register(name="calc")
    resource.jobs.execute.create(spec={"agent": "calc", "input": "2+2"})

    assert paths == [
        "/apis/agents/v2/workspaces/default/agents",
        "/apis/agents/v2/workspaces/default/jobs/execute",
    ]


async def test_async_agents_resource_uses_default_workspace_when_platform_workspace_is_unset() -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        return httpx.Response(201, json={"name": "execute-a1b2"})

    await AsyncAgentsResource(_async_client(handler, workspace=None)).jobs.execute.create(
        spec={"agent": "calc", "input": "2+2"}
    )

    assert paths == ["/apis/agents/v2/workspaces/default/jobs/execute"]


# Typed as Any, as an untyped caller's value would be: the runtime check is what's under test.
_NOT_A_CLIENT: Any = object()


def test_agents_resource_rejects_legacy_or_unknown_platform_client() -> None:
    with pytest.raises(TypeError, match="AgentsResource requires .*NemoClient"):
        AgentsResource(_NOT_A_CLIENT)


def test_async_agents_resource_rejects_legacy_or_unknown_platform_client() -> None:
    with pytest.raises(TypeError, match="AsyncAgentsResource requires .*AsyncNemoClient"):
        AsyncAgentsResource(_NOT_A_CLIENT)


def test_deployments_create_uses_client_workspace_by_default() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["path"] = req.url.path
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "calc-dep"})

    client = AgentsResource(_client(handler))

    result = client.deployments.create(agent="calc", deployment_mode="k8s", image="repo/calc:1.0")

    assert result == {"name": "calc-dep"}
    assert captured["path"] == "/apis/agents/v2/workspaces/team-a/deployments"
    assert captured["body"] == {"agent": "calc", "deployment_mode": "k8s", "image": "repo/calc:1.0"}


def test_deployments_create_forwards_image_entrypoint_mode() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "calc-dep"})

    client = AgentsResource(_client(handler))

    client.deployments.create(
        agent="calc",
        deployment_mode="docker",
        image="repo/calc:1.0",
        use_image_entrypoint=True,
        gateway_read_timeout_seconds=900,
    )

    assert captured["body"] == {
        "agent": "calc",
        "deployment_mode": "docker",
        "image": "repo/calc:1.0",
        "use_image_entrypoint": True,
        "gateway_read_timeout_seconds": 900,
    }


def test_deployments_create_rejects_image_entrypoint_for_subprocess() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("should not POST image entrypoint mode for subprocess")

    client = AgentsResource(_client(handler))

    with pytest.raises(ValueError, match="use_image_entrypoint"):
        client.deployments.create(agent="calc", use_image_entrypoint=True)


def test_deployments_create_rejects_image_entrypoint_for_openshell() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("should not POST image entrypoint mode for openshell")

    client = AgentsResource(_client(handler))

    with pytest.raises(ValueError, match="use_image_entrypoint"):
        client.deployments.create(agent="calc", deployment_mode="openshell", use_image_entrypoint=True)


@pytest.mark.parametrize("session_id", ["c46d3588-d205-497f-b96b-37f938263064", "agent-session-RFppQd3GgwudZJeKDx5t8K"])
def test_invoke_sends_session_id_as_header(session_id: str) -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["path"] = req.url.path
        captured["body"] = _read_json(req)
        captured["session_id"] = req.headers.get(SESSION_ID_HEADER)
        return httpx.Response(200, json={"id": "completion-id"})

    client = AgentsResource(_client(handler))

    result = client.invoke(input="Continue", deployment="calc-dep", session_id=session_id)

    assert result == {"id": "completion-id"}
    assert captured["path"] == "/apis/agents/v2/workspaces/team-a/deployments/calc-dep/-/v1/chat/completions"
    assert captured["session_id"] == session_id
    assert captured["body"] == {
        "messages": [{"role": "user", "content": "Continue"}],
        "stream": False,
    }


def test_invoke_without_session_id_omits_header() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["session_id"] = req.headers.get(SESSION_ID_HEADER)
        return httpx.Response(200, json={"id": "completion-id"})

    client = AgentsResource(_client(handler))

    client.invoke(input="Hello", agent="calc")

    assert captured["session_id"] is None


def test_invoke_rejects_empty_session_id() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("should not invoke with an empty session ID")

    client = AgentsResource(_client(handler))

    with pytest.raises(ValueError, match="session_id must not be empty"):
        client.invoke(input="Hello", agent="calc", session_id="")


# ---------------------------------------------------------------------------
# environment / environment-spec / compute-spec resources
# ---------------------------------------------------------------------------


def test_deployments_create_forwards_environment() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "d1"})

    client = AgentsResource(_client(handler, workspace="default"))
    client.deployments.create(agent="calc", environment="default/env1")

    assert captured["body"]["environment"] == "default/env1"


def test_environment_specs_create_posts_inline_fields() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["path"] = req.url.path
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "ben"})

    client = AgentsResource(_client(handler))
    result = client.environment_specs.create(
        name="ben", spec={"env": {"LOG_LEVEL": "debug"}, "secrets": {"TOK": "default/tok"}}
    )

    assert result == {"name": "ben"}
    assert captured["path"] == "/apis/agents/v2/workspaces/team-a/environment-specs"
    assert captured["body"] == {"name": "ben", "env": {"LOG_LEVEL": "debug"}, "secrets": {"TOK": "default/tok"}}


def test_environments_create_with_refs() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["path"] = req.url.path
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "env1"})

    client = AgentsResource(_client(handler, workspace="default"))
    client.environments.create(name="env1", environment_spec="default/ben", compute_spec="default/big")

    assert captured["path"] == "/apis/agents/v2/workspaces/default/environments"
    assert captured["body"]["environment_spec"] == "default/ben"
    assert captured["body"]["compute_spec"] == "default/big"


def test_environments_create_omits_unset_refs() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "env2"})

    client = AgentsResource(_client(handler, workspace="default"))
    client.environments.create(name="env2", environment_spec="default/ben")

    assert "compute_spec" not in captured["body"]
    assert captured["body"]["environment_spec"] == "default/ben"


def test_compute_specs_get_and_delete() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured.setdefault("calls", []).append((req.method, req.url.path))
        if req.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"name": "big"})

    client = AgentsResource(_client(handler))
    got = client.compute_specs.get("big")
    client.compute_specs.delete("big")

    assert got == {"name": "big"}
    assert ("GET", "/apis/agents/v2/workspaces/team-a/compute-specs/big") in captured["calls"]
    assert ("DELETE", "/apis/agents/v2/workspaces/team-a/compute-specs/big") in captured["calls"]


def test_skills_create_list_get_and_delete() -> None:
    calls: list[tuple[str, str]] = []
    bodies: list[dict[str, Any]] = []
    skill = {"name": "code-review", "source": {"fileset": "team-a/review-skills", "path": "code-review"}}
    pagination = {"page": 1, "page_size": 1, "current_page_size": 1, "total_pages": 1, "total_results": 1}
    page = {"data": [skill], "pagination": pagination}

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.method == "POST":
            bodies.append(_read_json(req))
            return httpx.Response(201, json=skill)
        if req.method == "DELETE":
            return httpx.Response(204)
        if req.url.path.endswith("/skills"):
            return httpx.Response(200, json=page)
        return httpx.Response(200, json=skill)

    client = AgentsResource(_client(handler))
    # The source is a typed model or a plain dict; an unset `path` is left out, so the skill is its whole FileSet.
    created = client.skills.create(
        name="code-review",
        source=FilesetSkillSource(fileset="review-skills", path="code-review"),
        description="Reviews a diff.",
    )
    client.skills.create(name="triage", source={"fileset": "triage-skills"})
    listed = client.skills.list()
    got = client.skills.get("code-review")
    client.skills.delete("code-review")

    assert created == got == skill
    assert listed == page
    assert bodies == [
        {
            "name": "code-review",
            "description": "Reviews a diff.",
            "source": {"fileset": "review-skills", "path": "code-review"},
        },
        {"name": "triage", "description": "", "source": {"fileset": "triage-skills"}},
    ]
    skills = "/apis/agents/v2/workspaces/team-a/skills"
    assert calls == [
        ("POST", skills),
        ("POST", skills),
        ("GET", skills),
        ("GET", f"{skills}/code-review"),
        ("DELETE", f"{skills}/code-review"),
    ]


def test_execute_job_create_posts_spec_to_job_collection() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["method"] = req.method
        captured["path"] = req.url.path
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "execute-a1b2"})

    resource = AgentsResource(_client(handler))

    result = resource.jobs.execute.create(spec={"agent": "calc", "input": "2+2"}, workspace="team-a")

    assert result == {"name": "execute-a1b2"}
    assert captured == {
        "method": "POST",
        "path": "/apis/agents/v2/workspaces/team-a/jobs/execute",
        "body": {"spec": {"agent": "calc", "input": "2+2"}},
    }


def test_execute_job_create_omits_name_when_unset() -> None:
    """An omitted name lets the Jobs service generate a unique one."""
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "execute-a1b2"})

    AgentsResource(_client(handler)).jobs.execute.create(spec={"agent": "calc", "input": "hi"})

    assert isinstance(captured["body"], dict)
    assert "name" not in captured["body"]


def test_execute_job_create_includes_name_and_description_when_given() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "execute-a1b2"})

    AgentsResource(_client(handler)).jobs.execute.create(
        spec={"agent": "calc", "input": "hi"}, name="run-1", description="demo"
    )

    assert isinstance(captured["body"], dict)
    assert captured["body"]["name"] == "run-1"
    assert captured["body"]["description"] == "demo"


def test_execute_job_get_and_list_results_paths() -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        if req.url.path.endswith("/results"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "name": "result",
                            "job": "execute-a1b2",
                            "workspace": "team-a",
                            "artifact_url": "fileset://result",
                            "artifact_storage_type": "fileset",
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"name": "execute-a1b2"})

    jobs = AgentsResource(_client(handler)).jobs.execute

    jobs.get("execute-a1b2", workspace="team-a")
    jobs.list_results("execute-a1b2", workspace="team-a")

    assert paths == [
        "/apis/agents/v2/workspaces/team-a/jobs/execute/execute-a1b2",
        "/apis/agents/v2/workspaces/team-a/jobs/execute/execute-a1b2/results",
    ]


def test_execute_job_download_result_returns_bytes() -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        return httpx.Response(200, content=b'{"status": "succeeded"}\n')

    jobs = AgentsResource(_client(handler)).jobs.execute

    content = jobs.download_result("fabric_run_result", job="execute-a1b2", workspace="team-a")

    assert content == b'{"status": "succeeded"}\n'
    assert paths == ["/apis/agents/v2/workspaces/team-a/jobs/execute/execute-a1b2/results/fabric_run_result/download"]


def test_execute_job_download_result_uses_client_workspace_when_unset() -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        return httpx.Response(200, content=b"tarball")

    jobs = AgentsResource(_client(handler, workspace=None)).jobs.execute

    assert jobs.download_result("output_workdir", job="execute-a1b2") == b"tarball"
    assert paths == ["/apis/agents/v2/workspaces/default/jobs/execute/execute-a1b2/results/output_workdir/download"]


@pytest.mark.asyncio
async def test_async_execute_job_download_result_returns_bytes() -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        return httpx.Response(200, content=b"tarball")

    jobs = AsyncAgentsResource(_async_client(handler)).jobs.execute

    assert await jobs.download_result("output_workdir", job="execute-a1b2", workspace="team-a") == b"tarball"
    assert paths == ["/apis/agents/v2/workspaces/team-a/jobs/execute/execute-a1b2/results/output_workdir/download"]


def test_execute_job_get_accepts_workspace_positionally() -> None:
    """Mirrors sibling ``get``/``delete`` methods, which take workspace positional-or-keyword."""
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        return httpx.Response(200, json={"name": "execute-a1b2"})

    jobs = AgentsResource(_client(handler)).jobs.execute

    jobs.get("execute-a1b2", "team-a")

    assert paths[0] == "/apis/agents/v2/workspaces/team-a/jobs/execute/execute-a1b2"


def test_execute_job_create_uses_client_workspace_by_default() -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        return httpx.Response(201, json={"name": "execute-a1b2"})

    AgentsResource(_client(handler, workspace="team-a")).jobs.execute.create(spec={"agent": "calc", "input": "2+2"})

    assert paths[0] == "/apis/agents/v2/workspaces/team-a/jobs/execute"


def test_execute_job_get_and_list_results_use_client_workspace_by_default() -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        if req.url.path.endswith("/results"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "name": "result",
                            "job": "execute-a1b2",
                            "workspace": "team-a",
                            "artifact_url": "fileset://result",
                            "artifact_storage_type": "fileset",
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"name": "execute-a1b2"})

    jobs = AgentsResource(_client(handler, workspace="team-a")).jobs.execute

    jobs.get("execute-a1b2")
    jobs.list_results("execute-a1b2")

    assert paths == [
        "/apis/agents/v2/workspaces/team-a/jobs/execute/execute-a1b2",
        "/apis/agents/v2/workspaces/team-a/jobs/execute/execute-a1b2/results",
    ]


async def test_async_execute_job_create_uses_client_workspace_by_default() -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        return httpx.Response(201, json={"name": "execute-a1b2"})

    async_client = _async_client(handler, workspace="team-a")

    await AsyncAgentsResource(async_client).jobs.execute.create(spec={"agent": "calc", "input": "2+2"})

    assert paths[0] == "/apis/agents/v2/workspaces/team-a/jobs/execute"


async def test_async_execute_job_create_mirrors_sync_shape() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["path"] = req.url.path
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "execute-a1b2"})

    async_client = _async_client(handler, workspace=None)

    result = await AsyncAgentsResource(async_client).jobs.execute.create(
        spec={"agent": "calc", "input": "2+2"}, workspace="team-a"
    )

    assert result == {"name": "execute-a1b2"}
    assert captured["path"] == "/apis/agents/v2/workspaces/team-a/jobs/execute"
    assert captured["body"] == {"spec": {"agent": "calc", "input": "2+2"}}


def test_agents_sdk_resources_registers_both_sync_and_async() -> None:
    assert agents_sdk_resources.sync_resource is AgentsResource
    assert agents_sdk_resources.async_resource is AsyncAgentsResource


def test_environment_specs_create_accepts_typed_model() -> None:
    """A typed ``EnvironmentSpecInline`` sends only the fields that were set."""
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "ben"})

    client = AgentsResource(_client(handler))
    spec = EnvironmentSpecInline(env={"LOG_LEVEL": "debug"}, secrets={"TOK": "default/tok"})
    client.environment_specs.create(name="ben", spec=spec)

    # exclude_unset: provider/description/etc. are NOT sent because the caller
    # never set them — matching the old **spec behavior.
    assert captured["body"] == {"name": "ben", "env": {"LOG_LEVEL": "debug"}, "secrets": {"TOK": "default/tok"}}


def test_environment_specs_create_accepts_dict_spec() -> None:
    """A plain dict passed as ``spec=`` is sent verbatim."""
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "ben"})

    client = AgentsResource(_client(handler))
    client.environment_specs.create(name="ben", spec={"provider": "local"})

    assert captured["body"] == {"name": "ben", "provider": "local"}


def test_environment_specs_create_name_arg_is_authoritative() -> None:
    """An explicit ``name=`` wins over a ``name`` key smuggled in via ``spec``.

    Regression guard: the payload must apply ``name`` AFTER the spec/kwargs
    expansion so a dict spec carrying its own ``name`` cannot silently create the
    resource under a different name than the caller asked for.
    """
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "wanted"})

    client = AgentsResource(_client(handler))
    client.environment_specs.create(name="wanted", spec={"name": "sneaky", "provider": "local"})

    assert captured["body"]["name"] == "wanted"


def test_compute_specs_create_accepts_typed_model() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["path"] = req.url.path
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "big"})

    client = AgentsResource(_client(handler))
    spec = ComputeSpecInline(resources=ComputeResources(limits={"cpu": "2"}))
    client.compute_specs.create(name="big", spec=spec)

    assert captured["path"] == "/apis/agents/v2/workspaces/team-a/compute-specs"
    assert captured["body"] == {"name": "big", "resources": {"limits": {"cpu": "2"}}}


def test_environments_create_accepts_typed_model() -> None:
    """A typed ``AgentEnvironmentInline`` sends its set fields; ref args override."""
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "env1"})

    client = AgentsResource(_client(handler, workspace="default"))
    spec = AgentEnvironmentInline(environment_spec="default/ben")
    client.environments.create(name="env1", spec=spec, compute_spec="default/big")

    assert captured["body"]["name"] == "env1"
    assert captured["body"]["environment_spec"] == "default/ben"
    # explicit compute_spec arg is applied on top of the typed spec
    assert captured["body"]["compute_spec"] == "default/big"


def test_default_headers_are_sent_on_every_request() -> None:
    """``client.default_headers`` (how the CLI threads its token) reach the wire."""
    auth_headers: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        auth_headers.append(req.headers.get("authorization"))
        if req.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"name": "big"})

    client = AgentsResource(_client(handler, default_headers={"Authorization": "Bearer tok-123"}))
    client.compute_specs.create(name="big", spec=ComputeSpecInline())
    client.compute_specs.get("big")
    client.compute_specs.delete("big")

    assert auth_headers == ["Bearer tok-123", "Bearer tok-123", "Bearer tok-123"]


_EMPTY_PAGE = {
    "data": [],
    "pagination": {"page": 1, "page_size": 10, "current_page_size": 0, "total_pages": 1, "total_results": 0},
}


def test_register_sends_labels() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = _read_json(req)
        return httpx.Response(201, json={"name": "calc"})

    AgentsResource(_client(handler)).register(name="calc", labels={"acme/owner": "insights"})

    assert captured["body"]["labels"] == {"acme/owner": "insights"}


def test_list_filters_by_labels() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["path"] = req.url.path
        captured["filter"] = req.url.params.get("filter")
        return httpx.Response(200, json=_EMPTY_PAGE)

    AgentsResource(_client(handler)).list(labels={"acme/target": "team-a/bot", "team": "search"})

    assert captured["path"] == "/apis/agents/v2/workspaces/team-a/agents"
    assert json.loads(captured["filter"]) == {
        "labels.acme/target": "team-a/bot",
        "labels.team": "search",
    }


def test_execute_job_list_filters_by_agent_refs() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["path"] = req.url.path
        captured["filter"] = req.url.params.get("filter")
        return httpx.Response(200, json=_EMPTY_PAGE)

    AgentsResource(_client(handler)).jobs.execute.list(agents=["research/x", "team-a/y"])

    assert captured["path"] == "/apis/agents/v2/workspaces/team-a/jobs/execute"
    assert json.loads(captured["filter"]) == {"spec.agent_ref": {"$in": ["research/x", "team-a/y"]}}


async def test_async_execute_job_list_filters_by_agent_refs() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["filter"] = req.url.params.get("filter")
        return httpx.Response(200, json=_EMPTY_PAGE)

    await AsyncAgentsResource(_async_client(handler)).jobs.execute.list(agents=["research/x"])

    assert json.loads(captured["filter"]) == {"spec.agent_ref": {"$in": ["research/x"]}}


def test_execute_job_list_qualifies_bare_agent_name_with_listing_workspace() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["path"] = req.url.path
        captured["filter"] = req.url.params.get("filter")
        return httpx.Response(200, json=_EMPTY_PAGE)

    AgentsResource(_client(handler)).jobs.execute.list("research", agents=["x", "team-a/y"])

    assert captured["path"] == "/apis/agents/v2/workspaces/research/jobs/execute"
    assert json.loads(captured["filter"]) == {"spec.agent_ref": {"$in": ["research/x", "team-a/y"]}}


def test_execute_job_list_qualifies_bare_agent_name_with_client_workspace() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["filter"] = req.url.params.get("filter")
        return httpx.Response(200, json=_EMPTY_PAGE)

    AgentsResource(_client(handler)).jobs.execute.list(agents=["x"])

    assert json.loads(captured["filter"]) == {"spec.agent_ref": {"$in": ["team-a/x"]}}


async def test_async_execute_job_list_qualifies_bare_agent_name() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["filter"] = req.url.params.get("filter")
        return httpx.Response(200, json=_EMPTY_PAGE)

    await AsyncAgentsResource(_async_client(handler)).jobs.execute.list(agents=["x"])

    assert json.loads(captured["filter"]) == {"spec.agent_ref": {"$in": ["team-a/x"]}}


def test_execute_job_list_across_workspaces_accepts_qualified_refs() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["path"] = req.url.path
        captured["filter"] = req.url.params.get("filter")
        return httpx.Response(200, json=_EMPTY_PAGE)

    AgentsResource(_client(handler)).jobs.execute.list("-", agents=["research/x"])

    assert captured["path"] == "/apis/agents/v2/workspaces/-/jobs/execute"
    assert json.loads(captured["filter"]) == {"spec.agent_ref": {"$in": ["research/x"]}}


def test_execute_job_list_across_workspaces_rejects_bare_agent_name() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("should not list with a bare name across workspaces")

    with pytest.raises(ValueError, match="'workspace/x'"):
        AgentsResource(_client(handler)).jobs.execute.list("-", agents=["x"])


@pytest.mark.parametrize("ref", ["a/b/c", "a/", "/b", ""])
def test_execute_job_list_rejects_malformed_agent_ref(ref: str) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("should not list with a malformed ref")

    with pytest.raises(ValueError, match="invalid entity reference"):
        AgentsResource(_client(handler)).jobs.execute.list(agents=[ref])
