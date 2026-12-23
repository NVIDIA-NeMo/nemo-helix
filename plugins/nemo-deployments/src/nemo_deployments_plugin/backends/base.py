# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deployment backend ABC and status projection types."""

from __future__ import annotations

import abc
from abc import abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from nemo_deployments_plugin.types import DeploymentStatus, Endpoint, VolumeStatus
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.capabilities import CapabilityUnavailableError
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.openshell.types import GatewayProviderBinding, GatewayWorkload
from pydantic import BaseModel, Field


class MissingBackendDependencyError(CapabilityUnavailableError):
    """A backend cannot initialize because a required capability is unavailable.

    Raised when an optional packaging extra is missing (e.g. ``openshell``) or when
    a runtime substrate is unreachable (e.g. Docker daemon/socket). The executor
    registry catches this, skips that executor with a warning, and continues
    starting the deployments service. Subclasses
    :class:`~nemo_helix_plugin.capabilities.CapabilityUnavailableError` (and
    therefore ``RuntimeError``) so existing ``except RuntimeError`` paths keep
    working and jobs/deployments share one unavailable-capability type.
    """


class BackendStatusUpdate(BaseModel):
    """Status projection returned by backends — consumed by the reconciler (758)."""

    status: DeploymentStatus
    status_message: str = ""
    error_details: dict[str, Any] | None = None
    endpoints: list[Endpoint] = Field(default_factory=list)
    exit_code: int | None = None


class VolumeStatusUpdate(BaseModel):
    status: VolumeStatus
    status_message: str = ""
    error_details: dict[str, Any] | None = None


class ImageInUseError(RuntimeError):
    """The image store refused to remove an image a container still uses."""


@dataclass(frozen=True)
class ManagedImage:
    """A platform-labeled image in a backend's local image store."""

    id: str
    tags: list[str]
    labels: dict[str, str]
    created: datetime
    size_bytes: int = 0


@dataclass(frozen=True)
class LogResult:
    lines: list[str]
    truncated: bool = False


class DeploymentBackend(abc.ABC):
    """Abstract substrate backend for deployment and volume lifecycle."""

    supports_gateway_providers = False
    # Whether a PENDING volume that requests backend initialization (Docker initChmod) must be
    # BOUND before a deployment mounts it. False keeps PENDING mountable for k8s
    # WaitForFirstConsumer binding.
    requires_initialized_volumes = False

    def __init__(self, client: AsyncNemoClient, config: dict[str, Any]) -> None:
        self._nemo_client = client
        self._config = config
        self.init()

    def init(self) -> None:
        """Optional hook for backend-specific startup."""

    @abstractmethod
    def shutdown(self) -> None:
        """Release backend resources."""
        raise NotImplementedError

    @abstractmethod
    async def create_deployment(
        self,
        *,
        workspace: str,
        name: str,
        config_name: str,
        labels: dict[str, str],
        backend_config: dict[str, Any],
        auth_context: AuthContext | None = None,
    ) -> BackendStatusUpdate:
        raise NotImplementedError

    @abstractmethod
    async def read_status(self, *, workspace: str, name: str) -> BackendStatusUpdate:
        raise NotImplementedError

    async def renew_gateway_credentials(
        self,
        *,
        workload: GatewayWorkload,
        bindings: dict[str, GatewayProviderBinding],
        auth_context: AuthContext | None,
    ) -> None:
        """Renew active workload bindings when the executor uses controller renewal."""

    @abstractmethod
    async def delete_deployment(self, workspace: str, name: str) -> BackendStatusUpdate:
        raise NotImplementedError

    @abstractmethod
    async def list_managed_deployment_names(self) -> list[str]:
        raise NotImplementedError

    async def list_managed_images(self) -> list[ManagedImage]:
        """Images labeled as managed by this platform; empty on backends without a local image store."""
        return []

    async def delete_image(self, image: ManagedImage) -> None:
        """Untag each of *image*'s tags, or remove it by id when it has none, without forcing.

        The last tag removed deletes the image, so callers pass only the tags they own and a
        tag added elsewhere keeps the image on disk. A tag that now names a different image, or an
        untagged image that has since been tagged, is skipped. Raises :class:`ImageInUseError` when a
        container still uses it. A no-op on backends without a local image store.
        """
        return None

    @abstractmethod
    async def get_logs(
        self,
        *,
        workspace: str,
        name: str,
        tail: int = 100,
    ) -> LogResult:
        raise NotImplementedError

    @abstractmethod
    async def create_volume(
        self,
        *,
        workspace: str,
        name: str,
        size: str,
        access_modes: list[str],
        backend_config: dict[str, Any],
    ) -> VolumeStatusUpdate:
        raise NotImplementedError

    @abstractmethod
    async def read_volume_status(
        self,
        *,
        workspace: str,
        name: str,
        backend_config: dict[str, Any] | None = None,
    ) -> VolumeStatusUpdate:
        raise NotImplementedError

    @abstractmethod
    async def delete_volume(
        self,
        workspace: str,
        name: str,
        *,
        backend_config: dict[str, Any] | None = None,
    ) -> VolumeStatusUpdate:
        raise NotImplementedError
