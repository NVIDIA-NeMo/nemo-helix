# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tool-call and tool-result rails for chat completions that pass through IGW.

A tool-calling conversation crosses the model boundary twice. The model returns ``tool_calls``,
which ``tool_call`` rails check before the client runs them. The client then sends the results back
as ``role: "tool"`` messages, which ``tool_result`` rails check before they reach the model.

Only IORails runs these rails: LLMRails ignores them. So the plugin always checks tool traffic on
IORails, on an engine built from the config's tool rails alone (:func:`tool_rails_view`). That keeps
the check independent of where the config's input and output rails run, and of whether IORails can
serve them.
"""

import hashlib
from dataclasses import dataclass, field, replace
from typing import Any

from nemo_guardrails_plugin.llmrails_cache import GuardrailConfigSource, StableRailsConfig
from nemoguardrails import RailsConfig as LibraryRailsConfig
from nemoguardrails.guardrails.iorails import IORails
from nemoguardrails.rails.llm.options import GenerationResponse

TOOL_CALL_RAIL_TYPE = "tool_call"
TOOL_RESULT_RAIL_TYPE = "tool_result"

# Before NeMo Guardrails 0.25 the rails were named for the wrong side of the call, and stored configs
# may still use those names.
_DEPRECATED_SECTION_NAMES = {TOOL_CALL_RAIL_TYPE: "tool_output", TOOL_RESULT_RAIL_TYPE: "tool_input"}


def _section_has_flows(section: Any) -> bool:
    if not isinstance(section, dict):
        return False
    per_tool = section.get("per_tool")
    return bool(section.get("flows")) or (isinstance(per_tool, dict) and any(per_tool.values()))


def _source_has_tool_rails(source: GuardrailConfigSource, rail_type: str) -> bool:
    rails = source.rails.rails
    if rails is None:
        return False
    return _section_has_flows(getattr(rails, rail_type, None)) or _section_has_flows(
        getattr(rails, _DEPRECATED_SECTION_NAMES[rail_type], None)
    )


def source_has_tool_call_rails(source: GuardrailConfigSource) -> bool:
    """Whether ``source`` configures any rail on the tool calls a model returns."""
    return _source_has_tool_rails(source, TOOL_CALL_RAIL_TYPE)


def source_has_tool_result_rails(source: GuardrailConfigSource) -> bool:
    """Whether ``source`` configures any rail on the tool results a client sends back."""
    return _source_has_tool_rails(source, TOOL_RESULT_RAIL_TYPE)


def tool_rails_view(stable: StableRailsConfig) -> StableRailsConfig:
    """The config reduced to what its tool rails need: models, prompts, rail settings and tool rails.

    IORails refuses a config that has any rail it can't run, so an engine for the tool rails can't be
    built from a config whose input or output rails need LLMRails. Leaving those rails out lets the
    tool rails run on IORails anyway.

    Raises ``ValueError`` when IORails can't run the tool rails either, such as a regex tool rail
    listed under ``flows`` (regex tool rails are per tool only).
    """
    dumped = stable.rails.model_dump(mode="json", exclude_none=True)
    rails = dumped.get("rails", {})
    view = LibraryRailsConfig.model_validate(
        {
            "models": dumped.get("models", []),
            "prompts": dumped.get("prompts"),
            "rails": {
                key: rails[key] for key in ("config", TOOL_CALL_RAIL_TYPE, TOOL_RESULT_RAIL_TYPE) if key in rails
            },
        }
    )
    if (reason := IORails.unsupported_reason(view)) is not None:
        raise ValueError(f"The guardrail config's tool rails can't run: {reason}")
    # A distinct cache key, so the tool engine never shares a slot with the config's full engine.
    content_hash = hashlib.sha256(f"{stable.content_hash}:tool-rails".encode()).hexdigest()
    return replace(stable, rails=view, content_hash=content_hash)


def current_tool_exchange(messages: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """The tool exchange this request sends back to the model, or None when it sends none.

    That is the last assistant message with ``tool_calls`` and the ``role: "tool"`` messages after it,
    when no assistant reply has followed them. An exchange the model has already answered was checked
    when the client first sent it. Later user messages are left out: input rails check those.
    """
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        if not message.get("tool_calls"):
            # The model has replied since the last tool exchange.
            return None
        results = [m for m in messages[index + 1 :] if isinstance(m, dict) and m.get("role") == "tool"]
        return [message, *results] if results else None
    return None


def response_tool_call_message(response_body: Any) -> dict[str, Any] | None:
    """The first choice's assistant message when it carries tool calls, else None."""
    try:
        message = response_body["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return None
    if isinstance(message, dict) and message.get("tool_calls"):
        return message
    return None


def request_tools(request_body: dict[str, Any]) -> list[dict[str, Any]]:
    """The tools the request declares; ``tool_call`` rails block a call to any other tool."""
    tools = request_body.get("tools")
    return list(tools) if isinstance(tools, list) else []


@dataclass
class _StreamedToolCall:
    id: str | None = None
    type: str | None = None
    name: str = ""
    arguments: str = ""


@dataclass
class StreamedToolCalls:
    """Tool calls reassembled from the ``delta.tool_calls`` fragments of a streamed response.

    A model streams each call as fragments keyed by ``index``: the id, type and name arrive once, the
    arguments in pieces. They are held back until the stream ends so the complete calls can be
    checked before any of them reach the client.
    """

    _calls: dict[int, _StreamedToolCall] = field(default_factory=dict)

    def add_chunk(self, chunk: dict[str, Any]) -> None:
        """Record the tool-call fragments in an upstream chat-completion chunk, if any."""
        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return
        delta = choices[0].get("delta")
        if not isinstance(delta, dict) or not isinstance(delta.get("tool_calls"), list):
            return
        for position, fragment in enumerate(delta["tool_calls"]):
            if not isinstance(fragment, dict):
                continue
            index = fragment.get("index", position)
            call = self._calls.setdefault(index if isinstance(index, int) else position, _StreamedToolCall())
            if isinstance(fragment.get("id"), str):
                call.id = fragment["id"]
            if isinstance(fragment.get("type"), str):
                call.type = fragment["type"]
            function = fragment.get("function")
            if isinstance(function, dict):
                if isinstance(function.get("name"), str):
                    call.name += function["name"]
                if isinstance(function.get("arguments"), str):
                    call.arguments += function["arguments"]

    def __bool__(self) -> bool:
        return bool(self._calls)

    def as_message(self) -> dict[str, Any]:
        """The calls as a complete assistant message, the shape the tool-call check reads."""
        return {"role": "assistant", "content": None, "tool_calls": self.tool_calls()}

    def tool_calls(self, *, with_index: bool = False) -> list[dict[str, Any]]:
        """The complete calls in index order; ``with_index`` adds the ``index`` a streamed delta carries."""
        calls = []
        for index in sorted(self._calls):
            call = self._calls[index]
            entry: dict[str, Any] = {
                "id": call.id,
                "type": call.type or "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            calls.append({"index": index, **entry} if with_index else entry)
        return calls


def without_tool_call_deltas(chunk: dict[str, Any]) -> dict[str, Any] | None:
    """The chunk with its ``delta.tool_calls`` removed, or None when nothing else was in it."""
    choices = chunk.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return chunk
    first = choices[0]
    delta = first.get("delta")
    if not isinstance(delta, dict) or "tool_calls" not in delta:
        return chunk
    remaining = {key: value for key, value in delta.items() if key != "tool_calls"}
    if not remaining and first.get("finish_reason") is None and not chunk.get("usage"):
        return None
    return {**chunk, "choices": [{**first, "delta": remaining}, *choices[1:]]}


def blocked_rail_details(generation_response: GenerationResponse) -> tuple[str | None, list[dict[str, Any]] | None]:
    """The reason the blocking rail gave, and the tool calls or results it blocked, if any.

    IORails results carry both in the blocking rail's ``additional_info``. LLMRails reports the rail's
    ``RailOutcome`` as the return value of the action that blocked.
    """
    log = generation_response.log
    for rail in log.activated_rails if log else []:
        if not rail.stop:
            continue
        info = rail.additional_info or {}
        reason = info.get("reason") if isinstance(info.get("reason"), str) else None
        violations = info.get("tool_violations") if isinstance(info.get("tool_violations"), list) else None
        if reason is None:
            for action in rail.executed_actions:
                candidate = getattr(action.return_value, "reason", None)
                if isinstance(candidate, str) and candidate:
                    reason = candidate
        return reason, violations
    return None, None
