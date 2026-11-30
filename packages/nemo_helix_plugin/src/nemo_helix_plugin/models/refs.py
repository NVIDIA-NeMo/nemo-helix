# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pure Models route-reference helpers.

They live in the plugin client package so typed clients can build route
references without importing server modules.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

_logger = logging.getLogger(__name__)


class ServedModelMappingLike(Protocol):
    """A provider mapping from a Model Entity id to the upstream served name."""

    @property
    def model_entity_id(self) -> str: ...
    @property
    def served_model_name(self) -> str: ...


class ProviderServedModelsLike(Protocol):
    """An object that may list which Model Entities it serves."""

    @property
    def served_models(self) -> Sequence[ServedModelMappingLike] | None: ...


class ModelEntityRefLike(Protocol):
    """An object identifying a Model Entity by workspace-qualified name."""

    @property
    def workspace(self) -> str: ...
    @property
    def name(self) -> str: ...


class VirtualModelLike(Protocol):
    """A VirtualModel's routing identity."""

    @property
    def autoprovisioned(self) -> bool | None: ...
    @property
    def default_model_entity(self) -> str | None: ...


@dataclass(frozen=True, slots=True)
class ResolvedModelReference:
    """Inference route details for a workspace-qualified model reference."""

    url: str
    name: str
    host_url: str | None
    served_model_name: str | None = None
    virtual_model: bool = False
    """The name is held by a user-managed VirtualModel, so calls may go to any model it routes to."""


def parse_workspace_name_ref(ref: str, *, label: str, expected_format: str = "workspace/name") -> tuple[str, str]:
    """Parse a strict workspace-qualified reference."""
    workspace, separator, name = ref.partition("/")
    if separator != "/" or not workspace or not name or "/" in name:
        raise ValueError(f"{label} must be in format '{expected_format}'")
    return workspace, name


_ADAPTERS_INFIX = "&adapters/"


def split_adapter_ref(ref: str) -> tuple[str, tuple[str, str] | None]:
    """Split ``base_workspace/base&adapters/adapter_workspace/adapter`` into its base ref and adapter parts.

    A plain ``workspace/name`` returns ``(ref, None)``. A composite whose adapter tail is not exactly
    ``workspace/name`` is left whole, so the strict parser downstream rejects it with its usual message.

    This mirrors ``nhx.common.entities.utils.parse_adapters_suffix``; this package does not depend on
    ``nhx_common``, so the small grammar is repeated here.
    """
    base, infix, adapter_tail = ref.partition(_ADAPTERS_INFIX)
    adapter_workspace, separator, adapter_name = adapter_tail.partition("/")
    if not infix or not base or not separator or not adapter_workspace or not adapter_name or "/" in adapter_name:
        return ref, None
    return base, (adapter_workspace, adapter_name)


def adapter_model_reference(
    base: ResolvedModelReference, *, ref: str, openai_route_base_url: str
) -> ResolvedModelReference:
    """Route details for a LoRA adapter: the gateway's OpenAI route, naming the composite model id.

    The gateway sends a composite id through its base model's deployment, so the base's entity route and
    provider details do not apply; only whether a user-managed VirtualModel fronts the base carries over.
    """
    return ResolvedModelReference(
        url=openai_route_base_url, name=ref, host_url=None, served_model_name=None, virtual_model=base.virtual_model
    )


def first_provider_ref(model_providers: list[str] | None) -> tuple[str, str, str] | None:
    """Return the first valid ``(ref, workspace, name)`` provider reference, if present."""
    if not model_providers:
        return None

    provider_ref = model_providers[0]
    try:
        provider_workspace, provider_name = parse_workspace_name_ref(provider_ref, label="Provider reference")
    except ValueError:
        _logger.warning("Invalid provider reference format", extra={"provider_ref": provider_ref})
        return None
    return provider_ref, provider_workspace, provider_name


def model_entity_route_openai_url(*, base_url: str, workspace: str, name: str) -> str:
    """OpenAI SDK-compatible URL for a model-entity proxy route."""
    return f"{base_url.rstrip('/')}/apis/inference-gateway/v2/workspaces/{workspace}/model/{name}/-/v1"


def workspace_openai_route_url(*, base_url: str, workspace: str) -> str:
    """OpenAI SDK-compatible URL for the workspace route that picks the model from the request body."""
    return f"{base_url.rstrip('/')}/apis/inference-gateway/v2/workspaces/{workspace}/openai/-/v1"


def resolved_model_reference(
    *,
    base_url: str,
    name: str,
    route_workspace: str,
    route_model_name: str,
    host_url: str | None,
    served_model_name: str | None = None,
) -> ResolvedModelReference:
    """Build route details for a resolved model entity."""
    return ResolvedModelReference(
        url=model_entity_route_openai_url(base_url=base_url, workspace=route_workspace, name=route_model_name),
        name=name,
        host_url=host_url,
        served_model_name=served_model_name,
    )


def is_passthrough_virtual_model(virtual_model: VirtualModelLike, workspace: str, name: str) -> bool:
    """Whether ``virtual_model`` is the passthrough the platform created for model entity ``workspace/name``."""
    return bool(virtual_model.autoprovisioned) and virtual_model.default_model_entity == f"{workspace}/{name}"


def resolved_virtual_model_reference(*, base_url: str, workspace: str, name: str) -> ResolvedModelReference:
    """Build route details for a VirtualModel; the gateway serves it on the same per-model route as an entity."""
    return ResolvedModelReference(
        url=model_entity_route_openai_url(base_url=base_url, workspace=workspace, name=name),
        name=name,
        host_url=None,
        virtual_model=True,
    )


def served_model_name_for_entity(provider: ProviderServedModelsLike, model_entity: ModelEntityRefLike) -> str | None:
    """Return the provider model id mapped to this Model Entity."""
    entity_ref = f"{model_entity.workspace}/{model_entity.name}"
    for mapping in getattr(provider, "served_models", None) or ():
        if mapping.model_entity_id == entity_ref:
            return mapping.served_model_name
    return None


def warn_provider_host_url_resolution_failure(
    provider_ref: str,
    exc: Exception,
    *,
    not_found_error_type: type[Exception],
) -> None:
    """Log a provider host-url lookup failure with the expected severity."""
    if isinstance(exc, not_found_error_type):
        _logger.warning("Provider not found during host_url resolution", extra={"provider_ref": provider_ref})
        return
    _logger.warning("Failed to resolve provider host_url", extra={"provider_ref": provider_ref}, exc_info=True)
