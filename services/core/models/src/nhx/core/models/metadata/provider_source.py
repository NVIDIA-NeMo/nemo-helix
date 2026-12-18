# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from typing import Any

from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NemoClientError, NotFoundError
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.inference_gateway.client import AsyncInferenceGatewayClient
from nemo_helix_plugin.inference_gateway.types import ProviderModelsQueryParams
from nemo_helix_plugin.models.metadata import (
    MAX_DESCRIPTION_LENGTH,
    MAX_DISPLAY_NAME_LENGTH,
    MetadataSourceContext,
    MetadataTarget,
    NemoModelMetadataSource,
    SourceUnavailableError,
    as_positive_int,
    bounded_text,
    modalities,
)
from nemo_helix_plugin.models.types import ModelCapability, ModelMetadata, ModelProvider, ModelReasoning

# Followed via has_more/last_id, as Anthropic pages its model list.
MAX_LISTING_PAGES = 20

_CAPABILITY_PARAMETERS: dict[str, ModelCapability] = {
    "tools": ModelCapability.TOOL_CALLING,
    "tool_choice": ModelCapability.TOOL_CALLING,
    "reasoning": ModelCapability.REASONING,
    "include_reasoning": ModelCapability.REASONING,
    "structured_outputs": ModelCapability.STRUCTURED_OUTPUT,
    "response_format": ModelCapability.STRUCTURED_OUTPUT,
}


def _supported(capability: object) -> bool:
    return isinstance(capability, dict) and capability.get("supported") is True


def _supported_keys(capability: object) -> list[str]:
    if not isinstance(capability, dict):
        return []
    return [key for key, value in capability.items() if key != "supported" and _supported(value)]


def parse_anthropic_reasoning(capabilities: object) -> ModelReasoning | None:
    if not isinstance(capabilities, dict):
        return None
    thinking = capabilities.get("thinking")
    if not _supported(thinking):
        return None
    effort = capabilities.get("effort")
    return ModelReasoning(
        effort_levels=_supported_keys(effort) if _supported(effort) else [],
        thinking_types=_supported_keys(thinking.get("types") if isinstance(thinking, dict) else None),
        upstream_validates=True,
    )


def parse_provider_model(entry: dict[str, Any]) -> ModelMetadata:
    architecture = entry.get("architecture")
    if not isinstance(architecture, dict):
        architecture = {}
    top_provider = entry.get("top_provider")
    if not isinstance(top_provider, dict):
        top_provider = {}
    supported = entry.get("supported_parameters")
    capabilities: list[ModelCapability] = []
    if isinstance(supported, list):
        for parameter in supported:
            capability = _CAPABILITY_PARAMETERS.get(parameter) if isinstance(parameter, str) else None
            if capability is not None and capability not in capabilities:
                capabilities.append(capability)
    reasoning = parse_anthropic_reasoning(entry.get("capabilities"))
    if reasoning is not None and ModelCapability.REASONING not in capabilities:
        capabilities.append(ModelCapability.REASONING)

    return ModelMetadata(
        display_name=bounded_text(entry.get("name"), MAX_DISPLAY_NAME_LENGTH),
        description=bounded_text(entry.get("description"), MAX_DESCRIPTION_LENGTH),
        capabilities=capabilities,
        input_modalities=modalities(architecture.get("input_modalities")),
        output_modalities=modalities(architecture.get("output_modalities")),
        context_length=as_positive_int(entry.get("context_length")) or as_positive_int(entry.get("max_model_len")),
        max_output_tokens=as_positive_int(top_provider.get("max_completion_tokens")),
        reasoning=reasoning,
    )


class ProviderModelsSource(NemoModelMetadataSource):
    """Reads the provider's own ``GET /v1/models`` through the inference gateway, which supplies its credentials."""

    name = "provider"

    def __init__(self, client: AsyncNemoClient, request_timeout_seconds: float) -> None:
        no_retry_client = client.with_options(retry=RetryPolicy(max_retries=0), timeout=request_timeout_seconds)
        self._gateway_client = AsyncInferenceGatewayClient.from_client(no_retry_client)

    def handles(self, provider: ModelProvider) -> bool:
        return True

    async def fetch(self, target: MetadataTarget, ctx: MetadataSourceContext) -> ModelMetadata | None:
        provider = target.provider
        listing = await self.cached_for_cycle(
            f"{provider.workspace}/{provider.name}", lambda: self._fetch_listing(provider)
        )
        entry = listing.get(target.upstream_model_id)
        if entry is None:
            return None
        return parse_provider_model(entry)

    async def _fetch_listing(self, provider: ModelProvider) -> dict[str, dict[str, Any]]:
        provider_ref = f"{provider.workspace}/{provider.name}"
        listing: dict[str, dict[str, Any]] = {}
        query_params: ProviderModelsQueryParams | None = None
        used_cursors: set[str] = set()
        for _ in range(MAX_LISTING_PAGES):
            try:
                body = await self._gateway_client.get_provider_models(
                    workspace=provider.workspace, name=provider.name, query_params=query_params
                )
            except NotFoundError as exc:
                if not listing and await _gateway_routes(provider, self._gateway_client):
                    return {}
                raise SourceUnavailableError(f"No model list found for provider {provider_ref}: {exc}") from exc
            except NemoClientError as exc:
                raise SourceUnavailableError(f"Could not list models for provider {provider_ref}: {exc}") from exc
            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, list):
                raise SourceUnavailableError(f"Provider {provider_ref} returned a model list without a data array")
            listing.update(
                (entry["id"], entry) for entry in data if isinstance(entry, dict) and isinstance(entry.get("id"), str)
            )
            try:
                next_cursor = next_page_cursor(body)
            except MalformedModelListPageError as exc:
                raise SourceUnavailableError(f"Provider {provider_ref} returned {exc}") from exc
            if next_cursor is None:
                return listing
            if next_cursor in used_cursors:
                raise SourceUnavailableError(f"Provider {provider_ref} repeated model list cursor {next_cursor!r}")
            used_cursors.add(next_cursor)
            query_params = {"after_id": next_cursor}
        raise SourceUnavailableError(f"Provider {provider_ref} has more than {MAX_LISTING_PAGES} model list pages")


class MalformedModelListPageError(ValueError):
    pass


def next_page_cursor(body: object) -> str | None:
    if not isinstance(body, dict) or body.get("has_more") is not True:
        return None
    last_id = body.get("last_id")
    if not isinstance(last_id, str) or not last_id:
        raise MalformedModelListPageError("a model list page with more results but no last_id")
    return last_id


# A 404 from a provider the gateway knows came from an upstream without a model list.
async def _gateway_routes(provider: ModelProvider, gateway_client: AsyncInferenceGatewayClient) -> bool:
    try:
        await gateway_client.provider_ready(workspace=provider.workspace, name=provider.name)
    except NemoClientError:
        return False
    return True
