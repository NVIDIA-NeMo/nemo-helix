# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for Agent Deployment route handlers."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_agents_plugin.api.v2 import deployments as deployments_router_module
from nemo_agents_plugin.api.v2.dependencies import get_entity_client, get_files_client
from nemo_agents_plugin.config import AgentsConfig
from nemo_agents_plugin.entities import (
    NAT_WORKFLOW_CONFIG_FORMAT,
    NEMO_AGENTS_SPEC_CONFIG_FORMAT,
    Agent,
    AgentComputeSpec,
    AgentDeployment,
    AgentEnvironment,
    AgentEnvironmentInline,
    AgentEnvironmentSpec,
    ComputeResources,
    ComputeSpecInline,
    DeploymentStatus,
    EnvironmentSpecInline,
)
from nemo_deployments_plugin.config import DeploymentsConfig, ExecutorConfigEntry
from nemo_deployments_plugin.entities import Deployment
from nemo_helix_plugin.agents.types import ReferenceConfig
from nemo_helix_plugin.api import response_policy
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.capabilities import CapabilityUnavailableError
from nemo_helix_plugin.client.errors import NotFoundError as PluginClientNotFoundError
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.entity_client import (
    NemoEntityConflictError,
    NemoEntityNotFoundError,
    NemoEntityValidationError,
)
from nemo_helix_plugin.files.storage_config import GithubStorageConfig, LocalStorageConfig, StorageConfig
from nemo_helix_plugin.refs import FilesetRef

NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def policy_auth_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(response_policy, "current_auth_client", lambda request: SimpleNamespace(auth_enabled=False))


def _fabric_agent_config() -> dict[str, Any]:
    return {
        "config_format": NEMO_AGENTS_SPEC_CONFIG_FORMAT,
        "name": "fabric-agent",
        "description": "Fabric-backed agent",
        "default_harness": "hermes",
        "harnesses": {
            "hermes": {
                "kind": "hermes",
            },
        },
        "models": {
            "default": {
                "provider": "openai",
                "model": "openai/gpt-5.4",
            },
        },
    }


def _make_agent(
    *,
    name: str = "fabric-agent",
    workspace: str = "default",
    config: dict[str, Any] | None = None,
    config_format: str = NEMO_AGENTS_SPEC_CONFIG_FORMAT,
) -> Agent:
    agent = Agent(
        name=name,
        workspace=workspace,
        config=config if config is not None else _fabric_agent_config(),
        config_format=config_format,
    )
    agent._id = f"agent-{name}-id"
    agent._created_at = NOW
    return agent


def _make_deployment(
    *,
    name: str = "fabric-dep",
    workspace: str = "default",
    agent: str = "fabric-agent",
    status: DeploymentStatus = "pending",
) -> AgentDeployment:
    deployment = AgentDeployment(name=name, workspace=workspace, agent=agent, status=status)
    deployment._id = f"deployment-{name}-id"
    deployment._created_at = NOW
    return deployment


def _files_client(storage: StorageConfig | None = None) -> AsyncMock:
    """A files client whose Ethos fileset is absent unless *storage* is given."""
    client = AsyncMock()
    if storage is None:
        client.get_fileset = AsyncMock(
            side_effect=PluginClientNotFoundError(httpx.Response(404, json={"detail": "not found"}))
        )
        return client

    response = AsyncMock()
    response.data = lambda: SimpleNamespace(storage=storage)
    client.get_fileset = AsyncMock(return_value=response)
    return client


def _github_storage(revision: str, original_revision: str) -> GithubStorageConfig:
    return GithubStorageConfig(owner="acme", repo="agents", revision=revision, original_revision=original_revision)


def _test_client(mock_entity_client: AsyncMock, mock_files_client: AsyncMock | None = None) -> TestClient:
    app = FastAPI()
    app.include_router(
        deployments_router_module.router,
        prefix="/apis/agents/v2/workspaces/{workspace}",
    )
    app.dependency_overrides[get_entity_client] = lambda: mock_entity_client
    app.dependency_overrides[get_files_client] = lambda: mock_files_client or _files_client()

    return TestClient(app, raise_server_exceptions=False)


def _configure_deployments(
    monkeypatch: pytest.MonkeyPatch,
    *,
    executors: dict[str, str],
    default_executor: str | None = None,
    docker_executor: str | None = None,
    k8s_executor: str | None = None,
    openshell_executor: str | None = None,
    default_image: str = "",
    docker_available: bool = True,
    executor_configs: dict[str, dict[str, Any]] | None = None,
) -> list[str | None]:
    configs = executor_configs or {}
    deployments_cfg = DeploymentsConfig(
        executors=[
            ExecutorConfigEntry(name=name, backend=backend, config=configs.get(name, {}))
            for name, backend in executors.items()
        ]
    )
    monkeypatch.setattr(DeploymentsConfig, "get", classmethod(lambda cls: deployments_cfg))
    agents_cfg = AgentsConfig.get()
    monkeypatch.setattr(agents_cfg.deployments, "default_executor", default_executor)
    monkeypatch.setattr(agents_cfg.deployments, "docker_executor", docker_executor)
    monkeypatch.setattr(agents_cfg.deployments, "k8s_executor", k8s_executor)
    monkeypatch.setattr(agents_cfg.deployments, "openshell_executor", openshell_executor)
    monkeypatch.setattr(agents_cfg.deployments, "default_image", default_image)
    monkeypatch.setattr(AgentsConfig, "get", classmethod(lambda cls: agents_cfg))

    probed_hosts: list[str | None] = []

    def _require_docker(*, docker_host: str | None = None, **_: Any) -> None:
        probed_hosts.append(docker_host)
        if not docker_available:
            raise CapabilityUnavailableError("Docker daemon unreachable (tcp://10.20.0.5:2376)")

    monkeypatch.setattr("nemo_agents_plugin.runner.deployments_backend.require_docker", _require_docker)
    return probed_hosts


def test_list_deployments_redacts_read_protected_error_details() -> None:
    deployment = _make_deployment(status="failed")
    deployment.error = "Process exited with code 1. Last log lines:\nactionable startup diagnostic"
    mock_entity_client = AsyncMock()
    mock_entity_client.list = AsyncMock(return_value=SimpleNamespace(data=[deployment], pagination=None))
    client = _test_client(mock_entity_client)

    response = client.get("/apis/agents/v2/workspaces/default/deployments")

    assert response.status_code == 200
    assert response.json()["data"][0]["error"] == ""
    assert deployment.error.endswith("actionable startup diagnostic")


class TestSpecRevisionSnapshot:
    @staticmethod
    def _create(files_client: AsyncMock, *, agent: Agent | None = None) -> AgentDeployment:
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=agent or _make_agent())
        mock_entity_client.create = AsyncMock(side_effect=lambda deployment: deployment)
        client = _test_client(mock_entity_client, files_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={"agent": "fabric-agent", "name": "fabric-dep"},
        )

        assert resp.status_code == 201
        assert resp.json()["source_fileset"] == mock_entity_client.create.call_args[0][0].source_fileset
        return mock_entity_client.create.call_args[0][0]

    @pytest.mark.parametrize("source_fileset", [None, FilesetRef("agent-source"), FilesetRef("sources/agent-source")])
    def test_records_the_revision_the_deployment_stages(self, source_fileset: FilesetRef | None) -> None:
        files_client = _files_client(_github_storage(revision="abc123", original_revision="main"))
        agent = _make_agent()
        agent.reference = ReferenceConfig(fileset=source_fileset)

        deployment = self._create(files_client, agent=agent)

        assert deployment.spec_revision == "abc123"
        assert deployment.spec_tracked_revision == "main"
        workspace = "sources" if source_fileset and "/" in source_fileset else "default"
        name = "agent-source" if source_fileset else "fabric-agent-ethos"
        assert deployment.source_fileset == (f"{workspace}/{name}" if source_fileset else None)
        assert all(
            call.kwargs == {"workspace": workspace, "name": name} for call in files_client.get_fileset.await_args_list
        )

    @pytest.mark.parametrize(
        "error,status_code",
        [(PluginClientNotFoundError(httpx.Response(404)), 400), (PermissionDeniedError(httpx.Response(403)), 403)],
    )
    def test_rejects_unavailable_explicit_source(self, error: Exception, status_code: int) -> None:
        agent = _make_agent()
        agent.reference = ReferenceConfig(fileset=FilesetRef("sources/agent-source"))
        entity_client = AsyncMock()
        entity_client.get.return_value = agent
        files_client = AsyncMock()
        files_client.get_fileset.side_effect = error

        response = _test_client(entity_client, files_client).post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={"agent": "fabric-agent", "name": "fabric-dep"},
        )

        assert response.status_code == status_code
        assert "sources/agent-source" in response.json()["detail"]
        entity_client.create.assert_not_awaited()

    def test_a_fileset_pinned_to_a_commit_tracks_nothing(self) -> None:
        sha = "1" * 40
        deployment = self._create(_files_client(_github_storage(revision=sha, original_revision=sha)))

        assert deployment.spec_revision == sha
        assert deployment.spec_tracked_revision == ""

    def test_reads_no_fileset_for_an_agent_that_does_not_stage_one(self) -> None:
        files_client = _files_client(_github_storage(revision="abc123", original_revision="main"))
        nat_agent = _make_agent(
            name="nat-agent",
            config={"workflow": {"_type": "chat_completion"}},
            config_format=NAT_WORKFLOW_CONFIG_FORMAT,
        )

        deployment = self._create(files_client, agent=nat_agent)

        assert deployment.spec_revision == ""
        assert deployment.spec_tracked_revision == ""
        files_client.get_fileset.assert_not_awaited()

    def test_records_nothing_for_an_agent_with_no_fileset(self) -> None:
        deployment = self._create(_files_client())

        assert deployment.spec_revision == ""
        assert deployment.spec_tracked_revision == ""

    def test_records_nothing_for_a_backend_that_pins_no_revision(self) -> None:
        deployment = self._create(_files_client(LocalStorageConfig(path="/data")))

        assert deployment.spec_revision == ""
        assert deployment.spec_tracked_revision == ""

    def test_an_unreadable_fileset_does_not_fail_the_deployment(self) -> None:
        files_client = AsyncMock()
        files_client.get_fileset = AsyncMock(side_effect=RuntimeError("files service down"))

        deployment = self._create(files_client)

        assert deployment.spec_revision == ""
        assert deployment.status == "pending"


class TestCreateDeployment:
    @pytest.fixture(autouse=True)
    def _reachable_docker_executor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure_deployments(monkeypatch, executors={"local": "docker"}, default_executor="local")

    def test_create_preserves_platform_agent_config(self) -> None:
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=_make_agent())

        async def _save_deployment(deployment: AgentDeployment) -> AgentDeployment:
            deployment._id = f"deployment-{deployment.name}-id"
            deployment._created_at = NOW
            return deployment

        mock_entity_client.create = AsyncMock(side_effect=_save_deployment)
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={"agent": "fabric-agent", "name": "fabric-dep"},
        )

        assert resp.status_code == 201
        created_deployment: AgentDeployment = mock_entity_client.create.call_args[0][0]
        assert created_deployment.config["config_format"] == NEMO_AGENTS_SPEC_CONFIG_FORMAT
        assert created_deployment.config["environment"]["provider"] == "local"
        assert created_deployment.config["models"]["default"]["base_url"] == (
            "http://localhost:8080/apis/inference-gateway/v2/workspaces/default/openai/-/v1"
        )
        assert "functions" not in created_deployment.config
        assert "workflow" not in created_deployment.config

    @pytest.mark.parametrize("use_reference", [False, True])
    def test_create_snapshots_image_entrypoint_mode(self, use_reference: bool) -> None:
        agent = _make_agent()
        if use_reference:
            agent.reference = ReferenceConfig(container_image="hand-built-agent:latest")
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=agent)

        async def _save_deployment(deployment: AgentDeployment) -> AgentDeployment:
            deployment._id = f"deployment-{deployment.name}-id"
            deployment._created_at = NOW
            return deployment

        mock_entity_client.create = AsyncMock(side_effect=_save_deployment)
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={
                "agent": "fabric-agent",
                "name": "fabric-dep",
                "deployment_mode": "docker",
                "image": "" if use_reference else "hand-built-agent:latest",
                "use_image_entrypoint": True,
            },
        )

        assert resp.status_code == 201
        created_deployment: AgentDeployment = mock_entity_client.create.call_args[0][0]
        assert created_deployment.deployment_mode == "docker"
        assert created_deployment.image == "hand-built-agent:latest"
        assert created_deployment.use_image_entrypoint is True

    def test_create_rejects_a_mode_the_executor_will_not_honour(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure_deployments(monkeypatch, executors={"default-exec": "docker"}, default_executor="default-exec")
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=_make_agent())

        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={
                "agent": "fabric-agent",
                "name": "fabric-dep",
                "deployment_mode": "k8s",
                "image": "registry.example/agent:1.0",
            },
        )

        assert resp.status_code == 400
        assert "runs on 'docker'" in resp.json()["detail"]
        # The controller would have failed this on reconcile; nothing should persist.
        mock_entity_client.create.assert_not_called()

    @pytest.mark.parametrize(
        ("config", "expected"),
        [
            ({"executors": {}}, "Set 'agents.deployments.docker_executor' or 'agents.deployments.default_executor'"),
            ({"executors": {"local": "docker"}, "docker_executor": "typo"}, "'typo', which is not listed"),
            (
                {"executors": {"local": "docker"}, "default_executor": "local", "docker_available": False},
                "Docker daemon for executor 'local' was unreachable when last checked",
            ),
        ],
    )
    def test_create_refuses_a_docker_mode_that_cannot_run(
        self, monkeypatch: pytest.MonkeyPatch, config: dict[str, Any], expected: str
    ) -> None:
        _configure_deployments(monkeypatch, **config)
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=_make_agent())
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={
                "agent": "fabric-agent",
                "name": "fabric-dep",
                "deployment_mode": "docker",
                "image": "registry.example/agent:1.0",
            },
        )

        assert resp.status_code == 400
        assert expected in resp.json()["detail"]
        assert "10.20.0.5" not in resp.json()["detail"]
        mock_entity_client.create.assert_not_called()

    @pytest.mark.parametrize("image", ["", "   "])
    def test_create_rejects_container_deployment_with_no_resolvable_image(self, image: str) -> None:
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=_make_agent())
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={"agent": "fabric-agent", "name": "fabric-dep", "deployment_mode": "docker", "image": image},
        )

        assert resp.status_code == 400
        assert "requires a container image" in resp.json()["detail"]
        assert "deployments.default_image" in resp.json()["detail"]
        mock_entity_client.create.assert_not_called()

    @pytest.mark.parametrize("mode", ["docker", "k8s", "openshell"])
    @pytest.mark.parametrize(
        ("request_image", "reference_image", "expected_image"),
        [
            ("", None, ""),
            ("   ", None, ""),
            ("", "registry.example/agent:registered", "registry.example/agent:registered"),
            ("   ", "registry.example/agent:registered", "registry.example/agent:registered"),
            ("registry.example/agent:override", "registry.example/agent:registered", "registry.example/agent:override"),
            (
                "  registry.example/agent:override  ",
                "registry.example/agent:registered",
                "registry.example/agent:override",
            ),
        ],
    )
    def test_create_resolves_container_image(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mode: str,
        request_image: str,
        reference_image: str | None,
        expected_image: str,
    ) -> None:
        _configure_deployments(
            monkeypatch,
            executors={"local": mode},
            default_executor="local",
            default_image="registry.example/agent:pinned",
        )

        agent = _make_agent()
        if reference_image is not None:
            agent.reference = ReferenceConfig(container_image=reference_image)
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=agent)

        async def _save_deployment(deployment: AgentDeployment) -> AgentDeployment:
            deployment._id = f"deployment-{deployment.name}-id"
            deployment._created_at = NOW
            return deployment

        mock_entity_client.create = AsyncMock(side_effect=_save_deployment)
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={"agent": "fabric-agent", "name": "fabric-dep", "deployment_mode": mode, "image": request_image},
        )

        assert resp.status_code == 201
        created_deployment: AgentDeployment = mock_entity_client.create.call_args[0][0]
        assert created_deployment.image == expected_image

    def test_create_ignores_raw_auth_context_headers(self) -> None:
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=_make_agent())

        async def _save_deployment(deployment: AgentDeployment) -> AgentDeployment:
            deployment._id = f"deployment-{deployment.name}-id"
            deployment._created_at = NOW
            return deployment

        mock_entity_client.create = AsyncMock(side_effect=_save_deployment)
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={
                "agent": "fabric-agent",
                "name": "fabric-dep",
                "deployment_mode": "docker",
                "image": "registry.example/agent:1.0",
            },
            headers={
                "X-NHX-Principal-Id": "user:alice",
                "X-NHX-Principal-Email": "alice@example.com",
                "X-NHX-Principal-Groups": "research,platform",
            },
        )

        assert resp.status_code == 201
        created_deployment: AgentDeployment = mock_entity_client.create.call_args[0][0]
        assert created_deployment.auth_context is None

    def test_create_captures_runtime_auth_context(self) -> None:
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=_make_agent())

        async def _save_deployment(deployment: AgentDeployment) -> AgentDeployment:
            deployment._id = f"deployment-{deployment.name}-id"
            deployment._created_at = NOW
            return deployment

        mock_entity_client.create = AsyncMock(side_effect=_save_deployment)
        client = _test_client(mock_entity_client)

        with patch(
            "nemo_agents_plugin.api.v2.deployments.current_auth_context",
            return_value=AuthContext(
                principal_id="bearer@example.com",
                principal_email="bearer@example.com",
                principal_groups=["runtime"],
            ),
        ):
            resp = client.post(
                "/apis/agents/v2/workspaces/default/deployments",
                json={
                    "agent": "fabric-agent",
                    "name": "fabric-dep",
                    "deployment_mode": "docker",
                    "image": "registry.example/agent:1.0",
                },
            )

        assert resp.status_code == 201
        created_deployment: AgentDeployment = mock_entity_client.create.call_args[0][0]
        assert created_deployment.auth_context is not None
        assert created_deployment.auth_context.principal_id == "bearer@example.com"
        assert created_deployment.auth_context.principal_email == "bearer@example.com"
        assert created_deployment.auth_context.principal_groups == ["runtime"]

    @pytest.mark.parametrize("reference_image", [None, "registry.example/agent:registered"])
    def test_create_allows_subprocess_deployment_without_an_image(self, reference_image: str | None) -> None:
        agent = _make_agent()
        agent.reference = ReferenceConfig(container_image=reference_image)
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=agent)

        async def _save_deployment(deployment: AgentDeployment) -> AgentDeployment:
            deployment._id = f"deployment-{deployment.name}-id"
            deployment._created_at = NOW
            return deployment

        mock_entity_client.create = AsyncMock(side_effect=_save_deployment)
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={"agent": "fabric-agent", "name": "fabric-dep", "deployment_mode": "subprocess"},
        )

        assert resp.status_code == 201
        assert mock_entity_client.create.call_args[0][0].image == ""

    def test_create_rejects_subprocess_when_turned_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure_deployments(monkeypatch, executors={})
        monkeypatch.setattr(AgentsConfig.get(), "subprocess_enabled", False)
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=_make_agent())
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={"agent": "fabric-agent", "name": "fabric-dep", "deployment_mode": "subprocess"},
        )

        assert resp.status_code == 400
        assert "'subprocess' is disabled" in resp.json()["detail"]
        mock_entity_client.create.assert_not_called()

    def test_create_rejects_image_entrypoint_for_subprocess(self) -> None:
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=_make_agent())
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={"agent": "fabric-agent", "name": "fabric-dep", "use_image_entrypoint": True},
        )

        assert resp.status_code == 400
        assert "use_image_entrypoint requires deployment_mode" in resp.json()["detail"]
        mock_entity_client.create.assert_not_called()

    def test_create_rejects_image_entrypoint_for_openshell(self) -> None:
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=_make_agent())
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={
                "agent": "fabric-agent",
                "name": "fabric-dep",
                "deployment_mode": "openshell",
                "use_image_entrypoint": True,
            },
        )

        assert resp.status_code == 400
        assert "not supported for deployment_mode 'openshell'" in resp.json()["detail"]
        mock_entity_client.create.assert_not_called()

    def test_create_with_environment_ref_snapshots_config_and_compute(self) -> None:
        agent = _make_agent()
        environment = AgentEnvironment(
            name="env1",
            workspace="default",
            environment_spec="default/espec",
            compute_spec="default/cspec",
        )
        espec = AgentEnvironmentSpec(
            name="espec",
            workspace="default",
            env={"CUSTOM": "from-spec"},
            secrets={"APP_TOKEN": "default/app-token"},
        )
        cspec = AgentComputeSpec(name="cspec", workspace="default", resources=ComputeResources(limits={"cpu": "2"}))

        mock_entity_client = AsyncMock()
        # get order: agent (route), then AgentEnvironment, env spec, compute spec (resolver).
        mock_entity_client.get = AsyncMock(side_effect=[agent, environment, espec, cspec])

        async def _save_deployment(deployment: AgentDeployment) -> AgentDeployment:
            deployment._id = f"deployment-{deployment.name}-id"
            deployment._created_at = NOW
            return deployment

        mock_entity_client.create = AsyncMock(side_effect=_save_deployment)
        client = _test_client(mock_entity_client)
        secrets_client = AsyncMock(spec=deployments_router_module.AsyncSecretsClient)

        with patch.object(deployments_router_module.AsyncSecretsClient, "from_client", return_value=secrets_client):
            resp = client.post(
                "/apis/agents/v2/workspaces/default/deployments",
                json={"agent": "fabric-agent", "name": "fabric-dep", "environment": "default/env1"},
            )

        assert resp.status_code == 201
        secrets_client.get_secret.assert_awaited_once_with(workspace="default", name="app-token")
        created: AgentDeployment = mock_entity_client.create.call_args[0][0]
        # Raw environment ref is snapshotted for provenance.
        assert created.environment == "default/env1"
        # Environment spec env merged into the resolved config.
        assert created.config["environment"]["env"]["CUSTOM"] == "from-spec"
        # Compute spec snapshotted onto the deployment.
        assert created.compute is not None
        assert created.compute.resources.limits == {"cpu": "2"}
        # Secret env references snapshotted (never merged into config as plaintext).
        assert created.secrets == {"APP_TOKEN": "default/app-token"}
        assert "APP_TOKEN" not in created.config.get("environment", {}).get("env", {})

    def test_create_with_inline_environment(self) -> None:
        agent = _make_agent()
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=agent)

        async def _save_deployment(deployment: AgentDeployment) -> AgentDeployment:
            deployment._id = f"deployment-{deployment.name}-id"
            deployment._created_at = NOW
            return deployment

        mock_entity_client.create = AsyncMock(side_effect=_save_deployment)
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={
                "agent": "fabric-agent",
                "name": "fabric-dep",
                "environment": {
                    "environment_spec": {"env": {"INLINE": "yes"}},
                    "compute_spec": {"resources": {"requests": {"cpu": "1"}}},
                },
            },
        )

        assert resp.status_code == 201
        created: AgentDeployment = mock_entity_client.create.call_args[0][0]
        assert created.config["environment"]["env"]["INLINE"] == "yes"
        assert created.compute is not None
        assert created.compute.resources.requests == {"cpu": "1"}
        # Only the agent lookup hit the entity store; inline specs need no deref.
        assert mock_entity_client.get.await_count == 1

    def test_create_rejects_provider_fulfillments_before_saving_deployment(self) -> None:
        entity_client = AsyncMock()
        entity_client.get.return_value = _make_agent()
        client = _test_client(entity_client)
        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={
                "agent": "fabric-agent",
                "name": "fabric-dep",
                "environment": {
                    "environment_spec": {
                        "settings": {
                            "openshell": {
                                "providers": {
                                    "service": {
                                        "profile": "service-read",
                                        "credentials": {"API_TOKEN": "default/service-token"},
                                    }
                                }
                            }
                        },
                    },
                },
            },
        )
        assert resp.status_code == 422
        assert "require a configured OpenShell execution backend" in resp.json()["detail"]
        entity_client.create.assert_not_awaited()

    def test_create_uses_the_agent_default_environment(self) -> None:
        agent = _make_agent(workspace="team")
        agent.environment = AgentEnvironmentInline(
            environment_spec=EnvironmentSpecInline(
                env={"REGION": "us"}, secrets={"REMOTE_AGENT_API_KEY": "remote-key"}
            ),
            compute_spec=ComputeSpecInline(resources=ComputeResources(limits={"cpu": "1"})),
        )
        entity_client = AsyncMock()
        entity_client.get = AsyncMock(return_value=agent)
        entity_client.create = AsyncMock(side_effect=lambda deployment: deployment)
        secrets_client = AsyncMock(spec=deployments_router_module.AsyncSecretsClient)

        with patch.object(deployments_router_module.AsyncSecretsClient, "from_client", return_value=secrets_client):
            resp = _test_client(entity_client).post(
                "/apis/agents/v2/workspaces/team/deployments",
                json={"agent": "fabric-agent", "name": "fabric-dep"},
            )

        assert resp.status_code == 201
        created: AgentDeployment = entity_client.create.call_args[0][0]
        assert created.secrets == {"REMOTE_AGENT_API_KEY": "team/remote-key"}
        assert created.config["environment"]["env"]["REGION"] == "us"
        assert created.compute is not None
        assert created.compute.resources.limits == {"cpu": "1"}
        assert created.environment is None
        secrets_client.get_secret.assert_awaited_once_with(workspace="team", name="remote-key")

    def test_create_layers_the_requested_environment_over_the_agent_default(self) -> None:
        agent = _make_agent()
        agent.environment = AgentEnvironmentInline(
            environment_spec=EnvironmentSpecInline(
                env={"REGION": "us", "TOKEN": "plain"}, secrets={"REMOTE_AGENT_API_KEY": "default/remote-key"}
            ),
            compute_spec=ComputeSpecInline(resources=ComputeResources(limits={"cpu": "1"})),
        )
        entity_client = AsyncMock()
        entity_client.get = AsyncMock(return_value=agent)
        entity_client.create = AsyncMock(side_effect=lambda deployment: deployment)
        secrets_client = AsyncMock(spec=deployments_router_module.AsyncSecretsClient)

        with patch.object(deployments_router_module.AsyncSecretsClient, "from_client", return_value=secrets_client):
            resp = _test_client(entity_client).post(
                "/apis/agents/v2/workspaces/default/deployments",
                json={
                    "agent": "fabric-agent",
                    "name": "fabric-dep",
                    "environment": {
                        "environment_spec": {"env": {"REGION": "eu"}, "secrets": {"TOKEN": "default/token"}},
                        "compute_spec": {"resources": {"limits": {"cpu": "4"}}},
                    },
                },
            )

        assert resp.status_code == 201
        created: AgentDeployment = entity_client.create.call_args[0][0]
        assert created.secrets == {"REMOTE_AGENT_API_KEY": "default/remote-key", "TOKEN": "default/token"}
        assert created.config["environment"]["env"]["REGION"] == "eu"
        assert "TOKEN" not in created.config["environment"]["env"]
        assert created.compute is not None
        assert created.compute.resources.limits == {"cpu": "4"}

    @pytest.mark.parametrize(
        ("error_type", "status_code"), [(PluginClientNotFoundError, 404), (PermissionDeniedError, 403)]
    )
    def test_create_refuses_a_secret_the_caller_cannot_read(
        self, error_type: type[PluginClientNotFoundError] | type[PermissionDeniedError], status_code: int
    ) -> None:
        agent = _make_agent()
        agent.environment = AgentEnvironmentInline(
            environment_spec=EnvironmentSpecInline(secrets={"REMOTE_AGENT_API_KEY": "default/remote-key"})
        )
        entity_client = AsyncMock()
        entity_client.get = AsyncMock(return_value=agent)
        secrets_client = AsyncMock(spec=deployments_router_module.AsyncSecretsClient)
        secrets_client.get_secret.side_effect = error_type(httpx.Response(status_code, json={"detail": "no"}))

        with patch.object(deployments_router_module.AsyncSecretsClient, "from_client", return_value=secrets_client):
            resp = _test_client(entity_client).post(
                "/apis/agents/v2/workspaces/default/deployments",
                json={"agent": "fabric-agent", "name": "fabric-dep"},
            )

        assert resp.status_code == status_code
        entity_client.create.assert_not_awaited()

    def test_create_rejects_missing_environment_ref(self) -> None:
        agent = _make_agent()
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(side_effect=[agent, NemoEntityNotFoundError("gone")])
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={"agent": "fabric-agent", "name": "fabric-dep", "environment": "default/missing"},
        )

        assert resp.status_code == 422
        assert "AgentEnvironment 'missing' not found" in resp.json()["detail"]
        mock_entity_client.create.assert_not_called()

    @pytest.mark.parametrize(
        ("config", "error"),
        [
            ({}, "Agent 'default/fabric-agent' has no configuration"),
            ({**_fabric_agent_config(), "default_harness": "missing"}, "Invalid agent config"),
        ],
    )
    @pytest.mark.parametrize("mode", ["subprocess", "docker"])
    def test_create_rejects_invalid_platform_agent_config(self, config: dict[str, Any], error: str, mode: str) -> None:
        agent = _make_agent(config=config)
        agent.reference = ReferenceConfig(container_image="registry.example/agent:registered")
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=agent)
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={"agent": "fabric-agent", "name": "fabric-dep", "deployment_mode": mode},
        )

        assert resp.status_code == 400
        assert error in resp.json()["detail"]
        mock_entity_client.create.assert_not_called()

    @pytest.mark.parametrize(
        "request_fields",
        [
            {"deployment_mode": "subprocess"},
            # A subprocess runs in the platform's own environment, whatever image the request names.
            {"deployment_mode": "subprocess", "image": "acme-agent:1"},
            # Falling back to the platform image still requires a known adapter.
            {"deployment_mode": "docker", "image": "   "},
        ],
    )
    @pytest.mark.usefixtures("installed_adapter_manifests")
    def test_create_rejects_an_unknown_adapter_id(
        self, monkeypatch: pytest.MonkeyPatch, request_fields: dict[str, str]
    ) -> None:
        _configure_deployments(
            monkeypatch,
            executors={"local": "docker"},
            default_executor="local",
            default_image="registry.example/agent:pinned",
        )
        config = _fabric_agent_config()
        config["harnesses"]["hermes"]["kind"] = "nvidia.fabric.hermess"
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=_make_agent(config=config))
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={"agent": "fabric-agent", "name": "fabric-dep", **request_fields},
        )

        assert resp.status_code == 400
        assert "Harness 'hermes': Unsupported harness kind 'nvidia.fabric.hermess'" in resp.json()["detail"]
        assert "accepted when the request names that image" in resp.json()["detail"]
        mock_entity_client.create.assert_not_called()

    @pytest.mark.usefixtures("installed_adapter_manifests")
    @pytest.mark.parametrize("use_reference", [False, True])
    def test_create_leaves_adapter_ids_to_an_agent_image(self, use_reference: bool) -> None:
        """The API can't see a custom image's adapters, so the container checks harness kinds itself."""
        config = _fabric_agent_config()
        config["harnesses"]["hermes"]["kind"] = "acme.custom.native"
        agent = _make_agent(config=config)
        if use_reference:
            agent.reference = ReferenceConfig(container_image="acme-agent:1")
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=agent)

        async def _save_deployment(deployment: AgentDeployment) -> AgentDeployment:
            deployment._id = f"deployment-{deployment.name}-id"
            deployment._created_at = NOW
            return deployment

        mock_entity_client.create = AsyncMock(side_effect=_save_deployment)
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={
                "agent": "fabric-agent",
                "name": "fabric-dep",
                "deployment_mode": "docker",
                "image": "" if use_reference else "acme-agent:1",
            },
        )

        assert resp.status_code == 201
        created_deployment: AgentDeployment = mock_entity_client.create.call_args[0][0]
        assert created_deployment.config["harnesses"]["hermes"]["kind"] == "acme.custom.native"

    def test_create_returns_422_when_the_store_rejects_the_name(self) -> None:
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=_make_agent())
        mock_entity_client.create = AsyncMock(
            side_effect=NemoEntityValidationError("name: string does not match pattern")
        )
        client = _test_client(mock_entity_client)

        resp = client.post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={"agent": "fabric-agent", "name": "my deployment"},
        )

        assert resp.status_code == 422
        assert "pattern" in resp.json()["detail"]


class TestDeleteDeployment:
    def test_delete_marks_deployment_deleting(self) -> None:
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=_make_deployment(status="starting"))
        mock_entity_client.update = AsyncMock(return_value=None)
        client = _test_client(mock_entity_client)

        resp = client.delete("/apis/agents/v2/workspaces/default/deployments/fabric-dep")

        assert resp.status_code == 204
        updated: AgentDeployment = mock_entity_client.update.call_args[0][0]
        assert updated.status == "deleting"

    def test_delete_retries_concurrent_update_conflict(self) -> None:
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(
            side_effect=[
                _make_deployment(status="pending"),
                _make_deployment(status="starting"),
            ]
        )
        mock_entity_client.update = AsyncMock(side_effect=[NemoEntityConflictError("conflict"), None])
        client = _test_client(mock_entity_client)

        resp = client.delete("/apis/agents/v2/workspaces/default/deployments/fabric-dep")

        assert resp.status_code == 204
        assert mock_entity_client.get.await_count == 2
        assert mock_entity_client.update.await_count == 2

    def test_delete_returns_success_when_entity_disappears_during_retry(self) -> None:
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(
            side_effect=[
                _make_deployment(status="pending"),
                NemoEntityNotFoundError("gone"),
            ]
        )
        mock_entity_client.update = AsyncMock(side_effect=NemoEntityConflictError("conflict"))
        client = _test_client(mock_entity_client)

        resp = client.delete("/apis/agents/v2/workspaces/default/deployments/fabric-dep")

        assert resp.status_code == 204

    def test_delete_returns_409_when_conflicts_exhausted(self) -> None:
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(
            side_effect=[
                _make_deployment(status="pending")
                for _ in range(deployments_router_module._DELETE_MARK_ATTEMPTS)  # noqa: SLF001
            ]
        )
        mock_entity_client.update = AsyncMock(side_effect=NemoEntityConflictError("conflict"))
        client = _test_client(mock_entity_client)

        resp = client.delete("/apis/agents/v2/workspaces/default/deployments/fabric-dep")

        assert resp.status_code == 409
        assert mock_entity_client.update.await_count == deployments_router_module._DELETE_MARK_ATTEMPTS  # noqa: SLF001

    def test_delete_reopens_timed_out_backend_teardown_when_already_deleting(self) -> None:
        agent_dep = _make_deployment(status="deleting")
        agent_dep.deployment_mode = "docker"
        backend_dep = Deployment(
            name="fabric-dep",
            workspace="default",
            deployment_config="fabric-dep",
            status="FAILED",
            error_details={"reason": "deleting_timeout"},
        )
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(side_effect=lambda cls, **_: backend_dep if cls is Deployment else agent_dep)
        client = _test_client(mock_entity_client)

        resp = client.delete("/apis/agents/v2/workspaces/default/deployments/fabric-dep")

        assert resp.status_code == 204
        assert backend_dep.status == "DELETING"
        mock_entity_client.update.assert_awaited_once_with(backend_dep)

    @pytest.mark.parametrize(("error_details", "reopened"), [({"reason": "deleting_timeout"}, True), (None, False)])
    def test_delete_reopens_only_timed_out_backend_teardown(
        self, error_details: dict[str, Any] | None, reopened: bool
    ) -> None:
        agent_dep = _make_deployment(status="failed")
        agent_dep.deployment_mode = "docker"
        backend_dep = Deployment(
            name="fabric-dep",
            workspace="default",
            deployment_config="fabric-dep",
            status="FAILED",
            error_details=error_details,
        )
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(side_effect=lambda cls, **_: backend_dep if cls is Deployment else agent_dep)
        client = _test_client(mock_entity_client)

        resp = client.delete("/apis/agents/v2/workspaces/default/deployments/fabric-dep")

        assert resp.status_code == 204
        assert (backend_dep.status == "DELETING") is reopened
        assert agent_dep.status == "deleting"
        assert mock_entity_client.update.await_count == (2 if reopened else 1)


class TestListDeploymentModes:
    @staticmethod
    def _modes() -> dict[str, dict[str, Any]]:
        resp = _test_client(AsyncMock()).get("/apis/agents/v2/workspaces/default/deployment-modes")
        assert resp.status_code == 200
        return {entry["mode"]: entry for entry in resp.json()["data"]}

    def test_only_subprocess_is_enabled_without_executors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure_deployments(monkeypatch, executors={})

        assert self._modes() == {
            "subprocess": {"mode": "subprocess", "enabled": True, "requires_image": False},
            "docker": {"mode": "docker", "enabled": False, "requires_image": True},
            "k8s": {"mode": "k8s", "enabled": False, "requires_image": True},
            "openshell": {"mode": "openshell", "enabled": False, "requires_image": True},
        }

    def test_subprocess_is_disabled_when_turned_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure_deployments(monkeypatch, executors={"cluster": "k8s"}, k8s_executor="cluster")
        monkeypatch.setattr(AgentsConfig.get(), "subprocess_enabled", False)

        modes = self._modes()

        assert modes["subprocess"]["enabled"] is False
        assert modes["k8s"]["enabled"] is True

    def test_k8s_is_disabled_when_it_would_fall_back_to_a_docker_executor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_deployments(monkeypatch, executors={"local": "docker"}, default_executor="local")

        modes = self._modes()

        assert modes["docker"]["enabled"] is True
        assert modes["k8s"]["enabled"] is False

    def test_each_container_mode_is_enabled_by_its_own_executor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure_deployments(
            monkeypatch,
            executors={"local": "docker", "cluster": "k8s", "sandboxes": "openshell"},
            docker_executor="local",
            k8s_executor="cluster",
            openshell_executor="sandboxes",
        )

        modes = self._modes()

        assert modes["docker"]["enabled"] is True
        assert modes["k8s"]["enabled"] is True
        assert modes["openshell"]["enabled"] is True

    def test_docker_is_disabled_when_the_daemon_is_unreachable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure_deployments(
            monkeypatch,
            executors={"local": "docker", "cluster": "k8s"},
            docker_executor="local",
            k8s_executor="cluster",
            docker_available=False,
        )

        modes = self._modes()

        assert modes["docker"]["enabled"] is False
        assert modes["k8s"]["enabled"] is True

    def test_a_mode_naming_an_unconfigured_executor_is_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure_deployments(monkeypatch, executors={"local": "docker"}, docker_executor="typo")

        assert self._modes()["docker"]["enabled"] is False

    def test_docker_probes_the_host_the_executor_is_configured_with(self, monkeypatch: pytest.MonkeyPatch) -> None:
        probed_hosts = _configure_deployments(
            monkeypatch,
            executors={"remote": "docker"},
            default_executor="remote",
            executor_configs={"remote": {"docker_host": "tcp://docker.internal:2376"}},
        )

        assert self._modes()["docker"]["enabled"] is True
        assert probed_hosts == ["tcp://docker.internal:2376"]

    def test_a_docker_executor_with_invalid_config_is_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        probed_hosts = _configure_deployments(
            monkeypatch,
            executors={"local": "docker"},
            default_executor="local",
            executor_configs={"local": {"docker_timeout": "not-a-number"}},
        )

        assert self._modes()["docker"]["enabled"] is False
        assert probed_hosts == []

    def test_a_default_image_means_container_modes_need_no_image(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure_deployments(
            monkeypatch,
            executors={"local": "docker"},
            default_executor="local",
            default_image="registry.example/agent:pinned",
        )

        modes = self._modes()

        assert modes["docker"]["requires_image"] is False
        assert modes["k8s"]["requires_image"] is False

    @pytest.mark.parametrize(
        "config",
        [
            {"executors": {}},
            {"executors": {"local": "docker"}, "default_executor": "local"},
            {"executors": {"local": "docker"}, "docker_executor": "typo"},
            {"executors": {"local": "docker"}, "default_executor": "local", "docker_available": False},
            {"executors": {"local": "docker", "cluster": "k8s"}, "docker_executor": "local", "k8s_executor": "cluster"},
            {"executors": {"local": "docker"}, "default_executor": "local", "default_image": "registry.example/a:1"},
        ],
    )
    def test_create_agrees_with_the_listing(self, monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]) -> None:
        _configure_deployments(monkeypatch, **config)
        mock_entity_client = AsyncMock()
        mock_entity_client.get = AsyncMock(return_value=_make_agent())
        mock_entity_client.create = AsyncMock(side_effect=lambda deployment: deployment)
        client = _test_client(mock_entity_client)

        for mode, availability in self._modes().items():
            request = {"agent": "fabric-agent", "name": f"fabric-{mode}", "deployment_mode": mode}
            with_image = client.post(
                "/apis/agents/v2/workspaces/default/deployments",
                json={**request, "image": "registry.example/agent:1.0"},
            )
            assert with_image.status_code == (201 if availability["enabled"] else 400), (mode, with_image.text)
            if availability["enabled"]:
                without_image = client.post("/apis/agents/v2/workspaces/default/deployments", json=request)
                expected = 400 if availability["requires_image"] else 201
                assert without_image.status_code == expected, (mode, without_image.text)


@pytest.mark.parametrize("secret_ref", ["default/service-token", "service-token", "team/service-token"])
@pytest.mark.parametrize(
    "error_type,status_code", [(None, 201), (PluginClientNotFoundError, 404), (PermissionDeniedError, 403)]
)
def test_inline_provider_secret_admission(
    monkeypatch: pytest.MonkeyPatch,
    secret_ref: str,
    error_type: type[PluginClientNotFoundError] | type[PermissionDeniedError] | None,
    status_code: int,
) -> None:
    _configure_deployments(
        monkeypatch, executors={"sandboxes": "openshell"}, openshell_executor="sandboxes", default_image="agent:test"
    )
    entity_client = AsyncMock()
    entity_client.get.return_value = _make_agent()
    entity_client.create.side_effect = lambda deployment: deployment
    secrets_client = AsyncMock(spec=deployments_router_module.AsyncSecretsClient)
    if error_type is not None:
        secrets_client.get_secret.side_effect = error_type(
            httpx.Response(status_code, json={"detail": "sensitive upstream detail"})
        )
    with patch.object(deployments_router_module.AsyncSecretsClient, "from_client", return_value=secrets_client):
        response = _test_client(entity_client).post(
            "/apis/agents/v2/workspaces/default/deployments",
            json={
                "agent": "fabric-agent",
                "name": "fabric-dep",
                "deployment_mode": "openshell",
                "environment": {
                    "environment_spec": {
                        "settings": {
                            "openshell": {
                                "providers": {
                                    "service": {
                                        "profile": "service-read",
                                        "credentials": {"API_TOKEN": secret_ref},
                                    }
                                }
                            }
                        },
                    }
                },
            },
        )
    secret_workspace = "team" if secret_ref.startswith("team/") else "default"
    secrets_client.get_secret.assert_awaited_once_with(workspace=secret_workspace, name="service-token")
    assert response.status_code == status_code
    if error_type is None:
        entity_client.create.assert_awaited_once()
        assert entity_client.create.await_args is not None
        deployment = entity_client.create.await_args.args[0]
        assert deployment.providers["service"].credentials == {"API_TOKEN": secret_ref}
        assert deployment.secrets == {}
        return
    assert "provider secret" in response.json()["detail"]
    assert "sensitive upstream" not in response.text
    entity_client.create.assert_not_awaited()
