# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from helpers import list_response, make_deployment, make_deployment_config
from nemo_deployments_plugin.api.v2 import deployment_configs as configs_module
from nemo_deployments_plugin.api.v2.dependencies import get_entity_client
from nemo_helix_plugin.entity_client import (
    NemoEntityConflictError,
    NemoEntityNotFoundError,
    NemoEntityValidationError,
)


@pytest.fixture
def mock_entity_client() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def client(mock_entity_client: AsyncMock) -> TestClient:
    app = FastAPI()
    app.include_router(
        configs_module.router,
        prefix="/apis/deployments/v2/workspaces/{workspace}",
    )
    app.dependency_overrides[get_entity_client] = lambda: mock_entity_client
    return TestClient(app, raise_server_exceptions=False)


def test_create_deployment_config_201(client: TestClient, mock_entity_client: AsyncMock) -> None:
    mock_entity_client.create.return_value = make_deployment_config("cfg1")
    resp = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={"name": "cfg1", "containers": [{"name": "main", "image": "nginx"}]},
    )
    assert resp.status_code == 201
    assert resp.json()["name"] == "cfg1"
    # The runtime default of 64Mi is too small for multi-process workloads.
    assert mock_entity_client.create.await_args.args[0].shm_size == "8Gi"


@pytest.mark.parametrize(
    "field",
    [
        "authProxySidecarIdentity",
        "auth_proxy_sidecar_identity",
        "authProxySidecarOnBehalfOf",
        "auth_proxy_sidecar_on_behalf_of",
    ],
)
def test_create_deployment_config_rejects_caller_selected_proxy_identity(
    client: TestClient, mock_entity_client: AsyncMock, field: str
) -> None:
    resp = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={"name": "cfg1", "authProxySidecar": True, field: "service:privileged"},
    )

    assert resp.status_code == 422
    assert "identity and delegation are managed by the server" in resp.text
    mock_entity_client.create.assert_not_awaited()


@pytest.mark.parametrize(
    "label_key",
    [
        "nemo.agents/deployment",
        "nemo.agents/mode",
        "nemo.agents/runtime",
    ],
)
def test_create_deployment_config_rejects_reserved_agent_labels(
    client: TestClient, mock_entity_client: AsyncMock, label_key: str
) -> None:
    resp = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={
            "name": "cfg1",
            "containers": [{"name": "main", "image": "nginx"}],
            "labels": {label_key: "spoofed"},
        },
    )

    assert resp.status_code == 422
    assert label_key in resp.text
    assert "reserved platform prefix" in resp.text
    mock_entity_client.create.assert_not_awaited()


def test_create_deployment_config_allows_non_reserved_labels(client: TestClient, mock_entity_client: AsyncMock) -> None:
    mock_entity_client.create.side_effect = lambda config: config

    resp = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={
            "name": "cfg1",
            "containers": [{"name": "main", "image": "nginx"}],
            "labels": {"app": "demo", "team": "platform"},
        },
    )

    assert resp.status_code == 201
    created_config = mock_entity_client.create.await_args.args[0]
    assert created_config.labels == {"app": "demo", "team": "platform"}


def test_internal_deployment_config_entity_still_allows_agent_labels() -> None:
    config = configs_module.DeploymentConfig(
        name="agent-cfg",
        workspace="default",
        labels={"nemo.agents/deployment": "my-agent"},
    )
    assert config.labels == {"nemo.agents/deployment": "my-agent"}


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("exchange", [False, True])
@pytest.mark.parametrize("legacy_flags", [{}, {"authProxySidecar": False}, {"auth_proxy_sidecar": True}])
def test_create_deployment_config_derives_auth_from_platform(
    client: TestClient,
    mock_entity_client: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    exchange: bool,
    legacy_flags: dict,
) -> None:
    monkeypatch.setattr("nemo_deployments_plugin.deployment_auth.platform_auth_enabled", lambda: enabled)
    monkeypatch.setattr(
        "nemo_deployments_plugin.deployment_auth.is_workload_identity_token_exchange_enabled", lambda: exchange
    )
    mock_entity_client.create.side_effect = lambda config: config
    response = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={"name": "cfg1", **legacy_flags},
    )
    assert response.status_code == 201
    config = mock_entity_client.create.await_args.args[0]
    assert config.auth_proxy_sidecar is enabled
    assert config.auth_proxy_sidecar_identity == ("deployments" if enabled else None)
    assert config.auth_proxy_sidecar_on_behalf_of is None
    assert (config.workload_identity is not None and config.workload_identity.enabled) is (enabled and exchange)
    assert config.explicit_workload_identity is False  # the platform added it, the request did not


@pytest.mark.parametrize(("requested", "explicit"), [({"enabled": True}, True), ({"enabled": False}, False)])
def test_create_deployment_config_records_whether_the_request_asked_for_a_workload_identity(
    client: TestClient,
    mock_entity_client: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    requested: dict,
    explicit: bool,
) -> None:
    monkeypatch.setattr("nemo_deployments_plugin.deployment_auth.platform_auth_enabled", lambda: True)
    monkeypatch.setattr(
        "nemo_deployments_plugin.deployment_auth.is_workload_identity_token_exchange_enabled", lambda: True
    )
    mock_entity_client.create.side_effect = lambda config: config
    response = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={"name": "cfg1", "workload_identity": requested},
    )
    assert response.status_code == 201
    config = mock_entity_client.create.await_args.args[0]
    assert config.workload_identity is not None and config.workload_identity.enabled  # on either way: platform adds it
    assert config.explicit_workload_identity is explicit


@pytest.mark.parametrize("proxy_config", [{}, {"authProxySidecar": False}, {"auth_proxy_sidecar": False}])
def test_create_deployment_config_without_auth_proxy_needs_no_identity(
    client: TestClient, mock_entity_client: AsyncMock, proxy_config: dict
) -> None:
    mock_entity_client.create.side_effect = lambda config: config

    resp = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={"name": "cfg1", **proxy_config},
    )

    assert resp.status_code == 201
    created_config = mock_entity_client.create.await_args.args[0]
    assert created_config.auth_proxy_sidecar is False
    assert created_config.auth_proxy_sidecar_identity is None


def test_automatic_workload_identity_rejects_reserved_token_environment(
    client: TestClient, mock_entity_client: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("nemo_deployments_plugin.deployment_auth.platform_auth_enabled", lambda: True)
    monkeypatch.setattr(
        "nemo_deployments_plugin.deployment_auth.is_workload_identity_token_exchange_enabled", lambda: True
    )
    response = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={
            "name": "cfg1",
            "containers": [
                {
                    "name": "main",
                    "image": "example:latest",
                    "env": [{"name": "NHX_WORKLOAD_IDENTITY_TOKEN_FILE", "value": "/caller-selected/token"}],
                }
            ],
        },
    )
    assert response.status_code == 422
    assert "managed by workload_identity" in response.text
    mock_entity_client.create.assert_not_awaited()


def test_create_deployment_config_accepts_camel_case_restart_policy(
    client: TestClient,
    mock_entity_client: AsyncMock,
) -> None:
    mock_entity_client.create.side_effect = lambda config: config

    resp = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={
            "name": "cfg1",
            "containers": [{"name": "main", "image": "nginx"}],
            "restartPolicy": "Never",
            "backoffLimit": 3,
            "shmSize": "32Gi",
        },
    )

    assert resp.status_code == 201
    created_config = mock_entity_client.create.await_args.args[0]
    assert created_config.restart_policy == "Never"
    assert created_config.backoff_limit == 3
    assert created_config.shm_size == "32Gi"
    assert created_config.auth_proxy_sidecar is False
    assert created_config.auth_proxy_sidecar_identity is None
    assert created_config.auth_proxy_sidecar_on_behalf_of is None


def test_create_deployment_config_accepts_snake_case_top_level_fields(
    client: TestClient,
    mock_entity_client: AsyncMock,
) -> None:
    mock_entity_client.create.side_effect = lambda config: config

    resp = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={
            "name": "cfg1",
            "containers": [{"name": "main", "image": "nginx"}],
            "init_containers": [{"name": "init", "image": "busybox"}],
            "volume_mounts": [{"name": "data", "mountPath": "/data"}],
            "config_files": [{"path": "/etc/config.txt", "content": "value"}],
            "restart_policy": "Never",
            "backoff_limit": 3,
            "drift_recovery": {"max_attempts": 2},
            "shm_size": "16Gi",
            "backend_config": {"k8s": {"namespace": "dep-ns", "serviceAccount": "dep-sa"}},
            "workload_identity": {
                "enabled": True,
                "tokenExpirationSeconds": 900,
            },
        },
    )

    assert resp.status_code == 201
    await_args = mock_entity_client.create.await_args
    assert await_args is not None
    created_config = await_args.args[0]
    assert created_config.init_containers[0].name == "init"
    assert created_config.volume_mounts[0].mount_path == "/data"
    assert created_config.config_files[0].path == "/etc/config.txt"
    assert created_config.restart_policy == "Never"
    assert created_config.backoff_limit == 3
    assert created_config.drift_recovery.max_attempts == 2
    assert created_config.shm_size == "16Gi"
    assert created_config.auth_proxy_sidecar is False
    assert created_config.auth_proxy_sidecar_identity is None
    assert created_config.auth_proxy_sidecar_on_behalf_of is None
    assert created_config.backend_config.k8s is not None
    assert created_config.backend_config.k8s.namespace == "dep-ns"
    assert created_config.backend_config.k8s.service_account == "dep-sa"
    assert created_config.workload_identity is not None
    assert created_config.workload_identity.token_expiration_seconds == 900


@pytest.mark.parametrize(
    "invalid",
    [
        {"backoff_limit": 0},
        {"shmSize": "32GB"},
        {"shm_size": "lots"},
        {"shmSize": " 32Gi "},
        {"shmSize": "0"},
        {"shmSize": "0.5"},
    ],
    ids=[
        "zero-backoff-limit",
        "shm-size-unit",
        "shm-size-text",
        "shm-size-spaces",
        "shm-size-zero",
        "shm-size-sub-byte",
    ],
)
def test_create_deployment_config_rejects_invalid_fields(
    client: TestClient,
    mock_entity_client: AsyncMock,
    invalid: dict,
) -> None:
    resp = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={"name": "cfg1", "containers": [{"name": "main", "image": "nginx"}], **invalid},
    )

    assert resp.status_code == 422
    mock_entity_client.create.assert_not_awaited()


@pytest.mark.parametrize("network", ["host", "container:other", "", " bridge "])
@pytest.mark.parametrize("alias", ["backendConfig", "backend_config"])
def test_create_deployment_config_rejects_docker_namespace_mode(
    client: TestClient, mock_entity_client: AsyncMock, network: str, alias: str
) -> None:
    resp = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={"name": "cfg1", alias: {"docker": {"network": network}}},
    )
    assert resp.status_code == 422
    mock_entity_client.create.assert_not_awaited()


def test_get_deployment_config_404(client: TestClient, mock_entity_client: AsyncMock) -> None:
    mock_entity_client.get.side_effect = NemoEntityNotFoundError("missing")
    resp = client.get("/apis/deployments/v2/workspaces/default/deployment-configs/missing")
    assert resp.status_code == 404


def test_delete_deployment_config_204(client: TestClient, mock_entity_client: AsyncMock) -> None:
    mock_entity_client.list.return_value = list_response([])
    resp = client.delete("/apis/deployments/v2/workspaces/default/deployment-configs/cfg1")
    assert resp.status_code == 204
    mock_entity_client.delete_by_id.assert_awaited_once_with(
        configs_module.DeploymentConfig,
        mock_entity_client.get.return_value.id,
        expected_db_version=mock_entity_client.get.return_value.db_version,
    )


def test_delete_deployment_config_409_when_referenced(client: TestClient, mock_entity_client: AsyncMock) -> None:
    mock_entity_client.list.return_value = list_response([make_deployment("dep1")])
    resp = client.delete("/apis/deployments/v2/workspaces/default/deployment-configs/cfg1")
    assert resp.status_code == 409
    assert "referenced" in resp.json()["detail"].lower()
    mock_entity_client.delete_by_id.assert_not_awaited()


def test_delete_deployment_config_409_when_changed(client: TestClient, mock_entity_client: AsyncMock) -> None:
    mock_entity_client.list.return_value = list_response([])
    mock_entity_client.delete_by_id.side_effect = NemoEntityConflictError("changed")
    resp = client.delete("/apis/deployments/v2/workspaces/default/deployment-configs/cfg1")
    assert resp.status_code == 409


def test_create_deployment_config_409(client: TestClient, mock_entity_client: AsyncMock) -> None:
    mock_entity_client.create.side_effect = NemoEntityConflictError("exists")
    resp = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={"name": "cfg1"},
    )
    assert resp.status_code == 409


def test_create_deployment_config_validation_422(client: TestClient, mock_entity_client: AsyncMock) -> None:
    mock_entity_client.create.side_effect = NemoEntityValidationError("name: string does not match pattern")
    resp = client.post(
        "/apis/deployments/v2/workspaces/default/deployment-configs",
        json={"name": "cfg 1"},
    )
    assert resp.status_code == 422
    assert "pattern" in resp.json()["detail"]
