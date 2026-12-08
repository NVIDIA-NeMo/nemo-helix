# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import threading
from unittest.mock import AsyncMock, Mock

import pytest
from nhx.core.inference_gateway.api.adapter_warmup import wait_for_adapter_warmup
from nhx.core.inference_gateway.api.middleware_registry import MiddlewareRegistry
from nhx.core.inference_gateway.config import DebugModelProvider, config
from nhx.core.inference_gateway.service import InferenceGatewayService


@pytest.fixture
def refresh_model_cache(mocker) -> AsyncMock:
    return mocker.patch("nhx.core.inference_gateway.api.model_cache.refresh_model_cache", AsyncMock())


@pytest.fixture
def model_entity_getter(mocker) -> Mock:
    getter = Mock()
    mocker.patch("nhx.core.inference_gateway.api.model_cache.model_entity_getter_from_client", return_value=getter)
    return getter


@pytest.fixture
def service(mocker, refresh_model_cache: AsyncMock, model_entity_getter: Mock) -> InferenceGatewayService:
    http_client = Mock()
    http_client.close = AsyncMock()

    mocker.patch(
        "nhx.core.inference_gateway.api.middleware_registry.load_middleware_plugins",
        AsyncMock(return_value=MiddlewareRegistry()),
    )
    mocker.patch("nhx.core.inference_gateway.service.ClientSession", return_value=http_client)
    mocker.patch.object(
        config,
        "debug_model_providers",
        [DebugModelProvider(workspace="default", name="debug", host_url="http://debug.local")],
    )

    service = InferenceGatewayService()
    mocker.patch.object(service.dependency_provider, "get_service_nemo_client", return_value=Mock())
    return service


@pytest.mark.asyncio
async def test_debug_startup_hydrates_model_entity_metadata(
    service: InferenceGatewayService, refresh_model_cache: AsyncMock, model_entity_getter: Mock
):
    await service.on_startup()
    await service.on_shutdown()

    refresh_model_cache.assert_awaited_once()
    await_args = refresh_model_cache.await_args
    assert await_args is not None
    assert await_args.kwargs["model_entity_getter"] is model_entity_getter


@pytest.mark.asyncio
async def test_startup_builds_typed_adapters_without_middleware_plugins(mocker, service: InferenceGatewayService):
    warm_typed_adapters = mocker.patch("nhx.core.inference_gateway.service.warm_typed_adapters")

    await service.on_startup()
    await asyncio.gather(*service._background_tasks)
    await service.on_shutdown()

    warm_typed_adapters.assert_called_once_with()


@pytest.mark.asyncio
async def test_requests_wait_for_the_startup_adapter_build(mocker, service: InferenceGatewayService):
    build_started = threading.Event()
    release_build = threading.Event()

    def slow_build() -> None:
        build_started.set()
        release_build.wait(timeout=5)

    mocker.patch("nhx.core.inference_gateway.service.warm_typed_adapters", side_effect=slow_build)

    await service.on_startup()
    await asyncio.to_thread(build_started.wait, 5)
    waiter = asyncio.create_task(wait_for_adapter_warmup())
    await asyncio.sleep(0.05)
    assert not waiter.done()

    release_build.set()
    await asyncio.wait_for(waiter, timeout=5)
    await service.on_shutdown()


@pytest.mark.asyncio
async def test_shutdown_stops_requests_waiting_on_the_adapter_build(mocker, service: InferenceGatewayService):
    release_build = threading.Event()
    mocker.patch(
        "nhx.core.inference_gateway.service.warm_typed_adapters",
        side_effect=lambda: release_build.wait(timeout=5),
    )

    await service.on_startup()
    waiter = asyncio.create_task(wait_for_adapter_warmup())
    await asyncio.sleep(0.05)
    assert not waiter.done()

    await service.on_shutdown()
    await asyncio.wait_for(waiter, timeout=1)
    release_build.set()


@pytest.mark.asyncio
async def test_startup_logs_a_failed_typed_adapter_build(
    mocker, service: InferenceGatewayService, caplog: pytest.LogCaptureFixture
):
    mocker.patch(
        "nhx.core.inference_gateway.service.warm_typed_adapters",
        side_effect=ImportError("No module named 'openai'"),
    )

    await service.on_startup()
    await asyncio.gather(*service._background_tasks, return_exceptions=True)
    await service.on_shutdown()

    assert "Failed to build typed inference adapters at startup" in caplog.text
    assert not service._background_tasks
