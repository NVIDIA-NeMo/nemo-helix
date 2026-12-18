# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Normalize a Fabric run, whatever its streaming method, into the session event vocabulary."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping
from typing import Any

from nemo_agents_plugin.fabric.runtime import FabricRuntimeStream, StreamingMethod
from nemo_agents_plugin.fabric.serving_models import ChatCompletionStep, ChatCompletionStreamDelta
from nemo_agents_plugin.fabric.streaming import FabricStreamResultError, iter_fabric_assistant_deltas
from nemo_agents_plugin.session_events import (
    ReasoningDelta,
    RunError,
    RunFinished,
    RunStarted,
    SessionEvent,
    StepFinished,
    StepStarted,
    TextDelta,
    TextEnd,
    TextStart,
    ToolCallEnd,
    ToolCallStart,
)

logger = logging.getLogger(__name__)


async def iter_fabric_session_events(
    stream: FabricRuntimeStream, *, run_id: str, message_id: str
) -> AsyncIterator[SessionEvent]:
    """Yield one run's events; a failed run ends with ``run.error`` instead of raising."""
    yield RunStarted(run_id=run_id)
    text_started = False
    try:
        async for delta in _deltas(stream):
            if delta.nemo_step is not None:
                yield _step_event(delta.nemo_step)
            if delta.reasoning_content:
                yield ReasoningDelta(message_id=message_id, delta=delta.reasoning_content)
            if delta.content:
                if not text_started:
                    text_started = True
                    yield TextStart(message_id=message_id)
                yield TextDelta(message_id=message_id, delta=delta.content)
    except Exception as error:
        logger.exception("Fabric session run %s failed.", run_id)
        if text_started:
            yield TextEnd(message_id=message_id)
        yield RunError(run_id=run_id, message=str(error) or "Agent run failed.", code=_error_code(error))
        return
    if text_started:
        yield TextEnd(message_id=message_id)
    yield RunFinished(run_id=run_id)


def _deltas(stream: FabricRuntimeStream) -> AsyncIterator[ChatCompletionStreamDelta]:
    if stream.streaming_method is StreamingMethod.OPENAI:
        return _openai_chunk_deltas(stream)
    return iter_fabric_assistant_deltas(stream)


async def _openai_chunk_deltas(stream: FabricRuntimeStream) -> AsyncIterator[ChatCompletionStreamDelta]:
    async for chunk in stream.records():
        for choice in chunk.get("choices") or ():
            delta = choice.get("delta") if isinstance(choice, Mapping) else None
            if isinstance(delta, Mapping):
                yield ChatCompletionStreamDelta(
                    content=_text(delta.get("content")), reasoning_content=_text(delta.get("reasoning_content"))
                )
    result = await stream.result()
    if result.status != "succeeded":
        raise FabricStreamResultError(result)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _step_event(step: ChatCompletionStep) -> SessionEvent:
    outcome = step.model_dump(include={"status", "agent", "agent_id", "duration_ms", "error_type", "http_status"})
    running = step.status == "running"
    if step.kind == "tool":
        tool_call = ToolCallStart if running else ToolCallEnd
        return tool_call(tool_call_id=step.id, name=step.name, **outcome)
    model_step = StepStarted if running else StepFinished
    return model_step(step_id=step.id, name=step.name, **outcome)


def _error_code(error: Exception) -> str:
    if isinstance(error, FabricStreamResultError) and isinstance(error.result.error, Mapping):
        code = error.result.error.get("code")
        if isinstance(code, str):
            return code
    return type(error).__name__
