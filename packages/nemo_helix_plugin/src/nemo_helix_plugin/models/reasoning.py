# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import re
from typing import Any

from nemo_helix_plugin.models.types import ModelReasoning, ReasoningBudget, SystemPromptSwitch
from pydantic import BaseModel, ConfigDict, Field

REASONING_FIELD = "reasoning"
REASONING_EFFORT_FIELD = "reasoning_effort"
CHAT_TEMPLATE_KWARGS_FIELD = "chat_template_kwargs"
THINKING_FIELD = "thinking"
OUTPUT_CONFIG_FIELD = "output_config"
OFF_EFFORT = "none"
DEFAULT_ON_EFFORT = "medium"
DEFAULT_THINKING_BUDGET = 4096
# Anthropic rejects a thinking budget under 1024 or not below the request's max_tokens.
MIN_THINKING_BUDGET = 1024


class ReasoningRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool | None = Field(default=None, description="Turn reasoning on or off.")
    effort: str | None = Field(
        default=None, description="Reasoning effort, such as `low` or `high`; `none` turns it off."
    )
    max_tokens: int | None = Field(default=None, ge=0, description="Most tokens the model may spend reasoning.")

    @property
    def turns_off(self) -> bool:
        return self.enabled is False or self.effort == OFF_EFFORT

    @property
    def is_empty(self) -> bool:
        return self.enabled is None and self.effort is None and self.max_tokens is None


def _pop_request(body: dict[str, Any]) -> ReasoningRequest | None:
    if REASONING_FIELD not in body:
        return None
    value = body.pop(REASONING_FIELD)
    if value is None:
        return None
    request = ReasoningRequest.model_validate(value)
    return None if request.is_empty else request


def apply_reasoning(body: dict[str, Any], controls: ModelReasoning | None) -> list[str]:
    if controls is None:
        return []
    request = _pop_request(body)
    if request is None:
        return []

    notes: list[str] = []
    if request.turns_off:
        _turn_off(body, controls, notes)
    elif request.effort is not None:
        _set_effort(body, controls, request.effort, notes)
    elif request.enabled or request.max_tokens is not None:
        _turn_on(body, controls, notes)

    if request.max_tokens is not None and not request.turns_off:
        _set_budget(body, controls.budget, request.max_tokens, notes)
    return notes


def apply_messages_reasoning(body: dict[str, Any], controls: ModelReasoning | None) -> list[str]:
    if controls is None:
        return []
    request = _pop_request(body)
    if request is None:
        return []
    types = controls.thinking_types
    if not types:
        return ["the model's thinking types are unknown, so the reasoning setting was not applied"]

    notes: list[str] = []
    if request.turns_off:
        if "disabled" in types:
            body.setdefault(THINKING_FIELD, {"type": "disabled"})
        else:
            notes.append("the model cannot turn thinking off")
        return notes

    if request.max_tokens is not None and request.effort is None and "enabled" in types:
        _set_thinking_budget(body, request.max_tokens, notes)
        return notes
    if "adaptive" not in types:
        if "enabled" not in types:
            notes.append("the model does not support adaptive or budgeted thinking")
            return notes
        _set_thinking_budget(body, request.max_tokens, notes)
        if request.effort is not None:
            notes.append(f"the model takes a thinking budget, not an effort, so {request.effort!r} was ignored")
        return notes
    body.setdefault(THINKING_FIELD, {"type": "adaptive"})
    if request.max_tokens is not None:
        notes.append("adaptive thinking takes no token budget, so max_tokens was ignored")
    if request.effort is not None and _accepts_effort(controls, request.effort, notes):
        output_config = body.setdefault(OUTPUT_CONFIG_FIELD, {})
        if isinstance(output_config, dict):
            output_config.setdefault("effort", request.effort)
    return notes


def _set_thinking_budget(body: dict[str, Any], requested: int | None, notes: list[str]) -> None:
    if requested is not None and requested < MIN_THINKING_BUDGET:
        raise ValueError(f"max_tokens {requested} is below the model's minimum of {MIN_THINKING_BUDGET}")
    budget = _fit_thinking_budget(body, requested)
    if budget is None:
        notes.append("max_tokens leaves no room for a thinking budget, so thinking was not turned on")
        return
    if requested is not None and budget != requested:
        notes.append(f"the thinking budget was changed from {requested} to {budget} to fit the model's limits")
    body.setdefault(THINKING_FIELD, {"type": "enabled", "budget_tokens": budget})


def _fit_thinking_budget(body: dict[str, Any], requested: int | None) -> int | None:
    max_tokens = body.get("max_tokens")
    if not isinstance(max_tokens, int):
        if requested is None:
            return DEFAULT_THINKING_BUDGET
        return requested
    if max_tokens <= MIN_THINKING_BUDGET:
        return None
    if requested is None:
        return min(DEFAULT_THINKING_BUDGET, max(MIN_THINKING_BUDGET, max_tokens // 2))
    return min(requested, max_tokens - 1)


def _accepts_effort(controls: ModelReasoning, effort: str, notes: list[str]) -> bool:
    if effort in controls.effort_levels or controls.upstream_validates:
        return True
    supported = ", ".join(controls.effort_levels) or "none"
    notes.append(f"the model does not accept reasoning effort {effort!r} (supported: {supported})")
    return False


def _turn_on(body: dict[str, Any], controls: ModelReasoning, notes: list[str]) -> None:
    if controls.thinking_toggle is not None:
        _set_template_kwarg(body, controls.thinking_toggle, True)
    elif controls.system_prompt_switch is not None:
        _set_system_switch(body, controls.system_prompt_switch, enabled=True, notes=notes)
    else:
        effort = _default_on_effort(controls)
        if effort is not None:
            body.setdefault(REASONING_EFFORT_FIELD, effort)
        elif not controls.always_on:
            notes.append("the model has no known way to turn reasoning on")


def _default_on_effort(controls: ModelReasoning) -> str | None:
    levels = [level for level in controls.effort_levels if level != OFF_EFFORT]
    if DEFAULT_ON_EFFORT in levels or (not levels and controls.upstream_validates):
        return DEFAULT_ON_EFFORT
    if levels:
        return levels[0]
    return None


def _turn_off(body: dict[str, Any], controls: ModelReasoning, notes: list[str]) -> None:
    if controls.always_on:
        notes.append("the model always reasons and cannot turn it off")
    elif OFF_EFFORT in controls.effort_levels:
        body.setdefault(REASONING_EFFORT_FIELD, OFF_EFFORT)
    elif controls.thinking_toggle is not None:
        _set_template_kwarg(body, controls.thinking_toggle, False)
    elif controls.system_prompt_switch is not None:
        _set_system_switch(body, controls.system_prompt_switch, enabled=False, notes=notes)
    elif controls.upstream_validates and not controls.effort_levels:
        body.setdefault(REASONING_EFFORT_FIELD, OFF_EFFORT)
    else:
        notes.append("the model has no known way to turn reasoning off")


def _set_effort(body: dict[str, Any], controls: ModelReasoning, effort: str, notes: list[str]) -> None:
    if effort in controls.effort_levels or (controls.upstream_validates and effort not in controls.effort_flags):
        body.setdefault(REASONING_EFFORT_FIELD, effort)
        _turn_on(body, controls, notes)
        return
    if effort in controls.effort_flags:
        _turn_on(body, controls, notes)
        selected = controls.effort_flags[effort]
        for flag in controls.effort_flags.values():
            if flag is not None:
                _set_template_kwarg(body, flag, flag == selected)
        return
    supported = ", ".join([*controls.effort_levels, *controls.effort_flags]) or "none"
    notes.append(f"the model does not accept reasoning effort {effort!r} (supported: {supported})")
    _turn_on(body, controls, notes)


def _caller_set(body: dict[str, Any], budget: ReasoningBudget) -> bool:
    if not budget.in_chat_template:
        return budget.field in body
    kwargs = body.get(CHAT_TEMPLATE_KWARGS_FIELD)
    return isinstance(kwargs, dict) and budget.field in kwargs


def _set_template_kwarg(body: dict[str, Any], key: str, value: object) -> None:
    if body.get(CHAT_TEMPLATE_KWARGS_FIELD) is None:
        body[CHAT_TEMPLATE_KWARGS_FIELD] = {}
    kwargs = body[CHAT_TEMPLATE_KWARGS_FIELD]
    if isinstance(kwargs, dict):
        kwargs.setdefault(key, value)


def _set_system_switch(body: dict[str, Any], switch: SystemPromptSwitch, *, enabled: bool, notes: list[str]) -> None:
    text = switch.on if enabled else switch.off
    opposite = switch.off if enabled else switch.on
    messages = body.get("messages")
    if not isinstance(messages, list):
        return
    first = messages[0] if messages else None
    if not (isinstance(first, dict) and first.get("role") == "system"):
        messages.insert(0, {"role": "system", "content": text})
        return
    content = first.get("content")
    if not isinstance(content, str):
        notes.append("the system message is not plain text, so the reasoning switch was not added")
        return
    if _has_switch(content, text):
        return
    if _has_switch(content, opposite):
        notes.append(f"the system message already says {opposite!r}, so the reasoning switch was not added")
        return
    first["content"] = f"{text}\n{content}" if content else text


def _has_switch(content: str, text: str) -> bool:
    return re.search(rf"(?<![\w/]){re.escape(text)}(?!\w)", content) is not None


def _set_budget(body: dict[str, Any], budget: ReasoningBudget | None, max_tokens: int, notes: list[str]) -> None:
    if budget is None:
        notes.append("the model has no known reasoning token budget")
        return
    if _caller_set(body, budget):
        return
    if budget.minimum is not None and max_tokens < budget.minimum:
        raise ValueError(f"max_tokens {max_tokens} is below the model's minimum of {budget.minimum}")
    clamped = max_tokens
    if budget.maximum is not None:
        clamped = min(clamped, budget.maximum)
    if budget.in_chat_template:
        _set_template_kwarg(body, budget.field, clamped)
    else:
        body.setdefault(budget.field, clamped)
