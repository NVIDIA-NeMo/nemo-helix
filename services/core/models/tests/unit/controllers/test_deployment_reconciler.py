# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ModelDeploymentReconciler."""

import logging
from datetime import datetime, timedelta, timezone
from enum import Enum
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from nemo_helix_plugin.deployments.types import Deployment, Endpoint
from nemo_helix_plugin.models.backends import BedrockRuntimeBackendConfig, GenericHTTPBackendConfig
from nemo_helix_plugin.models.types import (
    AuthContext,
    ModelDeploymentStatus,
    ModelDeploymentStatusHistoryItem,
    ModelProvider,
    ServedModelMapping,
)
from nemo_helix_plugin.models.types import ModelDeployment as ModelDeploymentDTO
from nhx.common.auth import Principal
from nhx.core.models.config import ControllerConfig
from nhx.core.models.controllers.backends.backends import DeploymentStatusUpdate
from nhx.core.models.controllers.backends.deployments_plugin.backend import DeploymentsPluginServiceBackend
from nhx.core.models.controllers.backends.deployments_plugin.naming import entity_names
from nhx.core.models.controllers.backends.registry import BackendRegistry
from nhx.core.models.controllers.context import ModelContext
from nhx.core.models.controllers.deployment_reconciler import ModelDeploymentReconciler, ProviderRegistrationError
from nhx.core.models.controllers.entity_cache import ModelEntityCache
from nhx.core.models.schemas import ModelDeployment

from .conftest import (
    _AsyncPage,
    _ModelResponse,
    _status_error,
    make_entity,
    make_mock_platform_client,
    patch_typed_clients,
)

pytestmark = pytest.mark.time_machine("2026-01-01T00:00:00Z", tick=False)


def _linked_provider(workspace: str) -> ModelProvider:
    now = datetime.now(timezone.utc)
    return ModelProvider(
        id="provider-id",
        db_version=7,
        workspace=workspace,
        name="test-deployment",
        model_deployment_id=f"{workspace}/test-deployment",
        host_url="https://host.example",
        created_at=now,
        updated_at=now,
    )


def _created_provider(*, workspace, body):
    return _ModelResponse(
        _linked_provider(workspace).model_copy(
            update={
                "id": "created-id",
                "name": body.name,
                "model_deployment_id": body.model_deployment_id,
                "model_deployment_uid": body.model_deployment_uid,
            }
        )
    )


def _enum_value(value: Enum | str) -> str:
    return value.value if isinstance(value, Enum) else value


def _deployment_status_call(update_status: AsyncMock, index: int = -1) -> dict[str, str | None]:
    call = update_status.call_args_list[index]
    body = call.kwargs["body"]
    query_params = call.kwargs["query_params"]
    return {
        "name": call.kwargs["name"],
        "workspace": call.kwargs["workspace"],
        "version": query_params.get("version"),
        "status": _enum_value(body.status),
        "status_message": body.status_message,
        "model_provider_id": body.model_provider_id,
        "model_provider_uid": body.model_provider_uid,
    }


def _request_body_call(method: AsyncMock, index: int = -1) -> dict[str, object]:
    call = method.call_args_list[index]
    values: dict[str, object] = {}
    if "workspace" in call.kwargs:
        values["workspace"] = call.kwargs["workspace"]
    if "name" in call.kwargs:
        values["name"] = call.kwargs["name"]
    if "provider_id" in call.kwargs:
        values["provider_id"] = call.kwargs["provider_id"]
        values.update(call.kwargs["query_params"])
    values.update(call.kwargs["body"].model_dump(exclude_unset=True, mode="json"))
    return values


@pytest.fixture
def mock_client():
    """Create a mock AsyncNemoClient whose ``AsyncModelsClient.from_client`` resolves
    to ``mock_client.models_client``."""
    client = make_mock_platform_client()
    with patch_typed_clients():
        yield client


@pytest.fixture
def mock_backend_registry():
    """Create a mock BackendRegistry."""
    return MagicMock(spec=BackendRegistry)


@pytest.fixture
def controller_config():
    """Create a ControllerConfig instance."""
    return ControllerConfig()


@pytest.fixture
def heartbeat_calls():
    """Collects heartbeat emissions so tests can assert progress was reported."""
    return []


@pytest.fixture
def reconciler(mock_client, mock_backend_registry, controller_config, heartbeat_calls):
    """Create a ModelDeploymentReconciler instance."""
    return ModelDeploymentReconciler(
        client=mock_client,
        backend_registry=mock_backend_registry,
        controller_config=controller_config,
        entity_cache=ModelEntityCache(mock_client, lambda: None),
        emit_heartbeat=lambda: heartbeat_calls.append(1),
    )


@pytest.fixture
def make_deployment():
    """Factory fixture for creating mock deployments with common defaults."""

    def _make(
        *,
        workspace="default",
        name="test-deployment",
        entity_version="v1",
        status="CREATED",
        spec=None,
        **kwargs,
    ):
        deployment = MagicMock(spec=spec) if spec else MagicMock()
        deployment.id = "deployment-id"
        deployment.workspace = workspace
        deployment.name = name
        deployment.entity_version = entity_version
        deployment.project = None
        deployment.status = status
        deployment.model_provider_id = None
        deployment.model_provider_uid = None
        for key, value in kwargs.items():
            setattr(deployment, key, value)
        return deployment

    return _make


# ============================================================================
# Individual Deployment Reconciliation Tests
# ============================================================================


@pytest.mark.asyncio
async def test_handle_created_deployment_success(reconciler, mock_backend_registry, make_deployment):
    """Test handling a CREATED deployment successfully."""
    deployment = make_deployment(status="CREATED")

    # Mock backend to return PENDING status
    mock_backend = MagicMock()
    mock_status_update = MagicMock()
    mock_status_update.status = "PENDING"
    mock_status_update.status_message = "Deployment created"
    mock_backend.create_model_deployment = AsyncMock(return_value=mock_status_update)
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client update_status method
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    # Call the handler with the backend function
    await reconciler._reconcile_individual_deployment(deployment, mock_backend.create_model_deployment, "create")

    # Verify backend was called
    mock_backend.create_model_deployment.assert_called_once_with(deployment)

    assert _deployment_status_call(reconciler._models_client.update_deployment_status) == {
        "name": "test-deployment",
        "workspace": "default",
        "status": "PENDING",
        "version": "v1",
        "status_message": "Deployment created",
        "model_provider_id": None,
        "model_provider_uid": None,
    }


@pytest.mark.asyncio
async def test_handle_created_deployment_backend_failure(reconciler, mock_backend_registry, make_deployment):
    """Test handling a CREATED deployment when backend fails."""
    deployment = make_deployment(status="CREATED")

    # Mock backend to raise exception
    mock_backend = MagicMock()
    mock_backend.create_model_deployment = AsyncMock(side_effect=Exception("Backend error"))
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client update_status method
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    # Call the handler - should not raise exception
    await reconciler._reconcile_individual_deployment(deployment, mock_backend.create_model_deployment, "create")

    # Verify backend was called
    mock_backend.create_model_deployment.assert_called_once_with(deployment)

    # Verify client update was called with ERROR status
    reconciler._models_client.update_deployment_status.assert_called_once()
    call_kwargs = _deployment_status_call(reconciler._models_client.update_deployment_status)
    assert call_kwargs["name"] == "test-deployment"
    assert call_kwargs["workspace"] == "default"
    assert call_kwargs["version"] == "v1"
    assert call_kwargs["status"] == "ERROR"
    assert "Failed to create deployment default/test-deployment" in call_kwargs["status_message"]


@pytest.mark.asyncio
async def test_reconcile_individual_deployment_monitor_ready_no_message_logs_debug(reconciler, make_deployment, caplog):
    """Routine monitor + READY with no status message should log at DEBUG, not INFO."""
    deployment = make_deployment(status="READY")
    status_update = DeploymentStatusUpdate(status="READY", status_message="", host_url=None)
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    with caplog.at_level(logging.DEBUG, logger="nhx.core.models.controllers.deployment_reconciler"):
        await reconciler._reconcile_individual_deployment(
            deployment,
            AsyncMock(),
            "monitor",
            status_update=status_update,
        )

    monitor_records = [r for r in caplog.records if "Backend monitor status update" in r.message]
    assert len(monitor_records) == 1
    assert monitor_records[0].levelno == logging.DEBUG


@pytest.mark.asyncio
async def test_reconcile_individual_deployment_monitor_ready_with_message_logs_info(
    reconciler, make_deployment, caplog
):
    """Monitor + READY with a status message stays at INFO."""
    deployment = make_deployment(status="READY")
    status_update = DeploymentStatusUpdate(status="READY", status_message="NIM loading", host_url=None)
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    with caplog.at_level(logging.INFO, logger="nhx.core.models.controllers.deployment_reconciler"):
        await reconciler._reconcile_individual_deployment(
            deployment,
            AsyncMock(),
            "monitor",
            status_update=status_update,
        )

    monitor_records = [r for r in caplog.records if "Backend monitor status update" in r.message]
    assert len(monitor_records) == 1
    assert monitor_records[0].levelno == logging.INFO


@pytest.mark.asyncio
async def test_reconcile_individual_deployment_conflict_is_noop(reconciler, mock_backend_registry, make_deployment):
    """Test ConflictError during status update is treated as no-op."""
    deployment = make_deployment(status="CREATED")

    # Mock backend to return PENDING status
    mock_backend = MagicMock()
    status_update = DeploymentStatusUpdate(
        status="PENDING",
        status_message="Deployment created",
        host_url=None,
    )
    mock_backend.create_model_deployment = AsyncMock(return_value=status_update)
    mock_backend_registry.get_backend.return_value = mock_backend

    # Main status update conflicts (deployment was marked DELETING server-side)
    reconciler._models_client.update_deployment_status = AsyncMock(side_effect=_status_error(409, "Conflict"))

    # Should not raise and should not attempt ERROR update
    await reconciler._reconcile_individual_deployment(deployment, mock_backend.create_model_deployment, "create")

    reconciler._models_client.update_deployment_status.assert_called_once()
    call_kwargs = _deployment_status_call(reconciler._models_client.update_deployment_status)
    assert call_kwargs["status"] == "PENDING"


@pytest.mark.asyncio
async def test_reconcile_individual_deployment_error_fallback_conflict_is_noop(
    reconciler, mock_backend_registry, make_deployment
):
    """Test ConflictError during fallback ERROR status update is treated as no-op."""
    deployment = make_deployment(status="CREATED")

    # Backend fails so reconciler enters fallback path to set ERROR
    mock_backend = MagicMock()
    mock_backend.create_model_deployment = AsyncMock(side_effect=Exception("Backend error"))
    mock_backend_registry.get_backend.return_value = mock_backend

    reconciler._models_client.update_deployment_status = AsyncMock(side_effect=_status_error(409, "Conflict"))

    # Should not raise if fallback ERROR update hits 409 conflict
    await reconciler._reconcile_individual_deployment(deployment, mock_backend.create_model_deployment, "create")

    reconciler._models_client.update_deployment_status.assert_called_once()
    call_kwargs = _deployment_status_call(reconciler._models_client.update_deployment_status)
    assert call_kwargs["status"] == "ERROR"


@pytest.mark.asyncio
async def test_reconcile_created_backend_error_persisted(reconciler, mock_backend_registry, make_deployment):
    """CREATED + backend ERROR is persisted verbatim to the deployment status."""
    deployment = make_deployment(status="CREATED")
    mock_backend = MagicMock()
    mock_backend.create_model_deployment = AsyncMock(
        return_value=DeploymentStatusUpdate(
            status="ERROR",
            status_message="Backend create failed for some reason",
        )
    )
    mock_backend_registry.get_backend.return_value = mock_backend
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    await reconciler._reconcile_individual_deployment(deployment, mock_backend.create_model_deployment, "create")

    call_kwargs = _deployment_status_call(reconciler._models_client.update_deployment_status)
    assert call_kwargs["status"] == "ERROR"
    assert call_kwargs["status_message"] == "Backend create failed for some reason"


@pytest.mark.asyncio
async def test_reconcile_deployments_with_created_status(reconciler, mock_backend_registry, make_deployment):
    """Test processing deployments calls handler for CREATED deployments."""
    created_deployment = make_deployment(
        name="created-deployment", status="CREATED", config="test-config", config_version="v1"
    )
    pending_deployment = make_deployment(name="pending-deployment", status="PENDING")

    # Mock deployment config
    mock_deployment_config = MagicMock()

    # Create context objects (simulating what get_non_terminal_deployments returns)
    created_context = ModelContext(
        model_deployment=created_deployment,
        model_deployment_config=mock_deployment_config,
        model_provider=None,
        model_entity=None,
    )
    pending_context = ModelContext(
        model_deployment=pending_deployment,
        model_deployment_config=None,
        model_provider=None,
        model_entity=None,
    )

    # Mock backend
    mock_backend = MagicMock()
    mock_status_update = MagicMock()
    mock_status_update.status = "PENDING"
    mock_status_update.status_message = "Created"
    mock_backend.create_model_deployment = AsyncMock(return_value=mock_status_update)
    mock_backend.get_model_deployment_status = AsyncMock(return_value=mock_status_update)
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    # Process deployments (now passing contexts with pre-fetched data)
    await reconciler.reconcile_deployments([created_context, pending_context])

    # Verify backend.create was called for CREATED deployment with the full context
    # (the context bundles deployment + config + entity; already pre-fetched, so no
    # retrieve happens during reconciliation).
    mock_backend.create_model_deployment.assert_called_once_with(created_context)

    # Verify backend.get_status was called for PENDING deployment with the context.
    mock_backend.get_model_deployment_status.assert_called_once_with(pending_context)

    # Verify client update was called twice (once for each deployment)
    assert reconciler._models_client.update_deployment_status.call_count == 2


# ============================================================================
# ModelProvider Lifecycle Management Tests
# ============================================================================


@pytest.mark.asyncio
async def test_ensure_model_provider_creates_when_not_exists(reconciler, make_deployment):
    """Test that ensure_model_provider creates provider when it doesn't exist."""
    # Mock provider doesn't exist (retrieve raises NotFoundError)
    reconciler._models_client.get_provider = AsyncMock(side_effect=_status_error(404, "Not found"))
    reconciler._models_client.create_provider = AsyncMock(side_effect=_created_provider)

    deployment = make_deployment(workspace="test-ns", project="test-project")

    host_url = "http://test-ns/test-deployment"
    model_provider_id = await reconciler._ensure_model_provider(deployment, host_url)

    # Verify correct model_provider_id is returned
    assert f"{model_provider_id.workspace}/{model_provider_id.name}" == "test-ns/test-deployment"

    # Verify retrieve was called to check existence
    assert reconciler._models_client.get_provider.await_args_list == [
        call(name="test-deployment_deployment-id", workspace="test-ns"),
        call(name="test-deployment", workspace="test-ns"),
    ]

    assert _request_body_call(reconciler._models_client.create_provider) == {
        "workspace": "test-ns",
        "name": "test-deployment",
        "host_url": "http://test-ns/test-deployment",
        "api_key_secret_name": None,
        "description": "Auto-created provider for deployment test-deployment",
        "project": "test-project",
        "model_deployment_id": "test-ns/test-deployment",
        "model_deployment_uid": "deployment-id",
        "status": "READY",
    }


@pytest.mark.asyncio
async def test_provider_registration_name_collision_cannot_adopt_a_foreign_provider(reconciler, make_deployment):
    deployment = make_deployment(workspace="ws")
    foreign_provider = _linked_provider("ws").model_copy(
        update={"name": "test-deployment_deployment-id", "model_deployment_id": "ws/other"}
    )
    client = reconciler._models_client
    client.get_provider.return_value = _ModelResponse(foreign_provider)

    with pytest.raises(ProviderRegistrationError, match="occupied by a provider for another deployment"):
        await reconciler._ensure_model_provider(deployment, "https://host.example")

    client.create_provider.assert_not_called()
    client.patch_provider.assert_not_called()


@pytest.mark.asyncio
async def test_ensure_model_provider_reuses_existing_when_already_set(reconciler, make_deployment):
    """Test that ensure_model_provider reuses existing provider when deployment.model_provider_id is set and host_url matches."""
    # Mock provider exists (retrieve succeeds) with matching host_url
    mock_provider = MagicMock()
    mock_provider.name = "existing-provider"
    mock_provider.workspace = "test-ns"
    mock_provider.model_deployment_id = "test-ns/test-deployment"
    mock_provider.model_deployment_uid = None
    mock_provider.http_config.api_key_secret_name = None
    mock_provider.host_url = "http://test-ns/test-deployment"
    mock_provider.http_config.host_url = mock_provider.host_url
    mock_provider.backend_config = None
    mock_provider.description = "Existing provider"
    mock_provider.enabled_models = None
    reconciler._models_client.get_provider.return_value = _ModelResponse(mock_provider)
    reconciler._models_client.create_provider = AsyncMock(side_effect=_created_provider)
    reconciler._models_client.patch_provider = AsyncMock()

    deployment = make_deployment(
        workspace="test-ns", project="test-project", model_provider_id="test-ns/existing-provider"
    )

    host_url = "http://test-ns/test-deployment"
    model_provider_id = await reconciler._ensure_model_provider(deployment, host_url)

    # Verify the existing provider ID is returned
    assert f"{model_provider_id.workspace}/{model_provider_id.name}" == "test-ns/existing-provider"

    # Verify retrieve was called to check the existing provider exists
    reconciler._models_client.get_provider.assert_awaited_once_with(workspace="test-ns", name="existing-provider")

    # Verify create was NOT called since we're reusing existing provider
    reconciler._models_client.create_provider.assert_not_called()

    # Verify update was NOT called since host_url matches
    reconciler._models_client.patch_provider.assert_not_called()


@pytest.mark.asyncio
async def test_missing_provider_uid_does_not_fall_back_to_name(reconciler, make_deployment):
    deployment = make_deployment(workspace="ws", model_provider_id="ws/reused-name", model_provider_uid="missing-uid")
    client = reconciler._models_client
    client.get_provider_by_id = AsyncMock(side_effect=_status_error(404, "Missing provider"))
    assert await reconciler.find_deployment_provider(deployment) is None
    client.get_provider_by_id.assert_awaited_once_with(workspace="ws", provider_id="missing-uid")
    client.get_provider.assert_not_called()
    await reconciler._delete_model_provider(deployment)
    client.get_provider.assert_not_called()
    client.delete_provider_by_id.assert_not_called()


@pytest.mark.asyncio
async def test_missing_legacy_provider_never_patches_another_version(reconciler, make_deployment):
    deployment = make_deployment(workspace="ws", model_provider_id="ws/missing-v1")
    client = reconciler._models_client
    client.get_provider.side_effect = _status_error(404, "Missing provider")
    sibling = _linked_provider("ws").model_copy(update={"id": "v2-provider", "name": "provider-v2"})
    client.list_providers.return_value = _AsyncPage([sibling])
    client.create_provider = AsyncMock(side_effect=_created_provider)

    provider = await reconciler._ensure_model_provider(deployment, "https://v1.example")
    assert provider.id == "created-id"
    client.list_providers.assert_not_called()
    client.patch_provider.assert_not_called()


@pytest.fixture
def delegated_provider_client():
    module = "nhx.core.models.controllers.deployment_reconciler"
    with patch(f"{module}.get_auth_config") as config, patch(f"{module}.get_async_nemo_client") as factory:
        config.return_value.enabled = True
        factory.return_value = make_mock_platform_client()
        factory.return_value.models_client.patch_provider = AsyncMock()
        factory.return_value.models_client.create_provider = AsyncMock(side_effect=_created_provider)
        yield factory


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "rotate", "repoint"])
async def test_provider_write_uses_deployment_account(
    reconciler, mock_client, make_deployment, delegated_provider_client, operation
):
    context = AuthContext(principal_id="alice", principal_account_id="account-a")
    if operation != "create":
        context = AuthContext(
            principal_id="service:jobs", principal_on_behalf_of="alice", principal_on_behalf_of_account_id="account-a"
        )
    deployment = make_deployment(
        workspace="ws",
        project=None,
        auth_context=context,
        model_provider_id=None if operation == "create" else "ws/provider",
        model_provider_uid=None if operation == "create" else "provider-id",
    )
    existing = ModelProvider(
        id="provider-id",
        db_version=7,
        name="provider",
        workspace="ws",
        model_deployment_id="ws/test-deployment",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        backend_config=GenericHTTPBackendConfig(host_url="https://old.example", api_key_secret_name="old"),
    )
    service = mock_client.models_client
    service.get_provider.side_effect = _status_error(404, "Not found")
    service.patch_provider = AsyncMock()
    await reconciler._ensure_model_provider(
        deployment,
        "https://new.example" if operation == "repoint" else "https://old.example",
        existing if operation != "create" else None,
        api_key_secret_name=None if operation == "repoint" else "new",
    )
    delegated_provider_client.assert_called_once_with(
        as_service="models",
        internal=True,
        on_behalf_of=Principal(id="alice", account_id="account-a"),
        http_client=mock_client.http_client,
    )
    delegated = delegated_provider_client.return_value.models_client
    if operation == "create":
        body = _request_body_call(delegated.create_provider)
        assert body["model_deployment_id"] == "ws/test-deployment"
        assert body["workspace"] == "ws"
        assert body["host_url"] == "https://old.example"
        assert body["api_key_secret_name"] == "new"
    else:
        body = _request_body_call(delegated.patch_provider)
        assert body["provider_id"] == "provider-id"
        assert body["expected_db_version"] == 7
        assert body["workspace"] == "ws"
        assert body["host_url"] == ("https://new.example" if operation == "repoint" else "https://old.example")
        if operation == "rotate":
            assert body["api_key_secret_name"] == "new"
        else:
            assert "api_key_secret_name" not in body
    service.create_provider.assert_not_called()
    service.patch_provider.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context",
    [
        None,
        AuthContext(principal_id=""),
        AuthContext(principal_id="service:models"),
        AuthContext(principal_id="service:jobs", principal_on_behalf_of="service:models"),
        AuthContext(principal_id="alice", principal_on_behalf_of="bob"),
    ],
)
async def test_secret_provider_rejects_invalid_identity(
    reconciler, make_deployment, delegated_provider_client, context
):
    deployment = make_deployment(model_provider_id=None, auth_context=context, project=None)
    reconciler._models_client.get_provider.side_effect = _status_error(404, "Not found")
    update = DeploymentStatusUpdate(status="READY", host_url="https://host", api_key_secret_name="key")
    await reconciler._reconcile_individual_deployment(deployment, AsyncMock(), "monitor", status_update=update)
    assert _deployment_status_call(reconciler._models_client.update_deployment_status)["status"] == "PENDING"
    delegated_provider_client.assert_not_called()
    reconciler._models_client.create_provider.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [403, 404, 409])
async def test_provider_patch_cannot_fall_back_to_creation(
    reconciler, make_deployment, delegated_provider_client, failure
):
    deployment = make_deployment(
        workspace="ws", model_provider_id="ws/provider", auth_context=AuthContext(principal_id="alice")
    )
    provider = ModelProvider(
        id="provider-id",
        db_version=7,
        name="provider",
        workspace="ws",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        model_deployment_id="ws/test-deployment",
        backend_config=GenericHTTPBackendConfig(host_url="https://host"),
    )
    delegated = delegated_provider_client.return_value.models_client
    delegated.patch_provider.side_effect = _status_error(failure, "PATCH failed")
    update = DeploymentStatusUpdate(status="READY", host_url="https://host", api_key_secret_name="key")
    status_client = reconciler._models_client.update_deployment_status
    await reconciler._reconcile_individual_deployment(
        deployment, AsyncMock(), "monitor", existing_provider=provider, status_update=update
    )
    status_client.assert_awaited_once()
    call = _deployment_status_call(status_client)
    assert call["status"] == "PENDING"
    assert call["status_message"] == "Could not register the deployment's model provider. Will retry."
    assert call["model_provider_id"] is None
    delegated.patch_provider.assert_awaited_once()
    delegated.create_provider.assert_not_called()
    reconciler._models_client.create_provider.assert_not_called()
    reconciler._models_client.get_provider.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_host", ["https://host", "https://foreign"])
@pytest.mark.parametrize("foreign_workspace", ["ws", "other"])
async def test_secret_provider_repairs_link_without_modifying_foreign_provider(
    reconciler, make_deployment, delegated_provider_client, foreign_host, foreign_workspace
):
    deployment = make_deployment(
        workspace="ws",
        project=None,
        model_provider_id=f"{foreign_workspace}/test-deployment",
        auth_context=AuthContext(principal_id="alice"),
    )
    provider = ModelProvider(
        id="foreign-id",
        name="test-deployment",
        workspace=foreign_workspace,
        model_deployment_id=f"{foreign_workspace}/other-deployment",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        backend_config=GenericHTTPBackendConfig(host_url=foreign_host, api_key_secret_name="foreign-key"),
    )
    service = reconciler._models_client

    async def get_provider(*, name, workspace):
        if (workspace, name) == (provider.workspace, provider.name):
            return _ModelResponse(provider)
        raise _status_error(404, "Not found")

    service.get_provider.side_effect = get_provider
    delegated = delegated_provider_client.return_value.models_client

    update = DeploymentStatusUpdate(status="READY", host_url="https://host", api_key_secret_name="foreign-key")
    await reconciler._reconcile_individual_deployment(
        deployment, AsyncMock(), "monitor", existing_provider=provider, status_update=update
    )

    delegated.patch_provider.assert_not_called()
    service.patch_provider.assert_not_called()
    delegated.create_provider.assert_awaited_once()
    request = _request_body_call(delegated.create_provider)
    assert request["workspace"] == "ws"
    assert request["model_deployment_id"] == "ws/test-deployment"
    assert request["api_key_secret_name"] == update.api_key_secret_name
    assert request["name"] == (
        "test-deployment_deployment-id_replacement" if foreign_workspace == "ws" else "test-deployment"
    )
    status = _deployment_status_call(service.update_deployment_status)
    assert status["status"] == "READY"
    assert status["model_provider_id"] == f"ws/{request['name']}"
    assert status["model_provider_uid"] == "created-id"


@pytest.mark.asyncio
async def test_secret_provider_does_not_copy_secret_from_foreign_provider(
    reconciler, make_deployment, delegated_provider_client
):
    deployment = make_deployment(
        workspace="ws", model_provider_id="ws/provider", auth_context=AuthContext(principal_id="alice")
    )
    provider = ModelProvider(
        id="foreign-id",
        name="provider",
        workspace="ws",
        model_deployment_id="ws/other",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        backend_config=GenericHTTPBackendConfig(host_url="https://old", api_key_secret_name="foreign-key"),
    )
    reconciler._models_client.get_provider.return_value = _ModelResponse(provider)
    update = DeploymentStatusUpdate(status="READY", host_url="https://host")
    await reconciler._reconcile_individual_deployment(deployment, AsyncMock(), "monitor", status_update=update)

    reconciler._models_client.list_providers.assert_not_called()
    assert reconciler._models_client.get_provider.await_args_list == [call(name="provider", workspace="ws")] * 2
    delegated_provider_client.assert_not_called()
    reconciler._models_client.create_provider.assert_not_called()
    assert _deployment_status_call(reconciler._models_client.update_deployment_status)["status"] == "PENDING"


@pytest.mark.asyncio
async def test_non_http_provider_is_replaced(reconciler, make_deployment):
    deployment = make_deployment(workspace="ws", project=None, model_provider_id="ws/provider")
    provider = ModelProvider(
        id="provider-id",
        name="provider",
        workspace="ws",
        model_deployment_id="ws/test-deployment",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        backend_type="aws_bedrock_runtime",
        backend_config=BedrockRuntimeBackendConfig(),
    )
    service = reconciler._models_client
    service.get_provider.side_effect = _status_error(404, "Not found")
    service.create_provider = AsyncMock(side_effect=_created_provider)

    replacement = await reconciler._ensure_model_provider(deployment, "https://host", provider)

    assert replacement is not None and replacement.id == "created-id"
    service.patch_provider.assert_not_called()
    service.create_provider.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_write_fails", [False, True])
async def test_secret_provider_lookup_failure_remains_retryable(
    reconciler, make_deployment, delegated_provider_client, status_write_fails
):
    deployment = make_deployment(
        workspace="ws",
        status="PENDING",
        model_provider_id="ws/provider",
        model_provider_uid="provider-id",
        auth_context=AuthContext(principal_id="alice"),
    )
    service = reconciler._models_client
    service.get_provider_by_id.side_effect = _status_error(503, "Unavailable")
    if status_write_fails:
        service.update_deployment_status.side_effect = _status_error(503, "Unavailable")
    update = DeploymentStatusUpdate(status="READY", host_url="https://host", api_key_secret_name="key")

    await reconciler._reconcile_individual_deployment(deployment, AsyncMock(), "check status of", status_update=update)

    delegated_provider_client.assert_not_called()
    service.update_deployment_status.assert_awaited_once()
    assert _deployment_status_call(service.update_deployment_status)["status"] == "PENDING"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "repoint"])
async def test_secret_provider_write_retries_before_reporting_ready(
    reconciler, make_deployment, delegated_provider_client, operation
):
    provider_id = "ws/test-deployment"
    deployment = make_deployment(
        workspace="ws",
        project=None,
        model_provider_id=None if operation == "create" else provider_id,
        model_provider_uid=None if operation == "create" else "provider-id",
        auth_context=AuthContext(principal_id="alice"),
    )
    service = reconciler._models_client
    service.get_provider.side_effect = _status_error(404, "Not found")
    delegated = delegated_provider_client.return_value.models_client
    provider = None
    if operation == "create":
        write = delegated.create_provider
        update = DeploymentStatusUpdate(status="READY", host_url="https://new.example", api_key_secret_name="key")
    else:
        provider = ModelProvider(
            id="provider-id",
            db_version=7,
            name="test-deployment",
            workspace="ws",
            model_deployment_id=provider_id,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            backend_config=GenericHTTPBackendConfig(host_url="https://old.example", api_key_secret_name="key"),
        )
        write = delegated.patch_provider
        update = DeploymentStatusUpdate(status="READY", host_url="https://new.example")

    if operation == "create":

        async def create_after_retry(**kwargs):
            if write.await_count == 1:
                raise _status_error(503, "Retry")
            return _created_provider(**kwargs)

        write.side_effect = create_after_retry
    else:
        write.side_effect = [_status_error(409, "Retry"), None]
    await reconciler._reconcile_individual_deployment(
        deployment, AsyncMock(), "monitor", existing_provider=provider, status_update=update
    )
    service.update_deployment_status.assert_awaited_once()
    assert _deployment_status_call(service.update_deployment_status)["status"] == "PENDING"

    deployment.status = "PENDING"
    if operation == "repoint":
        service.get_provider_by_id.side_effect = _status_error(503, "Lookup failed")
        await reconciler._reconcile_individual_deployment(
            deployment, AsyncMock(), "check status of", status_update=update
        )
        assert _deployment_status_call(service.update_deployment_status)["status"] == "PENDING"
        write.assert_awaited_once()
        service.get_provider_by_id.side_effect = None
        assert provider is not None
        service.get_provider_by_id.return_value = _ModelResponse(provider.model_copy(update={"db_version": 8}))
    await reconciler._reconcile_individual_deployment(deployment, AsyncMock(), "check status of", status_update=update)
    assert write.await_count == 2
    if operation == "repoint":
        assert _request_body_call(write)["expected_db_version"] == 8
    call = _deployment_status_call(service.update_deployment_status)
    assert call["status"] == "READY"
    assert call["model_provider_id"] == provider_id
    assert call["model_provider_uid"] == ("created-id" if operation == "create" else "provider-id")


@pytest.mark.asyncio
@pytest.mark.parametrize("secret_name", [None, "provider-key"])
@pytest.mark.parametrize("name_occupied", [False, True])
async def test_ready_write_failure_recovers_existing_provider_on_next_poll(
    reconciler, make_deployment, delegated_provider_client, secret_name, name_occupied
):
    deployment = make_deployment(workspace="ws", status="PENDING", auth_context=AuthContext(principal_id="alice"))
    client = reconciler._models_client
    writer = delegated_provider_client.return_value.models_client if secret_name else client
    providers: dict[str, ModelProvider] = {}
    if name_occupied:
        providers[deployment.name] = _linked_provider(deployment.workspace).model_copy(
            update={"model_deployment_uid": "another-version"}
        )

    async def load_provider(*, workspace, name):
        assert workspace == deployment.workspace
        if name not in providers:
            raise _status_error(404, "Not found")
        return _ModelResponse(providers[name])

    async def create_provider(*, workspace, body):
        provider = _linked_provider(workspace).model_copy(
            update={
                "name": body.name,
                "model_deployment_uid": body.model_deployment_uid,
                "backend_config": GenericHTTPBackendConfig(
                    host_url=body.host_url, api_key_secret_name=body.api_key_secret_name
                ),
            }
        )
        providers[body.name] = provider
        return _ModelResponse(provider)

    client.get_provider.side_effect = load_provider
    writer.create_provider = AsyncMock(side_effect=create_provider)
    client.update_deployment_status.side_effect = [_status_error(503, "Unavailable"), _ModelResponse()]
    update = DeploymentStatusUpdate(status="READY", host_url="https://host.example", api_key_secret_name=secret_name)

    await reconciler._reconcile_individual_deployment(deployment, AsyncMock(), "monitor", status_update=update)

    client.update_deployment_status.assert_awaited_once()
    assert _deployment_status_call(client.update_deployment_status)["status"] == "READY"
    assert deployment.model_provider_uid is None
    if name_occupied:
        del providers[deployment.name]

    await reconciler._reconcile_individual_deployment(deployment, AsyncMock(), "monitor", status_update=update)

    writer.create_provider.assert_awaited_once()
    assert client.update_deployment_status.await_count == 2
    linked = _deployment_status_call(client.update_deployment_status)
    assert linked["status"] == "READY"
    assert linked["model_provider_uid"] == "provider-id"
    assert linked["model_provider_id"] == (
        "ws/test-deployment_deployment-id" if name_occupied else "ws/test-deployment"
    )
    if secret_name:
        patch_call = _request_body_call(writer.patch_provider)
        assert patch_call["provider_id"] == "provider-id"
        assert patch_call["expected_db_version"] == 7


@pytest.mark.asyncio
async def test_server_disappearing_before_first_registration_uses_pending_timeout(
    reconciler, mock_client, mock_backend_registry, delegated_provider_client, time_machine
):
    now = datetime.now(timezone.utc)
    deployment = ModelDeploymentDTO(
        id="deployment-id",
        name="test-deployment",
        workspace="ws",
        config="test-config",
        config_version=1,
        entity_version=1,
        status=ModelDeploymentStatus.PENDING,
        status_history=[ModelDeploymentStatusHistoryItem(timestamp=now, status=ModelDeploymentStatus.PENDING)],
        created_at=now,
        updated_at=now,
        auth_context=AuthContext(principal_id="alice"),
    )
    server_name = entity_names(deployment.name).server
    servers = {
        server_name: Deployment(
            name=server_name,
            workspace=deployment.workspace,
            deployment_config=server_name,
            status="READY",
            endpoints=[Endpoint(name="http", protocol="http", url="https://host", auth_secret="key")],
        )
    }
    backend = DeploymentsPluginServiceBackend(mock_client, {"pending_timeout_seconds": 60}, "puller:latest")
    mock_backend_registry.get_backend.return_value = backend
    client = mock_client.models_client
    client.get_provider.side_effect = _status_error(404, "Not found")
    write = delegated_provider_client.return_value.models_client.create_provider
    write.side_effect = _status_error(503, "Unavailable")
    ctx = ModelContext(model_deployment=deployment)

    with (
        patch.object(backend, "_get_optional_deployment", new_callable=AsyncMock) as read_server,
        patch.object(backend, "_get_optional_volume", new_callable=AsyncMock, return_value=None),
    ):
        read_server.side_effect = lambda workspace, name: servers.get(name)
        await reconciler.reconcile_deployments([ctx])
        client.update_deployment_status.assert_awaited_once()
        assert _deployment_status_call(client.update_deployment_status)["status"] == "PENDING"
        write.assert_awaited_once()

        servers.clear()
        time_machine.shift(10)
        await reconciler.reconcile_deployments([ctx])
        assert client.update_deployment_status.await_count == 2
        missing = _deployment_status_call(client.update_deployment_status)
        assert missing["status"] == "PENDING"
        assert missing["status_message"] == "Waiting for deployments-plugin substrate resources."

        time_machine.shift(60)
        await reconciler.reconcile_deployments([ctx])

    assert client.update_deployment_status.await_count == 3
    final = client.update_deployment_status.await_args.kwargs["body"]
    assert final.status == ModelDeploymentStatus.ERROR
    assert "timed out" in final.status_message
    write.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("registration_succeeds", [False, True])
async def test_ready_report_at_pending_timeout_depends_on_provider_registration(
    reconciler, make_deployment, delegated_provider_client, registration_succeeds
):
    deployment = make_deployment(
        workspace="ws", status="PENDING", auth_context=AuthContext(principal_id="alice"), project=None
    )
    client = reconciler._models_client
    client.get_provider.side_effect = _status_error(404, "Not found")
    write = delegated_provider_client.return_value.models_client.create_provider
    if not registration_succeeds:
        write.side_effect = _status_error(503, "Unavailable")
    update = DeploymentStatusUpdate(
        status="READY", host_url="https://host", api_key_secret_name="key", pending_timeout_reached=True
    )

    await reconciler._reconcile_individual_deployment(deployment, AsyncMock(), "check status of", status_update=update)

    call = _deployment_status_call(client.update_deployment_status)
    if registration_succeeds:
        assert call["status"] == "READY"
        assert call["model_provider_uid"] == "created-id"
    else:
        assert call["status"] == "ERROR"
        assert call["model_provider_uid"] is None
        assert call["status_message"] == "Deployment timed out waiting for provider registration."


@pytest.mark.asyncio
async def test_nested_provider_repoint_patches_only_host(reconciler, make_deployment):
    provider = ModelProvider(
        id="provider-id",
        db_version=7,
        name="existing-provider",
        workspace="test-ns",
        model_deployment_id="test-ns/test-deployment",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        backend_config=GenericHTTPBackendConfig(
            host_url="https://old.example", api_key_secret_name="old-key", auth_header_format="X-Key: <auth_secret>"
        ),
    )
    reconciler._models_client.patch_provider = AsyncMock()
    deployment = make_deployment(workspace="test-ns", model_provider_id="test-ns/existing-provider")
    await reconciler._ensure_model_provider(deployment, "https://new.example", provider)
    body = reconciler._models_client.patch_provider.call_args.kwargs["body"]
    # Server retains and reauthorizes stored credentials; the controller does not replay them.
    assert body.model_dump(exclude_unset=True) == {"host_url": "https://new.example"}


@pytest.mark.asyncio
async def test_ensure_model_provider_updates_when_host_url_changes(reconciler, make_deployment):
    """Test that ensure_model_provider updates existing provider when host_url changes."""
    # Mock provider exists (retrieve succeeds) with different host_url
    mock_provider = MagicMock()
    mock_provider.id = "provider-id"
    mock_provider.db_version = 7
    mock_provider.name = "existing-provider"
    mock_provider.workspace = "test-ns"
    mock_provider.model_deployment_id = "test-ns/test-deployment"
    mock_provider.model_deployment_uid = None
    mock_provider.host_url = "http://old-host/test-deployment"
    mock_provider.http_config.host_url = mock_provider.host_url
    mock_provider.http_config.api_key_secret_name = None
    mock_provider.backend_config = None
    mock_provider.description = "Existing provider"
    mock_provider.enabled_models = ["model1", "model2"]
    reconciler._models_client.get_provider.return_value = _ModelResponse(mock_provider)
    reconciler._models_client.create_provider = AsyncMock(side_effect=_created_provider)
    reconciler._models_client.patch_provider = AsyncMock()

    deployment = make_deployment(
        workspace="test-ns", project="test-project", model_provider_id="test-ns/existing-provider"
    )

    new_host_url = "http://new-host/test-deployment"
    model_provider_id = await reconciler._ensure_model_provider(deployment, new_host_url)

    # Verify the existing provider ID is returned
    assert f"{model_provider_id.workspace}/{model_provider_id.name}" == "test-ns/existing-provider"

    # Verify retrieve was called to check the existing provider
    reconciler._models_client.get_provider.assert_awaited_once_with(workspace="test-ns", name="existing-provider")

    assert _request_body_call(reconciler._models_client.patch_provider) == {
        "provider_id": "provider-id",
        "expected_db_version": 7,
        "workspace": "test-ns",
        "host_url": new_host_url,
    }

    # Verify create was NOT called since we're updating existing provider
    reconciler._models_client.create_provider.assert_not_called()


@pytest.mark.asyncio
async def test_ensure_model_provider_sets_the_backend_reported_api_key_secret(reconciler, make_deployment):
    """A backend that fronts its host with auth reports the secret; new and existing providers both carry it."""
    reconciler._models_client.get_provider = AsyncMock(side_effect=_status_error(404, "Not found"))
    reconciler._models_client.create_provider = AsyncMock(side_effect=_created_provider)
    deployment = make_deployment(workspace="test-ns", project="test-project")
    await reconciler._ensure_model_provider(deployment, "http://host", api_key_secret_name="token")
    assert _request_body_call(reconciler._models_client.create_provider)["api_key_secret_name"] == "token"

    existing = MagicMock()
    existing.id = "provider-id"
    existing.db_version = 7
    existing.name = "existing"
    existing.workspace = "test-ns"
    existing.model_deployment_id = "test-ns/test-deployment"
    existing.model_deployment_uid = None
    existing.http_config.host_url = "http://host"
    existing.http_config.api_key_secret_name = None
    reconciler._models_client.get_provider = AsyncMock(return_value=_ModelResponse(existing))
    reconciler._models_client.patch_provider = AsyncMock()
    deployment = make_deployment(workspace="test-ns", model_provider_id="test-ns/existing")
    await reconciler._ensure_model_provider(deployment, "http://host", api_key_secret_name="token")
    assert _request_body_call(reconciler._models_client.patch_provider)["api_key_secret_name"] == "token"

    # Same host, backend reports no secret: the provider keeps the key it has, and is not rewritten.
    existing.http_config.api_key_secret_name = "token"
    reconciler._models_client.patch_provider.reset_mock()
    await reconciler._ensure_model_provider(deployment, "http://host")
    reconciler._models_client.patch_provider.assert_not_called()
    await reconciler._ensure_model_provider(deployment, "http://new-host")
    assert "api_key_secret_name" not in _request_body_call(reconciler._models_client.patch_provider)  # kept as is


@pytest.mark.asyncio
async def test_ensure_model_provider_creates_new_when_existing_not_found(reconciler, make_deployment):
    """Test that ensure_model_provider creates new provider when existing provider_id points to non-existent provider."""
    # First retrieve (checking existing provider) fails, second retrieve (checking name collision) fails too
    reconciler._models_client.get_provider = AsyncMock(side_effect=_status_error(404, "Not found"))
    reconciler._models_client.create_provider = AsyncMock(side_effect=_created_provider)

    deployment = make_deployment(
        workspace="test-ns", project="test-project", model_provider_id="test-ns/missing-provider"
    )

    host_url = "http://test-ns/test-deployment"
    model_provider_id = await reconciler._ensure_model_provider(deployment, host_url)

    # Verify a new provider was created with the deployment name
    assert f"{model_provider_id.workspace}/{model_provider_id.name}" == "test-ns/test-deployment"

    assert reconciler._models_client.get_provider.await_args_list == [
        call(name="missing-provider", workspace="test-ns"),
        call(name="test-deployment_deployment-id_replacement", workspace="test-ns"),
        call(name="test-deployment", workspace="test-ns"),
    ]

    assert _request_body_call(reconciler._models_client.create_provider) == {
        "workspace": "test-ns",
        "name": "test-deployment",
        "host_url": "http://test-ns/test-deployment",
        "api_key_secret_name": None,
        "description": "Auto-created provider for deployment test-deployment",
        "project": "test-project",
        "model_deployment_id": "test-ns/test-deployment",
        "model_deployment_uid": "deployment-id",
        "status": "READY",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_delete_model_provider_uses_verified_id_and_revision(reconciler, make_deployment, legacy):
    deployment = make_deployment(
        workspace="ws", model_provider_id="ws/test-deployment", model_provider_uid=None if legacy else "provider-id"
    )
    provider = _linked_provider("ws")
    client = reconciler._models_client
    client.get_provider.return_value = _ModelResponse(provider)
    client.get_provider_by_id = AsyncMock(return_value=_ModelResponse(provider))

    await reconciler._delete_model_provider(deployment)

    client.delete_provider_by_id.assert_awaited_once_with(
        workspace="ws", provider_id="provider-id", query_params={"expected_db_version": 7}
    )
    if not legacy:
        client.get_provider.assert_not_called()


@pytest.mark.asyncio
async def test_deleted_provider_unlink_retries_after_a_conflict(reconciler, make_deployment):
    deployment = make_deployment(workspace="ws", model_provider_uid="provider-id")
    provider = _linked_provider("ws")
    provider.served_models = [ServedModelMapping(served_model_name="model", model_entity_id="ws/model")]
    model = make_entity("ws", "model", model_providers=["ws/test-deployment", "ws/other"])
    client = reconciler._models_client
    client.get_provider_by_id = AsyncMock(return_value=_ModelResponse(provider))
    client.list_models.return_value = _AsyncPage([model])
    client.update_model = AsyncMock(side_effect=[_status_error(409, "Concurrent update"), _ModelResponse()])
    cache = reconciler._entity_cache
    await cache.refresh()

    await reconciler._delete_model_provider(deployment)
    await cache.flush()
    await cache.refresh()
    await cache.flush()

    client.delete_provider_by_id.assert_awaited_once()
    assert client.update_model.await_count == 2
    assert client.update_model.await_args.kwargs["body"].model_providers == ["ws/other"]


@pytest.mark.asyncio
async def test_delete_legacy_provider_rejects_reassigned_name(reconciler, make_deployment):
    deployment = make_deployment(workspace="ws", model_provider_id="ws/test-deployment")
    provider = _linked_provider("ws").model_copy(update={"model_deployment_id": "ws/other"})
    reconciler._models_client.get_provider.return_value = _ModelResponse(provider)

    await reconciler._delete_model_provider(deployment)

    reconciler._models_client.delete_provider_by_id.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_model_provider_creates_for_ready_status(reconciler, make_deployment):
    """Test that reconcile_model_provider creates provider when status is READY."""
    # Mock provider doesn't exist
    reconciler._models_client.get_provider = AsyncMock(side_effect=_status_error(404, "Not found"))
    reconciler._models_client.create_provider = AsyncMock(side_effect=_created_provider)

    deployment = make_deployment(workspace="test-ns", project="test-project")

    status_update = DeploymentStatusUpdate(
        status="READY", status_message="Deployment is ready", host_url="http://test-ns/test-deployment"
    )
    model_provider_id = await reconciler._reconcile_model_provider(deployment, status_update)

    # Verify model_provider_id is returned
    assert f"{model_provider_id.workspace}/{model_provider_id.name}" == "test-ns/test-deployment"

    # Verify create was called
    reconciler._models_client.create_provider.assert_called_once()


@pytest.mark.asyncio
async def test_reconcile_model_provider_deletes_for_deleted_status(reconciler, make_deployment):
    """Test that reconcile_model_provider deletes provider when status is DELETED or DELETING."""
    # Mock provider exists
    reconciler._models_client.get_provider.return_value = _ModelResponse(_linked_provider("test-ns"))

    deployment = make_deployment(workspace="test-ns", model_provider_id="test-ns/test-deployment")

    status_update = DeploymentStatusUpdate(status="DELETED", status_message="Deployment deleted", host_url=None)
    model_provider_id = await reconciler._reconcile_model_provider(deployment, status_update)

    # Verify None is returned for DELETED status
    assert model_provider_id is None

    # Verify delete was called
    reconciler._models_client.delete_provider_by_id.assert_called_once()


@pytest.mark.asyncio
async def test_reconcile_model_provider_deletes_for_deleting_status(reconciler, make_deployment):
    """Test that reconcile_model_provider deletes provider when status is DELETING."""
    # Mock provider exists
    reconciler._models_client.get_provider.return_value = _ModelResponse(_linked_provider("test-ns"))

    deployment = make_deployment(workspace="test-ns", model_provider_id="test-ns/test-deployment")

    status_update = DeploymentStatusUpdate(status="DELETING", status_message="Deployment deleting", host_url=None)
    model_provider_id = await reconciler._reconcile_model_provider(deployment, status_update)

    # Verify None is returned for DELETING status
    assert model_provider_id is None

    # Verify delete was called
    reconciler._models_client.delete_provider_by_id.assert_called_once()


@pytest.mark.asyncio
async def test_reconcile_model_provider_does_nothing_for_other_statuses(reconciler, make_deployment):
    """Test that reconcile_model_provider does nothing for statuses other than READY/DELETED/DELETING."""
    reconciler._models_client.get_provider = AsyncMock()
    reconciler._models_client.create_provider = AsyncMock(side_effect=_created_provider)
    reconciler._models_client.delete_provider = AsyncMock()

    deployment = make_deployment(workspace="test-ns")

    # Test PENDING status
    status_update = DeploymentStatusUpdate(status="PENDING", status_message="Deployment pending")
    result = await reconciler._reconcile_model_provider(deployment, status_update)
    assert result is None

    # Test CREATED status
    status_update = DeploymentStatusUpdate(status="CREATED", status_message="Deployment created")
    result = await reconciler._reconcile_model_provider(deployment, status_update)
    assert result is None

    # Test ERROR status
    status_update = DeploymentStatusUpdate(status="ERROR", status_message="Deployment error")
    result = await reconciler._reconcile_model_provider(deployment, status_update)
    assert result is None

    # Verify no provider operations were called
    reconciler._models_client.get_provider.assert_not_called()
    reconciler._models_client.create_provider.assert_not_called()
    reconciler._models_client.delete_provider.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_model_provider_handles_errors_gracefully(reconciler, make_deployment):
    """Test that reconcile_model_provider handles errors without failing deployment update."""
    # Mock provider creation fails with unexpected error
    reconciler._models_client.get_provider = AsyncMock(side_effect=_status_error(404, "Not found"))
    reconciler._models_client.create_provider = AsyncMock(side_effect=Exception("API Error"))

    deployment = make_deployment(workspace="test-ns", project="test-project")

    # Should not raise exception - error is logged as warning
    status_update = DeploymentStatusUpdate(
        status="READY", status_message="Deployment is ready", host_url="http://test-ns/test-deployment"
    )
    result = await reconciler._reconcile_model_provider(deployment, status_update)

    # Verify None is returned when error occurs
    assert result is None

    # Verify create was attempted
    reconciler._models_client.create_provider.assert_called_once()


@pytest.mark.asyncio
async def test_full_deployment_lifecycle_with_provider_management(reconciler, mock_backend_registry, make_deployment):
    """Test full deployment lifecycle: CREATED -> READY -> DELETED with provider management."""
    # Setup mocks
    mock_backend = MagicMock()
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock backend responses for different states
    created_status = DeploymentStatusUpdate(
        status="PENDING",
        status_message="Deployment created",
        host_url="http://test-ns/test-deployment",
    )

    ready_status = DeploymentStatusUpdate(
        status="READY",
        status_message="Deployment ready",
        host_url="http://test-ns/test-deployment",
    )

    deleted_status = DeploymentStatusUpdate(
        status="DELETED",
        status_message="Deployment deleted",
        host_url=None,
    )

    mock_backend.create_model_deployment = AsyncMock(return_value=created_status)
    mock_backend.get_model_deployment_status = AsyncMock(return_value=ready_status)
    mock_backend.delete_model_deployment = AsyncMock(return_value=deleted_status)

    # Mock provider operations
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())
    reconciler._models_client.get_provider = AsyncMock(side_effect=_status_error(404, "Not found"))
    reconciler._models_client.create_provider = AsyncMock(side_effect=_created_provider)
    reconciler._models_client.delete_provider = AsyncMock()

    deployment = make_deployment(workspace="test-ns", status="CREATED", project="test-project")

    # Step 1: Create deployment (CREATED -> PENDING)
    await reconciler._reconcile_individual_deployment(deployment, mock_backend.create_model_deployment, "create")

    # Provider should NOT be created for PENDING status
    reconciler._models_client.create_provider.assert_not_called()

    # Step 2: Deployment becomes READY
    deployment.status = "PENDING"
    await reconciler._reconcile_individual_deployment(
        deployment, mock_backend.get_model_deployment_status, "check status"
    )

    assert _request_body_call(reconciler._models_client.create_provider) == {
        "workspace": "test-ns",
        "name": "test-deployment",
        "host_url": "http://test-ns/test-deployment",
        "api_key_secret_name": None,
        "description": "Auto-created provider for deployment test-deployment",
        "project": "test-project",
        "model_deployment_id": "test-ns/test-deployment",
        "model_deployment_uid": "deployment-id",
        "status": "READY",
    }

    # Verify the status update for READY included model_provider_id
    ready_call = _deployment_status_call(reconciler._models_client.update_deployment_status, 1)
    assert ready_call["model_provider_id"] == "test-ns/test-deployment"

    # Step 3: Delete deployment (READY -> DELETED)
    # The deployment should now have the model_provider_id set from when it was READY
    deployment.status = "DELETING"
    deployment.model_provider_id = ready_call["model_provider_id"]
    deployment.model_provider_uid = "created-id"
    assert ready_call["model_provider_uid"] == "created-id"
    reconciler._models_client.get_provider_by_id = AsyncMock(
        return_value=_ModelResponse(
            _linked_provider("test-ns").model_copy(update={"id": "created-id", "name": "test-deployment"})
        )
    )
    await reconciler._reconcile_individual_deployment(
        deployment, lambda d: mock_backend.delete_model_deployment(d.workspace, d.name), "delete"
    )

    # Provider SHOULD be deleted for DELETED status
    reconciler._models_client.delete_provider_by_id.assert_awaited_once_with(
        workspace="test-ns",
        provider_id="created-id",
        query_params={"expected_db_version": 7},
    )

    # Verify all deployment status updates were called
    assert reconciler._models_client.update_deployment_status.call_count == 3


# ============================================================================
# DELETED Deployment Cleanup Tests
# ============================================================================


@pytest.mark.asyncio
async def test_handle_deleted_deployment_cleanup_after_grace_period(reconciler, make_deployment):
    """Test that DELETED deployments are hard-deleted after grace period."""
    past_time = datetime.now(timezone.utc) - timedelta(seconds=31)
    deployment = make_deployment(
        spec=ModelDeployment,
        workspace="test-workspace",
        status="DELETED",
        entity_version=1,
        updated_at=past_time,
    )

    # Mock the client's delete_deployment_version method
    reconciler._models_client.delete_deployment_version = AsyncMock()

    # Call handle_deleted_deployment
    await reconciler._handle_deleted_deployment(deployment)

    # Verify hard delete was called for the specific version
    reconciler._models_client.delete_deployment_version.assert_called_once_with(
        name="1",
        workspace="test-workspace",
        deployment="test-deployment",
    )


@pytest.mark.asyncio
async def test_handle_deleted_deployment_no_cleanup_within_grace_period(reconciler, make_deployment):
    """Test that DELETED deployments are NOT hard-deleted within grace period."""
    past_time = datetime.now(timezone.utc) - timedelta(seconds=15)
    deployment = make_deployment(
        spec=ModelDeployment,
        workspace="test-workspace",
        status="DELETED",
        entity_version=1,
        updated_at=past_time,
    )

    # Mock the client's delete_deployment_version method
    reconciler._models_client.delete_deployment_version = AsyncMock()

    # Call handle_deleted_deployment
    await reconciler._handle_deleted_deployment(deployment)

    # Verify hard delete was NOT called
    reconciler._models_client.delete_deployment_version.assert_not_called()


@pytest.mark.asyncio
async def test_handle_deleted_deployment_with_naive_datetime(reconciler, make_deployment):
    """Test that handle_deleted_deployment handles timezone-naive datetimes correctly."""
    # Use a naive datetime that represents UTC time minus 31 seconds.
    # We use datetime.now(timezone.utc).replace(tzinfo=None) to get a naive datetime
    # that represents actual UTC time, ensuring the test works regardless of local timezone.
    past_time_naive = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=31)
    deployment = make_deployment(
        spec=ModelDeployment,
        workspace="test-workspace",
        status="DELETED",
        entity_version=1,
        updated_at=past_time_naive,
    )

    # Mock the client's delete_deployment_version method
    reconciler._models_client.delete_deployment_version = AsyncMock()

    # Call handle_deleted_deployment - should NOT raise TypeError
    await reconciler._handle_deleted_deployment(deployment)

    # Verify hard delete was called for the specific version (deployment is past grace period)
    reconciler._models_client.delete_deployment_version.assert_called_once_with(
        name="1",
        workspace="test-workspace",
        deployment="test-deployment",
    )


@pytest.mark.asyncio
async def test_reconcile_deployments_calls_handle_deleted(reconciler, make_deployment):
    """Test that reconcile_deployments calls handle_deleted_deployment for DELETED status."""
    past_time = datetime.now(timezone.utc) - timedelta(seconds=31)
    deleted_deployment = make_deployment(
        spec=ModelDeployment,
        name="deleted-deployment",
        workspace="test-workspace",
        status="DELETED",
        entity_version=1,
        updated_at=past_time,
    )

    # Create context object
    deleted_context = ModelContext(
        model_deployment=deleted_deployment,
        model_deployment_config=None,
        model_provider=None,
        model_entity=None,
    )

    # Mock the client's delete_deployment_version method
    reconciler._models_client.delete_deployment_version = AsyncMock()

    # Call reconcile_deployments with a list containing the DELETED deployment context
    await reconciler.reconcile_deployments([deleted_context])

    # Verify hard delete was called for the specific version (since it's past grace period)
    reconciler._models_client.delete_deployment_version.assert_called_once_with(
        name="1",
        workspace="test-workspace",
        deployment="deleted-deployment",
    )


@pytest.mark.asyncio
async def test_lost_status_triggers_drift_recovery(reconciler, mock_backend_registry, make_deployment):
    """Test that LOST status from backend triggers drift recovery."""
    deployment = make_deployment(status="PENDING")

    # Mock deployment config
    mock_deployment_config = MagicMock()

    # Create context
    ctx = ModelContext(
        model_deployment=deployment,
        model_deployment_config=mock_deployment_config,
        model_provider=None,
        model_entity=None,
    )

    # Mock backend to return LOST on status check, then PENDING on create
    mock_backend = MagicMock()
    lost_status = DeploymentStatusUpdate(
        status="LOST",
        status_message="Container not found",
        host_url=None,
    )
    pending_status = DeploymentStatusUpdate(
        status="PENDING",
        status_message="Container created",
        host_url="http://localhost:8500",
    )
    mock_backend.get_model_deployment_status = AsyncMock(return_value=lost_status)
    mock_backend.create_model_deployment = AsyncMock(return_value=pending_status)
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    # Process deployment
    await reconciler.reconcile_deployments([ctx])

    # Verify backend.create_model_deployment was called for recovery with the context
    mock_backend.create_model_deployment.assert_called_once_with(ctx)

    # Verify status was updated to PENDING with recovery message
    reconciler._models_client.update_deployment_status.assert_called_once()
    call_kwargs = _deployment_status_call(reconciler._models_client.update_deployment_status)
    assert call_kwargs["status"] == "PENDING"
    assert "Recovering deployment" in call_kwargs["status_message"]
    assert "attempt 1/" in call_kwargs["status_message"]


@pytest.mark.asyncio
async def test_successful_status_clears_drift_state(reconciler, mock_backend_registry, make_deployment):
    """Test that successful status check clears drift recovery state."""
    deployment = make_deployment(status="READY")

    ctx = ModelContext(
        model_deployment=deployment,
        model_deployment_config=None,
        model_provider=None,
        model_entity=None,
    )

    # Pre-populate drift recovery state via cache internals (acceptable for tests)
    from nhx.core.models.controllers.deployment_reconciler import DriftRecoveryState

    reconciler._drift_recovery_cache._states["default/test-deployment"] = DriftRecoveryState(attempts=2)

    # Mock backend to return READY status (healthy)
    mock_backend = MagicMock()
    ready_status = DeploymentStatusUpdate(
        status="READY",
        status_message="Container is ready",
        host_url="http://localhost:8500",
    )
    mock_backend.get_model_deployment_status = AsyncMock(return_value=ready_status)
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())
    reconciler._models_client.get_provider = AsyncMock(side_effect=_status_error(404, "Not found"))
    reconciler._models_client.create_provider = AsyncMock(side_effect=_created_provider)

    # Process deployment
    await reconciler.reconcile_deployments([ctx])

    # Verify drift recovery state was cleared
    assert "default/test-deployment" not in reconciler._drift_recovery_cache._states


@pytest.mark.asyncio
async def test_pending_status_preserves_drift_state(reconciler, mock_backend_registry, make_deployment):
    """Test that PENDING status does NOT clear drift recovery state.

    This is critical to prevent infinite LOST -> PENDING -> LOST loops.
    The retry counter should only be cleared when deployment reaches READY.
    """
    deployment = make_deployment(status="PENDING", model_provider_id=None)

    ctx = ModelContext(
        model_deployment=deployment,
        model_deployment_config=None,
        model_provider=None,
        model_entity=None,
    )

    # Pre-populate drift recovery state (simulating a previous recovery attempt)
    from nhx.core.models.controllers.deployment_reconciler import DriftRecoveryState

    reconciler._drift_recovery_cache._states["default/test-deployment"] = DriftRecoveryState(attempts=2)

    # Mock backend to return PENDING status (still starting up after recreation)
    mock_backend = MagicMock()
    pending_status = DeploymentStatusUpdate(
        status="PENDING",
        status_message="Container is starting",
        host_url=None,
    )
    mock_backend.get_model_deployment_status = AsyncMock(return_value=pending_status)
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    # Process deployment
    await reconciler.reconcile_deployments([ctx])

    # Verify drift recovery state was NOT cleared - this is the key assertion
    assert "default/test-deployment" in reconciler._drift_recovery_cache._states
    assert reconciler._drift_recovery_cache.get_attempts("default/test-deployment") == 2


@pytest.mark.asyncio
async def test_drift_recovery_max_retries_exceeded(reconciler, mock_backend_registry, make_deployment):
    """Test that exceeding max retries sets deployment to ERROR."""
    deployment = make_deployment(status="PENDING")

    mock_deployment_config = MagicMock()

    ctx = ModelContext(
        model_deployment=deployment,
        model_deployment_config=mock_deployment_config,
        model_provider=None,
        model_entity=None,
    )

    # Set max attempts to 3 for testing (need to recreate cache with new config)
    reconciler._controller_config.drift_recovery_max_attempts = 3
    reconciler._drift_recovery_cache._max_attempts = 3

    # Pre-populate drift recovery state at max attempts
    from nhx.core.models.controllers.deployment_reconciler import DriftRecoveryState

    reconciler._drift_recovery_cache._states["default/test-deployment"] = DriftRecoveryState(attempts=3)

    # Mock backend to return LOST
    mock_backend = MagicMock()
    lost_status = DeploymentStatusUpdate(
        status="LOST",
        status_message="Container not found",
        host_url=None,
    )
    mock_backend.get_model_deployment_status = AsyncMock(return_value=lost_status)
    mock_backend.create_model_deployment = AsyncMock()  # Should not be called
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    # Process deployment
    await reconciler.reconcile_deployments([ctx])

    # Verify create was NOT called (max retries exceeded)
    mock_backend.create_model_deployment.assert_not_called()

    # Verify status was updated to ERROR
    reconciler._models_client.update_deployment_status.assert_called_once()
    call_kwargs = _deployment_status_call(reconciler._models_client.update_deployment_status)
    assert call_kwargs["status"] == "ERROR"
    assert "failed after 3 attempts" in call_kwargs["status_message"]


@pytest.mark.asyncio
async def test_drift_recovery_respects_backoff(reconciler, mock_backend_registry, make_deployment):
    """Test that drift recovery respects exponential backoff."""
    deployment = make_deployment(status="PENDING")

    mock_deployment_config = MagicMock()

    ctx = ModelContext(
        model_deployment=deployment,
        model_deployment_config=mock_deployment_config,
        model_provider=None,
        model_entity=None,
    )

    # Set short backoff for testing (update cache config)
    reconciler._controller_config.drift_recovery_base_delay_seconds = 60
    reconciler._controller_config.drift_recovery_max_delay_seconds = 300
    reconciler._drift_recovery_cache._base_delay_seconds = 60
    reconciler._drift_recovery_cache._max_delay_seconds = 300

    # Pre-populate drift recovery state with recent attempt
    from nhx.core.models.controllers.deployment_reconciler import DriftRecoveryState

    reconciler._drift_recovery_cache._states["default/test-deployment"] = DriftRecoveryState(
        attempts=1,
        last_attempt_at=datetime.now(timezone.utc),  # Just now
    )

    # Mock backend to return LOST
    mock_backend = MagicMock()
    lost_status = DeploymentStatusUpdate(
        status="LOST",
        status_message="Container not found",
        host_url=None,
    )
    mock_backend.get_model_deployment_status = AsyncMock(return_value=lost_status)
    mock_backend.create_model_deployment = AsyncMock()
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    # Process deployment
    await reconciler.reconcile_deployments([ctx])

    # Verify create was NOT called (in backoff period)
    mock_backend.create_model_deployment.assert_not_called()

    # Verify status was NOT updated (skipped this cycle)
    reconciler._models_client.update_deployment_status.assert_not_called()


@pytest.mark.asyncio
async def test_drift_recovery_proceeds_after_backoff(reconciler, mock_backend_registry, make_deployment):
    """Test that drift recovery proceeds after backoff period."""
    deployment = make_deployment(status="PENDING")

    mock_deployment_config = MagicMock()

    ctx = ModelContext(
        model_deployment=deployment,
        model_deployment_config=mock_deployment_config,
        model_provider=None,
        model_entity=None,
    )

    # Set short backoff for testing (update cache config)
    reconciler._controller_config.drift_recovery_base_delay_seconds = 30
    reconciler._controller_config.drift_recovery_max_delay_seconds = 300
    reconciler._drift_recovery_cache._base_delay_seconds = 30
    reconciler._drift_recovery_cache._max_delay_seconds = 300

    # Pre-populate drift recovery state with old attempt (backoff expired)
    from nhx.core.models.controllers.deployment_reconciler import DriftRecoveryState

    reconciler._drift_recovery_cache._states["default/test-deployment"] = DriftRecoveryState(
        attempts=1,
        last_attempt_at=datetime.now(timezone.utc) - timedelta(seconds=120),  # 2 minutes ago
    )

    # Mock backend
    mock_backend = MagicMock()
    lost_status = DeploymentStatusUpdate(
        status="LOST",
        status_message="Container not found",
        host_url=None,
    )
    pending_status = DeploymentStatusUpdate(
        status="PENDING",
        status_message="Container created",
        host_url="http://localhost:8500",
    )
    mock_backend.get_model_deployment_status = AsyncMock(return_value=lost_status)
    mock_backend.create_model_deployment = AsyncMock(return_value=pending_status)
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    # Process deployment
    await reconciler.reconcile_deployments([ctx])

    # Verify create WAS called (backoff expired)
    mock_backend.create_model_deployment.assert_called_once()

    # Verify attempts was incremented
    assert reconciler._drift_recovery_cache.get_attempts("default/test-deployment") == 2


@pytest.mark.asyncio
async def test_drift_recovery_ready_deployment(reconciler, mock_backend_registry, make_deployment):
    """Test that LOST status triggers recovery for READY deployments too."""
    deployment = make_deployment(status="READY")  # Was READY, now lost

    mock_deployment_config = MagicMock()

    ctx = ModelContext(
        model_deployment=deployment,
        model_deployment_config=mock_deployment_config,
        model_provider=None,
        model_entity=None,
    )

    # Mock backend
    mock_backend = MagicMock()
    lost_status = DeploymentStatusUpdate(
        status="LOST",
        status_message="Container not found",
        host_url=None,
    )
    pending_status = DeploymentStatusUpdate(
        status="PENDING",
        status_message="Container recreated",
        host_url="http://localhost:8500",
    )
    mock_backend.get_model_deployment_status = AsyncMock(return_value=lost_status)
    mock_backend.create_model_deployment = AsyncMock(return_value=pending_status)
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    # Process deployment
    await reconciler.reconcile_deployments([ctx])

    # Verify recovery was triggered
    mock_backend.create_model_deployment.assert_called_once()

    # Verify status message indicates recovery
    call_kwargs = _deployment_status_call(reconciler._models_client.update_deployment_status)
    assert "Recovering deployment" in call_kwargs["status_message"]


@pytest.mark.asyncio
async def test_unknown_status_triggers_handler_and_updates_status(reconciler, mock_backend_registry, make_deployment):
    """Test that UNKNOWN status from backend triggers unknown handler and updates deployment."""
    deployment = make_deployment(status="PENDING")

    ctx = ModelContext(
        model_deployment=deployment,
        model_deployment_config=None,
        model_provider=None,
        model_entity=None,
    )

    # Mock backend to return UNKNOWN (simulating Docker API failure)
    mock_backend = MagicMock()
    unknown_status = DeploymentStatusUpdate(
        status="UNKNOWN",
        status_message="Failed to communicate with backend: connection refused",
        host_url=None,
    )
    mock_backend.get_model_deployment_status = AsyncMock(return_value=unknown_status)
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    # Process deployment
    await reconciler.reconcile_deployments([ctx])

    # Verify status was updated to UNKNOWN with attempt info
    reconciler._models_client.update_deployment_status.assert_called_once()
    call_kwargs = _deployment_status_call(reconciler._models_client.update_deployment_status)
    assert call_kwargs["status"] == "UNKNOWN"
    assert "attempt 1/" in call_kwargs["status_message"]
    assert "Unable to determine deployment status" in call_kwargs["status_message"]

    # Verify attempt was tracked
    assert reconciler._drift_recovery_cache.get_attempts("default/test-deployment") == 1


@pytest.mark.asyncio
async def test_unknown_status_max_retries_sets_error(reconciler, mock_backend_registry, make_deployment):
    """Test that repeated UNKNOWN status eventually transitions to ERROR."""
    deployment = make_deployment(status="UNKNOWN")

    ctx = ModelContext(
        model_deployment=deployment,
        model_deployment_config=None,
        model_provider=None,
        model_entity=None,
    )

    # Set max attempts to 3 for testing
    reconciler._controller_config.drift_recovery_max_attempts = 3
    reconciler._drift_recovery_cache._max_attempts = 3

    # Pre-populate state at max attempts
    from nhx.core.models.controllers.deployment_reconciler import DriftRecoveryState

    reconciler._drift_recovery_cache._states["default/test-deployment"] = DriftRecoveryState(attempts=3)

    # Mock backend to return UNKNOWN
    mock_backend = MagicMock()
    unknown_status = DeploymentStatusUpdate(
        status="UNKNOWN",
        status_message="Backend unavailable",
        host_url=None,
    )
    mock_backend.get_model_deployment_status = AsyncMock(return_value=unknown_status)
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    # Process deployment
    await reconciler.reconcile_deployments([ctx])

    # Verify status was set to ERROR
    reconciler._models_client.update_deployment_status.assert_called_once()
    call_kwargs = _deployment_status_call(reconciler._models_client.update_deployment_status)
    assert call_kwargs["status"] == "ERROR"
    assert "Unable to communicate with backend after 3 attempts" in call_kwargs["status_message"]


@pytest.mark.asyncio
async def test_unknown_status_respects_backoff(reconciler, mock_backend_registry, make_deployment):
    """Test that UNKNOWN handling respects exponential backoff."""
    deployment = make_deployment(status="UNKNOWN")

    ctx = ModelContext(
        model_deployment=deployment,
        model_deployment_config=None,
        model_provider=None,
        model_entity=None,
    )

    # Set backoff config
    reconciler._controller_config.drift_recovery_base_delay_seconds = 60
    reconciler._drift_recovery_cache._base_delay_seconds = 60

    # Pre-populate state with recent attempt
    from nhx.core.models.controllers.deployment_reconciler import DriftRecoveryState

    reconciler._drift_recovery_cache._states["default/test-deployment"] = DriftRecoveryState(
        attempts=1,
        last_attempt_at=datetime.now(timezone.utc),  # Just now
    )

    # Mock backend to return UNKNOWN
    mock_backend = MagicMock()
    unknown_status = DeploymentStatusUpdate(
        status="UNKNOWN",
        status_message="Backend unavailable",
        host_url=None,
    )
    mock_backend.get_model_deployment_status = AsyncMock(return_value=unknown_status)
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())

    # Process deployment
    await reconciler.reconcile_deployments([ctx])

    # Verify status was NOT updated (in backoff period)
    reconciler._models_client.update_deployment_status.assert_not_called()

    # Verify attempts was NOT incremented
    assert reconciler._drift_recovery_cache.get_attempts("default/test-deployment") == 1


@pytest.mark.asyncio
async def test_unknown_status_clears_on_recovery(reconciler, mock_backend_registry, make_deployment):
    """Test that recovery state is cleared when backend returns READY after UNKNOWN."""
    deployment = make_deployment(status="UNKNOWN")  # Was UNKNOWN, now checking again

    ctx = ModelContext(
        model_deployment=deployment,
        model_deployment_config=None,
        model_provider=None,
        model_entity=None,
    )

    # Pre-populate recovery state (from previous UNKNOWN attempts)
    from nhx.core.models.controllers.deployment_reconciler import DriftRecoveryState

    reconciler._drift_recovery_cache._states["default/test-deployment"] = DriftRecoveryState(attempts=2)

    # Mock backend to return READY (backend recovered)
    mock_backend = MagicMock()
    ready_status = DeploymentStatusUpdate(
        status="READY",
        status_message="Container is healthy",
        host_url="http://localhost:8500",
    )
    mock_backend.get_model_deployment_status = AsyncMock(return_value=ready_status)
    mock_backend_registry.get_backend.return_value = mock_backend

    # Mock client
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())
    reconciler._models_client.get_provider = AsyncMock(side_effect=_status_error(404, "Not found"))
    reconciler._models_client.create_provider = AsyncMock(side_effect=_created_provider)

    # Process deployment
    await reconciler.reconcile_deployments([ctx])

    # Verify recovery state was cleared
    assert "default/test-deployment" not in reconciler._drift_recovery_cache._states

    # Verify status was updated to READY
    call_kwargs = _deployment_status_call(reconciler._models_client.update_deployment_status)
    assert call_kwargs["status"] == "READY"


# ============================================================================
# Orphan reconciliation tests
# ============================================================================


@pytest.mark.asyncio
async def test_reconcile_orphans_empty_backend_list(reconciler, mock_backend_registry):
    """reconcile_orphans with backend returning empty list does not call delete."""
    mock_backend_registry.list_backends.return_value = ["docker"]
    mock_backend = MagicMock()
    mock_backend.list_managed_deployment_names = AsyncMock(return_value=[])
    mock_backend_registry.get_backend.return_value = mock_backend

    await reconciler.reconcile_orphans({"ws/a"})

    mock_backend.list_managed_deployment_names.assert_called_once()
    mock_backend.delete_model_deployment.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_orphans_no_orphans_when_all_known(reconciler, mock_backend_registry):
    """reconcile_orphans when backend list equals known set does not call delete."""
    mock_backend_registry.list_backends.return_value = ["docker"]
    mock_backend = MagicMock()
    mock_backend.list_managed_deployment_names = AsyncMock(return_value=["ws/a", "ws/b"])
    mock_backend_registry.get_backend.return_value = mock_backend

    await reconciler.reconcile_orphans({"ws/a", "ws/b"})

    mock_backend.delete_model_deployment.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_orphans_deletes_orphans(reconciler, mock_backend_registry):
    """reconcile_orphans calls delete_model_deployment(workspace, name) for backend names not in known set."""
    mock_backend_registry.list_backends.return_value = ["docker"]
    mock_backend = MagicMock()
    mock_backend.list_managed_deployment_names = AsyncMock(return_value=["ws/a", "ws/b", "ws/c"])
    mock_backend.delete_model_deployment = AsyncMock(
        return_value=DeploymentStatusUpdate(status="DELETED", status_message="")
    )
    mock_backend_registry.get_backend.return_value = mock_backend

    await reconciler.reconcile_orphans({"ws/a"})

    assert mock_backend.delete_model_deployment.call_count == 2
    calls = [c.args for c in mock_backend.delete_model_deployment.call_args_list]
    assert ("ws", "b") in calls
    assert ("ws", "c") in calls


@pytest.mark.asyncio
async def test_reconcile_orphans_continues_on_delete_failure(reconciler, mock_backend_registry):
    """reconcile_orphans continues to next orphan when delete_model_deployment raises."""
    mock_backend_registry.list_backends.return_value = ["docker"]
    mock_backend = MagicMock()
    mock_backend.list_managed_deployment_names = AsyncMock(return_value=["ws/orphan1", "ws/orphan2"])
    mock_backend_registry.get_backend.return_value = mock_backend
    mock_backend.delete_model_deployment = AsyncMock(
        side_effect=[Exception("delete failed"), DeploymentStatusUpdate(status="DELETED", status_message="")]
    )

    await reconciler.reconcile_orphans(set())

    assert mock_backend.delete_model_deployment.call_count == 2


@pytest.mark.asyncio
async def test_reconcile_orphans_skips_invalid_deployment_id(reconciler, mock_backend_registry):
    """reconcile_orphans skips backend names that do not contain '/' and does not call delete with invalid id."""
    mock_backend_registry.list_backends.return_value = ["docker"]
    mock_backend = MagicMock()
    mock_backend.list_managed_deployment_names = AsyncMock(return_value=["no-slash"])
    mock_backend_registry.get_backend.return_value = mock_backend

    await reconciler.reconcile_orphans(set())

    mock_backend.delete_model_deployment.assert_not_called()


# ============================================================================
# ERROR Deployment Garbage Collection Tests
# ============================================================================

ERROR_GC_TTL = 10800  # 3 hours — default from ControllerConfig


@pytest.fixture
def gc_reconciler(mock_client, mock_backend_registry):
    """Create a reconciler with default ERROR GC TTL for GC tests."""
    config = ControllerConfig()
    reconciler = ModelDeploymentReconciler(
        client=mock_client,
        backend_registry=mock_backend_registry,
        controller_config=config,
        entity_cache=ModelEntityCache(mock_client, lambda: None),
        emit_heartbeat=lambda: None,
    )
    mock_backend = MagicMock()
    mock_backend.delete_model_deployment = AsyncMock(
        return_value=DeploymentStatusUpdate(status="DELETED", status_message="")
    )
    mock_backend_registry.get_backend.return_value = mock_backend
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())
    reconciler._delete_model_provider = AsyncMock()
    return reconciler


_UNSET = object()


def _make_error_deployment(
    *,
    workspace="default",
    name="err-deploy",
    entity_version=1,
    updated_at=_UNSET,
    status_message="NIM health check failed",
    model_provider_id=None,
):
    """Helper to create a mock ERROR deployment with sensible defaults."""
    dep = MagicMock(spec=ModelDeployment)
    dep.workspace = workspace
    dep.name = name
    dep.entity_version = entity_version
    dep.status = "ERROR"
    dep.status_message = status_message
    dep.model_provider_id = model_provider_id
    dep.updated_at = (
        updated_at if updated_at is not _UNSET else (datetime.now(timezone.utc) - timedelta(seconds=ERROR_GC_TTL + 60))
    )
    return dep


@pytest.mark.asyncio
async def test_gc_triggers_after_ttl(gc_reconciler, mock_backend_registry):
    """ERROR deployment past TTL has backend resources deleted and status set to DELETING."""
    dep = _make_error_deployment(
        updated_at=datetime.now(timezone.utc) - timedelta(seconds=ERROR_GC_TTL + 100),
    )

    await gc_reconciler.gc_error_deployments([dep])

    mock_backend = mock_backend_registry.get_backend()
    mock_backend.delete_model_deployment.assert_called_once_with("default", "err-deploy")

    gc_reconciler._models_client.update_deployment_status.assert_called_once()
    call_kw = _deployment_status_call(gc_reconciler._models_client.update_deployment_status)
    assert call_kw["status"] == "DELETING"
    assert call_kw["name"] == "err-deploy"
    assert call_kw["workspace"] == "default"
    assert "garbage collected" in call_kw["status_message"]


@pytest.mark.asyncio
async def test_gc_handles_naive_datetime(gc_reconciler, mock_backend_registry):
    """Timezone-naive updated_at is treated as UTC."""
    naive_past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=ERROR_GC_TTL + 60)
    dep = _make_error_deployment(updated_at=naive_past)

    await gc_reconciler.gc_error_deployments([dep])

    mock_backend = mock_backend_registry.get_backend()
    mock_backend.delete_model_deployment.assert_called_once()


@pytest.mark.asyncio
async def test_gc_skips_deployment_with_no_updated_at(gc_reconciler, mock_backend_registry):
    """Deployment with updated_at=None is skipped gracefully."""
    dep = _make_error_deployment(updated_at=None)

    await gc_reconciler.gc_error_deployments([dep])

    mock_backend = mock_backend_registry.get_backend()
    mock_backend.delete_model_deployment.assert_not_called()
    gc_reconciler._models_client.update_deployment_status.assert_not_called()


@pytest.mark.asyncio
async def test_gc_backend_delete_failure_still_transitions(gc_reconciler, mock_backend_registry):
    """If backend.delete raises, GC still transitions deployment to DELETING."""
    mock_backend = mock_backend_registry.get_backend()
    mock_backend.delete_model_deployment = AsyncMock(side_effect=Exception("container gone"))

    dep = _make_error_deployment()

    await gc_reconciler.gc_error_deployments([dep])

    gc_reconciler._models_client.update_deployment_status.assert_called_once()
    call_kw = _deployment_status_call(gc_reconciler._models_client.update_deployment_status)
    assert call_kw["status"] == "DELETING"


@pytest.mark.asyncio
async def test_gc_status_update_failure_does_not_block_others(gc_reconciler, mock_backend_registry):
    """If status update fails for one deployment, subsequent deployments are still processed."""
    dep1 = _make_error_deployment(name="dep-1")
    dep2 = _make_error_deployment(name="dep-2")

    gc_reconciler._models_client.update_deployment_status = AsyncMock(side_effect=[Exception("version conflict"), None])

    await gc_reconciler.gc_error_deployments([dep1, dep2])

    mock_backend = mock_backend_registry.get_backend()
    assert mock_backend.delete_model_deployment.call_count == 2


@pytest.mark.asyncio
async def test_gc_mixed_ttl_only_expired_cleaned(gc_reconciler, mock_backend_registry):
    """Only deployments past TTL are GC'd; recent ones are left alone."""
    expired = _make_error_deployment(
        name="old-deploy",
        updated_at=datetime.now(timezone.utc) - timedelta(seconds=ERROR_GC_TTL + 3600),
    )
    recent = _make_error_deployment(
        name="new-deploy",
        updated_at=datetime.now(timezone.utc) - timedelta(seconds=600),
    )

    await gc_reconciler.gc_error_deployments([expired, recent])

    mock_backend = mock_backend_registry.get_backend()
    mock_backend.delete_model_deployment.assert_called_once_with("default", "old-deploy")
    gc_reconciler._models_client.update_deployment_status.assert_called_once()


@pytest.mark.asyncio
async def test_gc_calls_delete_model_provider(gc_reconciler, mock_backend_registry):
    """GC cleans up the associated ModelProvider."""
    dep = _make_error_deployment(model_provider_id="default/my-provider")

    await gc_reconciler.gc_error_deployments([dep])

    gc_reconciler._delete_model_provider.assert_called_once_with(dep)


@pytest.mark.asyncio
async def test_gc_provider_cleanup_failure_is_non_fatal(gc_reconciler, mock_backend_registry):
    """Provider deletion failure does not prevent status transition to DELETING."""
    dep = _make_error_deployment(model_provider_id="default/my-provider")
    gc_reconciler._delete_model_provider = AsyncMock(side_effect=Exception("provider gone"))

    await gc_reconciler.gc_error_deployments([dep])

    mock_backend = mock_backend_registry.get_backend()
    mock_backend.delete_model_deployment.assert_called_once()

    gc_reconciler._models_client.update_deployment_status.assert_called_once()
    call_kw = _deployment_status_call(gc_reconciler._models_client.update_deployment_status)
    assert call_kw["status"] == "DELETING"
    assert "Provider cleanup failed" in call_kw["status_message"]


@pytest.mark.asyncio
async def test_gc_empty_list_no_ops(gc_reconciler, mock_backend_registry):
    """Empty deployment list results in no backend or client calls."""
    await gc_reconciler.gc_error_deployments([])

    mock_backend = mock_backend_registry.get_backend()
    mock_backend.delete_model_deployment.assert_not_called()
    gc_reconciler._models_client.update_deployment_status.assert_not_called()


@pytest.mark.asyncio
async def test_gc_custom_ttl_respected(mock_client, mock_backend_registry):
    """Non-default TTL value from config is respected."""
    custom_ttl = 3600  # 1 hour
    config = ControllerConfig(error_deployment_ttl_seconds=custom_ttl)
    reconciler = ModelDeploymentReconciler(
        client=mock_client,
        backend_registry=mock_backend_registry,
        controller_config=config,
        entity_cache=ModelEntityCache(mock_client, lambda: None),
        emit_heartbeat=lambda: None,
    )

    mock_backend = MagicMock()
    mock_backend.delete_model_deployment = AsyncMock(
        return_value=DeploymentStatusUpdate(status="DELETED", status_message="")
    )
    mock_backend_registry.get_backend.return_value = mock_backend
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())
    reconciler._delete_model_provider = AsyncMock()

    within_default_but_past_custom = _make_error_deployment(
        updated_at=datetime.now(timezone.utc) - timedelta(seconds=7200),
    )

    await reconciler.gc_error_deployments([within_default_but_past_custom])

    mock_backend.delete_model_deployment.assert_called_once()


@pytest.mark.asyncio
async def test_gc_status_message_includes_original_error(gc_reconciler, mock_backend_registry):
    """DELETING status message preserves the original error context."""
    dep = _make_error_deployment(status_message="NIM health check timed out after 7200s")

    await gc_reconciler.gc_error_deployments([dep])

    call_kw = _deployment_status_call(gc_reconciler._models_client.update_deployment_status)
    assert "garbage collected" in call_kw["status_message"]
    assert "NIM health check timed out after 7200s" in call_kw["status_message"]
    assert "Original error:" in call_kw["status_message"]


@pytest.mark.asyncio
async def test_gc_status_message_without_original_error(gc_reconciler, mock_backend_registry):
    """DELETING status message works when original status_message is empty."""
    dep = _make_error_deployment(status_message="")

    await gc_reconciler.gc_error_deployments([dep])

    call_kw = _deployment_status_call(gc_reconciler._models_client.update_deployment_status)
    assert "garbage collected" in call_kw["status_message"]
    assert "Original error:" not in call_kw["status_message"]


@pytest.mark.asyncio
async def test_gc_not_found_on_status_update_handled(gc_reconciler, mock_backend_registry):
    """NotFoundError on status update (deployment deleted between query and GC) is handled."""
    dep = _make_error_deployment()
    gc_reconciler._models_client.update_deployment_status = AsyncMock(side_effect=_status_error(404, "Not found"))

    # Should not raise
    await gc_reconciler.gc_error_deployments([dep])

    mock_backend = mock_backend_registry.get_backend()
    mock_backend.delete_model_deployment.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ttl,age_seconds,should_gc",
    [
        (10800, 10801, True),
        (10800, 10800, True),
        (10800, 10799, False),
        (3600, 3601, True),
        (3600, 3599, False),
        (0, 0, True),
    ],
    ids=[
        "just-past-default-ttl",
        "exactly-at-default-ttl",
        "just-before-default-ttl",
        "just-past-1h-ttl",
        "just-before-1h-ttl",
        "zero-ttl-immediate-gc",
    ],
)
async def test_gc_ttl_boundary_parametrized(mock_client, mock_backend_registry, ttl, age_seconds, should_gc):
    """Parametrized boundary tests for various TTL values and ages."""
    now = datetime.now(timezone.utc)
    config = ControllerConfig(error_deployment_ttl_seconds=ttl)
    reconciler = ModelDeploymentReconciler(
        client=mock_client,
        backend_registry=mock_backend_registry,
        controller_config=config,
        entity_cache=ModelEntityCache(mock_client, lambda: None),
        emit_heartbeat=lambda: None,
    )

    mock_backend = MagicMock()
    mock_backend.delete_model_deployment = AsyncMock(
        return_value=DeploymentStatusUpdate(status="DELETED", status_message="")
    )
    mock_backend_registry.get_backend.return_value = mock_backend
    reconciler._models_client.update_deployment_status = AsyncMock(return_value=_ModelResponse())
    reconciler._delete_model_provider = AsyncMock()

    dep = _make_error_deployment(
        updated_at=now - timedelta(seconds=age_seconds),
    )

    with patch("nhx.core.models.controllers.deployment_reconciler.datetime") as mock_datetime:
        mock_datetime.now.return_value = now
        await reconciler.gc_error_deployments([dep])

    if should_gc:
        mock_backend.delete_model_deployment.assert_called_once()
        reconciler._models_client.update_deployment_status.assert_called_once()
    else:
        mock_backend.delete_model_deployment.assert_not_called()
        reconciler._models_client.update_deployment_status.assert_not_called()
