# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Transport selection and OpenAI-compatible SSE framing for Fabric responses.

Server-Sent Events (SSE) stream newline-delimited HTTP frames. OpenAI Chat
Completions streams encode each JSON chunk as ``data: <json>`` and terminate
with ``data: [DONE]``. When the agent opts in, tools it already ran are framed
on a separate ``executed_tool: <json>`` field, which SSE clients that only read ``data``
ignore, so they are never mistaken for ``tool_calls`` the client must run.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterable, AsyncIterator, Mapping
from datetime import datetime
from typing import Any, Literal, overload

from nemo_agents_plugin.fabric.runtime import (
    FabricRuntimeResult,
    FabricRuntimeStream,
    StreamingMethod,
    fabric_streaming_options,
)
from nemo_agents_plugin.fabric.serving_models import (
    ChatCompletionStep,
    ChatCompletionStreamChoice,
    ChatCompletionStreamDelta,
    ChatCompletionStreamError,
    ChatCompletionStreamErrorResponse,
    ChatCompletionStreamResponse,
    ExecutedToolStep,
)
from nemo_fabric import FabricConfig, RunPlan

# Fabric streams raw ATOF records. ATOF's envelope tells us which records
# represent completed LLM work; the payload remains producer-defined, so the
# extraction below only handles known assistant-output shapes. Relay also
# attaches a provider-neutral ``category_profile.annotated_response`` to LLM
# scopes, which is used as a text fallback.
_ASSISTANT_ROLES = frozenset({"assistant", "ai"})
_USER_ROLES = frozenset({"user", "human"})
_ATOF_EVENT_KINDS = frozenset({"scope", "mark"})
# Content blocks carry reasoning under a key matching their type: LangChain uses
# ``{"type": "reasoning", "reasoning": ...}`` and Anthropic ``{"type": "thinking", "thinking": ...}``.
_REASONING_PART_TYPES = frozenset({"reasoning", "thinking"})
_REASONING_FIELDS = ("reasoning_content", "reasoning")
_ASSISTANT_MESSAGE_KEYS = ("__nemo_relay_integrations_langchain_model_response", "message", "data", "payload")
_TOOL_RESULT_SCHEMA = "nemo.relay.tool_result@1"
EXECUTED_TOOL_SSE_FIELD = "executed_tool"
_SUSPENDED_EXCEPTION_TYPES = frozenset({"GraphInterrupt", "NodeInterrupt", "GraphDrained"})
_HANDOFF_EXCEPTION_TYPE = "ParentCommand"
_IDENTIFIER = re.compile(r"[A-Za-z_][\w.]{0,63}")
_HTTP_STATUS = re.compile(r"(?:\b(?:error|status)(?: code)?:?\s*|error '|\bHTTP\s*)([45]\d{2})\b", re.IGNORECASE)
_TEXT_EVENT_TYPES = frozenset(
    {
        "agentMessage",
        "agent_message",
        "assistant_message",
        "content_delta",
        "message_delta",
        "output_text",
        "output_text_delta",
        "text_delta",
    }
)


def resolve_streaming_method(plan: RunPlan, config: FabricConfig) -> StreamingMethod:
    """Prefer Relay, then native streaming, otherwise buffer the completion.

    Inspect the plan before adding serving-owned Relay configuration. Selection
    checks declared support and configuration without modifying either input.
    Telemetry export settings do not control serving-owned Relay streaming.
    Invalid Relay streaming configuration raises rather than falling back.
    """
    resolved = plan.get("adapter_descriptor")
    if not isinstance(resolved, Mapping):
        return StreamingMethod.BUFFERED
    descriptor = resolved.get("descriptor", resolved)
    if not isinstance(descriptor, Mapping):
        return StreamingMethod.BUFFERED

    telemetry = descriptor.get("telemetry")
    providers = telemetry.get("providers") if isinstance(telemetry, Mapping) else None
    if isinstance(providers, Mapping) and isinstance(providers.get("relay"), Mapping):
        fabric_streaming_options(config)
        return StreamingMethod.RELAY

    capabilities = descriptor.get("capabilities")
    if plan.capabilities.streaming and isinstance(capabilities, Mapping) and capabilities.get("streaming") is True:
        return StreamingMethod.OPENAI
    return StreamingMethod.BUFFERED


class FabricStreamResultError(RuntimeError):
    """Raised when the terminal Fabric streaming result is not successful."""

    def __init__(self, result: FabricRuntimeResult) -> None:
        self.result = result
        super().__init__(_failed_result_detail(result))


def extract_assistant_delta(record: Mapping[str, Any]) -> ChatCompletionStreamDelta | None:
    """Extract assistant text and reasoning from a known ATOF record shape.

    Fabric streams raw Relay ATOF dictionaries rather than a normalized delta
    contract. Completed LLM scopes yield text and reasoning; other records only
    yield known assistant text shapes. Lifecycle, metadata, tool, and
    user-message records are skipped. Tool calls are omitted because Chat
    Completions ``tool_calls`` asks the client to run them.
    """
    if _is_atof_record(record):
        return _extract_llm_output_delta(record) if _is_llm_output_scope(record) else None
    content = _extract_payload_text_delta(record)
    return ChatCompletionStreamDelta(content=content) if content is not None else None


def extract_output_reasoning(output: Any) -> str | None:
    """Collect the final turn's reasoning and tool-step narration from a Fabric result's ``messages``."""
    messages = output.get("messages") if isinstance(output, Mapping) else None
    if not isinstance(messages, list):
        return None
    turn_start = 0
    for index, message in enumerate(messages):
        if isinstance(message, Mapping) and message.get("role") in _USER_ROLES:
            turn_start = index + 1

    parts: list[str] = []
    for message in messages[turn_start:]:
        if not isinstance(message, Mapping) or message.get("role") not in _ASSISTANT_ROLES:
            continue
        reasoning = _reasoning_from_message(message)
        narration = _text_from_content(message.get("content")) if _requested_tools({}, message) else None
        parts.extend(part for part in (reasoning, narration) if part)
    return "\n\n".join(parts) or None


async def iter_openai_chat_completion_sse(
    *,
    completion_id: str,
    deltas: AsyncIterable[ChatCompletionStreamDelta | ExecutedToolStep],
    model: str = "unknown-model",
) -> AsyncIterator[str]:
    """Serialize assistant deltas as OpenAI Chat Completions SSE frames and executed tools on their own field."""
    yield _to_sse_frame(
        ChatCompletionStreamResponse(
            id=completion_id,
            model=model,
            choices=[
                ChatCompletionStreamChoice(
                    delta=ChatCompletionStreamDelta(role="assistant"),
                )
            ],
        )
    )

    async for delta in deltas:
        if isinstance(delta, ExecutedToolStep):
            yield _to_sse_frame(delta, field=EXECUTED_TOOL_SSE_FIELD)
            continue
        yield _to_sse_frame(
            ChatCompletionStreamResponse(
                id=completion_id,
                model=model,
                choices=[ChatCompletionStreamChoice(delta=delta)],
            )
        )

    yield _to_sse_frame(
        ChatCompletionStreamResponse(
            id=completion_id,
            model=model,
            choices=[
                ChatCompletionStreamChoice(
                    delta=ChatCompletionStreamDelta(),
                    finish_reason="stop",
                )
            ],
        )
    )
    yield "data: [DONE]\n\n"


def openai_chat_completion_error_sse(error: BaseException) -> str:
    """Serialize a mid-stream error as an OpenAI-compatible SSE frame."""
    return _to_sse_frame(
        ChatCompletionStreamErrorResponse(
            error=ChatCompletionStreamError(
                message=str(error) or "Streaming response failed.",
                type=type(error).__name__,
            )
        )
    )


async def iter_fabric_chat_completion_sse(
    stream: FabricRuntimeStream, *, completion_id: str, model: str, stream_tool_arguments: bool = False
) -> AsyncIterator[str]:
    """Preserve native chunks or frame Relay/buffered text as OpenAI SSE."""
    if stream.streaming_method is StreamingMethod.OPENAI:
        async for chunk in stream.records():
            yield _to_sse_frame(chunk)
        result = await stream.result()
        if result.status != "succeeded":
            raise FabricStreamResultError(result)
        yield "data: [DONE]\n\n"
    else:
        async for event in iter_openai_chat_completion_sse(
            completion_id=completion_id,
            deltas=iter_fabric_assistant_deltas(stream, stream_tool_arguments=stream_tool_arguments),
            model=model,
        ):
            yield event


@overload
def iter_fabric_assistant_deltas(
    stream: FabricRuntimeStream, *, stream_tool_arguments: Literal[False] = False
) -> AsyncIterator[ChatCompletionStreamDelta]: ...


@overload
def iter_fabric_assistant_deltas(
    stream: FabricRuntimeStream, *, stream_tool_arguments: bool
) -> AsyncIterator[ChatCompletionStreamDelta | ExecutedToolStep]: ...


async def iter_fabric_assistant_deltas(
    stream: FabricRuntimeStream, *, stream_tool_arguments: bool = False
) -> AsyncIterator[ChatCompletionStreamDelta | ExecutedToolStep]:
    """Yield the primary agent's assistant deltas and steps, and validate the terminal result.

    With ``stream_tool_arguments``, also yield each tool the primary agent ran with its arguments.
    """
    emitted_text = False
    emitted_reasoning = False
    agents = _PrimaryAgentScopes()
    steps = _Steps(agents)
    tools = _ExecutedTools() if stream_tool_arguments else None
    try:
        async for record in stream.records():
            agents.observe(record)
            is_llm_step = _is_atof_record(record) and _is_llm_output_scope(record)
            if (step := steps.observe(record)) is not None:
                yield ChatCompletionStreamDelta(nemo_step=step)
                if tools is not None and (executed := tools.observe(record, step)) is not None:
                    yield executed
            if not is_llm_step and step is not None:
                continue
            if is_llm_step and not agents.is_primary(record):
                continue
            delta = extract_assistant_delta(record)
            if delta is None:
                continue
            if is_llm_step:
                delta = _separate_from_previous_step(delta, after_text=emitted_text, after_reasoning=emitted_reasoning)
            emitted_text = emitted_text or delta.content is not None
            emitted_reasoning = emitted_reasoning or delta.reasoning_content is not None
            yield delta
        result = await stream.result()
    except Exception as error:
        for step in steps.fail_running({"code": type(error).__name__, "message": str(error)}):
            yield ChatCompletionStreamDelta(nemo_step=step)
        raise

    if result.status != "succeeded":
        for step in steps.fail_running(result.error):
            yield ChatCompletionStreamDelta(nemo_step=step)
        raise FabricStreamResultError(result)
    if stream.streaming_method is StreamingMethod.BUFFERED and not isinstance(result.response, str):
        raise ValueError("Fabric invocation did not return a text response.")
    if not emitted_text and isinstance(result.response, str) and result.response:
        reasoning = None if emitted_reasoning else extract_output_reasoning(result.output)
        yield ChatCompletionStreamDelta(content=result.response, reasoning_content=reasoning)


class _PrimaryAgentScopes:
    """Treat the first agent-scoped LLM step's agent as primary; subagents only run after it delegates."""

    def __init__(self) -> None:
        self._scopes: dict[str, tuple[Any, Any, Any]] = {}
        self._primary_agent: str | None = None

    def observe(self, record: Mapping[str, Any]) -> None:
        uuid = record.get("uuid")
        if record.get("kind") == "scope" and record.get("scope_category") == "start" and isinstance(uuid, str):
            self._scopes[uuid] = (record.get("category"), record.get("parent_uuid"), record.get("name"))

    def is_primary(self, record: Mapping[str, Any]) -> bool:
        agent = self._nearest_agent(record.get("parent_uuid"))
        if agent is None:
            return True
        if self._primary_agent is None:
            self._primary_agent = agent
        return agent == self._primary_agent

    def subagent(self, record: Mapping[str, Any]) -> tuple[str, str] | None:
        agent = self._nearest_agent(record.get("parent_uuid"))
        if agent is None or self._primary_agent in (None, agent):
            return None
        name = self._scopes[agent][2]
        return agent, name if isinstance(name, str) else "subagent"

    def _nearest_agent(self, uuid: Any) -> str | None:
        visited: set[str] = set()
        while isinstance(uuid, str) and uuid in self._scopes and uuid not in visited:
            visited.add(uuid)
            category, parent_uuid, _ = self._scopes[uuid]
            if category == "agent":
                return uuid
            uuid = parent_uuid
        return None


class _Steps:
    """Turn model and tool scopes into steps that name the call and its outcome, never its payload."""

    def __init__(self, agents: _PrimaryAgentScopes) -> None:
        self._agents = agents
        self._running: dict[str, tuple[ChatCompletionStep, datetime | None]] = {}

    def observe(self, record: Mapping[str, Any]) -> ChatCompletionStep | None:
        uuid, name, phase = record.get("uuid"), record.get("name"), record.get("scope_category")
        kind = _STEP_KINDS.get(record.get("category")) if record.get("kind") == "scope" else None
        if kind is None or not isinstance(uuid, str) or not isinstance(name, str) or phase not in ("start", "end"):
            return None
        timestamp = _parse_timestamp(record.get("timestamp"))
        if phase == "start":
            step = self._new_step(record, uuid, kind, name)
            self._running[uuid] = (step, timestamp)
            return step
        step, started = self._running.pop(uuid, None) or (self._new_step(record, uuid, kind, name), None)
        failed = _step_failed(record)
        return step.model_copy(
            update={
                "status": "failed" if failed else "succeeded",
                "duration_ms": round((timestamp - started).total_seconds() * 1000) if timestamp and started else None,
                **(_step_error(record) if failed else {}),
            }
        )

    def fail_running(self, error: Any) -> list[ChatCompletionStep]:
        error = error if isinstance(error, Mapping) else {}
        update = {
            "status": "failed",
            "error_type": _identifier(error.get("code")),
            "http_status": _http_status(error.get("message")),
        }
        failed = [step.model_copy(update=update) for step, _ in self._running.values()]
        self._running.clear()
        return failed

    def _new_step(
        self, record: Mapping[str, Any], uuid: str, kind: Literal["model", "tool"], name: str
    ) -> ChatCompletionStep:
        agent_id, agent = self._agents.subagent(record) or (None, None)
        return ChatCompletionStep(id=uuid, kind=kind, name=name, status="running", agent=agent, agent_id=agent_id)


class _ExecutedTools:
    """Pair the primary agent's tool steps with their start arguments, which ``nemo_step`` never carries."""

    def __init__(self) -> None:
        self._arguments: dict[str, dict[str, Any]] = {}

    def observe(self, record: Mapping[str, Any], step: ChatCompletionStep) -> ExecutedToolStep | None:
        if step.kind != "tool" or step.agent_id is not None:
            return None
        if step.status == "running":
            data = record.get("data")
            self._arguments[step.id] = dict(data) if isinstance(data, Mapping) else {}
            return None
        arguments = self._arguments.pop(step.id, None)
        metadata = record.get("metadata")
        exception_type = metadata.get("exception.type") if isinstance(metadata, Mapping) else None
        if arguments is None or exception_type in _SUSPENDED_EXCEPTION_TYPES:
            return None
        failed = step.status == "failed" and exception_type != _HANDOFF_EXCEPTION_TYPE
        return ExecutedToolStep(
            id=step.id, name=step.name, arguments=arguments, status="failed" if failed else "succeeded"
        )


_STEP_KINDS: dict[Any, Literal["model", "tool"]] = {"llm": "model", "tool": "tool"}


def _step_failed(record: Mapping[str, Any]) -> bool:
    metadata, data = record.get("metadata"), record.get("data")
    return (isinstance(metadata, Mapping) and metadata.get("otel.status_code") == "ERROR") or (
        isinstance(data, Mapping) and data.get("schema") == _TOOL_RESULT_SCHEMA and data.get("is_error") is True
    )


def _step_error(record: Mapping[str, Any]) -> dict[str, Any]:
    metadata, data = record.get("metadata"), record.get("data")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    output = (
        _text_from_content(data.get("content"))
        if isinstance(data, Mapping) and data.get("schema") == _TOOL_RESULT_SCHEMA
        else None
    )
    return {
        "error_type": _identifier(metadata.get("error.type")),
        "http_status": _http_status(metadata.get("otel.status_description"), output),
    }


def _http_status(*texts: Any) -> int | None:
    """Pull an HTTP status out of error text, keeping none of the message itself."""
    for text in texts:
        if isinstance(text, str) and (match := _HTTP_STATUS.search(text)):
            return int(match.group(1))
    return None


def _identifier(value: Any) -> str | None:
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else None


def _parse_timestamp(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _separate_from_previous_step(
    delta: ChatCompletionStreamDelta, *, after_text: bool, after_reasoning: bool
) -> ChatCompletionStreamDelta:
    content = f"\n\n{delta.content}" if after_text and delta.content else delta.content
    reasoning = (
        f"\n\n{delta.reasoning_content}" if after_reasoning and delta.reasoning_content else delta.reasoning_content
    )
    return delta.model_copy(update={"content": content, "reasoning_content": reasoning})


def _to_sse_frame(
    chunk: ChatCompletionStreamResponse | ChatCompletionStreamErrorResponse | ExecutedToolStep | Mapping[str, Any],
    *,
    field: str = "data",
) -> str:
    data = dict(chunk) if isinstance(chunk, Mapping) else chunk.model_dump(mode="json", exclude_none=True)
    return f"{field}: {json.dumps(data, separators=(',', ':'))}\n\n"


def _extract_text_delta(value: Any) -> str | None:
    """Walk one ATOF value looking for assistant text in supported shapes."""
    if not isinstance(value, Mapping):
        return None

    if _is_atof_record(value):
        if not _is_llm_output_scope(value):
            return None
        return _extract_payload_text_delta(value.get("data"))

    return _extract_payload_text_delta(value)


def _extract_payload_text_delta(value: Any) -> str | None:
    """Walk producer payloads looking for known assistant text shapes."""
    if not isinstance(value, Mapping):
        return None

    choice_text = _extract_openai_choice_delta(value)
    if choice_text is not None:
        return choice_text

    role = value.get("role")
    if role in _ASSISTANT_ROLES:
        return _text_from_content(value.get("content"))

    event_type = value.get("type") or value.get("name") or value.get("event")
    if event_type in _TEXT_EVENT_TYPES and _role_allows_assistant_text(value):
        for key in ("text", "content", "delta", "payload"):
            text = _text_from_content(value.get(key))
            if text is not None:
                return text

    messages = value.get("messages")
    if isinstance(messages, list):
        for message in reversed(messages):
            text = _extract_text_delta(message)
            if text is not None:
                return text

    for key in ("message", "agent", "data", "payload", "content"):
        text = _extract_text_delta(value.get(key))
        if text is not None:
            return text

    return None


def _is_atof_record(value: Mapping[str, Any]) -> bool:
    """Return true when a dictionary has the ATOF event envelope shape."""
    return value.get("kind") in _ATOF_EVENT_KINDS or "atof_version" in value


def _is_llm_output_scope(value: Mapping[str, Any]) -> bool:
    """Return true for completed LLM scopes that can carry assistant output."""
    if value.get("kind") != "scope":
        return False
    return value.get("scope_category") == "end" and value.get("category") == "llm"


def _extract_llm_output_delta(record: Mapping[str, Any]) -> ChatCompletionStreamDelta | None:
    """Build one delta from a completed LLM scope; a tool-requesting step's text is narration, so it becomes reasoning."""
    data = record.get("data")
    profile = record.get("category_profile")
    annotated = profile.get("annotated_response") if isinstance(profile, Mapping) else None
    if not isinstance(annotated, Mapping):
        annotated = {}
    message = _find_assistant_message(data)
    if message is not None:
        content = _text_from_content(message.get("content"))
    else:
        message = {}
        content = _extract_payload_text_delta(data)
    content = content or _text_from_content(annotated.get("message"))
    reasoning = _reasoning_from_message(message)
    if content is not None and _requested_tools(annotated, message):
        reasoning = "\n\n".join(part.strip() for part in (reasoning, content) if part and part.strip()) or None
        content = None
    if content is None and reasoning is None:
        return None
    return ChatCompletionStreamDelta(content=content, reasoning_content=reasoning)


def _find_assistant_message(value: Any) -> Mapping[str, Any] | None:
    """Locate the assistant message in OpenAI, Anthropic, or serialized LangChain payloads."""
    if not isinstance(value, Mapping):
        return None
    if value.get("role") in _ASSISTANT_ROLES or (value.get("type") == "ai" and "content" in value):
        return value

    choices = value.get("choices")
    for choice in choices if isinstance(choices, list) else ():
        if isinstance(choice, Mapping) and (message := _find_assistant_message(choice.get("message"))) is not None:
            return message

    messages = value.get("messages")
    for item in reversed(messages) if isinstance(messages, list) else ():
        if (message := _find_assistant_message(item)) is not None:
            return message

    for key in _ASSISTANT_MESSAGE_KEYS:
        if (message := _find_assistant_message(value.get(key))) is not None:
            return message
    return None


def _requested_tools(annotated: Mapping[str, Any], message: Mapping[str, Any]) -> bool:
    """Return true when an LLM step requested OpenAI/LangChain tool calls or Anthropic ``tool_use`` blocks."""
    if annotated.get("tool_calls") or message.get("tool_calls"):
        return True
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(part, Mapping) and part.get("type") == "tool_use" for part in content
    )


def _reasoning_from_message(message: Mapping[str, Any]) -> str | None:
    """Return reasoning from message fields or reasoning/thinking content blocks."""
    for source in (message, message.get("additional_kwargs")):
        if not isinstance(source, Mapping):
            continue
        for key in _REASONING_FIELDS:
            value = source.get(key)
            if isinstance(value, str) and value:
                return value

    content = message.get("content")
    if not isinstance(content, list):
        return None
    parts = [
        part[part["type"]]
        for part in content
        if isinstance(part, Mapping)
        and part.get("type") in _REASONING_PART_TYPES
        and isinstance(part.get(part["type"]), str)
    ]
    return "".join(parts) or None


def _extract_openai_choice_delta(value: Mapping[str, Any]) -> str | None:
    """Extract text from OpenAI-style chat completion choices, when present."""
    choices = value.get("choices")
    if not isinstance(choices, list):
        return None
    for choice in choices:
        if not isinstance(choice, Mapping):
            continue
        delta = choice.get("delta")
        if isinstance(delta, Mapping) and _role_allows_assistant_text(delta):
            text = _text_from_content(delta.get("content"))
            if text is not None:
                return text
        message = choice.get("message")
        if isinstance(message, Mapping) and message.get("role") in _ASSISTANT_ROLES:
            text = _text_from_content(message.get("content"))
            if text is not None:
                return text
    return None


def _role_allows_assistant_text(value: Mapping[str, Any]) -> bool:
    """Return true when no role is declared or the role is assistant-like."""
    role = value.get("role")
    return role is None or role in _ASSISTANT_ROLES


def _text_from_content(content: Any) -> str | None:
    """Normalize string content or list-of-text-part content into one delta."""
    if isinstance(content, str):
        return content or None
    if isinstance(content, list):
        parts = [part["text"] for part in content if isinstance(part, Mapping) and isinstance(part.get("text"), str)]
        return "".join(parts) or None
    return None


def _failed_result_detail(result: FabricRuntimeResult) -> str:
    error = result.error
    if isinstance(error, Mapping):
        message = error.get("message")
        if isinstance(message, str):
            return message
    return f"Fabric streaming invocation returned status {result.status!r}."
