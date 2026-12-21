# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""E2E tests for the nemo-agents plugin.

These tests cover the backend-agnostic API and SDK surface.
"""

import time
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import NemoHTTPError
from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceRequest
from nhx.testing import MockProviderResponse, add_mock_provider

from e2e.agents_deploy_helpers import agents_resource

pytestmark = [pytest.mark.e2e_config("e2e/configs/local-subprocess.yaml")]

_TEST_AGENT_RESPONSE = "The answer to your question is 42."
_NEMO_AGENTS_SPEC_CONFIG_FORMAT = "nemo-agents-spec-v1"


def _unique_name(prefix: str) -> str:
    return f"e2e-{prefix}-{uuid.uuid4().hex[:8]}"


def _chat_completion_response(content: str, model: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-agents-e2e",
        "object": "chat.completion",
        "model": model,
        "choices": [
            {
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
                "index": 0,
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _mock_backed_agent_config(model_name: str) -> dict[str, Any]:
    return {
        "llms": {
            "main": {
                "_type": "openai",
                "model_name": model_name,
            }
        },
        "workflow": {
            "_type": "chat_completion",
            "llm_name": "main",
        },
    }


def _agent_config(label: str) -> dict[str, Any]:
    """Return a minimal legacy NAT config payload for API persistence tests.

    The create/list/get/delete API stores the config but does not execute it.
    Runtime-valid NAT configs are covered by the deployment tests.
    """
    return {
        "config_format": "nat-workflow-v1",
        "workflow": {
            "_type": "e2e-placeholder-agent",
            "label": label,
        },
    }


def _platform_agent_config(label: str) -> dict[str, Any]:
    """Leave the Fabric format implicit to exercise the registration default."""
    return {
        "name": label,
        "default_harness": "hermes",
        "harnesses": {
            "hermes": {
                "kind": "hermes",
            }
        },
    }


def _page_data(page: Any) -> list[dict[str, Any]]:
    if isinstance(page, dict):
        data = page.get("data", [])
    else:
        data = getattr(page, "data", [])
    assert isinstance(data, list)
    return data


def _pagination(page: Any) -> dict[str, Any]:
    if isinstance(page, dict):
        pagination = page.get("pagination")
    else:
        pagination = getattr(page, "pagination", None)
    assert isinstance(pagination, dict)
    return pagination


HTTPStatusException = httpx.HTTPStatusError | NemoHTTPError


def _http_status(exc: HTTPStatusException) -> int:
    return exc.status_code if isinstance(exc, NemoHTTPError) else exc.response.status_code


def _http_error_text(exc: HTTPStatusException) -> str:
    if isinstance(exc, NemoHTTPError):
        return str(exc.body) if exc.body is not None else str(exc)
    return exc.response.text


def _assert_http_status(exc_info: pytest.ExceptionInfo[HTTPStatusException], status_code: int) -> None:
    assert _http_status(exc_info.value) == status_code


def _assert_deployment_status(status: str) -> None:
    assert status in {"pending", "starting", "running", "failed"}


def _get_agents_page(
    client: NemoClient,
    workspace: str,
    *,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    response = client._client.get(
        f"/apis/agents/v2/workspaces/{workspace}/agents",
        params=params,
    )
    response.raise_for_status()
    return response.json()


def _delete_agent_if_exists(client: NemoClient, *, workspace: str, name: str) -> None:
    try:
        agents_resource(client).delete(name, workspace=workspace)
    except (httpx.HTTPStatusError, NemoHTTPError) as exc:
        if _http_status(exc) != 404:
            raise


def _delete_deployment_if_exists(client: NemoClient, *, workspace: str, name: str) -> None:
    try:
        agents_resource(client).deployments.delete(name, workspace=workspace)
    except (httpx.HTTPStatusError, NemoHTTPError) as exc:
        if _http_status(exc) == 404:
            return
        if _http_status(exc) in {409, 500}:
            try:
                agents_resource(client).deployments.get(name, workspace=workspace)
            except (httpx.HTTPStatusError, NemoHTTPError) as get_exc:
                if _http_status(get_exc) == 404:
                    return
        raise


def _get_deployment_log_text(client: NemoClient, *, workspace: str, name: str) -> str:
    try:
        response = client._client.get(
            f"/apis/agents/v2/workspaces/{workspace}/deployments/{name}/logs",
            params={"tail": 50},
        )
        response.raise_for_status()
    except (httpx.HTTPStatusError, NemoHTTPError) as exc:
        return _http_error_text(exc)

    payload = response.json()
    lines = _page_data(payload)
    return "\n".join(str(line.get("message", line)) for line in lines)


def _wait_for_deployment_deleted(
    client: NemoClient,
    *,
    workspace: str,
    name: str,
    timeout_seconds: float = 60,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_status: str | None = None

    while time.monotonic() < deadline:
        try:
            deployment = agents_resource(client).deployments.get(name, workspace=workspace)
            last_status = deployment.get("status")
        except (httpx.HTTPStatusError, NemoHTTPError) as exc:
            if _http_status(exc) == 404:
                return
            raise

        time.sleep(1)

    pytest.fail(f"Deployment {name!r} was not deleted within {timeout_seconds}s; last status={last_status!r}")


def _wait_for_deployment_running(
    client: NemoClient,
    *,
    workspace: str,
    name: str,
    timeout_seconds: float = 300,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    last_deployment: dict[str, Any] | None = None

    while time.monotonic() < deadline:
        deployment = agents_resource(client).deployments.get(name, workspace=workspace)
        last_deployment = deployment
        status = deployment["status"]

        if status == "running":
            assert deployment["endpoint"]
            return deployment
        if status == "failed":
            logs = _get_deployment_log_text(client, workspace=workspace, name=name)
            pytest.fail(f"Deployment {name!r} failed: {deployment.get('error', '')}\n{logs}")

        time.sleep(2)

    pytest.fail(f"Deployment {name!r} did not reach running within {timeout_seconds}s: {last_deployment}")


def test_agent_create_list_get_delete_lifecycle(client: NemoClient, workspace: str) -> None:
    """Create, list, get, and delete an agent through the plugin agents resource."""
    name = _unique_name("agent")
    config = _agent_config(name)

    created = agents_resource(client).register(
        workspace=workspace,
        name=name,
        description="E2E agent lifecycle test",
        config=config,
    )
    assert created["name"] == name
    assert created["workspace"] == workspace
    assert created["description"] == "E2E agent lifecycle test"
    assert created["config"] == config
    assert created["config_format"] == "nat-workflow-v1"

    try:
        retrieved = agents_resource(client).get(name, workspace=workspace)
        assert retrieved["name"] == name
        assert retrieved["config"] == config

        listed = agents_resource(client).list(workspace=workspace)
        listed_names = {agent["name"] for agent in _page_data(listed)}
        assert name in listed_names
    finally:
        _delete_agent_if_exists(client, workspace=workspace, name=name)

    with pytest.raises((httpx.HTTPStatusError, NemoHTTPError)) as exc_info:
        agents_resource(client).get(name, workspace=workspace)
    _assert_http_status(exc_info, 404)


def test_agent_duplicate_create_returns_conflict(client: NemoClient, workspace: str) -> None:
    name = _unique_name("duplicate")
    agents_resource(client).register(workspace=workspace, name=name, config=_agent_config(name))

    try:
        with pytest.raises((httpx.HTTPStatusError, NemoHTTPError)) as exc_info:
            agents_resource(client).register(workspace=workspace, name=name, config=_agent_config(f"{name}-again"))
        _assert_http_status(exc_info, 409)
    finally:
        _delete_agent_if_exists(client, workspace=workspace, name=name)


def test_agent_missing_get_and_delete_return_not_found(client: NemoClient, workspace: str) -> None:
    missing_name = _unique_name("missing")

    with pytest.raises((httpx.HTTPStatusError, NemoHTTPError)) as get_exc_info:
        agents_resource(client).get(missing_name, workspace=workspace)
    _assert_http_status(get_exc_info, 404)

    with pytest.raises((httpx.HTTPStatusError, NemoHTTPError)) as delete_exc_info:
        agents_resource(client).delete(missing_name, workspace=workspace)
    _assert_http_status(delete_exc_info, 404)


def test_agent_list_pagination_sorting_and_filtering(client: NemoClient, workspace: str) -> None:
    agent_names = [_unique_name(f"list-{i}") for i in range(3)]
    alternate_name = _unique_name("alternate-format")

    try:
        for name in agent_names:
            agents_resource(client).register(workspace=workspace, name=name, config=_agent_config(name))

        fabric = agents_resource(client).register(
            workspace=workspace,
            name=alternate_name,
            config=_platform_agent_config(alternate_name),
        )
        assert fabric["config_format"] == fabric["config"]["config_format"] == _NEMO_AGENTS_SPEC_CONFIG_FORMAT

        first_page = _get_agents_page(client, workspace, params={"page": 1, "page_size": 2, "sort": "name"})
        assert len(_page_data(first_page)) == 2
        assert _pagination(first_page)["page"] == 1
        assert _pagination(first_page)["page_size"] == 2
        assert _pagination(first_page)["total_results"] >= 4

        all_created_page = _get_agents_page(client, workspace, params={"page_size": 100, "sort": "name"})
        listed_names = [agent["name"] for agent in _page_data(all_created_page) if agent["name"] in agent_names]
        assert listed_names == sorted(agent_names)

        filtered_page = _get_agents_page(
            client,
            workspace,
            params={"page_size": 100, "filter[config_format]": _NEMO_AGENTS_SPEC_CONFIG_FORMAT},
        )
        filtered_names = {agent["name"] for agent in _page_data(filtered_page)}
        assert alternate_name in filtered_names
        assert not filtered_names.intersection(agent_names)
    finally:
        for name in [*agent_names, alternate_name]:
            _delete_agent_if_exists(client, workspace=workspace, name=name)


def test_agents_are_isolated_by_workspace(client: NemoClient, workspace: str) -> None:
    """Agents with the same name can exist independently in two workspaces."""
    workspaces = WorkspacesClient.from_client(client)
    other_workspace = _unique_name("workspace")
    agent_name = _unique_name("shared")
    workspaces.create_workspace(body=CreateWorkspaceRequest(name=other_workspace)).data()

    try:
        agents_resource(client).register(
            workspace=workspace,
            name=agent_name,
            description="Primary workspace agent",
            config=_agent_config(f"{agent_name}-primary"),
        )

        with pytest.raises((httpx.HTTPStatusError, NemoHTTPError)) as exc_info:
            agents_resource(client).get(agent_name, workspace=other_workspace)
        _assert_http_status(exc_info, 404)

        other_list = agents_resource(client).list(workspace=other_workspace)
        assert agent_name not in {agent["name"] for agent in _page_data(other_list)}

        other_agent = agents_resource(client).register(
            workspace=other_workspace,
            name=agent_name,
            description="Secondary workspace agent",
            config=_agent_config(f"{agent_name}-secondary"),
        )
        assert other_agent["workspace"] == other_workspace
        assert other_agent["name"] == agent_name

        primary_agent = agents_resource(client).get(agent_name, workspace=workspace)
        assert primary_agent["workspace"] == workspace
        assert primary_agent["description"] == "Primary workspace agent"

        agents_resource(client).delete(agent_name, workspace=workspace)

        other_agent_after_primary_delete = agents_resource(client).get(agent_name, workspace=other_workspace)
        assert other_agent_after_primary_delete["workspace"] == other_workspace
        assert other_agent_after_primary_delete["description"] == "Secondary workspace agent"
    finally:
        _delete_agent_if_exists(client, workspace=workspace, name=agent_name)
        _delete_agent_if_exists(client, workspace=other_workspace, name=agent_name)
        workspaces.delete_workspace(name=other_workspace).data()


def test_agents_sdk_resource_methods_are_available(client: NemoClient, workspace: str) -> None:
    """Verify the agents SDK resource exposes the expected subprocess-safe methods."""
    agents = agents_resource(client)
    for method_name in ("register", "list", "get", "delete"):
        method = getattr(agents, method_name, None)
        assert isinstance(method, Callable), f"agents_resource(client).{method_name} should be callable"

    for method_name in ("create", "list", "get", "delete"):
        method = getattr(agents.deployments, method_name, None)
        assert isinstance(method, Callable), f"agents_resource(client).deployments.{method_name} should be callable"

    deployments = agents.deployments.list(workspace=workspace)
    assert isinstance(_page_data(deployments), list)


def test_agents_sdk_missing_get_raises_not_found(client: NemoClient, workspace: str) -> None:
    with pytest.raises((httpx.HTTPStatusError, NemoHTTPError)) as exc_info:
        agents_resource(client).get(_unique_name("client-missing"), workspace=workspace)
    _assert_http_status(exc_info, 404)


@pytest.mark.container_only
def test_agent_deployment_missing_agent_returns_not_found(client: NemoClient, workspace: str) -> None:
    with pytest.raises((httpx.HTTPStatusError, NemoHTTPError)) as exc_info:
        agents_resource(client).deployments.create(
            workspace=workspace,
            agent=_unique_name("missing-agent"),
            name=_unique_name("missing-agent-deployment"),
        )
    _assert_http_status(exc_info, 404)


@pytest.mark.subprocess_only
def test_agent_deployment_create_list_get_delete_lifecycle(client: NemoClient, workspace: str) -> None:
    agent_name = _unique_name("deployment-agent")
    deployment_name = _unique_name("deployment")
    agents_resource(client).register(workspace=workspace, name=agent_name, config=_agent_config(agent_name))

    try:
        created = agents_resource(client).deployments.create(
            workspace=workspace,
            agent=agent_name,
            name=deployment_name,
        )
        assert created["name"] == deployment_name
        assert created["workspace"] == workspace
        assert created["agent"] == agent_name
        _assert_deployment_status(created["status"])

        deployments = agents_resource(client).deployments.list(workspace=workspace)
        deployment_names = {deployment["name"] for deployment in _page_data(deployments)}
        assert deployment_name in deployment_names

        retrieved = agents_resource(client).deployments.get(deployment_name, workspace=workspace)
        assert retrieved["name"] == deployment_name
        assert retrieved["workspace"] == workspace
        assert retrieved["agent"] == agent_name
        assert isinstance(retrieved["config"], dict)
        _assert_deployment_status(retrieved["status"])
    finally:
        _delete_deployment_if_exists(client, workspace=workspace, name=deployment_name)
        _wait_for_deployment_deleted(client, workspace=workspace, name=deployment_name)
        _delete_agent_if_exists(client, workspace=workspace, name=agent_name)

    with pytest.raises((httpx.HTTPStatusError, NemoHTTPError)) as exc_info:
        agents_resource(client).deployments.get(deployment_name, workspace=workspace)
    _assert_http_status(exc_info, 404)


@pytest.mark.subprocess_only
def test_agent_delete_is_blocked_while_deployment_is_active(client: NemoClient, workspace: str) -> None:
    agent_name = _unique_name("blocked-delete-agent")
    deployment_name = _unique_name("blocked-delete-deployment")
    agents_resource(client).register(workspace=workspace, name=agent_name, config=_agent_config(agent_name))

    try:
        deployment = agents_resource(client).deployments.create(
            workspace=workspace,
            agent=agent_name,
            name=deployment_name,
        )
        _assert_deployment_status(deployment["status"])

        with pytest.raises((httpx.HTTPStatusError, NemoHTTPError)) as exc_info:
            agents_resource(client).delete(agent_name, workspace=workspace)
        _assert_http_status(exc_info, 409)

        agent = agents_resource(client).get(agent_name, workspace=workspace)
        assert agent["name"] == agent_name
    finally:
        _delete_deployment_if_exists(client, workspace=workspace, name=deployment_name)
        _wait_for_deployment_deleted(client, workspace=workspace, name=deployment_name)
        _delete_agent_if_exists(client, workspace=workspace, name=agent_name)


@pytest.mark.container_only
def test_agent_gateway_missing_deployment_returns_not_found(client: NemoClient, workspace: str) -> None:
    with pytest.raises((httpx.HTTPStatusError, NemoHTTPError)) as exc_info:
        agents_resource(client).invoke(
            workspace=workspace,
            deployment=_unique_name("missing-deployment"),
            input="hello",
        )
    _assert_http_status(exc_info, 404)


@pytest.mark.subprocess_only
def test_agent_deployment_reaches_running(client: NemoClient, workspace: str) -> None:
    agent_name = _unique_name("running-agent")
    deployment_name = _unique_name("running-deployment")
    model_name = _unique_name("agent-model")
    add_mock_provider(
        client,
        workspace=workspace,
        name=_unique_name("agent-provider"),
        mock_response_body_by_model={
            f"{workspace}/{model_name}": [
                MockProviderResponse(response_body=_chat_completion_response(_TEST_AGENT_RESPONSE, model_name)),
            ],
        },
        served_models={model_name: model_name},
    )
    agents_resource(client).register(
        workspace=workspace,
        name=agent_name,
        config=_mock_backed_agent_config(f"{workspace}/{model_name}"),
        config_format="nat-workflow-v1",
    )

    try:
        agents_resource(client).deployments.create(
            workspace=workspace,
            agent=agent_name,
            name=deployment_name,
        )
        deployment = _wait_for_deployment_running(client, workspace=workspace, name=deployment_name)
        assert deployment["agent"] == agent_name
        assert deployment["endpoint"]
    finally:
        _delete_deployment_if_exists(client, workspace=workspace, name=deployment_name)
        _wait_for_deployment_deleted(client, workspace=workspace, name=deployment_name)
        _delete_agent_if_exists(client, workspace=workspace, name=agent_name)
