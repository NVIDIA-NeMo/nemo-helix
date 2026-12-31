# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Models service implementation."""

import logging
from contextlib import AsyncExitStack
from typing import ClassVar, List

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.entities.client import EntityClient
from nhx.common.service import RouterConfig, Service
from nhx.core.models.api.dependencies import get_metadata_resolver, get_provider_auth_context_client
from nhx.core.models.config import ModelsConfig, config
from nhx.core.models.metadata.controller import ModelMetadataController, build_http_client, load_plugin_sources
from starlette import status
from starlette.responses import JSONResponse

logger = logging.getLogger(__name__)


class ModelsService(Service[ModelsConfig]):
    """Models service for NeMo Helix."""

    dependencies: ClassVar[List[str]] = ["entities", "auth", "secrets", "files"]

    def __init__(self):
        """Initialize the models service."""
        super().__init__(name="models", module_name="nhx.core.models")
        self._metadata_resources = AsyncExitStack()
        self._metadata_resolver: ModelMetadataController | None = None

    async def on_startup(self) -> None:
        async with AsyncExitStack() as resources:
            client = await resources.enter_async_context(get_async_nemo_client(as_service=self.name, internal=True))
            http = await resources.enter_async_context(build_http_client(config.metadata))
            self._metadata_resolver = ModelMetadataController(config.metadata, client, http, load_plugin_sources())
            self._metadata_resources = resources.pop_all()

    async def on_shutdown(self) -> None:
        self._metadata_resolver = None
        try:
            await self._metadata_resources.aclose()
        finally:
            await super().on_shutdown()

    async def _get_metadata_resolver(self) -> ModelMetadataController:
        if self._metadata_resolver is None:
            raise HTTPException(status_code=503, detail="Model metadata resolver is unavailable")
        return self._metadata_resolver

    @property
    def title(self) -> str:
        return "NeMo Helix Models Microservice"

    @property
    def description(self) -> str:
        return "Service for model configuration, scaling, and deployment."

    def get_routers(self) -> List[RouterConfig]:
        """Return routers for the models service."""
        from nhx.core.models.api.v2 import adapters, deployment_configs, deployments, models, prompts, providers

        return [
            RouterConfig(
                models.router,
                tag="Models",
                description="Operations related to model entities.",
            ),
            RouterConfig(
                adapters.router,
                tag="Adapters",
                description="CRUD for adapter (LoRA, etc.) entities.",
            ),
            RouterConfig(
                deployment_configs.router,
                tag="ModelDeploymentConfigs",
                description="Operations related to model deployment configurations.",
            ),
            RouterConfig(
                deployments.router,
                tag="ModelDeployments",
                description="Operations related to model deployments.",
            ),
            RouterConfig(
                providers.router,
                tag="ModelProviders",
                description="Operations related to model providers.",
            ),
            RouterConfig(
                prompts.router,
                tag="Prompts",
                description="CRUD operations for reusable chat prompt entities.",
            ),
        ]

    def _get_provider_auth_context_client(self) -> EntityClient:
        return self.dependency_provider.get_service_entity_client(self.name)

    def _setup_dependencies(self, app: FastAPI) -> None:
        super()._setup_dependencies(app)
        app.dependency_overrides[get_metadata_resolver] = self._get_metadata_resolver
        app.dependency_overrides[get_provider_auth_context_client] = self._get_provider_auth_context_client

    def configure_app(self) -> None:
        """Configure exception handlers for the app."""

        @self.app.exception_handler(RequestValidationError)
        async def validation_error_exception_handler(request: Request, ex: RequestValidationError):
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={"detail": str(ex)},
            )
