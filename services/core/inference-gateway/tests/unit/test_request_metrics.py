# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Behavioral checks for inference gateway request metrics."""

import asyncio
import gzip
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from unittest.mock import Mock, create_autospec

import aiohttp
import httpx
import pytest
from fastapi import FastAPI
from multidict import CIMultiDict, CIMultiDictProxy
from nhx.core.inference_gateway.api import caller_context, dependencies, metrics, request_metrics_middleware
from nhx.core.inference_gateway.api.proxy import stream_response_result
from nhx.core.inference_gateway.api.request_metrics_middleware import InferenceRequestMetricsMiddleware
from nhx.core.inference_gateway.service import InferenceGatewayService
from opentelemetry.metrics import Counter, Histogram
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response, StreamingResponse
from starlette.types import Message

WORKSPACE_PATH = "/v2/workspaces/e2e-test"
OPENAI_PATH = f"{WORKSPACE_PATH}/openai/-"
CHAT_PATH = f"{OPENAI_PATH}/v1/chat/completions"
GENERIC_PATH = f"{WORKSPACE_PATH}/provider/private-provider/-/custom/private-operation"
MODEL = "meta_llama-3.2-1b-instruct"
CHAT_MESSAGES = [{"role": "user", "content": "hello"}]
FIRST_CHAT_OUTPUT = {"choices": [{"delta": {"content": "first"}}]}


@dataclass
class ObservedMetrics:
    requests: Mock
    first_output: Mock
    clock: Mock

    def assert_request(self, protocol: str, streaming: bool, outcome: str, first_output_s: float | None = None):
        attributes = {"protocol": protocol, "streaming": streaming, "outcome": outcome}
        self.requests.add.assert_called_once_with(1, attributes=attributes)
        if first_output_s is None:
            self.first_output.record.assert_not_called()
        else:
            self.first_output.record.assert_called_once_with(first_output_s, attributes=attributes)


@pytest.fixture
def observed_metrics(monkeypatch: pytest.MonkeyPatch) -> ObservedMetrics:
    observed = ObservedMetrics(
        requests=create_autospec(Counter, instance=True),
        first_output=create_autospec(Histogram, instance=True),
        clock=Mock(return_value=100.0),
    )
    monkeypatch.setattr(metrics, "requests_counter", observed.requests)
    monkeypatch.setattr(metrics, "time_to_first_useful_output", observed.first_output)
    monkeypatch.setattr(request_metrics_middleware, "monotonic", observed.clock)
    return observed


def sse_frame(payload: dict, *, named: bool = False) -> bytes:
    event = f"event: {payload['type']}\n" if named else ""
    return f"{event}data: {json.dumps(payload)}\n\n".encode()


def set_upstream_sse(mock_proxy_response, body: AsyncIterator[bytes]):
    mock_proxy_response.headers = CIMultiDictProxy(CIMultiDict({"content-type": "text/event-stream"}))
    mock_proxy_response.content.iter_any = Mock(return_value=body)


@pytest.mark.parametrize(
    ("path", "protocol", "body", "frames", "named"),
    [
        pytest.param(
            "v1/chat/completions",
            "openai_chat",
            {"messages": CHAT_MESSAGES},
            [
                {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
                FIRST_CHAT_OUTPUT,
                {"choices": [{"delta": {"content": " second"}}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ],
            False,
            id="chat-completions",
        ),
        pytest.param(
            "v1/completions",
            "openai_completions",
            {"prompt": "hello"},
            [
                {"choices": [{"text": "", "finish_reason": None}]},
                {"choices": [{"text": "first", "finish_reason": None}]},
                {"choices": [{"text": " second", "finish_reason": None}]},
                {"choices": [{"text": "", "finish_reason": "stop"}]},
            ],
            False,
            id="completions",
        ),
        pytest.param(
            "v1/responses",
            "openai_responses",
            {"input": "hello"},
            [
                {"type": "response.created", "response": {"status": "in_progress"}},
                {"type": "response.output_text.delta", "delta": "first"},
                {"type": "response.output_text.delta", "delta": " second"},
                {"type": "response.completed", "response": {"status": "completed"}},
            ],
            True,
            id="responses",
        ),
        pytest.param(
            "v1/messages",
            "anthropic_messages",
            {"messages": CHAT_MESSAGES, "max_tokens": 16},
            [
                {"type": "ping"},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "first"}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": " second"}},
                {"type": "message_stop"},
            ],
            True,
            id="anthropic-messages",
        ),
    ],
)
def test_real_gateway_times_first_useful_stream_output_once_at_completion(
    observed_metrics, client, mock_proxy_response, path, protocol, body, frames, named
):
    async def upstream():
        for elapsed, payload in enumerate(frames, 1):
            observed_metrics.requests.add.assert_not_called()
            observed_metrics.first_output.record.assert_not_called()
            observed_metrics.clock.return_value = 100.0 + elapsed
            frame = sse_frame(payload, named=named)
            midpoint = len(frame) // 2
            yield frame[:midpoint]
            yield frame[midpoint:]
        if not named:
            yield b"data: [DONE]\n\n"

    set_upstream_sse(mock_proxy_response, upstream())
    response = client.post(f"{OPENAI_PATH}/{path}", json={"model": MODEL, "stream": True, **body})

    assert response.status_code == 200
    wire = b"".join(sse_frame(payload, named=named) for payload in frames)
    if not named:
        wire += b"data: [DONE]\n\n"
    assert response.content == wire
    observed_metrics.assert_request(protocol, True, "success", first_output_s=2.0)


@pytest.mark.parametrize("failure", ["provider-error-event", "broken-upstream-body"])
async def test_real_gateway_stream_failure_does_not_count_as_http_200_success(
    observed_metrics, app, mock_proxy_response, failure
):
    async def upstream():
        observed_metrics.clock.return_value = 103.0
        yield sse_frame(FIRST_CHAT_OUTPUT)
        observed_metrics.clock.return_value = 107.0
        if failure == "broken-upstream-body":
            raise aiohttp.ClientPayloadError("upstream body ended early")
        yield sse_frame({"error": {"message": "provider failed after first output"}})
        yield b"data: [DONE]\n\n"

    set_upstream_sse(mock_proxy_response, upstream())
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(CHAT_PATH, json={"model": MODEL, "stream": True, "messages": CHAT_MESSAGES})

    assert response.status_code == 200
    assert response.content.startswith(sse_frame(FIRST_CHAT_OUTPUT))
    observed_metrics.assert_request("openai_chat", True, "stream_error", first_output_s=3.0)


@pytest.mark.parametrize(
    ("frames", "outcome", "first_output_s"),
    [
        pytest.param([], "incomplete", None, id="empty-stream-with-generated-done"),
        pytest.param([FIRST_CHAT_OUTPUT], "incomplete", 2.0, id="data-then-eof-with-generated-done"),
        pytest.param(
            [{"choices": [{"delta": {}, "finish_reason": "stop"}]}],
            "success",
            None,
            id="finished-without-useful-output",
        ),
        pytest.param(
            [{"choices": [{"delta": {}, "finish_reason": "content_filter"}]}],
            "policy_blocked",
            None,
            id="content-filter",
        ),
    ],
)
def test_real_gateway_uses_finish_evidence_and_never_times_a_control_frame(
    observed_metrics, client, mock_proxy_response, frames, outcome, first_output_s
):
    async def upstream():
        observed_metrics.clock.return_value = 102.0
        for payload in frames:
            yield sse_frame(payload)

    set_upstream_sse(mock_proxy_response, upstream())
    response = client.post(CHAT_PATH, json={"model": MODEL, "stream": True, "messages": CHAT_MESSAGES})

    assert response.status_code == 200
    assert response.content.endswith(b"data: [DONE]\n\n")
    observed_metrics.assert_request("openai_chat", True, outcome, first_output_s)


def test_real_gateway_does_not_measure_the_openai_model_catalog(observed_metrics, client):
    model_list = client.get(f"{OPENAI_PATH}/v1/models")
    assert model_list.status_code == 200
    assert model_list.json()["object"] == "list"

    model = client.get(f"{OPENAI_PATH}/v1/models/{MODEL}")
    assert model.status_code == 200
    assert model.json()["object"] == "model"

    observed_metrics.requests.add.assert_not_called()
    observed_metrics.first_output.record.assert_not_called()


@pytest.mark.parametrize(
    ("path", "protocol", "request_body", "reply", "outcome"),
    [
        pytest.param(
            "chat/completions",
            "openai_chat",
            {"messages": CHAT_MESSAGES},
            {"error": {"type": "guardrails_violation", "message": "output blocked"}},
            "policy_blocked",
            id="guardrails-violation",
        ),
        pytest.param(
            "responses",
            "openai_responses",
            {"input": "hello"},
            {"object": "response", "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
            "incomplete",
            id="incomplete-response",
        ),
    ],
)
def test_real_gateway_uses_unary_response_outcome_when_http_is_200(
    observed_metrics, client, mock_proxy_response, path, protocol, request_body, reply, outcome
):
    mock_proxy_response._body = [json.dumps(reply).encode()]
    response = client.post(f"{OPENAI_PATH}/v1/{path}", json={"model": MODEL, **request_body})

    assert response.status_code == 200
    assert response.json() == reply
    observed_metrics.assert_request(protocol, False, outcome)


async def test_provider_passthrough_observes_utf16_unary_error(observed_metrics):
    body = '{"object": "response", "status": "failed"}'.encode("utf-16")
    response = Response(body, media_type="application/json")
    transport = httpx.ASGITransport(app=InferenceRequestMetricsMiddleware(response))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.post(f"{WORKSPACE_PATH}/provider/private-provider/-/v1/responses")

    assert result.status_code == 200
    assert result.content == body
    observed_metrics.assert_request("openai_responses", False, "server_error")


@pytest.mark.parametrize(
    ("body", "content_encoding", "outcome"),
    [
        pytest.param(b'{"status":"failed"}', "gzip", "unobserved", id="compressed-error"),
        pytest.param(
            b'{"status":"failed","details":"' + b"x" * (256 * 1024) + b'"}',
            "identity",
            "unobserved",
            id="oversized-error",
        ),
        pytest.param(b"{", "identity", "unobserved", id="malformed-json"),
        pytest.param(b"[]", "identity", "unobserved", id="non-object-json"),
        pytest.param(
            b'{"details":"' + b"x" * (256 * 1024 - len(b'{"details":""}')) + b'"}',
            "identity",
            "success",
            id="at-limit",
        ),
        pytest.param(b"{}", "identity", "success", id="empty-object"),
    ],
)
async def test_provider_passthrough_classifies_unary_json_by_inspectability(
    observed_metrics, body, content_encoding, outcome
):
    wire_body = gzip.compress(body) if content_encoding == "gzip" else body

    async def upstream():
        midpoint = len(wire_body) // 2
        yield wire_body[:midpoint]
        observed_metrics.clock.return_value = 102.0
        yield wire_body[midpoint:]

    response = StreamingResponse(
        upstream(), media_type="application/json", headers={"content-encoding": content_encoding}
    )
    transport = httpx.ASGITransport(app=InferenceRequestMetricsMiddleware(response))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async with client.stream("POST", f"{WORKSPACE_PATH}/provider/private-provider/-/v1/responses") as result:
            assert result.status_code == 200
            assert result.headers["content-encoding"] == content_encoding
            assert b"".join([chunk async for chunk in result.aiter_raw()]) == wire_body

    observed_metrics.assert_request("openai_responses", False, outcome, 2.0 if outcome == "success" else None)


@pytest.mark.parametrize(
    ("content_encoding", "outcome", "first_output_s"),
    [("identity", "success", 2.0), ("gzip", "unobserved", None)],
)
async def test_provider_passthrough_only_observes_readable_sse(
    observed_metrics, content_encoding, outcome, first_output_s
):
    output = sse_frame({"type": "response.output_text.delta", "delta": "first"}, named=True).replace(b"\n", b"\r")
    completed = sse_frame({"type": "response.completed"}, named=True).replace(b"\n", b"\r")
    body = output + completed

    async def upstream():
        observed_metrics.clock.return_value = 101.0
        if content_encoding == "identity":
            yield output[:-1]
            observed_metrics.clock.return_value = 102.0
            yield output[-1:] + completed
        else:
            yield gzip.compress(body)

    response = StreamingResponse(
        upstream(), media_type="text/event-stream", headers={"content-encoding": content_encoding}
    )
    transport = httpx.ASGITransport(app=InferenceRequestMetricsMiddleware(response))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.get(f"{WORKSPACE_PATH}/provider/private-provider/-/v1/responses/private-response")

    assert result.status_code == 200
    assert result.headers["content-encoding"] == content_encoding
    assert result.content == body
    observed_metrics.assert_request("openai_responses", True, outcome, first_output_s)


@pytest.mark.parametrize(
    "frame_end",
    [pytest.param(b"\r\n\r\n", id="crlf"), pytest.param(b"\n\r\n", id="mixed")],
)
async def test_provider_passthrough_observes_fragmented_sse_frames(observed_metrics, frame_end):
    output_lines = [b"event: response.output_text.delta", b'data: {"delta":"first"}']
    completed = b"event: response.completed\r\ndata: {}\r\n\r\n"

    async def upstream():
        observed_metrics.clock.return_value = 101.0
        yield output_lines[0] + b"\r"
        yield b"\n" + output_lines[1][:8]
        yield output_lines[1][8:]
        observed_metrics.clock.return_value = 102.0
        for byte in frame_end:
            yield bytes([byte])
        observed_metrics.clock.return_value = 103.0
        yield memoryview(completed)

    response = StreamingResponse(upstream(), media_type="text/event-stream")
    transport = httpx.ASGITransport(app=InferenceRequestMetricsMiddleware(response))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.get(f"{WORKSPACE_PATH}/provider/private-provider/-/v1/responses/private-response")

    assert result.status_code == 200
    assert result.content == b"\r\n".join(output_lines) + frame_end + completed
    observed_metrics.assert_request("openai_responses", True, "success", first_output_s=2.0)


@pytest.mark.parametrize(
    "comment_chunks",
    [
        pytest.param((b": pi", b"ng\r", b"\n\r", b"\n"), id="split-keepalive"),
        pytest.param((b": ping\r\n",), id="comment-in-data-frame"),
        pytest.param((b": ping\r\n\r\n",), id="keepalive-before-data-in-same-chunk"),
    ],
)
async def test_provider_passthrough_ignores_crlf_comments_and_observes_data(observed_metrics, comment_chunks):
    output = b'event: response.output_text.delta\r\ndata: {"delta":"first"}\r\n\r\n'
    completed = b"event: response.completed\r\ndata: {}\r\n\r\n"
    chunks = (*comment_chunks[:-1], comment_chunks[-1] + output + completed)

    async def upstream():
        for elapsed, chunk in enumerate(chunks, start=1):
            observed_metrics.clock.return_value = 100.0 + elapsed
            yield chunk

    response = StreamingResponse(upstream(), media_type="text/event-stream")
    transport = httpx.ASGITransport(app=InferenceRequestMetricsMiddleware(response))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.get(f"{WORKSPACE_PATH}/provider/private-provider/-/v1/responses/private-response")

    assert result.status_code == 200
    assert result.content == b"".join(chunks)
    observed_metrics.assert_request("openai_responses", True, "success", first_output_s=len(chunks))


@pytest.mark.parametrize("split_delimiter", [False, True], ids=["one-chunk", "split-delimiter"])
async def test_provider_passthrough_observes_mixed_sse_event_burst(observed_metrics, split_delimiter):
    keepalive = b": starting\r\n\r\n"
    output = b'data: {"type":"response.output_text.delta","delta":"first"}\r\n\r\n'
    tail = b': ping\r\rdata: {"type":"response.in_progress"}\n\r\ndata: {"type":"response.completed"}\n\n'
    burst = (output[:-3], output[-3:] + tail) if split_delimiter else (output + tail,)

    async def upstream():
        for elapsed, chunk in enumerate((keepalive, *burst), start=1):
            observed_metrics.clock.return_value = 100.0 + elapsed
            yield chunk

    response = StreamingResponse(upstream(), media_type="text/event-stream")
    transport = httpx.ASGITransport(app=InferenceRequestMetricsMiddleware(response))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.get(f"{WORKSPACE_PATH}/provider/private-provider/-/v1/responses/private-response")

    assert result.status_code == 200
    assert result.content == keepalive + output + tail
    observed_metrics.assert_request("openai_responses", True, "success", first_output_s=1.0 + len(burst))


@pytest.mark.parametrize(
    ("extra_bytes", "first_output"),
    [(0, 1.0), (1, None), (8192, None)],
    ids=["at-limit", "over-limit", "two-extra-chunks-before-delimiter"],
)
async def test_provider_passthrough_observes_error_after_fragmented_sse_at_size_limit(
    observed_metrics, extra_bytes, first_output
):
    prefix = b'event: response.output_text.delta\r\ndata: {"delta":"'
    frame = prefix + b"x" * (256 * 1024 - len(prefix) - 2 + extra_bytes) + b'"}'
    error = b'event: error\r\ndata: {"message":"provider failed"}\r\n\r\n'

    async def upstream():
        observed_metrics.clock.return_value = 101.0
        for start in range(0, len(frame), 4096):
            yield frame[start : start + 4096]
        yield b"\r\n"
        yield b"\r"
        observed_metrics.clock.return_value = 102.0
        yield b"\n" + error

    response = StreamingResponse(upstream(), media_type="text/event-stream")
    transport = httpx.ASGITransport(app=InferenceRequestMetricsMiddleware(response))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.get(f"{WORKSPACE_PATH}/provider/private-provider/-/v1/responses/private-response")

    assert result.status_code == 200
    assert result.content == frame + b"\r\n\r\n" + error
    observed_metrics.assert_request("openai_responses", True, "stream_error", first_output)


@pytest.mark.parametrize(
    ("terminal", "outcome"),
    [
        pytest.param(b"event: response.completed\n\n", "incomplete", id="event-only"),
        pytest.param(b": ping\r\nevent: response.completed\r\n\r\n", "incomplete", id="event-with-comment"),
        pytest.param(b"event: response.completed\ndata: {}\n\n", "success", id="event-with-data"),
    ],
)
async def test_provider_passthrough_requires_data_to_observe_named_completion(observed_metrics, terminal, outcome):
    output = b'event: response.output_text.delta\ndata: {"delta":"first"}\n\n'

    async def upstream():
        observed_metrics.clock.return_value = 101.0
        yield output
        yield terminal

    response = StreamingResponse(upstream(), media_type="text/event-stream")
    transport = httpx.ASGITransport(app=InferenceRequestMetricsMiddleware(response))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.get(f"{WORKSPACE_PATH}/provider/private-provider/-/v1/responses/private-response")

    assert result.status_code == 200
    assert result.content == output + terminal
    observed_metrics.assert_request("openai_responses", True, outcome, first_output_s=1.0)


async def test_provider_passthrough_does_not_count_raw_done_as_completion(observed_metrics):
    response = Response(b"data: [DONE]\n\n", media_type="text/event-stream")
    transport = httpx.ASGITransport(app=InferenceRequestMetricsMiddleware(response))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.post(f"{WORKSPACE_PATH}/provider/private-provider/-/v1/chat/completions")

    assert result.status_code == 200
    assert result.content == b"data: [DONE]\n\n"
    observed_metrics.assert_request("openai_chat", True, "incomplete")


@pytest.mark.parametrize(
    ("bytes_past_budget", "outcome"),
    [(0, "stream_error"), (1, "unobserved")],
    ids=["error-within-budget", "error-crosses-budget"],
)
@pytest.mark.parametrize("split_at_budget", [False, True], ids=["bundled", "split"])
async def test_generic_sse_budget_preserves_response_bytes(
    observed_metrics, bytes_past_budget, outcome, split_at_budget
):
    budget = 256 * 1024
    keepalive = b": ping\r\n\r\n"
    error = b"event: error\ndata: {}\n\n"
    padding_size = budget - len(keepalive) - len(error) + bytes_past_budget
    padding = b":" + b" " * (padding_size - 3) + b"\n\n"
    body = keepalive + padding + error + b": final keepalive\n\n"
    if split_at_budget:
        chunks = (keepalive, body[len(keepalive) : budget], body[budget:])
    else:
        chunks = (keepalive, body[len(keepalive) :])

    async def upstream():
        for chunk in chunks:
            yield chunk

    response = StreamingResponse(upstream(), media_type="text/event-stream", headers={"x-provider": "test"})
    transport = httpx.ASGITransport(app=InferenceRequestMetricsMiddleware(response))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.post(GENERIC_PATH)

    assert result.status_code == 200
    assert result.headers["content-type"].split(";", 1)[0] == "text/event-stream"
    assert result.headers["x-provider"] == "test"
    assert result.content == body
    observed_metrics.assert_request("other", True, outcome)


@pytest.mark.parametrize(
    ("terminal", "bytes_past_budget", "outcome"),
    [
        pytest.param({"choices": [{"finish_reason": "stop"}]}, 0, "success", id="completion-at-limit"),
        pytest.param({"choices": [{"finish_reason": "stop"}]}, 1, "unobserved", id="completion-crosses-limit"),
        pytest.param({"error": {"message": "provider failed"}}, 0, "stream_error", id="error-at-limit"),
        pytest.param({"error": {"message": "provider failed"}}, 1, "unobserved", id="error-crosses-limit"),
    ],
)
@pytest.mark.parametrize("use_caller_context", [False, True], ids=["standalone", "platform-caller-context"])
async def test_raw_provider_sse_with_known_operation_observes_only_budgeted_bytes(
    observed_metrics,
    app,
    model_cache,
    mock_proxy_response,
    monkeypatch,
    terminal,
    bytes_past_budget,
    outcome,
    use_caller_context,
):
    output = sse_frame(FIRST_CHAT_OUTPUT)
    terminal_frame = sse_frame(terminal)
    padding_size = 256 * 1024 - len(output) - len(terminal_frame) + bytes_past_budget
    keepalive = b":" + b" " * (padding_size - 3) + b"\n\n"
    body = output + keepalive + terminal_frame

    async def upstream():
        observed_metrics.clock.return_value = 102.0
        yield output
        for offset in range(0, len(keepalive), 4096):
            yield keepalive[offset : offset + 4096]
        yield terminal_frame

    mock_proxy_response.headers = CIMultiDictProxy(CIMultiDict({"content-type": "text/event-stream"}))
    mock_proxy_response.content.iter_chunked = Mock(return_value=upstream())
    path = "/v2/workspaces/default/provider/ollama/-/v1/chat/completions"
    headers = {}
    if use_caller_context:
        router = model_cache.get_from_provider("default", "tot")
        assert router is not None and router.secret_value is not None
        router.model_provider.calls_back_as_caller = True
        seal = caller_context.CallerContextSeal(bytes(range(32)))
        monkeypatch.setattr(caller_context, "_seal", seal)
        monkeypatch.setattr(dependencies, "_MODEL_CACHE", model_cache)
        headers = {
            "Authorization": f"Bearer {router.secret_value}",
            caller_context.CALLER_CONTEXT_HEADER: seal.seal("default/tot", "trial-token"),
        }
        prefix = "/apis/inference-gateway"
        platform_app = FastAPI()
        platform_app.dependency_overrides.update(app.dependency_overrides)
        platform_app.include_router(app.router, prefix=prefix)
        InferenceGatewayService().configure_app(platform_app)
        app = platform_app
        path = prefix + path

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.post(path, headers=headers)

    assert result.status_code == 200
    assert result.headers["content-type"].split(";", 1)[0] == "text/event-stream"
    assert result.content == body
    observed_metrics.assert_request("openai_chat", True, outcome, first_output_s=2.0)


@pytest.mark.parametrize("send_fails", [False, True], ids=["late-provider-error", "caller-disconnect"])
async def test_typed_gateway_observes_output_only_after_relay_delivers_it(observed_metrics, send_fails):
    output_frame = {"choices": [{"delta": {"content": "x" * (8 * 1024)}}]}
    error_frame = {"error": {"message": "provider failed"}}

    async def upstream():
        yield output_frame
        yield error_frame

    response = await stream_response_result(upstream(), 200, {}, named_events=False, observe_parsed_events=True)

    async def passthrough(request: Request, call_next: RequestResponseEndpoint) -> Response:
        return await call_next(request)

    gateway = InferenceRequestMetricsMiddleware(BaseHTTPMiddleware(response, dispatch=passthrough))
    scope = {"type": "http", "method": "POST", "path": CHAT_PATH, "asgi": {"spec_version": "2.4"}}
    delivered = []

    async def receive():
        await asyncio.Future()

    async def send(message: Message):
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            return
        if send_fails:
            raise OSError("client disconnected before receiving output")
        observed_metrics.clock.return_value = 103.0 if not delivered else 107.0
        delivered.append(message.get("body", b""))

    async with asyncio.timeout(2):
        if send_fails:
            with pytest.raises(OSError, match="client disconnected"):
                await gateway(scope, receive, send)
        else:
            await gateway(scope, receive, send)

    if send_fails:
        assert not delivered
        observed_metrics.assert_request("openai_chat", True, "cancelled")
    else:
        assert b"".join(delivered) == sse_frame(output_frame) + sse_frame(error_frame) + b"data: [DONE]\n\n"
        observed_metrics.assert_request("openai_chat", True, "stream_error", first_output_s=3.0)


@pytest.mark.parametrize("extra_bytes", [0, 1], ids=["at-limit", "over-limit"])
def test_real_gateway_preserves_typed_stream_wire_bytes_at_observation_limit(
    observed_metrics, client, mock_proxy_response, extra_bytes
):
    chunk = {"choices": [{"delta": {"content": ""}, "finish_reason": "stop"}]}
    wire_overhead = len(sse_frame(chunk)) - 2
    chunk["choices"][0]["delta"]["content"] = "x" * (256 * 1024 - wire_overhead + extra_bytes)
    wire = sse_frame(chunk)

    async def upstream():
        observed_metrics.clock.return_value = 102.0
        yield wire

    set_upstream_sse(mock_proxy_response, upstream())
    response = client.post(CHAT_PATH, json={"model": MODEL, "stream": True, "messages": CHAT_MESSAGES})

    assert response.status_code == 200
    assert response.content == wire + b"data: [DONE]\n\n"
    if extra_bytes:
        observed_metrics.assert_request("openai_chat", True, "unobserved")
    else:
        observed_metrics.assert_request("openai_chat", True, "success", first_output_s=2.0)


@pytest.mark.parametrize("asgi_version", ["2.3", "2.4"])
async def test_stream_disconnect_records_one_cancelled_outcome(observed_metrics, asgi_version):
    first_frame_sent = asyncio.Event()

    async def upstream():
        observed_metrics.clock.return_value = 102.0
        yield sse_frame(FIRST_CHAT_OUTPUT)
        if asgi_version == "2.3":
            await asyncio.Future()
        yield sse_frame({"choices": [{"delta": {"content": "never sent"}}]})

    response = StreamingResponse(upstream(), media_type="text/event-stream")
    app = InferenceRequestMetricsMiddleware(response)
    scope = {"type": "http", "method": "POST", "path": CHAT_PATH, "asgi": {"spec_version": asgi_version}}

    async def receive() -> Message:
        await first_frame_sent.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            assert message["status"] == 200
        elif first_frame_sent.is_set():
            raise OSError("client disconnected")
        else:
            assert message["body"] == sse_frame(FIRST_CHAT_OUTPUT)
            first_frame_sent.set()

    async with asyncio.timeout(2):
        if asgi_version == "2.4":
            with pytest.raises(ClientDisconnect):
                await app(scope, receive, send)
        else:
            await app(scope, receive, send)

    assert first_frame_sent.is_set()
    observed_metrics.assert_request("openai_chat", True, "cancelled", first_output_s=2.0)


async def test_relay_cannot_complete_a_stream_after_the_caller_disconnects(observed_metrics):
    first_frame_sent = asyncio.Event()
    caller_disconnected = asyncio.Event()
    delivered: list[Message] = []
    first_frame = sse_frame(FIRST_CHAT_OUTPUT)

    async def upstream():
        yield first_frame
        await asyncio.Future()

    async def passthrough(request: Request, call_next: RequestResponseEndpoint) -> Response:
        return await call_next(request)

    response = StreamingResponse(upstream(), media_type="text/event-stream")
    app = InferenceRequestMetricsMiddleware(BaseHTTPMiddleware(response, dispatch=passthrough))
    scope = {"type": "http", "method": "POST", "path": CHAT_PATH, "asgi": {"spec_version": "2.3"}}

    async def receive() -> Message:
        await first_frame_sent.wait()
        caller_disconnected.set()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        # Uvicorn's ASGI 2.3 send returns without writing after a caller close.
        if caller_disconnected.is_set():
            return
        delivered.append(message)
        if message["type"] == "http.response.body":
            observed_metrics.clock.return_value = 102.0
            first_frame_sent.set()

    async with asyncio.timeout(2):
        await app(scope, receive, send)

    assert delivered[0]["status"] == 200
    assert delivered[1:] == [{"type": "http.response.body", "body": first_frame, "more_body": True}]
    observed_metrics.assert_request("openai_chat", True, "cancelled", first_output_s=2.0)


@pytest.mark.parametrize(
    ("finished", "failed", "outcome"),
    [
        pytest.param(False, True, "stream_error", id="failure-before-finish"),
        pytest.param(True, True, "stream_error", id="failure-after-finish"),
        pytest.param(False, False, "incomplete", id="clean-eof-without-finish"),
        pytest.param(True, False, "success", id="clean-completion"),
    ],
)
async def test_relay_records_upstream_stream_failure_after_final_body(observed_metrics, finished, failed, outcome):
    output = sse_frame(FIRST_CHAT_OUTPUT)
    finish = sse_frame({"choices": [{"finish_reason": "stop"}]})
    error = aiohttp.ClientPayloadError("upstream body ended early")

    async def upstream():
        yield output
        if finished:
            yield finish
        if failed:
            raise error

    async def passthrough(request: Request, call_next: RequestResponseEndpoint) -> Response:
        return await call_next(request)

    response = StreamingResponse(upstream(), media_type="text/event-stream")
    app = InferenceRequestMetricsMiddleware(BaseHTTPMiddleware(response, dispatch=passthrough))
    scope = {"type": "http", "method": "POST", "path": CHAT_PATH, "asgi": {"spec_version": "2.4"}}
    delivered: list[Message] = []

    async def receive() -> Message:
        await asyncio.Future()

    async def send(message: Message) -> None:
        delivered.append(message)
        if message.get("body") == output:
            observed_metrics.clock.return_value = 102.0

    async with asyncio.timeout(2):
        if failed:
            with pytest.raises(aiohttp.ClientPayloadError) as exc_info:
                await app(scope, receive, send)
            assert exc_info.value is error
        else:
            await app(scope, receive, send)

    assert delivered[0]["status"] == 200
    assert delivered[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
    assert b"".join(message.get("body", b"") for message in delivered[1:]) == output + (finish if finished else b"")
    observed_metrics.assert_request("openai_chat", True, outcome, first_output_s=2.0)


@pytest.mark.parametrize("outcome", ["stream_error", "cancelled"])
async def test_generic_sse_budget_preserves_transport_outcomes(observed_metrics, outcome):
    keepalive = b": " + b"x" * (256 * 1024) + b"\n\n"
    tail = b": last frame\n\n"
    error = aiohttp.ClientPayloadError("upstream body ended early")

    async def upstream():
        yield keepalive
        if outcome == "stream_error":
            raise error
        yield tail

    async def passthrough(request: Request, call_next: RequestResponseEndpoint) -> Response:
        return await call_next(request)

    response = StreamingResponse(upstream(), media_type="text/event-stream")
    app = InferenceRequestMetricsMiddleware(BaseHTTPMiddleware(response, dispatch=passthrough))
    scope = {"type": "http", "method": "POST", "path": GENERIC_PATH, "asgi": {"spec_version": "2.4"}}
    delivered: list[Message] = []

    async def receive() -> Message:
        await asyncio.Future()

    async def send(message: Message) -> None:
        if message.get("body") == tail:
            raise OSError("client disconnected")
        delivered.append(message)

    async with asyncio.timeout(2):
        if outcome == "stream_error":
            with pytest.raises(aiohttp.ClientPayloadError) as exc_info:
                await app(scope, receive, send)
            assert exc_info.value is error
        else:
            with pytest.raises(OSError, match="client disconnected"):
                await app(scope, receive, send)

    assert delivered[0]["status"] == 200
    assert b"".join(message["body"] for message in delivered[1:]) == keepalive
    observed_metrics.assert_request("other", True, outcome)


@pytest.mark.parametrize(
    ("status", "outcome"),
    [(200, "success"), (307, "redirect"), (403, "client_error"), (424, "server_error"), (429, "rate_limited")],
)
async def test_prefixed_gateway_proxy_routes_use_bounded_attributes_and_skip_other_services(
    observed_metrics, status, outcome
):
    prefix = "/apis/inference-gateway"
    app = FastAPI()
    InferenceGatewayService().configure_app(app)

    @app.post("/{path:path}")
    async def downstream() -> Response:
        observed_metrics.clock.return_value = 104.0
        return Response(b"provider reply", status_code=status)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for unrelated in (
            CHAT_PATH,
            f"/apis/another-service{CHAT_PATH}",
            f"/apis/inference-gateway-other{CHAT_PATH}",
            f"{prefix}/health/ready",
        ):
            assert (await client.post(unrelated)).status_code == status
        observed_metrics.clock.return_value = 100.0
        assert (
            await client.post(
                f"{prefix}{WORKSPACE_PATH}/provider/private-provider/-/custom/private-operation",
                params={"private": "not-a-metric-attribute"},
            )
        ).status_code == status

    observed_metrics.assert_request("other", False, outcome, first_output_s=4.0 if status == 200 else None)
