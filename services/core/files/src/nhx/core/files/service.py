# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Files service implementation."""

import asyncio
import logging
from contextlib import suppress
from functools import partial
from typing import ClassVar, List

import sniffio
from fastapi import Request
from fastapi.exceptions import RequestValidationError
from nhx.common.service import RouterConfig, Service
from nhx.core.files.api.v2.filesets import endpoints as filesets
from nhx.core.files.api.v2.git_repositories import endpoints as git_repositories
from nhx.core.files.api.v2.hf import endpoints as hf
from nhx.core.files.api.v2.otlp import endpoints as otlp
from nhx.core.files.app.backends import storage_impl_factory
from nhx.core.files.app.http_session import close_http_session
from nhx.core.files.app.job_artifact_inventory import build_job_artifact_inventory
from nhx.core.files.app.retained_bytes import JobRetainedBytesReporter, RetainedBytesInventory
from nhx.core.files.config import FilesConfig
from opentelemetry import metrics
from starlette import status
from starlette.responses import JSONResponse

logger = logging.getLogger(__name__)


class FilesService(Service[FilesConfig]):
    """Files service for NeMo Helix."""

    dependencies: ClassVar[List[str]] = ["entities", "auth", "secrets"]

    def __init__(self):
        """Initialize the files service."""
        super().__init__(name="files", module_name="nhx.core.files")
        self._inventory_task: asyncio.Task[None] | None = None

    def get_routers(self) -> List[RouterConfig]:
        """Return routers for the files service."""
        return [
            RouterConfig(filesets.router, tag="Files", description="File management endpoints"),
            RouterConfig(git_repositories.router, tag="Files", description="File management endpoints"),
            RouterConfig(
                hf.router,
                tag="HuggingFace",
                description="HuggingFace Hub compatible endpoints for dataset/model access",
            ),
            RouterConfig(
                otlp.router,
                tag="OTLP",
                description="OTLP ingestion endpoints for filesets",
            ),
        ]

    async def on_startup(self) -> None:
        """Initialize storage backend on startup."""
        # Short-circuit sniffio's async library detection.
        # This eliminates getpid() syscalls on every anyio checkpoint by telling
        # sniffio we're using asyncio without it needing to detect it each time.
        sniffio.current_async_library_cvar.set("asyncio")

        if self._service_config is None:
            logger.warning("FilesService started without config - storage validation skipped")
            return

        # Initialize storage backend
        impl = storage_impl_factory(self._service_config.default_storage_config)
        await impl.validate_storage()

        if (interval := self._service_config.retained_bytes_refresh_seconds) is not None:
            default_storage = self._service_config.default_storage_config
            storage = storage_impl_factory(default_storage.copy_config("filesets"))
            job_reporter = None
            if (job_interval := self._service_config.job_retained_bytes_snapshot_seconds) is not None:
                entities = self.dependency_provider.get_service_entity_client(self.name)
                job_reporter = JobRetainedBytesReporter(
                    partial(build_job_artifact_inventory, entities, default_storage), job_interval
                )
            inventory = RetainedBytesInventory(storage, meter=metrics.get_meter(__name__), job_reporter=job_reporter)
            self._inventory_task = asyncio.create_task(inventory.run(interval))

    async def on_shutdown(self) -> None:
        """Clean up resources on shutdown."""
        if self._inventory_task is not None:
            self._inventory_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._inventory_task
            self._inventory_task = None
        await close_http_session()
        await super().on_shutdown()

    def configure_app(self) -> None:
        """Configure the FastAPI app with custom exception handlers."""
        super().configure_app()

        @self.app.exception_handler(RequestValidationError)
        async def validation_error_exception_handler(request: Request, ex: RequestValidationError):
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={"detail": str(ex)},
            )
