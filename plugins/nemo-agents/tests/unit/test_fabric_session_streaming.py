# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from nemo_agents_plugin.fabric.runtime import FabricRuntimeResult, FabricRuntimeStream, StreamingMethod
from nemo_agents_plugin.fabric.session_streaming import iter_fabric_session_events


class _FakeStream(FabricRuntimeStream):
    def __init__(
        self,
        records: list[dict[str, Any]],
        *,
        result: FabricRuntimeResult | None = None,
        streaming_method: StreamingMethod = StreamingMethod.RELAY,
    ) -> None:
        super().__init__(stream=None, streaming_method=streaming_method)
        self._records = records
        self._result = result or FabricRuntimeResult(status="succeeded", response="done")

    async def records(self) -> AsyncIterator[dict[str, Any]]:
        for record in self._records:
            yield record

    async def result(self) -> FabricRuntimeResult:
        return self._result


def _tool_scope(phase: str, **extra: Any) -> dict[str, Any]:
    return {"kind": "scope", "scope_category": phase, "category": "tool", "name": "add", "uuid": "t1", **extra}


async def _events(stream: FabricRuntimeStream) -> list[dict[str, Any]]:
    return [
        event.model_dump(exclude_none=True)
        async for event in iter_fabric_session_events(stream, run_id="r1", message_id="m1")
    ]


@pytest.mark.asyncio
async def test_relay_run_yields_tool_calls_reasoning_and_text_between_run_bounds() -> None:
    stream = _FakeStream(
        [
            _tool_scope("start"),
            _tool_scope("end"),
            {
                "kind": "scope",
                "scope_category": "end",
                "category": "llm",
                "name": "model",
                "data": {"role": "assistant", "content": "3", "reasoning_content": "added"},
            },
        ]
    )

    assert await _events(stream) == [
        {"type": "run.started", "run_id": "r1"},
        {"type": "tool_call.start", "tool_call_id": "t1", "name": "add", "status": "running"},
        {"type": "tool_call.end", "tool_call_id": "t1", "name": "add", "status": "succeeded"},
        {"type": "reasoning.delta", "message_id": "m1", "delta": "added"},
        {"type": "text.start", "message_id": "m1"},
        {"type": "text.delta", "message_id": "m1", "delta": "3"},
        {"type": "text.end", "message_id": "m1"},
        {"type": "run.finished", "run_id": "r1"},
    ]


@pytest.mark.asyncio
async def test_model_steps_become_step_events() -> None:
    llm = {"kind": "scope", "category": "llm", "name": "gpt", "uuid": "s1"}
    stream = _FakeStream(
        [{**llm, "scope_category": "start"}, {**llm, "scope_category": "end", "data": {}}],
        result=FabricRuntimeResult(status="succeeded", response=""),
    )

    assert [event["type"] for event in await _events(stream)] == [
        "run.started",
        "step.started",
        "step.finished",
        "run.finished",
    ]


@pytest.mark.asyncio
async def test_native_openai_chunks_yield_text_and_reasoning_without_tool_calls() -> None:
    stream = _FakeStream(
        [
            {"choices": [{"delta": {"role": "assistant", "reasoning_content": "hmm"}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]}}]},
            {"choices": [{"delta": {"content": "hi"}}]},
            {"choices": [], "usage": {"total_tokens": 3}},
        ],
        streaming_method=StreamingMethod.OPENAI,
    )

    assert [event["type"] for event in await _events(stream)] == [
        "run.started",
        "reasoning.delta",
        "text.start",
        "text.delta",
        "text.end",
        "run.finished",
    ]


@pytest.mark.parametrize("streaming_method", [StreamingMethod.RELAY, StreamingMethod.OPENAI])
@pytest.mark.asyncio
async def test_failed_run_closes_text_and_ends_with_run_error(streaming_method: StreamingMethod) -> None:
    chunk = {"choices": [{"delta": {"content": "partial"}}]}
    stream = _FakeStream(
        [{"data": chunk} if streaming_method is StreamingMethod.RELAY else chunk],
        result=FabricRuntimeResult(status="failed", error={"code": "timeout", "message": "too slow"}),
        streaming_method=streaming_method,
    )

    assert (await _events(stream))[-2:] == [
        {"type": "text.end", "message_id": "m1"},
        {"type": "run.error", "run_id": "r1", "message": "too slow", "code": "timeout"},
    ]


@pytest.mark.asyncio
async def test_buffered_run_yields_the_terminal_response() -> None:
    stream = _FakeStream([], streaming_method=StreamingMethod.BUFFERED)

    assert [event for event in await _events(stream) if event["type"] == "text.delta"] == [
        {"type": "text.delta", "message_id": "m1", "delta": "done"}
    ]
