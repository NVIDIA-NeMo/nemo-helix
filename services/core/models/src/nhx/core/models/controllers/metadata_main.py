# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
import threading
from datetime import datetime

import httpx
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.types import PreparedRequest
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.config import get_platform_config
from nhx.common.controller import (
    Controller,
    ControllerManager,
    HeartbeatMixin,
    Loop,
    TimedLoopWaiter,
    TrackLastExecutionTime,
)
from nhx.common.controller.registry import MODEL_METADATA_CONTROLLER_NAME
from nhx.common.service.api.health import wait_for_service_ready
from nhx.core.models.config import MetadataControllerConfig
from nhx.core.models.config import config as models_config
from nhx.core.models.metadata.controller import (
    LookupResult,
    MetadataLookupModel,
    MetadataLookupResponse,
    ModelMetadataController,
    build_http_client,
)

logger = logging.getLogger(__name__)

_REQUIRED_SERVICES = ("models", "inference-gateway")


class _RemoteMetadataController(ModelMetadataController):
    def __init__(self, config: MetadataControllerConfig, client: AsyncNemoClient, http: httpx.AsyncClient) -> None:
        super().__init__(config, client, http, plugin_sources=[])
        self._client = client

    async def look_up(self, model: MetadataLookupModel, refreshed_at: datetime) -> LookupResult:
        response = await self._client.send(
            PreparedRequest(
                path_template="/apis/models/v2/workspaces/{workspace}/models/{model_id}/metadata/lookup",
                path_params={"workspace": model.workspace, "model_id": model.id},
                method="POST",
                content=None,
                content_type=None,
                response_type=MetadataLookupResponse,
            )
        )
        result = response.data()
        return LookupResult(result.metadata, "Provider metadata lookup failed" if result.provider_failed else None)


class _MetadataLoopStep(HeartbeatMixin, Controller):
    """Runs one async reconcile pass per loop step on a private event loop."""

    def __init__(self, controller: ModelMetadataController, http: httpx.AsyncClient) -> None:
        self._controller = controller
        self._http = http
        self._event_loop = asyncio.new_event_loop()

    def step(self) -> None:
        self._event_loop.run_until_complete(self._controller.reconcile(on_progress=self.emit_heartbeat))

    def shutdown(self) -> None:
        if self._event_loop.is_closed():
            return
        self._event_loop.run_until_complete(self._http.aclose())
        self._event_loop.close()


def run(parent_stop_signal: threading.Event | None = None) -> None:
    stop_signal = parent_stop_signal or threading.Event()
    config = models_config.metadata
    platform_config = get_platform_config()
    for service in _REQUIRED_SERVICES:
        if not wait_for_service_ready(platform_config, service, stop_signal) and stop_signal.is_set():
            return

    http = build_http_client(config)
    controller = _RemoteMetadataController(
        config=config,
        client=get_async_nemo_client(as_service=MODEL_METADATA_CONTROLLER_NAME, internal=True),
        http=http,
    )
    logger.info("Model metadata controller started")
    step = _MetadataLoopStep(controller, http)
    loop = Loop(
        TimedLoopWaiter(config.interval_seconds, stop_signal=stop_signal),
        TrackLastExecutionTime(step),
        shutdown_func=step.shutdown,
        stop_signal=stop_signal,
    )
    ControllerManager.get_instance().register(MODEL_METADATA_CONTROLLER_NAME, loop)
    loop.start()
    try:
        while not stop_signal.is_set():
            stop_signal.wait(timeout=1)
    finally:
        loop.stop()
        loop.join(timeout=10)
