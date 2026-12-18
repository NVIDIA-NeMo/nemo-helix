# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""HTTP request and response models for Fabric-backed agent serving."""

from __future__ import annotations

import time
from typing import Any, Literal

from nemo_agents_plugin.session_events import SessionMessage
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ChatCompletionMessage(BaseModel):
    """Supported OpenAI-compatible chat message."""

    model_config = ConfigDict(extra="allow")

    role: Literal["assistant", "developer", "system", "tool", "user"]
    content: str


class ChatCompletionRequest(BaseModel):
    """Supported subset of an OpenAI chat-completions request."""

    model_config = ConfigDict(extra="allow")

    messages: list[ChatCompletionMessage] = Field(min_length=1)
    stream: bool = False

    @model_validator(mode="after")
    def validate_current_turn(self) -> ChatCompletionRequest:
        if self.messages[-1].role != "user":
            raise ValueError("The final chat message must have role 'user'.")
        return self


class ChatCompletionResponseMessage(BaseModel):
    """OpenAI-compatible assistant response message."""

    role: Literal["assistant"] = "assistant"
    content: str
    reasoning_content: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ChatCompletionChoice(BaseModel):
    """OpenAI-compatible chat-completion choice."""

    index: int = 0
    message: ChatCompletionResponseMessage
    finish_reason: Literal["stop"] = "stop"


class ChatCompletionResponse(BaseModel):
    """OpenAI-compatible response for one Fabric runtime invocation."""

    id: str
    object: Literal["chat.completion"] = "chat.completion"
    model: str = "unknown-model"
    choices: list[ChatCompletionChoice]
    usage: dict[str, Any] | None = None


class ChatCompletionStep(BaseModel):
    """One step of an agent's work, a model or tool call, streamed as it starts and ends.

    Steps carry only what names the step and its outcome, never tool arguments, tool results, or model output.
    A failed step names its error only by structured type or code and by HTTP status, never by message.
    """

    id: str
    kind: Literal["model", "tool"]
    name: str
    status: Literal["running", "succeeded", "failed"]
    agent: str | None = None
    agent_id: str | None = None
    duration_ms: int | None = None
    error_type: str | None = None
    http_status: int | None = None


class ChatCompletionStreamDelta(BaseModel):
    """OpenAI-compatible streaming response delta."""

    role: Literal["assistant"] | None = None
    content: str | None = None
    reasoning_content: str | None = None
    nemo_step: ChatCompletionStep | None = None


class ChatCompletionStreamChoice(BaseModel):
    """OpenAI-compatible streaming chat-completion choice."""

    index: int = 0
    delta: ChatCompletionStreamDelta
    finish_reason: Literal["stop"] | None = None


class ChatCompletionStreamResponse(BaseModel):
    """OpenAI-compatible streaming chunk for one Fabric runtime invocation."""

    id: str
    object: Literal["chat.completion.chunk"] = "chat.completion.chunk"
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str = "unknown-model"
    choices: list[ChatCompletionStreamChoice]


class ChatCompletionStreamError(BaseModel):
    """OpenAI-compatible streaming error payload."""

    message: str
    type: str


class ChatCompletionStreamErrorResponse(BaseModel):
    """OpenAI-compatible streaming error frame payload."""

    error: ChatCompletionStreamError


class SessionRunRequest(BaseModel):
    """One run of a session: only the new user message, never the transcript."""

    run_id: str = Field(min_length=1, description="Client-chosen run ID.")
    message: str = Field(min_length=1)


class SessionMessagesResponse(BaseModel):
    """A session's live history in the harness-independent session message shape."""

    data: list[SessionMessage]
