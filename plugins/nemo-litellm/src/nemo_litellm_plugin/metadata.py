# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from typing import Any

import httpx
from nemo_helix_plugin.models.metadata import (
    MetadataSourceContext,
    MetadataTarget,
    NemoModelMetadataSource,
    SourceDeclinedError,
    SourceUnavailableError,
    as_positive_int,
)
from nemo_helix_plugin.models.types import (
    ModelCapability,
    ModelMetadata,
    ModelModality,
    ModelProvider,
    ModelReasoning,
)

MODEL_INFO_PATH = "model/info"

_CAPABILITY_FLAGS: dict[str, ModelCapability] = {
    "supports_function_calling": ModelCapability.TOOL_CALLING,
    "supports_reasoning": ModelCapability.REASONING,
    "supports_response_schema": ModelCapability.STRUCTURED_OUTPUT,
}

_CAPABILITY_MODES: dict[str, ModelCapability] = {
    "embedding": ModelCapability.EMBEDDING,
    "rerank": ModelCapability.RERANKING,
}

_INPUT_MODALITY_FLAGS: dict[str, ModelModality] = {
    "supports_vision": ModelModality.IMAGE,
    "supports_audio_input": ModelModality.AUDIO,
    "supports_video_input": ModelModality.VIDEO,
    "supports_pdf_input": ModelModality.PDF,
}

_OUTPUT_MODALITIES_BY_MODE: dict[str, list[ModelModality]] = {
    "chat": [ModelModality.TEXT],
    "responses": [ModelModality.TEXT],
    "completion": [ModelModality.TEXT],
    "embedding": [],
    "rerank": [],
    "image_generation": [ModelModality.IMAGE],
    "tts": [ModelModality.AUDIO],
    "video_generation": [ModelModality.VIDEO],
}

# LiteLLM's levels for a reasoning model, before its per-level flags add or remove any.
_DEFAULT_EFFORTS = frozenset({"low", "medium", "high"})
_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def _effort_levels(info: dict[str, Any], always_on: bool) -> list[str]:
    flags = {effort: info.get(f"supports_{effort}_reasoning_effort") for effort in _EFFORT_ORDER}
    if not any(isinstance(supported, bool) for supported in flags.values()):
        return []
    levels: list[str] = []
    for effort, supported in flags.items():
        if supported is None:
            supported = effort in _DEFAULT_EFFORTS
        if effort == "none" and always_on:
            supported = False
        if supported is True:
            levels.append(effort)
    return levels


def parse_litellm_reasoning(info: dict[str, Any]) -> ModelReasoning | None:
    if info.get("supports_reasoning") is not True:
        return None
    always_on = info.get("thinking_always_on") is True
    return ModelReasoning(
        effort_levels=_effort_levels(info, always_on),
        always_on=True if always_on else None,
        upstream_validates=True,
    )


def parse_litellm_model_info(info: dict[str, Any]) -> ModelMetadata:
    mode = info.get("mode")
    capabilities = [capability for flag, capability in _CAPABILITY_FLAGS.items() if info.get(flag) is True]
    mode_capability = _CAPABILITY_MODES.get(mode) if isinstance(mode, str) else None
    if mode_capability is not None:
        capabilities.append(mode_capability)

    output_modalities = _OUTPUT_MODALITIES_BY_MODE.get(mode) if isinstance(mode, str) else None
    input_modalities: list[ModelModality] = []
    if output_modalities is not None:
        input_modalities.append(ModelModality.TEXT)
        if info.get("supports_audio_output") is True and ModelModality.AUDIO not in output_modalities:
            output_modalities = [*output_modalities, ModelModality.AUDIO]
    input_modalities.extend(modality for flag, modality in _INPUT_MODALITY_FLAGS.items() if info.get(flag) is True)

    return ModelMetadata(
        capabilities=capabilities,
        input_modalities=input_modalities,
        output_modalities=output_modalities or [],
        context_length=as_positive_int(info.get("max_input_tokens")),
        max_output_tokens=as_positive_int(info.get("max_output_tokens")),
        reasoning=parse_litellm_reasoning(info),
    )


class LitellmMetadataSource(NemoModelMetadataSource):
    """Reads the model table a LiteLLM proxy serves at ``GET /model/info``."""

    name = "litellm"
    detects_at_fetch = True

    def handles(self, provider: ModelProvider) -> bool:
        return True

    async def fetch(self, target: MetadataTarget, ctx: MetadataSourceContext) -> ModelMetadata | None:
        provider = target.provider
        model_table = await self.cached_for_cycle(
            f"{provider.workspace}/{provider.name}", lambda: _fetch_model_table(provider, ctx)
        )
        if model_table is None:
            raise SourceDeclinedError(f"{provider.host_url} serves no LiteLLM model table")
        info = model_table.get(target.upstream_model_id)
        if info is None:
            return None
        return parse_litellm_model_info(info)


async def _fetch_model_table(provider: ModelProvider, ctx: MetadataSourceContext) -> dict[str, dict[str, Any]] | None:
    url = f"{provider.host_url.rstrip('/')}/{MODEL_INFO_PATH}"
    api_key = await ctx.provider_api_key(provider)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        response = await ctx.http.get(url, headers=headers)
    except httpx.HTTPError as exc:
        raise SourceUnavailableError(f"LiteLLM request to {url} failed: {exc}") from exc
    if 400 <= response.status_code < 500:
        return None
    if response.status_code != 200:
        raise SourceUnavailableError(f"LiteLLM request to {url} returned HTTP {response.status_code}")
    try:
        body: object = response.json()
    except ValueError:
        return None
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        return None
    model_table: dict[str, dict[str, Any]] = {}
    for entry in data:
        if not isinstance(entry, dict):
            continue
        name = entry.get("model_name")
        info = entry.get("model_info")
        if isinstance(name, str) and isinstance(info, dict):
            # A name repeats once per load-balanced deployment.
            model_table.setdefault(name, info)
    return model_table or None
