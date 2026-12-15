# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from nemo_agents_plugin.fabric.runtime import (
    FabricRuntimeResult,
    FabricRuntimeStartError,
    FabricRuntimeStream,
    FabricRuntimeTimeoutError,
)
from nemo_agents_plugin.fabric.serving_models import ChatCompletionStreamDelta, ExecutedToolStep
from nemo_agents_plugin.fabric.streaming import (
    FabricStreamResultError,
    StreamingMethod,
    extract_assistant_delta,
    extract_output_reasoning,
    iter_fabric_assistant_deltas,
    iter_fabric_chat_completion_sse,
    iter_openai_chat_completion_sse,
    resolve_streaming_method,
)
from nemo_fabric import FabricConfig, RunPlan


class _FakeFabricRuntimeStream(FabricRuntimeStream):
    """A Fabric runtime stream that replays scripted ATOF records and a terminal result."""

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
        self.result_awaited = False

    async def records(self) -> AsyncIterator[dict[str, Any]]:
        for record in self._records:
            yield record

    async def result(self) -> FabricRuntimeResult:
        self.result_awaited = True
        return self._result


async def _deltas() -> AsyncIterator[ChatCompletionStreamDelta]:
    yield ChatCompletionStreamDelta(content="hel")
    yield ChatCompletionStreamDelta(reasoning_content="think")
    yield ChatCompletionStreamDelta(content="lo")


def _event_payload(event: str) -> dict[str, Any]:
    assert event.startswith("data: ")
    assert event.endswith("\n\n")
    return json.loads(event.removeprefix("data: ").removesuffix("\n\n"))


@pytest.mark.asyncio
async def test_iter_openai_chat_completion_sse_frames_deltas() -> None:
    events = [
        event
        async for event in iter_openai_chat_completion_sse(
            completion_id="chatcmpl-test",
            deltas=_deltas(),
            model="test-model",
        )
    ]

    assert len(events) == 6
    assert events[-1] == "data: [DONE]\n\n"

    first_chunk = _event_payload(events[0])
    assert first_chunk["id"] == "chatcmpl-test"
    assert first_chunk["object"] == "chat.completion.chunk"
    assert first_chunk["model"] == "test-model"
    assert first_chunk["choices"] == [{"index": 0, "delta": {"role": "assistant"}}]

    second_chunk = _event_payload(events[1])
    assert second_chunk["choices"] == [{"index": 0, "delta": {"content": "hel"}}]

    third_chunk = _event_payload(events[2])
    assert third_chunk["choices"] == [{"index": 0, "delta": {"reasoning_content": "think"}}]

    fourth_chunk = _event_payload(events[3])
    assert fourth_chunk["choices"] == [{"index": 0, "delta": {"content": "lo"}}]

    terminal_chunk = _event_payload(events[4])
    assert terminal_chunk["choices"] == [{"index": 0, "delta": {}, "finish_reason": "stop"}]


@pytest.mark.asyncio
async def test_iter_fabric_chat_completion_sse_preserves_native_chunks() -> None:
    chunks = [
        {
            "id": "native-id",
            "object": "chat.completion.chunk",
            "model": "native-model",
            "created": 123,
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": "hello"}}],
        },
        {
            "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]}}],
        },
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"completion_tokens": 12, "prompt_tokens": 5, "total_tokens": 17}},
    ]
    stream = _FakeFabricRuntimeStream(chunks, streaming_method=StreamingMethod.OPENAI)

    events = [
        event
        async for event in iter_fabric_chat_completion_sse(stream, completion_id="platform-id", model="platform-model")
    ]

    assert [_event_payload(event) for event in events[:-1]] == chunks
    assert events[-1] == "data: [DONE]\n\n"
    assert stream.result_awaited


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (
            {"data": {"choices": [{"delta": {"content": "hel"}}]}},
            "hel",
        ),
        (
            {"data": {"choices": [{"delta": {"role": "assistant", "content": "assistant delta"}}]}},
            "assistant delta",
        ),
        (
            {"data": {"type": "agentMessage", "phase": "final_answer", "text": "done"}},
            "done",
        ),
        (
            {"payload": {"agent": {"messages": [{"role": "ai", "content": "deep result"}]}}},
            "deep result",
        ),
        (
            {"data": {"messages": [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]}},
            "hi",
        ),
        (
            {"data": {"role": "assistant", "content": [{"type": "text", "text": "hello"}]}},
            "hello",
        ),
        (
            {
                "kind": "scope",
                "scope_category": "end",
                "category": "llm",
                "name": "anthropic.messages",
                "data": {"role": "assistant", "content": [{"type": "text", "text": "llm text"}]},
            },
            "llm text",
        ),
    ],
)
def test_extract_assistant_delta_from_known_text_shapes(
    record: dict[str, object],
    expected: str,
) -> None:
    delta = extract_assistant_delta(record)

    assert delta is not None
    assert delta.content == expected


@pytest.mark.parametrize(
    "record",
    [
        {"kind": "scope", "scope_category": "start", "name": "request"},
        {"kind": "mark", "uuid": "mark-1", "parent_uuid": "scope-1"},
        {"payload": "lifecycle label"},
        {"data": {"role": "user", "content": "hello"}},
        {"data": {"type": "text_delta", "role": "user", "text": "user delta"}},
        {"data": {"choices": [{"delta": {"role": "user", "content": "user choice"}}]}},
        {"data": {"type": "toolCall", "text": "tool output"}},
        {
            "kind": "scope",
            "scope_category": "end",
            "category": "agent",
            "name": "agent-turn",
            "data": {"role": "assistant", "content": "agent summary"},
        },
        {
            "kind": "scope",
            "scope_category": "end",
            "category": "tool",
            "name": "tool-call",
            "data": {"type": "agentMessage", "text": "tool output"},
        },
        {
            "kind": "scope",
            "scope_category": "end",
            "category": "custom",
            "name": "claude-code-turn",
            "data": {
                "role": "assistant",
                "content": [{"type": "text", "text": "turn summary"}],
            },
        },
    ],
)
def test_extract_assistant_delta_skips_non_assistant_records(record: dict[str, object]) -> None:
    assert extract_assistant_delta(record) is None


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_preserves_extracted_text_order() -> None:
    stream = _FakeFabricRuntimeStream(
        [
            {"kind": "scope", "scope_category": "start", "name": "request"},
            {"data": {"choices": [{"delta": {"content": "hel"}}]}},
            {"data": {"type": "toolCall", "text": "tool output"}},
            {"data": {"type": "agentMessage", "phase": "final_answer", "text": "lo"}},
        ]
    )

    assert [delta.content async for delta in iter_fabric_assistant_deltas(stream)] == ["hel", "lo"]
    assert stream.result_awaited is True


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_skips_duplicate_turn_summary() -> None:
    stream = _FakeFabricRuntimeStream(
        [
            {
                "kind": "scope",
                "scope_category": "end",
                "name": "anthropic.messages",
                "category": "llm",
                "data": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
            {
                "kind": "scope",
                "scope_category": "end",
                "name": "claude-code-turn",
                "category": "custom",
                "metadata": {"nemo_relay_scope_role": "turn"},
                "data": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
        ]
    )

    assert [delta.content async for delta in iter_fabric_assistant_deltas(stream)] == ["hello"]


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_falls_back_to_terminal_response() -> None:
    stream = _FakeFabricRuntimeStream(
        [{"kind": "scope", "scope_category": "start", "name": "request"}],
        result=FabricRuntimeResult(status="succeeded", response="terminal response"),
    )

    assert [delta.content async for delta in iter_fabric_assistant_deltas(stream)] == ["terminal response"]


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_raises_failed_terminal_result() -> None:
    stream = _FakeFabricRuntimeStream(
        [{"data": {"choices": [{"delta": {"content": "partial"}}]}}],
        result=FabricRuntimeResult(status="failed", response="done", error={"message": "terminal failure"}),
    )

    with pytest.raises(FabricStreamResultError, match="terminal failure"):
        _ = [delta.content async for delta in iter_fabric_assistant_deltas(stream)]


def _streaming_plan(config: FabricConfig, descriptor: dict[str, Any] | None, *, streaming: bool = False) -> RunPlan:
    assert config.harness is not None
    return RunPlan.from_mapping(
        {
            "base_dir": "/tmp",
            "config": config.model_dump(mode="json"),
            "adapter": {"adapter_id": config.harness.adapter_id, "adapter_kind": "python"},
            "capabilities": {"streaming": streaming},
            "adapter_descriptor": {"descriptor": descriptor} if descriptor is not None else None,
        }
    )


@pytest.mark.parametrize(
    ("descriptor", "streaming", "expected"),
    [
        ({"telemetry": {"providers": {"relay": {}}}}, False, StreamingMethod.RELAY),
        (
            {"telemetry": {"providers": {"relay": {}}}, "capabilities": {"streaming": True}},
            True,
            StreamingMethod.RELAY,
        ),
        ({"capabilities": {"streaming": True}}, True, StreamingMethod.OPENAI),
        ({"capabilities": {"streaming": True}}, False, StreamingMethod.BUFFERED),
        ({"capabilities": {"streaming": False}}, True, StreamingMethod.BUFFERED),
        (None, True, StreamingMethod.BUFFERED),
        ({}, False, StreamingMethod.BUFFERED),
    ],
)
def test_resolve_streaming_method(
    descriptor: dict[str, Any] | None, streaming: bool, expected: StreamingMethod
) -> None:
    config = FabricConfig.model_validate(
        {"metadata": {"name": "test-agent"}, "harness": {"adapter_id": "nvidia.fabric.custom"}}
    )
    plan = _streaming_plan(config, descriptor, streaming=streaming)
    before_config, before_plan = config.model_dump(), plan.to_mapping()

    assert resolve_streaming_method(plan, config) is expected
    assert config.model_dump() == before_config
    assert plan.to_mapping() == before_plan


@pytest.mark.parametrize("configured", [False, True])
def test_streaming_method_validates_remote_collector(configured: bool) -> None:
    config = FabricConfig.model_validate(
        {
            "metadata": {"name": "remote"},
            "harness": {"adapter_id": "nvidia.fabric.remote-agent", "settings": {"relay_streaming": True}},
            "relay": {
                "observability": {
                    "atof": {
                        "enabled": True,
                        "sinks": (
                            [{"name": "nemo-fabric-stream", "type": "stream", "url": "http://collector:8080/v1/atof"}]
                            if configured
                            else []
                        ),
                    }
                }
            },
        }
    )
    plan = _streaming_plan(
        config,
        {"telemetry": {"providers": {"relay": {"outputs": ["atof"]}}}, "capabilities": {"streaming": True}},
        streaming=True,
    )
    if configured:
        assert resolve_streaming_method(plan, config) is StreamingMethod.RELAY
    else:
        with pytest.raises(FabricRuntimeStartError, match="shared collector"):
            resolve_streaming_method(plan, config)


def _llm_end(
    data: object, *, annotated_response: dict[str, object] | None = None, parent_uuid: str | None = None
) -> dict[str, object]:
    record: dict[str, object] = {
        "kind": "scope",
        "scope_category": "end",
        "category": "llm",
        "name": "model",
        "data": data,
    }
    if annotated_response is not None:
        record["category_profile"] = {"annotated_response": annotated_response, "model_name": "model"}
    if parent_uuid is not None:
        record["parent_uuid"] = parent_uuid
    return record


def _scope_start(uuid: str, category: str, parent_uuid: str | None) -> dict[str, object]:
    return {
        "kind": "scope",
        "scope_category": "start",
        "category": category,
        "name": uuid,
        "uuid": uuid,
        "parent_uuid": parent_uuid,
    }


# Shape captured from Relay's LangChain middleware for an AIMessage with reasoning and a tool call.
_LANGCHAIN_TOOL_TURN = _llm_end(
    {
        "__nemo_relay_integrations_langchain_model_response": {
            "messages": [
                {
                    "type": "ai",
                    "data": {
                        "type": "ai",
                        "additional_kwargs": {"reasoning_content": "Thinking about adding."},
                        "content": [
                            {"type": "reasoning", "reasoning": "I should add."},
                            {"type": "text", "text": "Let me add."},
                        ],
                        "tool_calls": [{"args": {"a": 1, "b": 2}, "id": "call_1", "name": "add", "type": "tool_call"}],
                    },
                }
            ]
        }
    },
    annotated_response={
        "finish_reason": "tool_use",
        "message": "Let me add.",
        "tool_calls": [{"arguments": {"a": 1, "b": 2}, "id": "call_1", "name": "add"}],
    },
)


def test_extract_assistant_delta_from_relay_langchain_llm_scope() -> None:
    delta = extract_assistant_delta(_LANGCHAIN_TOOL_TURN)

    assert delta is not None
    assert delta.model_dump(exclude_none=True) == {"reasoning_content": "Thinking about adding.\n\nLet me add."}


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "reasoning_content": "plan",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "search", "arguments": '{"q":"x"}'},
                                }
                            ],
                        }
                    }
                ]
            },
            {"reasoning_content": "plan"},
        ),
        (
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "hmm"},
                    {"type": "text", "text": "Searching."},
                    {"type": "tool_use", "id": "toolu_1", "name": "search", "input": {"q": "x"}},
                ],
            },
            {"reasoning_content": "hmm\n\nSearching."},
        ),
        (
            {
                "role": "assistant",
                "content": [{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "Done."}],
            },
            {"content": "Done.", "reasoning_content": "hmm"},
        ),
    ],
    ids=["openai", "anthropic-tool-step", "anthropic-final-step"],
)
def test_extract_assistant_delta_from_provider_llm_scopes(data: dict[str, object], expected: dict[str, object]) -> None:
    delta = extract_assistant_delta(_llm_end(data))

    assert delta is not None
    assert delta.model_dump(exclude_none=True) == expected


def test_extract_assistant_delta_skips_tool_scopes() -> None:
    record = {
        "kind": "scope",
        "scope_category": "end",
        "category": "tool",
        "name": "add",
        "category_profile": {"tool_call_id": "call_1"},
        "data": {"content": "3", "tool_call_id": "call_1", "type": "tool"},
    }

    assert extract_assistant_delta(record) is None


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_omits_tool_calls() -> None:
    stream = _FakeFabricRuntimeStream(
        [
            _LANGCHAIN_TOOL_TURN,
            _llm_end(
                {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_2", "name": "add", "input": {}}]}
            ),
            _llm_end({}, annotated_response={"message": "The answer is 3."}),
        ],
        result=FabricRuntimeResult(status="succeeded", response="The answer is 3."),
    )

    deltas = [delta.model_dump(exclude_none=True) async for delta in iter_fabric_assistant_deltas(stream)]

    assert deltas == [
        {"reasoning_content": "Thinking about adding.\n\nLet me add."},
        {"content": "The answer is 3."},
    ]


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_skips_subagent_llm_steps() -> None:
    stream = _FakeFabricRuntimeStream(
        [
            _scope_start("request", "agent", None),
            _scope_start("orchestrator", "agent", "request"),
            _llm_end(
                {"role": "assistant", "content": [{"type": "tool_use", "name": "task"}]}, parent_uuid="orchestrator"
            ),
            _scope_start("task", "tool", "orchestrator"),
            _scope_start("lister", "agent", "orchestrator"),
            _scope_start("ls", "tool", "lister"),
            _llm_end({}, annotated_response={"message": "Subagent report.", "tool_calls": []}, parent_uuid="lister"),
            _llm_end({}, annotated_response={"message": "Final answer."}, parent_uuid="orchestrator"),
        ],
        result=FabricRuntimeResult(status="succeeded", response="Final answer."),
    )

    deltas = [
        delta.model_dump(exclude_none=True)
        async for delta in iter_fabric_assistant_deltas(stream)
        if delta.nemo_step is None
    ]

    assert deltas == [{"content": "Final answer."}]


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_resolves_primary_agent_after_unscoped_llm_step() -> None:
    stream = _FakeFabricRuntimeStream(
        [
            _llm_end({}, annotated_response={"message": "Plan ready."}),
            _scope_start("orchestrator", "agent", None),
            _llm_end({}, annotated_response={"message": "Final answer."}, parent_uuid="orchestrator"),
        ],
        result=FabricRuntimeResult(status="succeeded", response="Final answer."),
    )

    deltas = [delta.model_dump(exclude_none=True) async for delta in iter_fabric_assistant_deltas(stream)]

    assert deltas == [{"content": "Plan ready."}, {"content": "\n\nFinal answer."}]


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_separates_consecutive_llm_steps() -> None:
    stream = _FakeFabricRuntimeStream(
        [
            _llm_end({"role": "assistant", "content": "Looking.", "reasoning_content": "first", "tool_calls": [{}]}),
            _llm_end({"role": "assistant", "content": "Part one.", "reasoning_content": "second"}),
            _llm_end({"role": "assistant", "content": "Part two."}),
        ],
        result=FabricRuntimeResult(status="succeeded", response="Part two."),
    )

    deltas = [delta.model_dump(exclude_none=True) async for delta in iter_fabric_assistant_deltas(stream)]

    assert deltas == [
        {"reasoning_content": "first\n\nLooking."},
        {"content": "Part one.", "reasoning_content": "\n\nsecond"},
        {"content": "\n\nPart two."},
    ]


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_falls_back_to_response_after_tool_only_turns() -> None:
    stream = _FakeFabricRuntimeStream(
        [
            _llm_end(
                {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "add", "input": {}}]}
            )
        ],
        result=FabricRuntimeResult(status="succeeded", response="final"),
    )

    deltas = [delta async for delta in iter_fabric_assistant_deltas(stream)]

    assert [delta.content for delta in deltas] == ["final"]


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_buffered_fallback_includes_output_reasoning() -> None:
    output = {
        "messages": [
            {"role": "human", "content": "list files"},
            {"role": "ai", "content": "Checking the root directory now.", "tool_calls": [{"name": "ls"}]},
            {"role": "tool", "content": "[]"},
            {"role": "ai", "content": "There are 0 entries."},
        ]
    }
    stream = _FakeFabricRuntimeStream(
        [],
        result=FabricRuntimeResult(status="succeeded", response="There are 0 entries.", output=output),
        streaming_method=StreamingMethod.BUFFERED,
    )

    deltas = [delta async for delta in iter_fabric_assistant_deltas(stream)]

    assert [(delta.content, delta.reasoning_content) for delta in deltas] == [
        ("There are 0 entries.", "Checking the root directory now.")
    ]


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_fallback_skips_output_reasoning_already_streamed() -> None:
    stream = _FakeFabricRuntimeStream(
        [_llm_end({"role": "assistant", "content": "", "reasoning_content": "streamed"})],
        result=FabricRuntimeResult(
            status="succeeded",
            response="final",
            output={"messages": [{"role": "ai", "content": "final", "reasoning_content": "streamed"}]},
        ),
    )

    deltas = [delta async for delta in iter_fabric_assistant_deltas(stream)]

    assert [(delta.content, delta.reasoning_content) for delta in deltas] == [
        (None, "streamed"),
        ("final", None),
    ]


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (
            {
                "messages": [
                    {"role": "human", "content": "earlier"},
                    {"role": "ai", "content": "Old narration.", "tool_calls": [{"name": "ls"}]},
                    {"role": "ai", "content": "Old answer."},
                    {"role": "human", "content": "now"},
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "hmm"},
                            {"type": "text", "text": "Searching."},
                            {"type": "tool_use", "name": "search", "input": {}},
                        ],
                    },
                    {"role": "tool", "content": "results"},
                    {"role": "ai", "content": "Answer.", "additional_kwargs": {"reasoning_content": "wrap up"}},
                ]
            },
            "hmm\n\nSearching.\n\nwrap up",
        ),
        ({"messages": [{"role": "user", "content": "hi"}, {"role": "ai", "content": "Hello."}]}, None),
        ({"response": "no transcript"}, None),
        (None, None),
    ],
    ids=["final-turn-only", "no-reasoning", "no-messages", "no-output"],
)
def test_extract_output_reasoning(output: object, expected: str | None) -> None:
    assert extract_output_reasoning(output) == expected


def _step_scope(
    phase: str,
    uuid: str,
    name: str,
    parent_uuid: str,
    second: int,
    data: object = None,
    metadata: object = None,
    *,
    category: str = "tool",
) -> dict[str, object]:
    return {
        "kind": "scope",
        "scope_category": phase,
        "category": category,
        "name": name,
        "uuid": uuid,
        "parent_uuid": parent_uuid,
        "timestamp": f"2026-12-10T20:12:{second:02d}.500000+00:00",
        "data": data,
        "metadata": metadata,
    }


def _tool_result(content: str, *, is_error: bool = False) -> dict[str, object]:
    return {"schema": "nemo.relay.tool_result@1", "content": content, "is_error": is_error, "result": {}}


def _model_end(uuid: str, parent_uuid: str, second: int, message: dict[str, object]) -> dict[str, object]:
    return {**_step_scope("end", uuid, "nemotron", parent_uuid, second, message, category="llm"), "metadata": None}


_DELEGATING_RUN = [
    _scope_start("request", "agent", None),
    {**_scope_start("orchestrator", "agent", "request"), "name": "DeepAgent"},
    _step_scope("start", "m1", "nemotron", "orchestrator", 0, category="llm"),
    _model_end("m1", "orchestrator", 1, {"role": "assistant", "content": "Delegating.", "tool_calls": [{}]}),
    _step_scope("start", "t1", "task", "orchestrator", 1, {"subagent_type": "researcher"}),
    {**_scope_start("sub", "agent", "orchestrator"), "name": "researcher"},
    _step_scope("start", "m2", "nemotron", "sub", 2, category="llm"),
    _model_end(
        "m2",
        "sub",
        3,
        {"role": "assistant", "content": "Looking up x.\n", "reasoning_content": "Need x.", "tool_calls": [{}]},
    ),
    _step_scope("start", "t2", "lookup", "sub", 3, {"q": "x"}),
    _step_scope(
        "end",
        "t2",
        "lookup",
        "sub",
        4,
        _tool_result("httpx.HTTPStatusError: Client error '404 Not Found' for url 'https://x/secret'", is_error=True),
        {"otel.status_code": "ERROR"},
    ),
    _step_scope("end", "t1", "task", "orchestrator", 9, _tool_result("Research report.")),
    _step_scope("start", "m3", "nemotron", "orchestrator", 9, category="llm"),
]


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_streams_model_and_tool_steps() -> None:
    stream = _FakeFabricRuntimeStream(
        [*_DELEGATING_RUN, _model_end("m3", "orchestrator", 10, {"role": "assistant", "content": "Final answer."})],
        result=FabricRuntimeResult(status="succeeded", response="Final answer."),
    )

    deltas = [delta.model_dump(exclude_none=True) async for delta in iter_fabric_assistant_deltas(stream)]

    model, sub = {"kind": "model", "name": "nemotron"}, {"agent": "researcher", "agent_id": "sub"}
    assert deltas == [
        {"nemo_step": {"id": "m1", "status": "running", **model}},
        {"nemo_step": {"id": "m1", "status": "succeeded", "duration_ms": 1000, **model}},
        {"reasoning_content": "Delegating."},
        {
            "nemo_step": {
                "id": "t1",
                "kind": "tool",
                "name": "task",
                "status": "running",
            }
        },
        {"nemo_step": {"id": "m2", "status": "running", **model, **sub}},
        {
            "nemo_step": {
                "id": "m2",
                "status": "succeeded",
                "duration_ms": 1000,
                **model,
                **sub,
            }
        },
        {
            "nemo_step": {
                "id": "t2",
                "kind": "tool",
                "name": "lookup",
                "status": "running",
                **sub,
            }
        },
        {
            "nemo_step": {
                "id": "t2",
                "kind": "tool",
                "name": "lookup",
                "status": "failed",
                "duration_ms": 1000,
                "http_status": 404,
                **sub,
            }
        },
        {
            "nemo_step": {
                "id": "t1",
                "kind": "tool",
                "name": "task",
                "status": "succeeded",
                "duration_ms": 8000,
            }
        },
        {"nemo_step": {"id": "m3", "status": "running", **model}},
        {"nemo_step": {"id": "m3", "status": "succeeded", "duration_ms": 1000, **model}},
        {"content": "Final answer."},
    ]


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_fails_running_steps_with_terminal_error() -> None:
    stream = _FakeFabricRuntimeStream(
        _DELEGATING_RUN,
        result=FabricRuntimeResult(status="failed", error={"message": "OpenAIRateLimitError: Error code: 429"}),
    )
    deltas: list[ChatCompletionStreamDelta] = []

    with pytest.raises(FabricStreamResultError):
        async for delta in iter_fabric_assistant_deltas(stream):
            deltas.append(delta)

    assert deltas[-1].model_dump(exclude_none=True) == {
        "nemo_step": {
            "id": "m3",
            "kind": "model",
            "name": "nemotron",
            "status": "failed",
            "http_status": 429,
        }
    }


class _TimingOutFabricRuntimeStream(_FakeFabricRuntimeStream):
    async def records(self) -> AsyncIterator[dict[str, Any]]:
        async for record in super().records():
            yield record
        raise FabricRuntimeTimeoutError("Fabric runtime invocation timed out: secret")


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_fails_running_steps_when_stream_raises() -> None:
    stream = _TimingOutFabricRuntimeStream([_step_scope("start", "m1", "nemotron", "agent", 0, category="llm")])
    deltas: list[ChatCompletionStreamDelta] = []

    with pytest.raises(FabricRuntimeTimeoutError):
        async for delta in iter_fabric_assistant_deltas(stream):
            deltas.append(delta)

    assert [delta.model_dump(exclude_none=True) for delta in deltas] == [
        {"nemo_step": {"id": "m1", "kind": "model", "name": "nemotron", "status": "running"}},
        {
            "nemo_step": {
                "id": "m1",
                "kind": "model",
                "name": "nemotron",
                "status": "failed",
                "error_type": "FabricRuntimeTimeoutError",
            }
        },
    ]
    assert not stream.result_awaited


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_reports_tool_exceptions_without_payloads() -> None:
    error = {"otel.status_code": "ERROR", "otel.status_description": "internal error: ToolException: secret"}
    stream = _FakeFabricRuntimeStream(
        [
            _step_scope("start", "t1", "read", "agent", 0, {"token": "secret"}),
            _step_scope("end", "t1", "read", "agent", 1, {"rows": ["secret"]}),
            _step_scope("end", "t2", "raise", "agent", 1, None, error),
        ]
    )

    deltas = [delta async for delta in iter_fabric_assistant_deltas(stream)]

    assert "secret" not in "".join(delta.model_dump_json() for delta in deltas)
    assert [
        (delta.nemo_step.name, delta.nemo_step.status, delta.nemo_step.error_type)
        for delta in deltas
        if delta.nemo_step
    ] == [
        ("read", "running", None),
        ("read", "succeeded", None),
        ("raise", "failed", None),
    ]


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (
            {"otel.status_description": "openai.RateLimitError: Error code: 429 - {'error': 'secret'}"},
            (None, 429),
        ),
        (
            {"otel.status_description": "Traceback (most recent call last):\n  ...\nValueError: secret"},
            (None, None),
        ),
        ({"otel.status_description": "Lookup failed: CustomerAliceError: restricted"}, (None, None)),
        ({"otel.status_description": "upstream returned HTTP 503 for secret"}, (None, 503)),
        ({"otel.status_description": "could not open SecretPlanError.txt: status 200"}, (None, None)),
        (
            {"otel.status_description": "TimeoutError: secret", "error.type": "openai.APITimeoutError"},
            ("openai.APITimeoutError", None),
        ),
        ({"otel.status_description": "secret", "error.type": "not an identifier"}, (None, None)),
    ],
)
async def test_iter_fabric_assistant_deltas_names_step_errors_without_messages(
    metadata: dict[str, str], expected: tuple[str | None, int | None]
) -> None:
    stream = _FakeFabricRuntimeStream(
        [
            _step_scope(
                "end", "m1", "nemotron", "agent", 1, None, {"otel.status_code": "ERROR", **metadata}, category="llm"
            )
        ]
    )

    [step] = [delta.nemo_step async for delta in iter_fabric_assistant_deltas(stream) if delta.nemo_step]

    assert (step.error_type, step.http_status) == expected


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_falls_back_to_the_run_error_code() -> None:
    stream = _FakeFabricRuntimeStream(
        [_step_scope("start", "t1", "read", "agent", 0)],
        result=FabricRuntimeResult(status="failed", error={"code": "runtime_stop_failed", "message": "secret"}),
    )
    deltas: list[ChatCompletionStreamDelta] = []

    with pytest.raises(FabricStreamResultError):
        async for delta in iter_fabric_assistant_deltas(stream):
            deltas.append(delta)

    assert deltas[-1].nemo_step is not None
    assert (deltas[-1].nemo_step.error_type, deltas[-1].nemo_step.http_status) == ("runtime_stop_failed", None)


@pytest.mark.asyncio
async def test_iter_fabric_chat_completion_sse_frames_steps() -> None:
    stream = _FakeFabricRuntimeStream([_step_scope("start", "t1", "search", "agent", 0, {"q": "x"})])

    events = [
        _event_payload(event)
        async for event in iter_fabric_chat_completion_sse(stream, completion_id="id", model="model")
        if event != "data: [DONE]\n\n"
    ]

    assert events[1]["choices"] == [
        {
            "index": 0,
            "delta": {
                "nemo_step": {
                    "id": "t1",
                    "kind": "tool",
                    "name": "search",
                    "status": "running",
                }
            },
        }
    ]


async def _executed_tools(stream: FabricRuntimeStream) -> list[ExecutedToolStep]:
    return [
        delta
        async for delta in iter_fabric_assistant_deltas(stream, stream_tool_arguments=True)
        if isinstance(delta, ExecutedToolStep)
    ]


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_streams_primary_tool_arguments_only_when_opted_in() -> None:
    def stream() -> FabricRuntimeStream:
        return _FakeFabricRuntimeStream(
            [
                *_DELEGATING_RUN,
                _step_scope("start", "t3", "read_file", "orchestrator", 9, {"file_path": "/missing"}),
                _step_scope("end", "t3", "read_file", "orchestrator", 10, None, {"otel.status_code": "ERROR"}),
            ],
            result=FabricRuntimeResult(status="succeeded", response="Done."),
        )

    assert not [delta async for delta in iter_fabric_assistant_deltas(stream()) if isinstance(delta, ExecutedToolStep)]
    assert await _executed_tools(stream()) == [
        ExecutedToolStep(id="t1", name="task", arguments={"subagent_type": "researcher"}, status="succeeded"),
        ExecutedToolStep(id="t3", name="read_file", arguments={"file_path": "/missing"}, status="failed"),
    ]


@pytest.mark.asyncio
async def test_iter_fabric_assistant_deltas_skips_suspended_tools_and_keeps_handoffs() -> None:
    bubbled = {"otel.status_code": "ERROR"}
    records = [
        record
        for uuid, name, exception_type in [
            ("t1", "ask", "GraphInterrupt"),
            ("t2", "ask", "NodeInterrupt"),
            ("t3", "ls", "GraphDrained"),
            ("t4", "handoff", "ParentCommand"),
        ]
        for record in (
            _step_scope("start", uuid, name, "orchestrator", 0, {"q": uuid}),
            _step_scope("end", uuid, name, "orchestrator", 1, None, {**bubbled, "exception.type": exception_type}),
        )
    ]
    stream = _FakeFabricRuntimeStream(records, result=FabricRuntimeResult(status="succeeded", response="Done."))

    assert await _executed_tools(stream) == [
        ExecutedToolStep(id="t4", name="handoff", arguments={"q": "t4"}, status="succeeded")
    ]


@pytest.mark.asyncio
async def test_iter_openai_chat_completion_sse_frames_executed_tools_off_the_data_channel() -> None:
    async def deltas() -> AsyncIterator[ChatCompletionStreamDelta | ExecutedToolStep]:
        yield ExecutedToolStep(id="s1", name="write_file", arguments={"file_path": "/a.txt"}, status="succeeded")
        yield ChatCompletionStreamDelta(content="ok")

    events = [event async for event in iter_openai_chat_completion_sse(completion_id="c", deltas=deltas())]

    assert events[1] == (
        'executed_tool: {"id":"s1","name":"write_file","arguments":{"file_path":"/a.txt"},"status":"succeeded"}\n\n'
    )
    assert _event_payload(events[2])["choices"][0]["delta"] == {"content": "ok"}
