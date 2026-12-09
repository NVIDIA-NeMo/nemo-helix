# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json

import anyio
import data_designer.config as dd
import httpx
import pytest
from data_designer.config.models import ModelProvider as DDModelProvider
from nemo_anonymizer_plugin.app.model_preflight import (
    ModelCheckResult,
    ModelIssue,
    check_models,
    describe_model_warnings,
    describe_unreachable_models,
)

PROVIDER = DDModelProvider(
    name="nvidia-build",
    endpoint="http://gateway/v1/",
    extra_headers={"X-Principal": "alice"},
)


def _configs(*models: str) -> list[dd.ModelConfig]:
    return [
        dd.ModelConfig(alias=f"model-{index}", model=model, provider="nvidia-build")
        for index, model in enumerate(models)
    ]


@pytest.mark.asyncio
async def test_reachable_model_passes_with_one_token_probe() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"choices": []})

    result = await check_models(_configs("nvidia/lightning"), [PROVIDER], transport=httpx.MockTransport(handler))

    assert result == ModelCheckResult()
    assert len(requests) == 1
    assert str(requests[0].url) == "http://gateway/v1/chat/completions"
    assert requests[0].headers["X-Principal"] == "alice"
    assert json.loads(requests[0].content)["max_tokens"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 404, 500])
async def test_responses_other_than_gateway_errors_count_as_reachable(status: int) -> None:
    result = await check_models(
        _configs("nvidia/lightning"),
        [PROVIDER],
        transport=httpx.MockTransport(lambda request: httpx.Response(status, json={"error": "nope"})),
    )

    assert result == ModelCheckResult()


@pytest.mark.asyncio
async def test_gateway_error_and_connection_failure_are_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["model"] == "down/model":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(502)

    result = await check_models(
        _configs("down/model", "flaky/model"), [PROVIDER], transport=httpx.MockTransport(handler)
    )

    assert result.warnings == []
    assert result.unreachable == [
        ModelIssue(model="down/model", provider="nvidia-build", reason="the connection failed"),
        ModelIssue(model="flaky/model", provider="nvidia-build", reason="it returned HTTP 502"),
    ]


@pytest.mark.asyncio
async def test_timeout_is_a_warning_not_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    result = await check_models(
        _configs("slow/model"), [PROVIDER], timeout_seconds=30, transport=httpx.MockTransport(handler)
    )

    assert result.unreachable == []
    assert result.warnings == [
        ModelIssue(model="slow/model", provider="nvidia-build", reason="no response within 30 seconds")
    ]


@pytest.mark.asyncio
async def test_duplicate_models_are_probed_once() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={})

    await check_models(
        _configs("nvidia/lightning", "nvidia/lightning"), [PROVIDER], transport=httpx.MockTransport(handler)
    )

    assert calls == 1


def test_description_names_model_and_provider() -> None:
    message = describe_unreachable_models(
        [ModelIssue(model="down/model", provider="nvidia-build", reason="the connection failed")]
    )

    assert "'down/model'" in message
    assert "'nvidia-build'" in message
    assert "the connection failed" in message


def test_warning_description_says_preview_continues() -> None:
    message = describe_model_warnings(
        [ModelIssue(model="slow/model", provider="nvidia-build", reason="no response within 30 seconds")]
    )

    assert "'slow/model'" in message
    assert "Continuing" in message


@pytest.mark.asyncio
async def test_rate_limit_is_a_warning_not_unreachable() -> None:
    result = await check_models(
        _configs("busy/model"),
        [PROVIDER],
        transport=httpx.MockTransport(lambda request: httpx.Response(429)),
    )

    assert result.unreachable == []
    assert result.warnings == [
        ModelIssue(model="busy/model", provider="nvidia-build", reason="it is rate limiting requests (HTTP 429)")
    ]


@pytest.mark.asyncio
async def test_probe_that_never_finishes_is_cut_off_at_the_deadline() -> None:
    class StallingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await anyio.sleep(60)
            return httpx.Response(200)

    with anyio.fail_after(5):
        result = await check_models(
            _configs("stalled/model"), [PROVIDER], timeout_seconds=0.05, transport=StallingTransport()
        )

    assert result.unreachable == []
    assert result.warnings == [
        ModelIssue(model="stalled/model", provider="nvidia-build", reason="no response within 0.05 seconds")
    ]
