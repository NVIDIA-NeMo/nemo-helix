# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Typed events and messages of an agent session, independent of any harness or outside protocol.

A run streams these events over SSE. Tool calls and steps name the call and its outcome only: never tool
arguments, tool results, or model output, as with ``ChatCompletionStep``.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter


class SessionToolCall(BaseModel):
    """A tool call an assistant message made."""

    id: str
    name: str


class SessionMessage(BaseModel):
    """One message of a session, in the same shape whatever the harness."""

    id: str
    parent_id: str | None = None
    role: Literal["user", "assistant"]
    text: str = ""
    reasoning: str | None = None
    tool_calls: list[SessionToolCall] = Field(default_factory=list)


class RunStarted(BaseModel):
    type: Literal["run.started"] = "run.started"
    run_id: str


class RunFinished(BaseModel):
    type: Literal["run.finished"] = "run.finished"
    run_id: str


class RunError(BaseModel):
    type: Literal["run.error"] = "run.error"
    run_id: str
    message: str
    code: str | None = None


class TextStart(BaseModel):
    type: Literal["text.start"] = "text.start"
    message_id: str


class TextDelta(BaseModel):
    type: Literal["text.delta"] = "text.delta"
    message_id: str
    delta: str


class TextEnd(BaseModel):
    type: Literal["text.end"] = "text.end"
    message_id: str


class ReasoningDelta(BaseModel):
    type: Literal["reasoning.delta"] = "reasoning.delta"
    message_id: str
    delta: str


class _Outcome(BaseModel):
    status: Literal["running", "succeeded", "failed"]
    agent: str | None = None
    agent_id: str | None = None
    duration_ms: int | None = None
    error_type: str | None = None
    http_status: int | None = None


class ToolCallStart(_Outcome):
    type: Literal["tool_call.start"] = "tool_call.start"
    tool_call_id: str
    name: str
    status: Literal["running", "succeeded", "failed"] = "running"


class ToolCallEnd(_Outcome):
    type: Literal["tool_call.end"] = "tool_call.end"
    tool_call_id: str
    name: str


class StepStarted(_Outcome):
    type: Literal["step.started"] = "step.started"
    step_id: str
    name: str
    status: Literal["running", "succeeded", "failed"] = "running"


class StepFinished(_Outcome):
    type: Literal["step.finished"] = "step.finished"
    step_id: str
    name: str


class MessagesSnapshot(BaseModel):
    type: Literal["messages.snapshot"] = "messages.snapshot"
    messages: list[SessionMessage]


SessionEvent = Annotated[
    RunStarted
    | RunFinished
    | RunError
    | TextStart
    | TextDelta
    | TextEnd
    | ReasoningDelta
    | ToolCallStart
    | ToolCallEnd
    | StepStarted
    | StepFinished
    | MessagesSnapshot,
    Field(discriminator="type"),
]

session_event_adapter: TypeAdapter[SessionEvent] = TypeAdapter(SessionEvent)


def session_event_sse(event: SessionEvent, *, event_id: int) -> str:
    """Frame one event as SSE, with an ``id`` a reattaching client can send back as ``Last-Event-ID``."""
    return f"id: {event_id}\nevent: {event.type}\ndata: {event.model_dump_json(exclude_none=True)}\n\n"
