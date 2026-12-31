# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Inference Gateway service implementation."""

import asyncio
import logging
from typing import ClassVar, List, Optional, Set

import aiohttp
from aiohttp import ClientSession
from fastapi import FastAPI
from nemo_helix_plugin.client.client import AsyncNemoClient
from nhx.common.service import RouterConfig, Service
from nhx.core.inference_gateway.api.adapter_warmup import clear_adapter_warmup, set_adapter_warmup

logger = logging.getLogger(__name__)


def warm_typed_adapters() -> None:
    from nhx.core.inference_gateway.api.typed_request import warm_request_adapters
    from nhx.core.inference_gateway.api.typed_response import warm_response_adapters

    warm_request_adapters()
    warm_response_adapters()


def _log_warm_failure(task: asyncio.Task[None]) -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error("Failed to build typed inference adapters at startup", exc_info=error)


class InferenceGatewayService(Service):
    """Inference Gateway service for NeMo Helix."""

    dependencies: ClassVar[List[str]] = ["entities", "auth", "secrets", "models"]

    def __init__(self):
        """Initialize the inference gateway service."""
        super().__init__(name="inference-gateway", module_name="nhx.core.inference_gateway")
        self._http_client: Optional[aiohttp.ClientSession] = None
        self._background_tasks: Set[asyncio.Task] = set()
        self._middleware_registry = None
        self._adapter_warmup: Optional[asyncio.Task[None]] = None

    @property
    def title(self) -> str:
        return "NeMo Helix Inference Gateway Microservice"

    @property
    def description(self) -> str:
        return "Service for proxying inference requests to various providers and gateways."

    def get_routers(self) -> List[RouterConfig]:
        """Return routers for the inference gateway service."""
        from nhx.core.inference_gateway.api.v2 import models, openai, providers, virtual_models

        return [
            RouterConfig(
                providers.router,
                tag="Inference Gateway",
                description="Operations related to inference request proxying.",
            ),
            RouterConfig(
                models.router,
                tag="Inference Gateway",
                description="Operations related to inference request proxying.",
            ),
            RouterConfig(
                openai.router,
                tag="Inference Gateway",
                description="Operations related to inference request proxying.",
            ),
            RouterConfig(
                virtual_models.router,
                tag="Virtual Models",
                description="CRUD operations for VirtualModel inference routing entities.",
            ),
        ]

    def configure_app(self, app: FastAPI) -> None:
        """Install gateway middleware outside the platform's authorization middleware."""
        from nhx.core.inference_gateway.api.caller_context_middleware import CallerContextMiddleware
        from nhx.core.inference_gateway.api.request_metrics_middleware import InferenceRequestMetricsMiddleware

        app.add_middleware(CallerContextMiddleware)
        app.add_middleware(InferenceRequestMetricsMiddleware, prefix=f"/apis/{self.name}")

    def _setup_dependencies(self, app: FastAPI) -> None:
        from nhx.core.inference_gateway.api.request_metrics_middleware import InferenceRequestMetricsMiddleware

        super()._setup_dependencies(app)
        app.add_middleware(InferenceRequestMetricsMiddleware)

    async def on_startup(self) -> None:
        """Initialize resources on startup."""
        from nhx.core.inference_gateway.api.dependencies import (
            set_global_http_client,
            set_global_middleware_registry,
            set_global_model_cache,
            set_global_virtual_model_cache,
        )
        from nhx.core.inference_gateway.api.middleware_registry import load_middleware_plugins
        from nhx.core.inference_gateway.api.model_cache import (
            ModelCache,
            debug_model_provider_getter,
            model_entity_getter_from_client,
            model_provider_getter_from_client,
            refresh_model_cache,
            refresh_model_cache_task,
        )
        from nhx.core.inference_gateway.api.virtual_model_cache import VirtualModelCache
        from nhx.core.inference_gateway.config import config as inference_gateway_config

        client = self.dependency_provider.get_service_nemo_client("inference-gateway")

        def plugin_client_factory(plugin_name: str) -> AsyncNemoClient:
            return self.dependency_provider.get_service_nemo_client(plugin_name)

        # Initialize caches
        model_cache = set_global_model_cache(
            ModelCache(
                secret_value_ttl=inference_gateway_config.secrets_ttl_sec,
                refresh_interval=inference_gateway_config.refresh_model_cache_interval_sec,
            )
        )
        virtual_model_cache = set_global_virtual_model_cache(VirtualModelCache())

        # Discover and load inference middleware plugins
        middleware_registry = set_global_middleware_registry(
            await load_middleware_plugins(model_cache, virtual_model_cache, plugin_client_factory=plugin_client_factory)
        )
        self._middleware_registry = middleware_registry
        warm_task = asyncio.create_task(asyncio.to_thread(warm_typed_adapters))
        self._adapter_warmup = warm_task
        set_adapter_warmup(warm_task)
        self._background_tasks.add(warm_task)
        warm_task.add_done_callback(self._background_tasks.discard)
        warm_task.add_done_callback(_log_warm_failure)

        if debug_model_providers := inference_gateway_config.debug_model_providers:
            await refresh_model_cache(
                model_cache=model_cache,
                model_provider_getter=debug_model_provider_getter(debug_model_providers),
                model_entity_getter=model_entity_getter_from_client(client),
                client=client,
                virtual_model_cache=virtual_model_cache,
                middleware_registry=middleware_registry,
            )
            logger.debug("Initialized model provider cache with debug providers")
        else:
            # Use the platform client to refresh the model_providers
            model_provider_getter = model_provider_getter_from_client(client)
            model_entity_getter = model_entity_getter_from_client(client)

            # Start background refresh task if configured — refreshes both caches each cycle
            if sleep_duration_s := inference_gateway_config.refresh_model_cache_interval_sec:
                self._background_tasks.add(
                    asyncio.create_task(
                        refresh_model_cache_task(
                            model_cache=model_cache,
                            model_provider_getter=model_provider_getter,
                            client=client,
                            model_entity_getter=model_entity_getter,
                            sleep_duration_s=sleep_duration_s,
                            virtual_model_cache=virtual_model_cache,
                            middleware_registry=middleware_registry,
                        )
                    )
                )
                logger.debug(f"Started background model cache refresh task (interval: {sleep_duration_s}s)")

        # Initialize HTTP client.
        #
        # - DummyCookieJar: this client session will be used across different
        #   domains, so we don't want to mix cookies between providers.
        # - auto_decompress=False: direct proxy responses pass through
        #   transparently. The inference-middleware request overrides this
        #   setting so aiohttp decodes before JSON or SSE parsing.
        # - skip_auto_headers=["Accept-Encoding"]: pass through the client's
        #   encoding preferences instead of advertising our own.
        # - Explicit TCPConnector: aiohttp's default ClientSession connector
        #   caps at limit=100 total outbound connections, which silently
        #   bottlenecks IGW under concurrent streaming load (every request
        #   above 100 in-flight queues for a slot). The values below mirror
        #   the pattern used by `services/core/files/.../http_session.py`.
        #   Per-host limit prevents one slow provider from starving the rest.
        self._http_client = set_global_http_client(
            ClientSession(
                cookie_jar=aiohttp.DummyCookieJar(),
                auto_decompress=False,
                skip_auto_headers=["Accept-Encoding"],
                connector=aiohttp.TCPConnector(
                    limit=500,
                    limit_per_host=100,
                    ttl_dns_cache=300,
                ),
            )
        )
        logger.debug("Initialized HTTP client for inference-gateway service")

    async def on_shutdown(self) -> None:
        """Cleanup resources on shutdown."""

        if self._adapter_warmup is not None:
            clear_adapter_warmup(self._adapter_warmup)
        for task in self._background_tasks:
            task.cancel()
        logger.debug("Cancelled background tasks for inference-gateway service")

        if self._middleware_registry is not None:
            await self._middleware_registry.shutdown()
            logger.debug("Shut down inference middleware plugins")

        from nhx.core.inference_gateway.backends.provider import aws_session

        await aws_session.close()
        if self._http_client is not None:
            await self._http_client.close()
            logger.debug("Closed HTTP client for inference-gateway service")
        await super().on_shutdown()
