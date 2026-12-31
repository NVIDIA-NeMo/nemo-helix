# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test fixtures for Models Controller tests."""

import inspect
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import ConflictError, NemoHTTPError, NotFoundError, UnprocessableEntityError
from nemo_helix_plugin.inference_gateway.client import AsyncInferenceGatewayProviderClient
from nemo_helix_plugin.models.client import AsyncModelsClient
from nemo_helix_plugin.virtual_models.client import AsyncVirtualModelsClient
from nhx.common.config import HelixConfig


def platform_config(
    *,
    base_url: str = "http://localhost:8080",
    service_discovery: dict[str, str] | None = None,
    **kwargs,
) -> HelixConfig:
    """Create a real HelixConfig for testing."""
    if service_discovery is None:
        service_discovery = {
            "files": "http://files-service:8000",
            "models": "http://models-api:8000",
        }
    return HelixConfig(  # type: ignore[abstract]
        base_url=base_url,
        service_discovery=service_discovery,
        **kwargs,
    )


@pytest.fixture
def mock_platform_config():
    """Create a platform config for testing (real HelixConfig instance)."""
    return platform_config()


@pytest.fixture
def mock_get_config_patch(mock_platform_config):
    """Patch get_platform_config to return mock config.

    Patches in nhx.core.models.config (used when loading backends) and
    nhx.core.models.controllers.main (used in run() for server ready check).
    """
    with (
        patch(
            "nhx.core.models.config.get_platform_config",
            return_value=mock_platform_config,
        ),
        patch(
            "nhx.core.models.controllers.main.get_platform_config",
            return_value=mock_platform_config,
        ),
    ):
        yield


@pytest.fixture
def mock_client_factory_patch():
    """Patch the get_async_nemo_client factory function."""
    with patch("nhx.core.models.controllers.models_controller.get_async_nemo_client") as mock:
        mock.return_value.close = AsyncMock()
        yield mock


@pytest.fixture
def mock_asyncio_run_patch():
    """Patch event loop run_until_complete for controller step tests."""
    # Create a mock event loop with run_until_complete method
    mock_loop = MagicMock()

    def _run_until_complete(awaitable):
        if inspect.iscoroutine(awaitable):
            awaitable.close()
        return mock_loop.run_until_complete.return_value

    mock_loop.run_until_complete.side_effect = _run_until_complete
    with patch("nhx.core.models.controllers.models_controller.new_event_loop", return_value=mock_loop):
        yield mock_loop.run_until_complete


@pytest.fixture
def mock_client():
    """Create a mock AsyncNemoClient carrying typed-client mocks for each service."""
    return make_mock_platform_client()


@pytest.fixture
def mock_backend_registry():
    """Create a mock BackendRegistry for testing."""
    mock_registry = MagicMock()
    mock_backend = MagicMock()
    mock_registry.get_backend.return_value = mock_backend
    mock_registry.list_backends.return_value = ["docker"]
    return mock_registry


@pytest.fixture
def sample_deployment():
    """Create a sample ModelDeployment for testing."""
    deployment = MagicMock()
    deployment.workspace = "default"
    deployment.name = "test-deployment"
    deployment.entity_version = "v1"
    deployment.status = "PENDING"
    deployment.config = None
    deployment.config_version = None
    deployment.model_provider_id = None
    return deployment


@pytest.fixture
def sample_deployment_ready():
    """Create a sample ModelDeployment in READY state for testing."""
    deployment = MagicMock()
    deployment.workspace = "default"
    deployment.name = "ready-deployment"
    deployment.entity_version = "v1"
    deployment.status = "READY"
    deployment.config = None
    deployment.config_version = None
    deployment.model_provider_id = None
    return deployment


@pytest.fixture
def sample_deployment_unknown():
    """Create a sample ModelDeployment in UNKNOWN state for testing."""
    deployment = MagicMock()
    deployment.workspace = "test-ns"
    deployment.name = "unknown-deployment"
    deployment.entity_version = "v2"
    deployment.status = "UNKNOWN"
    return deployment


def _assert_controller_initialized(controller, mock_backend_registry):
    """Assert that controller is properly initialized with expected state."""
    assert controller._is_healthy is False
    assert controller._backend_registry == mock_backend_registry


def _assert_controller_has_required_attributes(controller):
    """Assert that controller has all required attributes."""
    assert hasattr(controller, "_is_healthy")
    assert hasattr(controller, "_backend_registry")
    assert hasattr(controller, "_client")


def _assert_controller_healthy(controller, is_healthy=True):
    """Assert controller health status."""
    assert controller.is_healthy is is_healthy


def _assert_client_initialized_correctly(mock_client_factory_patch):
    """Assert that get_async_nemo_client was called with correct args for Models API."""
    # Controller initializes one client for Models API; endpoint and client ownership live in the factory.
    assert mock_client_factory_patch.call_count == 1
    call_kwargs = mock_client_factory_patch.call_args.kwargs
    assert call_kwargs["as_service"] == "models"
    assert call_kwargs["internal"] is True
    assert isinstance(call_kwargs["timeout"], httpx.Timeout)
    assert isinstance(call_kwargs["limits"], httpx.Limits)
    assert call_kwargs["follow_redirects"] is True


def _assert_asyncio_run_called_once(mock_asyncio_run_patch):
    """Assert that asyncio.run was called exactly once."""
    assert mock_asyncio_run_patch.call_count == 1


def _assert_deployments_count(deployments, expected_count):
    """Assert the number of deployments returned."""
    assert len(deployments) == expected_count


class AssertHelpers:
    """Container for assertion helper functions, accessible via fixture."""

    assert_controller_initialized = staticmethod(_assert_controller_initialized)
    assert_controller_has_required_attributes = staticmethod(_assert_controller_has_required_attributes)
    assert_controller_healthy = staticmethod(_assert_controller_healthy)
    assert_client_initialized_correctly = staticmethod(_assert_client_initialized_correctly)
    assert_asyncio_run_called_once = staticmethod(_assert_asyncio_run_called_once)
    assert_deployments_count = staticmethod(_assert_deployments_count)


@pytest.fixture
def assert_helpers():
    """Fixture providing access to assertion helper functions.

    Usage:
        def test_something(assert_helpers):
            assert_helpers.assert_controller_healthy(controller)
    """
    return AssertHelpers


class _AsyncPage:
    """Stand-in for ``AsyncNemoPaginatedResponse``: exposes an async ``items()``."""

    def __init__(self, items):
        self._items = list(items)

    async def items(self):
        for item in self._items:
            yield item


class _ModelResponse:
    """Stand-in for ``NemoResponse[ModelEntity]``: exposes ``data()``."""

    def __init__(self, value=None, exc: Exception | None = None):
        self._value = value
        self._exc = exc

    def data(self):
        if self._exc is not None:
            raise self._exc
        return self._value


def _status_error(status: int, detail: str, code: str | None = None):
    """Build a plugin client HTTP error for a given status, with an optional error ``code``."""
    request = httpx.Request("POST", "http://test")
    body = {"detail": detail} if code is None else {"detail": detail, "code": code}
    response = httpx.Response(status, request=request, json=body)
    if status == 404:
        return NotFoundError(response)
    if status == 409:
        return ConflictError(response)
    if status == 422:
        return UnprocessableEntityError(response)
    return NemoHTTPError(response)


def make_async_models_client() -> MagicMock:
    """Build a mock ``AsyncModelsClient`` exposing the typed surface the
    controllers/reconcilers consume via ``AsyncModelsClient.from_client``."""
    client = MagicMock()
    client.list_models = AsyncMock(return_value=_AsyncPage([]))
    client.create_model = AsyncMock(return_value=_ModelResponse())
    client.get_model = AsyncMock(return_value=_ModelResponse())
    client.update_model = AsyncMock(return_value=_ModelResponse())
    client.list_deployments = AsyncMock(return_value=_AsyncPage([]))
    client.get_deployment = AsyncMock(return_value=_ModelResponse())
    client.get_deployment_config_version = AsyncMock(return_value=_ModelResponse())
    client.update_deployment_status = AsyncMock(return_value=_ModelResponse())
    client.delete_deployment_version = AsyncMock(return_value=_ModelResponse())
    client.list_providers = AsyncMock(return_value=_AsyncPage([]))
    client.get_provider = AsyncMock(return_value=_ModelResponse())
    client.create_provider = AsyncMock(return_value=_ModelResponse())
    client.upsert_provider = AsyncMock(return_value=_ModelResponse())
    client.update_provider_status = AsyncMock(return_value=_ModelResponse())
    client.delete_provider = AsyncMock(return_value=_ModelResponse())
    client.get_provider_by_id = AsyncMock(return_value=_ModelResponse())
    client.delete_provider_by_id = AsyncMock(return_value=_ModelResponse())
    return client


@pytest.fixture
async def mock_models_client() -> MagicMock:
    """A mock ``AsyncModelsClient`` built by ``AsyncModelsClient.from_client`` in the
    controller/reconciler modules under test."""
    return make_async_models_client()


def make_mock_platform_client(models_client: MagicMock | None = None) -> MagicMock:
    """Build a mock ``AsyncNemoClient`` carrying one typed-client mock per service.

    Pair with :func:`patch_typed_clients` so ``X.from_client(client)`` resolves to
    the matching attribute. ``with_retry`` returns the same mock.
    """
    client = MagicMock(spec=AsyncNemoClient)
    client.models_client = models_client or make_async_models_client()
    client.virtual_models_client = MagicMock()
    client.virtual_models_client.list_virtual_models = AsyncMock(return_value=_AsyncPage([]))
    client.virtual_models_client.create_virtual_model = AsyncMock(return_value=_ModelResponse())
    client.virtual_models_client.delete_virtual_model = AsyncMock(return_value=_ModelResponse())
    client.gateway_provider_client = MagicMock()
    client.gateway_provider_client.get_provider_models = AsyncMock()
    client.with_retry = MagicMock(return_value=client)
    return client


@contextmanager
def patch_typed_clients() -> Iterator[None]:
    """Make ``AsyncModelsClient``/``AsyncVirtualModelsClient``/``AsyncInferenceGatewayProviderClient``
    ``.from_client(client)`` return the matching typed-client mock on *client*."""
    with (
        patch.object(AsyncModelsClient, "from_client", side_effect=lambda client: client.models_client),
        patch.object(AsyncVirtualModelsClient, "from_client", side_effect=lambda client: client.virtual_models_client),
        patch.object(
            AsyncInferenceGatewayProviderClient,
            "from_client",
            side_effect=lambda client: client.gateway_provider_client,
        ),
    ):
        yield


_ENTITY_FIELDS = ("model_providers", "fileset", "api_endpoint", "backend_format")


def make_entity(workspace: str, name: str, **attrs):
    """Model Entity stand-in addressable by ModelEntityCache.

    ``model_copy`` mirrors the real model in carrying every field across, which the
    cache relies on when overlaying staged changes onto a snapshot.
    """
    fields = {field: attrs.get(field) for field in _ENTITY_FIELDS}
    entity = MagicMock()
    entity.workspace = workspace
    entity.name = name
    for field, value in fields.items():
        setattr(entity, field, value)

    def _copy(update):
        return make_entity(workspace, name, **{**fields, **update})

    entity.model_copy = MagicMock(side_effect=_copy)
    return entity


async def seed_entity_cache(
    mock_client,
    entity_cache,
    entities=(),
    *,
    models_client: MagicMock | None = None,
):
    """Load the cache from the mock client so lookups resolve to ``entities``.

    ``models_client`` is the mock ``AsyncModelsClient`` returned by the patched
    ``from_client``; defaulting to ``mock_client.models_client``.
    """
    models_client = models_client or mock_client.models_client
    models_client.list_models.return_value = _AsyncPage(list(entities))
    await entity_cache.refresh()
