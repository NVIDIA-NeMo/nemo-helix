# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from datetime import datetime, timezone
from typing import Any

import httpx
import pytest
from nemo_helix_plugin.models.metadata import (
    MetadataSourceContext,
    MetadataTarget,
    SourceDeclinedError,
    SourceUnavailableError,
)
from nemo_helix_plugin.models.types import (
    ModelCapability,
    ModelMetadata,
    ModelModality,
    ModelProvider,
    ModelReasoning,
)
from nemo_litellm_plugin.metadata import LitellmMetadataSource, parse_litellm_model_info

HOST_URL = "https://inference-api.nvidia.com/v1"
API_KEY = "sk-test"

GPT_5_6 = {
    "mode": "responses",
    "max_input_tokens": 1050000,
    "max_output_tokens": 128000,
    "litellm_provider": "openai",
    "input_cost_per_token": 1.25e-06,
    "supports_response_schema": True,
    "supports_vision": True,
    "supports_function_calling": True,
    "supports_pdf_input": True,
    "supports_reasoning": True,
    "supports_none_reasoning_effort": True,
    "supports_minimal_reasoning_effort": False,
    "supports_xhigh_reasoning_effort": True,
}

GPT_6_ASTRA = {
    "mode": "responses",
    "max_input_tokens": 1050000,
    "max_output_tokens": 128000,
    "supports_function_calling": True,
    "supports_reasoning": True,
    "supports_none_reasoning_effort": False,
    "supports_minimal_reasoning_effort": False,
    "supports_xhigh_reasoning_effort": True,
    "supports_max_reasoning_effort": False,
}

CLAUDE_OPUS = {
    "mode": "chat",
    "max_input_tokens": 200000,
    "max_output_tokens": 64000,
    "supports_response_schema": True,
    "supports_vision": True,
    "supports_function_calling": True,
    "supports_pdf_input": True,
    "supports_reasoning": True,
}

GEMINI_FLASH_LITE = {
    "mode": "chat",
    "max_input_tokens": 1048576,
    "max_output_tokens": 65536,
    "supports_response_schema": True,
    "supports_vision": True,
    "supports_function_calling": True,
    "supports_audio_input": True,
    "supports_video_input": True,
    "supports_audio_output": False,
    "supports_pdf_input": True,
    "supports_reasoning": True,
    "supports_minimal_reasoning_effort": True,
}

NEMOTRON = {"mode": "chat", "max_tokens": 196608, "max_input_tokens": 196608, "litellm_provider": "openai"}
EMBEDDING = {"mode": "embedding", "litellm_provider": "openai"}
RERANK = {"mode": "rerank", "litellm_provider": "nvidia_nim"}


def _reasoning(*effort_levels: str, always_on: bool | None = None) -> ModelReasoning:
    return ModelReasoning(effort_levels=list(effort_levels), always_on=always_on, upstream_validates=True)


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        pytest.param(
            GPT_5_6,
            ModelMetadata(
                capabilities=[
                    ModelCapability.TOOL_CALLING,
                    ModelCapability.REASONING,
                    ModelCapability.STRUCTURED_OUTPUT,
                ],
                input_modalities=[ModelModality.TEXT, ModelModality.IMAGE, ModelModality.PDF],
                output_modalities=[ModelModality.TEXT],
                context_length=1050000,
                max_output_tokens=128000,
                reasoning=_reasoning("none", "low", "medium", "high", "xhigh"),
            ),
            id="effort-flags-add-and-remove-levels",
        ),
        pytest.param(
            GPT_6_ASTRA,
            ModelMetadata(
                capabilities=[ModelCapability.TOOL_CALLING, ModelCapability.REASONING],
                input_modalities=[ModelModality.TEXT],
                output_modalities=[ModelModality.TEXT],
                context_length=1050000,
                max_output_tokens=128000,
                reasoning=_reasoning("low", "medium", "high", "xhigh"),
            ),
            id="false-flags-leave-levels-out",
        ),
        pytest.param(
            CLAUDE_OPUS,
            ModelMetadata(
                capabilities=[
                    ModelCapability.TOOL_CALLING,
                    ModelCapability.REASONING,
                    ModelCapability.STRUCTURED_OUTPUT,
                ],
                input_modalities=[ModelModality.TEXT, ModelModality.IMAGE, ModelModality.PDF],
                output_modalities=[ModelModality.TEXT],
                context_length=200000,
                max_output_tokens=64000,
                reasoning=_reasoning(),
            ),
            id="reasoning-without-effort-flags-names-no-levels",
        ),
        pytest.param(
            GEMINI_FLASH_LITE,
            ModelMetadata(
                capabilities=[
                    ModelCapability.TOOL_CALLING,
                    ModelCapability.REASONING,
                    ModelCapability.STRUCTURED_OUTPUT,
                ],
                input_modalities=[
                    ModelModality.TEXT,
                    ModelModality.IMAGE,
                    ModelModality.AUDIO,
                    ModelModality.VIDEO,
                    ModelModality.PDF,
                ],
                output_modalities=[ModelModality.TEXT],
                context_length=1048576,
                max_output_tokens=65536,
                reasoning=_reasoning("minimal", "low", "medium", "high"),
            ),
            id="multimodal-inputs",
        ),
        pytest.param(
            NEMOTRON,
            ModelMetadata(
                input_modalities=[ModelModality.TEXT], output_modalities=[ModelModality.TEXT], context_length=196608
            ),
            id="no-reasoning-flag-leaves-reasoning-to-the-family-table",
        ),
        pytest.param(
            EMBEDDING,
            ModelMetadata(capabilities=[ModelCapability.EMBEDDING], input_modalities=[ModelModality.TEXT]),
            id="embedding-mode",
        ),
        pytest.param(
            RERANK,
            ModelMetadata(capabilities=[ModelCapability.RERANKING], input_modalities=[ModelModality.TEXT]),
            id="rerank-mode",
        ),
        pytest.param(
            {
                "mode": "chat",
                "supports_reasoning": True,
                "supports_none_reasoning_effort": True,
                "thinking_always_on": True,
            },
            ModelMetadata(
                capabilities=[ModelCapability.REASONING],
                input_modalities=[ModelModality.TEXT],
                output_modalities=[ModelModality.TEXT],
                reasoning=_reasoning("low", "medium", "high", always_on=True),
            ),
            id="always-on-thinking-has-no-off-level",
        ),
        pytest.param(
            {
                "mode": "chat",
                "supports_audio_output": True,
                "supports_reasoning": True,
                "supports_low_reasoning_effort": False,
            },
            ModelMetadata(
                capabilities=[ModelCapability.REASONING],
                input_modalities=[ModelModality.TEXT],
                output_modalities=[ModelModality.TEXT, ModelModality.AUDIO],
                reasoning=_reasoning("medium", "high"),
            ),
            id="audio-output-and-no-low-effort",
        ),
        pytest.param({"mode": "batch", "max_input_tokens": "many"}, ModelMetadata(), id="unknown-mode-and-bad-limit"),
    ],
)
def test_parse_litellm_model_info(info: dict[str, Any], expected: ModelMetadata) -> None:
    assert parse_litellm_model_info(info) == expected


def _provider(host_url: str = HOST_URL) -> ModelProvider:
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)
    return ModelProvider(name="inference-api", workspace="default", host_url=host_url, created_at=now, updated_at=now)


async def _api_key(provider: ModelProvider) -> str | None:
    return API_KEY


def _entry(model_name: str, model_info: dict[str, Any]) -> dict[str, Any]:
    return {"model_name": model_name, "litellm_params": {"model": "upstream"}, "model_info": model_info}


MODEL_TABLE = {
    "data": [
        _entry("azure/openai/gpt-5.6-terra", GPT_5_6),
        _entry("nvidia/nvidia/nemotron-3-ultra", NEMOTRON),
        _entry("nvidia/nvidia/nemotron-3-ultra", NEMOTRON | {"max_input_tokens": 1}),
        "not an entry",
    ]
}


def _transport(response: httpx.Response, seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return response

    return httpx.MockTransport(handler)


async def _fetch(source: LitellmMetadataSource, http: httpx.AsyncClient, model_id: str) -> ModelMetadata | None:
    ctx = MetadataSourceContext(http=http, api_key_resolver=_api_key)
    return await source.fetch(MetadataTarget(upstream_model_id=model_id, provider=_provider()), ctx)


async def test_fetch_reads_the_model_table_once_per_cycle_with_the_provider_key() -> None:
    seen: list[httpx.Request] = []
    source = LitellmMetadataSource()
    source.begin_cycle()
    async with httpx.AsyncClient(transport=_transport(httpx.Response(200, json=MODEL_TABLE), seen)) as http:
        gpt = await _fetch(source, http, "azure/openai/gpt-5.6-terra")
        nemotron = await _fetch(source, http, "nvidia/nvidia/nemotron-3-ultra")
        missing = await _fetch(source, http, "nvidia/nvidia/unknown")
        assert len(seen) == 1
        source.begin_cycle()
        await _fetch(source, http, "azure/openai/gpt-5.6-terra")

    assert gpt == parse_litellm_model_info(GPT_5_6)
    assert nemotron == parse_litellm_model_info(NEMOTRON)
    assert missing is None
    assert [str(request.url) for request in seen] == [f"{HOST_URL}/model/info"] * 2
    assert seen[0].headers["authorization"] == f"Bearer {API_KEY}"


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(404, json={"detail": "Not Found"}), id="no-such-path"),
        pytest.param(httpx.Response(401, json={"error": "nope"}), id="key-refused"),
        pytest.param(httpx.Response(200, text="<html>"), id="not-json"),
        pytest.param(httpx.Response(200, json={"models": []}), id="no-data-array"),
        pytest.param(
            httpx.Response(200, json={"data": [{"id": "gpt-5.6", "object": "model"}]}), id="openai-model-list"
        ),
    ],
)
async def test_fetch_declines_a_provider_without_a_litellm_model_table_once_per_cycle(response: httpx.Response) -> None:
    seen: list[httpx.Request] = []
    source = LitellmMetadataSource()
    source.begin_cycle()
    async with httpx.AsyncClient(transport=_transport(response, seen)) as http:
        for _ in range(2):
            with pytest.raises(SourceDeclinedError):
                await _fetch(source, http, "azure/openai/gpt-5.6-terra")
    assert len(seen) == 1


async def test_fetch_reports_a_server_error_once_per_cycle() -> None:
    seen: list[httpx.Request] = []
    source = LitellmMetadataSource()
    source.begin_cycle()
    async with httpx.AsyncClient(transport=_transport(httpx.Response(503), seen)) as http:
        for _ in range(2):
            with pytest.raises(SourceUnavailableError):
                await _fetch(source, http, "azure/openai/gpt-5.6-terra")
    assert len(seen) == 1


async def test_fetch_reports_a_transport_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    source = LitellmMetadataSource()
    source.begin_cycle()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(SourceUnavailableError, match="failed"):
            await _fetch(source, http, "azure/openai/gpt-5.6-terra")
