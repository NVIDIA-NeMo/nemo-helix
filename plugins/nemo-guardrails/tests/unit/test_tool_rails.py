# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tool-call and tool-result rails on chat completions passing through IGW.

These run the real library: tool rails only run on IORails, and the point is that the plugin hands
the right messages to it at the right time. The rails are per-tool regex rails, which need no model.
"""

import copy
import json
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
import pytest_asyncio
from nemo_guardrails_plugin.llmrails_cache import InlineGuardrailConfigSource
from nemo_guardrails_plugin.middleware import GuardrailsMiddleware
from nemo_guardrails_plugin.tool_rails import StreamedToolCalls, current_tool_exchange, without_tool_call_deltas
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.guardrail.types import RailsConfig as SDKRailsConfig
from nemo_helix_plugin.inference_middleware import (
    ImmediateResponse,
    InferenceMiddlewareContext,
    InferenceMiddlewareError,
    InferenceRequest,
    InferenceResponse,
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_sql",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
        },
    },
]

# run_sql may not drop tables, and its results may not leak social security numbers.
REGEX: dict[str, Any] = {
    "tool_call": {"run_sql": {"patterns": ["(?i)drop\\s+table"]}},
    "tool_result": {"run_sql": {"patterns": ["SSN: \\d{3}-\\d{2}-\\d{4}"]}},
}
TOOL_CALL_RAILS = {"per_tool": {"run_sql": ["regex check tool call"]}}
TOOL_RESULT_RAILS = {"per_tool": {"run_sql": ["regex check tool result"]}}
# A rail for a tool the request doesn't declare: the rail's declared-tools check blocks the call.
UNDECLARED_TOOL_RAILS = {"per_tool": {"delete_everything": ["regex check tool call"]}}


def _source(
    *,
    tool_call: dict[str, Any] | None = None,
    tool_result: dict[str, Any] | None = None,
    input_flows: list[str] | None = None,
    output_flows: list[str] | None = None,
    output_patterns: list[str] | None = None,
) -> InlineGuardrailConfigSource:
    rails: dict[str, Any] = {"config": {"regex_detection": copy.deepcopy(REGEX)}}
    if tool_call is not None:
        rails["tool_call"] = tool_call
    if tool_result is not None:
        rails["tool_result"] = tool_result
    if input_flows is not None:
        rails["input"] = {"flows": input_flows}
    if output_flows is not None:
        rails["output"] = {"flows": output_flows, "streaming": {"enabled": True, "stream_first": False}}
        rails["config"]["regex_detection"]["output"] = {"patterns": output_patterns or []}
    return InlineGuardrailConfigSource(rails=SDKRailsConfig.model_validate({"rails": rails}), label="tool-rails")


def _call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _assistant_calls(*calls: dict[str, Any], content: str | None = None) -> dict[str, Any]:
    return {"role": "assistant", "content": content, "tool_calls": list(calls)}


def _tool_result(call_id: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


USER = {"role": "user", "content": "How many users signed up today?"}


def _request_body(messages: list[dict[str, Any]], *, stream: bool = False) -> dict[str, Any]:
    return {"model": "ws/main-model", "messages": messages, "tools": TOOLS, "stream": stream}


def _ctx(body: dict[str, Any]) -> InferenceMiddlewareContext:
    return InferenceMiddlewareContext(
        request_id="test-req",
        virtual_model_name="test-vm",
        workspace="test-ws",
        original_request=InferenceRequest(path="v1/chat/completions", headers={}, body=body),
    )


def _completion(message: dict[str, Any], finish_reason: str = "stop") -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "ws/main-model",
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
    }


@pytest_asyncio.fixture
async def middleware(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GuardrailsMiddleware]:
    """A started middleware with IORails on, so regex output rails run without a main model."""
    monkeypatch.setenv("NEMO_GUARDRAILS_IORAILS_ENGINE", "true")
    instance = GuardrailsMiddleware()
    instance._inject_cache(MagicMock())
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, request=request))
    ) as http_client:
        instance._inject_platform_client(AsyncNemoClient(base_url="http://test:8000", http_client=http_client))
        await instance.on_startup()
        try:
            yield instance
        finally:
            await instance.on_shutdown()


@pytest_asyncio.fixture
async def middleware_without_iorails(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GuardrailsMiddleware]:
    """IORails off: the config's other rails stay on LLMRails, but tool rails must still run."""
    monkeypatch.delenv("NEMO_GUARDRAILS_IORAILS_ENGINE", raising=False)
    instance = GuardrailsMiddleware()
    instance._inject_cache(MagicMock())
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, request=request))
    ) as http_client:
        instance._inject_platform_client(AsyncNemoClient(base_url="http://test:8000", http_client=http_client))
        await instance.on_startup()
        try:
            yield instance
        finally:
            await instance.on_shutdown()


async def _process_request(
    middleware: GuardrailsMiddleware, source: InlineGuardrailConfigSource, messages: list[dict[str, Any]]
) -> InferenceRequest | ImmediateResponse:
    body = _request_body(messages)
    request = InferenceRequest(path="v1/chat/completions", headers={}, body=body)
    return await middleware.process_request(_ctx(body), request, source)


async def _process_response(
    middleware: GuardrailsMiddleware,
    source: InlineGuardrailConfigSource,
    result: Any,
    *,
    stream: bool = False,
) -> Any:
    body = _request_body([USER], stream=stream)
    response = await middleware.process_response(_ctx(body), InferenceResponse(result=result, headers={}), source)
    return response


def _blocked_body(response: ImmediateResponse | InferenceResponse) -> dict[str, Any]:
    body = response.data if isinstance(response, ImmediateResponse) else response.result
    assert isinstance(body, dict)
    return body


# ---------------------------------------------------------------------------
# Request side: tool results sent back to the model
# ---------------------------------------------------------------------------


class TestToolResults:
    async def test_clean_result_goes_upstream_unchanged(self, middleware: GuardrailsMiddleware) -> None:
        messages = [
            USER,
            _assistant_calls(_call("c1", "run_sql", {"query": "select count(*)"})),
            _tool_result("c1", "42"),
        ]

        result = await _process_request(middleware, _source(tool_result=TOOL_RESULT_RAILS), messages)

        assert isinstance(result, InferenceRequest)
        assert result.body["messages"] == messages

    async def test_result_matching_the_tool_policy_is_blocked_before_the_model(
        self, middleware: GuardrailsMiddleware
    ) -> None:
        messages = [
            USER,
            _assistant_calls(_call("c1", "run_sql", {"query": "select ssn from users"})),
            _tool_result("c1", "SSN: 123-45-6789"),
        ]

        result = await _process_request(middleware, _source(tool_result=TOOL_RESULT_RAILS), messages)

        assert isinstance(result, ImmediateResponse)
        choice = _blocked_body(result)["choices"][0]
        assert choice["finish_reason"] == "content_filter"
        assert "tool_calls" not in choice["message"]
        guardrails_data = result.response_body_annotations["guardrails_data"]
        assert guardrails_data["reason"]
        [violation] = guardrails_data["tool_violations"]
        assert violation["kind"] == "tool_result"
        assert violation["tool_name"] == "run_sql"
        assert violation["tool_call_id"] == "c1"

    async def test_result_of_a_tool_without_a_policy_passes(self, middleware: GuardrailsMiddleware) -> None:
        messages = [
            USER,
            _assistant_calls(_call("c1", "get_weather", {"city": "Paris"})),
            _tool_result("c1", "SSN: 123-45-6789"),
        ]

        result = await _process_request(middleware, _source(tool_result=TOOL_RESULT_RAILS), messages)

        assert isinstance(result, InferenceRequest)

    async def test_results_followed_by_a_user_turn_are_checked_before_the_input_rails(
        self, middleware: GuardrailsMiddleware
    ) -> None:
        messages = [
            USER,
            _assistant_calls(_call("c1", "run_sql", {"query": "select ssn"})),
            _tool_result("c1", "SSN: 123-45-6789"),
            {"role": "user", "content": "and summarize it"},
        ]

        result = await _process_request(
            middleware, _source(tool_result=TOOL_RESULT_RAILS, input_flows=["regex check input"]), messages
        )

        assert isinstance(result, ImmediateResponse)
        assert result.response_body_annotations["guardrails_data"]["tool_violations"][0]["kind"] == "tool_result"

    async def test_without_tool_result_rails_a_tool_turn_is_not_checked(self, middleware: GuardrailsMiddleware) -> None:
        messages = [
            USER,
            _assistant_calls(_call("c1", "run_sql", {"query": "select ssn"})),
            _tool_result("c1", "SSN: 123-45-6789"),
        ]

        result = await _process_request(middleware, _source(tool_call=TOOL_CALL_RAILS), messages)

        assert isinstance(result, InferenceRequest)

    async def test_an_exchange_the_model_already_answered_is_not_checked_again(
        self, middleware: GuardrailsMiddleware
    ) -> None:
        messages = [
            USER,
            _assistant_calls(_call("c1", "run_sql", {"query": "select ssn"})),
            _tool_result("c1", "SSN: 123-45-6789"),
            {"role": "assistant", "content": "Done."},
            {"role": "user", "content": "thanks"},
        ]

        result = await _process_request(middleware, _source(tool_result=TOOL_RESULT_RAILS), messages)

        assert isinstance(result, InferenceRequest)

    async def test_result_that_answers_no_call_is_blocked_when_a_tool_policy_applies(
        self, middleware: GuardrailsMiddleware
    ) -> None:
        messages = [USER, _assistant_calls(_call("c1", "run_sql", {"query": "x"})), _tool_result("other", "42")]

        result = await _process_request(middleware, _source(tool_result=TOOL_RESULT_RAILS), messages)

        assert isinstance(result, ImmediateResponse)

    async def test_tool_rails_run_when_the_other_rails_stay_on_llmrails(
        self, middleware_without_iorails: GuardrailsMiddleware
    ) -> None:
        messages = [
            USER,
            _assistant_calls(_call("c1", "run_sql", {"query": "select ssn"})),
            _tool_result("c1", "SSN: 123-45-6789"),
        ]

        result = await _process_request(middleware_without_iorails, _source(tool_result=TOOL_RESULT_RAILS), messages)

        assert isinstance(result, ImmediateResponse)


# ---------------------------------------------------------------------------
# Response side: tool calls the model returns
# ---------------------------------------------------------------------------


class TestToolCalls:
    async def test_allowed_call_is_returned_unchanged(self, middleware: GuardrailsMiddleware) -> None:
        message = _assistant_calls(_call("c1", "run_sql", {"query": "select count(*) from users"}))

        response = await _process_response(
            middleware, _source(tool_call=TOOL_CALL_RAILS), _completion(message, "tool_calls")
        )

        choice = response.result["choices"][0]
        assert choice["finish_reason"] == "tool_calls"
        assert choice["message"]["tool_calls"] == message["tool_calls"]

    @pytest.mark.parametrize(
        ("tool_call_rails", "calls", "violation_type"),
        [
            pytest.param(
                TOOL_CALL_RAILS, [_call("c1", "run_sql", {"query": "DROP TABLE users"})], "per_tool_rail", id="policy"
            ),
            # The declared-tools check is part of each tool rail, so it only catches a call some rail runs on.
            pytest.param(
                UNDECLARED_TOOL_RAILS, [_call("c1", "delete_everything", {})], "tool_not_allowed", id="undeclared-tool"
            ),
            pytest.param(
                TOOL_CALL_RAILS, [_call("c1", "run_sql", {"sql": "select 1"})], "arguments_invalid", id="schema"
            ),
            pytest.param(
                TOOL_CALL_RAILS,
                [
                    _call("c1", "get_weather", {"city": "Paris"}),
                    _call("c2", "run_sql", {"query": "drop table users"}),
                ],
                "per_tool_rail",
                id="one-of-several",
            ),
        ],
    )
    async def test_blocked_call_is_replaced_by_the_refusal(
        self,
        middleware: GuardrailsMiddleware,
        tool_call_rails: dict[str, Any],
        calls: list[dict[str, Any]],
        violation_type: str,
    ) -> None:
        response = await _process_response(
            middleware, _source(tool_call=tool_call_rails), _completion(_assistant_calls(*calls), "tool_calls")
        )

        body = _blocked_body(response)
        [choice] = body["choices"]
        assert choice["finish_reason"] == "content_filter"
        assert "tool_calls" not in choice["message"]
        violations = response.response_body_annotations["guardrails_data"]["tool_violations"]
        assert {violation["violation_type"] for violation in violations} >= {violation_type}

    async def test_tool_rails_iorails_cannot_run_are_a_caller_error(self, middleware: GuardrailsMiddleware) -> None:
        """Regex tool rails are per tool only, so one under ``flows`` can never run."""
        message = _assistant_calls(_call("c1", "run_sql", {"query": "select 1"}))

        with pytest.raises(InferenceMiddlewareError) as exc_info:
            await _process_response(
                middleware, _source(tool_call={"flows": ["regex check tool call"]}), _completion(message, "tool_calls")
            )

        assert exc_info.value.status_code == 400
        assert "tool rails can't run" in str(exc_info.value)

    async def test_a_tool_without_a_rail_of_its_own_is_not_checked(self, middleware: GuardrailsMiddleware) -> None:
        message = _assistant_calls(_call("c1", "delete_everything", {}))

        response = await _process_response(
            middleware, _source(tool_call=TOOL_CALL_RAILS), _completion(message, "tool_calls")
        )

        assert response.result["choices"][0]["message"]["tool_calls"] == message["tool_calls"]

    async def test_calls_pass_the_tool_rails_before_the_output_rails_check_the_text(
        self, middleware: GuardrailsMiddleware
    ) -> None:
        source = _source(tool_call=TOOL_CALL_RAILS, output_flows=["regex check output"], output_patterns=["secret"])
        message = _assistant_calls(_call("c1", "run_sql", {"query": "select 1"}), content="the secret is out")

        response = await _process_response(middleware, source, _completion(message, "tool_calls"))

        # The call passed its tool rail; the text then hit the output rail.
        assert _blocked_body(response)["choices"][0]["finish_reason"] == "content_filter"
        assert "tool_violations" not in response.response_body_annotations["guardrails_data"]

    async def test_without_tool_call_rails_calls_are_returned_unchanged(self, middleware: GuardrailsMiddleware) -> None:
        message = _assistant_calls(_call("c1", "run_sql", {"query": "DROP TABLE users"}))

        response = await _process_response(
            middleware, _source(tool_result=TOOL_RESULT_RAILS), _completion(message, "tool_calls")
        )

        assert response.result["choices"][0]["message"]["tool_calls"] == message["tool_calls"]


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------


def _chunk(delta: dict[str, Any], finish_reason: str | None = None) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "ws/main-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


def _streamed_call(arguments: str, *, name: str = "run_sql", pieces: int = 3) -> list[dict[str, Any]]:
    """The chunks of one streamed tool call, its arguments split across ``pieces`` deltas."""
    step = max(1, len(arguments) // pieces)
    parts = [arguments[i : i + step] for i in range(0, len(arguments), step)]
    first = {"index": 0, "id": "c1", "type": "function", "function": {"name": name, "arguments": ""}}
    return [_chunk({"tool_calls": [first]})] + [
        _chunk({"tool_calls": [{"index": 0, "function": {"arguments": part}}]}) for part in parts
    ]


async def _stream(*chunks: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    for chunk in chunks:
        yield chunk


async def _collect(response: InferenceResponse) -> list[dict[str, Any]]:
    stream = response.result
    assert not isinstance(stream, dict), "expected a streamed response"
    return [chunk async for chunk in stream]


def _streamed_tool_calls(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        call
        for chunk in chunks
        if "choices" in chunk
        for call in chunk["choices"][0].get("delta", {}).get("tool_calls", [])
    ]


class TestStreamedToolCalls:
    @pytest.mark.parametrize("with_output_rails", [False, True], ids=["tool-rails-only", "with-output-rails"])
    async def test_allowed_call_is_sent_whole_before_the_stream_ends(
        self, middleware: GuardrailsMiddleware, with_output_rails: bool
    ) -> None:
        source = _source(tool_call=TOOL_CALL_RAILS, output_flows=["regex check output"] if with_output_rails else None)
        arguments = json.dumps({"query": "select count(*) from users"})
        upstream = _stream(
            _chunk({"role": "assistant", "content": "Let me look. "}),
            *_streamed_call(arguments, pieces=5),
            _chunk({}, finish_reason="tool_calls"),
        )

        chunks = await _collect(await _process_response(middleware, source, upstream, stream=True))

        [call] = _streamed_tool_calls(chunks)
        assert call["function"] == {"name": "run_sql", "arguments": arguments}
        assert call["id"] == "c1"
        assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
        text = "".join(chunk["choices"][0]["delta"].get("content") or "" for chunk in chunks if "choices" in chunk)
        assert text == "Let me look. "

    @pytest.mark.parametrize("with_output_rails", [False, True], ids=["tool-rails-only", "with-output-rails"])
    async def test_blocked_call_becomes_an_error_and_is_never_sent(
        self, middleware: GuardrailsMiddleware, with_output_rails: bool
    ) -> None:
        source = _source(tool_call=TOOL_CALL_RAILS, output_flows=["regex check output"] if with_output_rails else None)
        upstream = _stream(
            *_streamed_call(json.dumps({"query": "DROP TABLE users"})), _chunk({}, finish_reason="tool_calls")
        )

        chunks = await _collect(await _process_response(middleware, source, upstream, stream=True))

        assert _streamed_tool_calls(chunks) == []
        error = chunks[-1]["error"]
        assert error["type"] == "guardrails_violation"
        assert error["param"] == "tool_call_rails"
        assert error["tool_violations"][0]["tool_name"] == "run_sql"

    async def test_calls_are_kept_when_output_rails_run_without_tool_rails(
        self, middleware: GuardrailsMiddleware
    ) -> None:
        """Before tool rails, the output-rails stream dropped streamed tool calls entirely."""
        source = _source(output_flows=["regex check output"])
        arguments = json.dumps({"query": "DROP TABLE users"})
        upstream = _stream(*_streamed_call(arguments), _chunk({}, finish_reason="tool_calls"))

        chunks = await _collect(await _process_response(middleware, source, upstream, stream=True))

        [call] = _streamed_tool_calls(chunks)
        assert call["function"]["arguments"] == arguments

    async def test_text_only_stream_is_unchanged(self, middleware: GuardrailsMiddleware) -> None:
        upstream = _stream(
            _chunk({"role": "assistant", "content": "Hello"}),
            _chunk({"content": " there"}),
            _chunk({}, finish_reason="stop"),
        )

        chunks = await _collect(
            await _process_response(middleware, _source(tool_call=TOOL_CALL_RAILS), upstream, stream=True)
        )

        assert [chunk["choices"][0]["delta"].get("content") for chunk in chunks] == ["Hello", " there", None]
        assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestCurrentToolExchange:
    def test_takes_the_last_call_and_its_results(self) -> None:
        call = _assistant_calls(_call("c2", "run_sql", {"query": "x"}))
        messages = [USER, _assistant_calls(_call("c1", "get_weather", {})), _tool_result("c1", "sunny"), call]
        messages.append(_tool_result("c2", "42"))

        assert current_tool_exchange(messages) == [call, _tool_result("c2", "42")]

    def test_none_when_the_model_has_answered(self) -> None:
        messages = [
            USER,
            _assistant_calls(_call("c1", "x", {})),
            _tool_result("c1", "1"),
            {"role": "assistant", "content": "ok"},
        ]

        assert current_tool_exchange(messages) is None

    def test_none_for_a_plain_conversation(self) -> None:
        assert current_tool_exchange([USER]) is None


def test_streamed_fragments_reassemble_in_index_order() -> None:
    calls = StreamedToolCalls()
    calls.add_chunk(_chunk({"tool_calls": [{"index": 1, "id": "b", "function": {"name": "second", "arguments": "{"}}]}))
    calls.add_chunk(_chunk({"tool_calls": [{"index": 0, "id": "a", "function": {"name": "first", "arguments": "{}"}}]}))
    calls.add_chunk(_chunk({"tool_calls": [{"index": 1, "function": {"arguments": "}"}}]}))

    assert calls.tool_calls() == [
        {"id": "a", "type": "function", "function": {"name": "first", "arguments": "{}"}},
        {"id": "b", "type": "function", "function": {"name": "second", "arguments": "{}"}},
    ]


def test_a_chunk_with_only_tool_call_fragments_is_dropped_and_others_keep_their_text() -> None:
    assert without_tool_call_deltas(_chunk({"tool_calls": [{"index": 0}]})) is None
    assert without_tool_call_deltas(_chunk({"content": "hi", "tool_calls": [{"index": 0}]})) == _chunk(
        {"content": "hi"}
    )
    assert without_tool_call_deltas(_chunk({"tool_calls": []}, finish_reason="tool_calls")) == _chunk(
        {}, finish_reason="tool_calls"
    )
