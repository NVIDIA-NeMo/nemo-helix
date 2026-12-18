# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Normalize a harness's live message history into session messages.

Deep Agents keeps LangChain message dicts (``type: human/ai/tool``, flat or under ``data``); other adapters keep
OpenAI-style dicts. Each user message starts a turn, and every assistant message of that turn folds into one session
message, as a run streams it: text from a step that requested tools becomes reasoning, and tool messages are dropped.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from nemo_agents_plugin.fabric.streaming import reasoning_from_message, requested_tools, text_from_content
from nemo_agents_plugin.session_events import SessionMessage, SessionToolCall

_ROLES = {"human": "user", "user": "user", "ai": "assistant", "assistant": "assistant"}


def session_messages(history: Sequence[Any]) -> list[SessionMessage]:
    """Return one user message per user turn and one assistant message per agent reply, chained by ``parent_id``."""
    messages: list[SessionMessage] = []
    for index, raw in enumerate(history):
        message = _unwrap(raw)
        role = _ROLES.get(str(message.get("role") or message.get("type")))
        if role is None:
            continue
        raw_id = message.get("id")
        message_id = raw_id if isinstance(raw_id, str) else f"message-{index}"
        parent_id = messages[-1].id if messages else None
        if role == "user":
            text = text_from_content(message.get("content")) or ""
            messages.append(SessionMessage(id=message_id, parent_id=parent_id, role="user", text=text))
            continue
        if not messages or messages[-1].role != "assistant":
            messages.append(SessionMessage(id=message_id, parent_id=parent_id, role="assistant"))
        _fold_assistant(messages[-1], message)
    return messages


def _unwrap(raw: Any) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        return {}
    data = raw.get("data")
    if isinstance(data, Mapping) and "content" not in raw:
        return {"type": raw.get("type"), **data}
    return raw


def _fold_assistant(turn: SessionMessage, message: Mapping[str, Any]) -> None:
    text = text_from_content(message.get("content"))
    reasoning = reasoning_from_message(message)
    if requested_tools({}, message):
        reasoning, text = _join(reasoning, text), None
    turn.text = _join(turn.text, text) or ""
    turn.reasoning = _join(turn.reasoning, reasoning)
    turn.tool_calls.extend(_tool_calls(message))


def _join(*parts: str | None) -> str | None:
    return "\n\n".join(part for part in parts if part) or None


def _tool_calls(message: Mapping[str, Any]) -> list[SessionToolCall]:
    content = message.get("content")
    blocks = [part for part in content if isinstance(part, Mapping)] if isinstance(content, list) else []
    calls = [*(message.get("tool_calls") or ()), *(part for part in blocks if part.get("type") == "tool_use")]
    return [tool_call for call in calls if (tool_call := _tool_call(call)) is not None]


def _tool_call(call: Any) -> SessionToolCall | None:
    if not isinstance(call, Mapping) or not isinstance(call.get("id"), str):
        return None
    function = call.get("function")
    name = function.get("name") if isinstance(function, Mapping) else call.get("name")
    return SessionToolCall(id=call["id"], name=name) if isinstance(name, str) else None
