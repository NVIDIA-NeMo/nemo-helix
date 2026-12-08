# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Discovery lifecycle through the gateway, reconciler and real entity storage; no live upstreams."""

import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from multidict import CIMultiDict
from nemo_helix_plugin.inference_gateway.client import AsyncInferenceGatewayClient
from nemo_helix_plugin.inference_gateway.types import JsonBody
from nemo_helix_plugin.models.client import AsyncModelsClient
from nemo_helix_plugin.models.types import (
    CreateModelEntityRequest,
    CreateModelProviderRequest,
    ModelProviderStatus,
    ServedModelMapping,
    UpdateModelProviderStatusRequest,
    UpsertModelProviderRequest,
)
from nemo_helix_plugin.virtual_models.client import AsyncVirtualModelsClient
from nemo_helix_plugin.virtual_models.types import CreateVirtualModelRequest
from nhx.core.inference_gateway.api.dependencies import global_model_cache
from nhx.core.inference_gateway.api.model_cache import ModelProviderInfo
from nhx.core.models.config import ControllerConfig
from nhx.core.models.controllers.context import ModelContext
from nhx.core.models.controllers.entity_cache import ModelEntityCache
from nhx.core.models.controllers.provider_reconciler import ModelProviderReconciler

pytestmark = pytest.mark.time_machine("2026-01-01T00:00:00Z", tick=False)


def _upstream_response(status: int, body: bytes) -> Mock:
    response = Mock(status=status, headers=CIMultiDict({"content-type": "application/json"}), closed=False)
    response.read = AsyncMock(return_value=body)

    async def chunks(_size):
        yield body

    response.content.iter_chunked = chunks
    return response


@pytest.mark.asyncio
async def test_discovery_failure_demotion_persists_and_recovers_after_restart(test_clients, monkeypatch, time_machine):
    time_machine.move_to("2026-01-01T00:00:00+00:00", tick=False)
    models_client = AsyncModelsClient.from_client(test_clients.async_client)
    await models_client.create_provider(
        workspace="default",
        body=CreateModelProviderRequest(name="provider", host_url="https://upstream.example/v1"),
    )
    previous = [ServedModelMapping(model_entity_id="default/old-model", served_model_name="vendor.old")]
    await models_client.create_model(
        workspace="default", body=CreateModelEntityRequest(name="old-model", model_providers=["default/provider"])
    )
    virtual_models_client = AsyncVirtualModelsClient.from_client(test_clients.async_client)
    await virtual_models_client.create_virtual_model(
        workspace="default",
        body=CreateVirtualModelRequest(
            name="old-model", default_model_entity="default/old-model", autoprovisioned=True
        ),
    )
    provider = (
        await models_client.update_provider_status(
            name="provider",
            workspace="default",
            body=UpdateModelProviderStatusRequest(status=ModelProviderStatus.READY, served_models=previous),
        )
    ).data()
    global_model_cache().update_model_info(ModelProviderInfo(model_provider=provider))
    entity_cache = ModelEntityCache(test_clients.async_client, emit_heartbeat=lambda: None)
    await entity_cache.refresh()
    reconciler = ModelProviderReconciler(
        test_clients.async_client, ControllerConfig(provider_discovery_max_retries=0), entity_cache, lambda: None
    )
    transport = Mock(request=AsyncMock(side_effect=lambda *a, **kw: _upstream_response(503, b"catalog unavailable")))
    monkeypatch.setattr("nhx.core.inference_gateway.api.dependencies._HTTP_CLIENT", transport)
    # An old creation date cannot turn this new demotion into permanent LOST.
    time_machine.shift(3600)
    ctx = ModelContext(model_provider=provider)
    for attempt in range(1, 11):
        await reconciler.reconcile_model_providers([ctx])
        await entity_cache.flush()
        stored = (await models_client.get_provider(workspace="default", name="provider")).data()
        assert stored.served_models == previous
        assert stored.status == (ModelProviderStatus.READY if attempt < 10 else ModelProviderStatus.ERROR)
        ctx.model_provider = stored
    assert transport.request.await_count == 10
    assert "10 consecutive attempts failed" in stored.status_message
    assert "Gateway error (HTTP 503)" in stored.status_message
    assert (await models_client.get_model(workspace="default", name="old-model")).data().model_providers == [
        "default/provider"
    ]
    assert (await virtual_models_client.get_virtual_model(workspace="default", name="old-model")).data().autoprovisioned

    # Reconstruct from persisted state with no in-memory failure history.
    restarted = ModelProviderReconciler(
        test_clients.async_client, ControllerConfig(provider_discovery_max_retries=0), entity_cache, lambda: None
    )
    time_machine.shift(59)
    await restarted.reconcile_model_providers([ctx])
    assert transport.request.await_count == 10
    first_failure_at = stored.updated_at
    time_machine.shift(2)
    await restarted.reconcile_model_providers([ctx])
    assert transport.request.await_count == 11
    stored = (await models_client.get_provider(workspace="default", name="provider")).data()
    assert stored.status == ModelProviderStatus.ERROR and stored.served_models == previous
    assert stored.status_message.startswith("Provider discovery failed (repeated): ")
    assert first_failure_at is not None
    assert stored.updated_at == first_failure_at + timedelta(seconds=61)

    # The failed retry starts a fresh cooldown, not just the initial demotion.
    ctx.model_provider = stored
    time_machine.shift(59)
    await restarted.reconcile_model_providers([ctx])
    assert transport.request.await_count == 11
    assert (
        await models_client.get_provider(workspace="default", name="provider")
    ).data().updated_at == stored.updated_at

    time_machine.shift(2)
    transport.request.side_effect = lambda *a, **kw: _upstream_response(200, b'{"data":[{"id":"vendor.new"}]}')
    ctx.model_provider = stored
    await restarted.reconcile_model_providers([ctx])
    await entity_cache.flush()
    stored = (await models_client.get_provider(workspace="default", name="provider")).data()
    assert stored.status == ModelProviderStatus.READY and stored.status_message == ""
    assert stored.served_models == [
        ServedModelMapping(model_entity_id="default/vendor-new", served_model_name="vendor.new")
    ]
    assert not (await models_client.get_model(workspace="default", name="old-model")).data().model_providers


@pytest.mark.asyncio
async def test_inflight_discovery_failure_cannot_demote_changed_endpoint(test_clients, monkeypatch):
    models_client = AsyncModelsClient.from_client(test_clients.async_client)
    await models_client.create_provider(
        workspace="default",
        body=CreateModelProviderRequest(name="provider", host_url="https://old.example/v1"),
    )
    previous = [ServedModelMapping(model_entity_id="default/old", served_model_name="old")]
    provider = (
        await models_client.update_provider_status(
            name="provider",
            workspace="default",
            body=UpdateModelProviderStatusRequest(status=ModelProviderStatus.READY, served_models=previous),
        )
    ).data()
    assert provider.db_version is not None
    global_model_cache().update_model_info(ModelProviderInfo(model_provider=provider))
    entity_cache = ModelEntityCache(test_clients.async_client, emit_heartbeat=lambda: None)
    reconciler = ModelProviderReconciler(
        test_clients.async_client, ControllerConfig(provider_discovery_max_retries=0), entity_cache, lambda: None
    )
    ctx = ModelContext(model_provider=provider)
    transport = Mock(request=AsyncMock(return_value=_upstream_response(503, b"unavailable")))
    monkeypatch.setattr("nhx.core.inference_gateway.api.dependencies._HTTP_CLIENT", transport)
    for _ in range(9):
        await reconciler.reconcile_model_providers([ctx])
    assert reconciler._consecutive_discovery_failures == {"default/provider": 9}

    started, release = asyncio.Event(), asyncio.Event()

    async def blocked_discovery(method, **kwargs):
        assert str(kwargs["url"]) == "https://old.example/v1/models"
        started.set()
        await release.wait()
        return _upstream_response(503, b"old endpoint failed")

    transport.request.side_effect = blocked_discovery
    pending = asyncio.create_task(reconciler.reconcile_model_providers([ctx]))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)  # deadlock guard, not simulated elapsed time
        changed = (
            await models_client.upsert_provider(
                name="provider",
                workspace="default",
                body=UpsertModelProviderRequest(host_url="https://fixed.example/v1"),
            )
        ).data()
        # Time stays frozen: database revision, not timestamp precision, detects the edit.
        assert changed.updated_at == provider.updated_at
        assert changed.db_version is not None and changed.db_version > provider.db_version
        assert changed.status == ModelProviderStatus.CREATED
    finally:
        release.set()
        await asyncio.wait_for(pending, timeout=5)

    stored = (await models_client.get_provider(workspace="default", name="provider")).data()
    assert stored == changed
    assert stored.served_models == previous
    assert reconciler._consecutive_discovery_failures == {}
    assert ctx.served_models is None

    # The next fresh snapshot gets normal discovery, not the ERROR retry cooldown.
    global_model_cache().update_model_info(ModelProviderInfo(model_provider=stored))
    ctx.model_provider = stored
    transport.request.side_effect = None
    transport.request.return_value = _upstream_response(200, b'{"data":[]}')
    await reconciler.reconcile_model_providers([ctx])
    assert transport.request.await_count == 11
    assert (
        await models_client.get_provider(workspace="default", name="provider")
    ).data().status == ModelProviderStatus.READY


@pytest.mark.asyncio
@pytest.mark.parametrize("discovery_status", [404, 200], ids=["missing-route", "noncompliant-body"])
async def test_discoveryless_provider_stays_ready_and_direct_proxy_passes_through(
    test_clients, monkeypatch, discovery_status
):
    models_client = AsyncModelsClient.from_client(test_clients.async_client)
    provider = (
        await models_client.create_provider(
            workspace="default",
            body=CreateModelProviderRequest(name="discoveryless", host_url="https://upstream.example/v1"),
        )
    ).data()
    cache = global_model_cache()
    cache.update_model_info(ModelProviderInfo(model_provider=provider))
    payload = {"model": "vendor/not-registered:latest", "messages": [{"role": "user", "content": "hello"}]}

    async def upstream(method, **kwargs):
        if method == "GET":
            assert str(kwargs["url"]) == "https://upstream.example/v1/models"
            return _upstream_response(discovery_status, b'{"message":"No model catalog"}')
        assert method == "POST"
        assert str(kwargs["url"]) == "https://upstream.example/v1/chat/completions"
        assert json.loads(kwargs["data"]) == payload
        return _upstream_response(200, b'{"id":"passthrough-success"}')

    transport = Mock(request=AsyncMock(side_effect=upstream))
    monkeypatch.setattr("nhx.core.inference_gateway.api.dependencies._HTTP_CLIENT", transport)
    entity_cache = ModelEntityCache(test_clients.async_client, emit_heartbeat=lambda: None)
    await entity_cache.refresh()
    reconciler = ModelProviderReconciler(
        test_clients.async_client, ControllerConfig(provider_discovery_max_retries=0), entity_cache, lambda: None
    )
    ctx = ModelContext(model_provider=provider)
    for _ in range(12):
        await reconciler.reconcile_model_providers([ctx])
    await entity_cache.flush()
    stored = (await models_client.get_provider(workspace="default", name="discoveryless")).data()
    assert stored.status == ModelProviderStatus.READY and stored.served_models == []
    assert "model entity routing disabled" in stored.status_message
    assert reconciler._consecutive_discovery_failures == {}
    assert [m async for m in (await models_client.list_models(workspace="default")).items()] == []
    cache.update_model_info(ModelProviderInfo(model_provider=stored))
    cache.rebuild_model_entity_map()
    assert cache.model_entity_info_map == {}

    gateway_client = AsyncInferenceGatewayClient.from_client(test_clients.async_client)
    response = await gateway_client.provider_post(
        name="discoveryless", workspace="default", trailing_uri="v1/chat/completions", body=JsonBody(payload)
    )
    assert response.data() == {"id": "passthrough-success"}
    assert transport.request.await_count == 13
