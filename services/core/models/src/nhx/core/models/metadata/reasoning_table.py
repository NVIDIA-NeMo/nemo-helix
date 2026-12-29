# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import re
from dataclasses import dataclass
from typing import Any

from nemo_helix_plugin.models.types import ModelMetadata, ModelReasoning, ReasoningBudget, SystemPromptSwitch

REASONING_TABLE_SOURCE = "reasoning-table"


@dataclass(frozen=True)
class _FamilyRule:
    pattern: re.Pattern[str]
    reasoning: ModelReasoning | None


def _rule(pattern: str, **reasoning: Any) -> _FamilyRule:
    return _FamilyRule(re.compile(pattern), ModelReasoning(**reasoning))


def _no_reasoning(pattern: str) -> _FamilyRule:
    return _FamilyRule(re.compile(pattern), None)


def _openai(pattern: str, *effort_levels: str) -> _FamilyRule:
    return _rule(pattern, effort_levels=list(effort_levels), upstream_validates=True)


_TOGGLE = "enable_thinking"
_THINK_SWITCH = SystemPromptSwitch(on="/think", off="/no_think")
_DETAILED_THINKING_SWITCH = SystemPromptSwitch(on="detailed thinking on", off="detailed thinking off")
_TEMPLATE_BUDGET = ReasoningBudget(field="reasoning_budget", in_chat_template=True)

# Open-weight rows mirror each family's Hugging Face chat template; the first matching row wins.
_FAMILY_RULES: tuple[_FamilyRule, ...] = (
    _rule(r"nemotron-?3[._-]5-content-safety", thinking_toggle=_TOGGLE),
    _no_reasoning(r"embed|rerank|safety|guard"),
    _rule(r"nemotron-?3-nano-omni|nemotron-cascade-2", thinking_toggle=_TOGGLE, budget=_TEMPLATE_BUDGET),
    _rule(
        r"nemotron-?3-super|nemotron-labs-3-puzzle",
        thinking_toggle=_TOGGLE,
        effort_flags={"low": "low_effort", "high": None},
    ),
    _rule(
        r"nemotron-?3-ultra|nemotron-?3[._-]5-(super|bolt-74b)|nemotron-labs-dory",
        thinking_toggle=_TOGGLE,
        effort_flags={"medium": "medium_effort", "high": None},
    ),
    _rule(r"nemotron-?3(?!\d|-8b)|nemotron-(cascade|orchestrator|terminal)", thinking_toggle=_TOGGLE),
    _rule(r"nemotron-nano-(9b|12b)-v2|llama-3[._]3-nemotron-super-49b-v1[._]5", system_prompt_switch=_THINK_SWITCH),
    _rule(
        r"llama-3[._][13]-nemotron-(nano-[48]b|super-49b|ultra-253b)-v1",
        system_prompt_switch=_DETAILED_THINKING_SWITCH,
    ),
    _rule(
        r"nemotron-h-\d+b-reasoning",
        system_prompt_switch=SystemPromptSwitch(on="{'reasoning': True}", off="{'reasoning': False}"),
    ),
    _rule(r"(openreasoning|opencodereasoning|acereason)-nemotron", always_on=True),
    _no_reasoning(r"qwen3-(coder|asr|tts)|qwen3-.*instruct"),
    _rule(r"qwen3-.*thinking", always_on=True),
    _rule(r"deepseek-r1", always_on=True),
    _rule(r"qwen3", thinking_toggle=_TOGGLE),
    _rule(r"qwen2", always_on=False),
    _rule(r"deepseek-v3[._-][12]", thinking_toggle="thinking"),
    _rule(r"deepseek-v4[._-]1(?!\d)", thinking_toggle=_TOGGLE, effort_levels=["low", "medium", "high", "max"]),
    _rule(r"deepseek-v4", effort_levels=["low", "high", "max"]),
    _rule(r"mistral-small-4(?!\d)", effort_levels=["none", "high"]),
    _rule(r"mistral-large-4(?!\d)", effort_levels=["low", "medium", "high"], always_on=True),
    _rule(r"gpt-oss", effort_levels=["low", "medium", "high"]),
    _openai(r"^gpt-6-(luna|sol)|^gpt-6\.1-terra", "none", "low", "medium", "high", "xhigh", "max"),
    _openai(r"^gpt-6(\.\d+)?-astra|^gpt-6\.[12]-sol", "low", "medium", "high", "xhigh", "max"),
    _openai(r"^gpt-6"),
    # GPT-5 rows follow LiteLLM's per-model effort flags.
    _openai(r"^gpt-5\.[45]-pro", "medium", "high", "xhigh"),
    _openai(r"^gpt-5\.(1-codex-max|2-pro|2-codex)", "minimal", "low", "medium", "high", "xhigh"),
    _openai(r"^gpt-5\.(4-(mini|nano)|[56])", "none", "low", "medium", "high", "xhigh"),
    _openai(r"^gpt-5\.[24](-\d|$)", "none", "minimal", "low", "medium", "high", "xhigh"),
    _openai(r"^gpt-5\.1(-\d|-chat|$)", "none", "minimal", "low", "medium", "high"),
    _openai(r"^gpt-5", "minimal", "low", "medium", "high"),
    _openai(r"^o\d(-|$)"),
    _rule(r"^(gpt-[34]|chatgpt-)", always_on=False),
)


def family_reasoning(model_id: str) -> ModelReasoning | None:
    name = model_id.rsplit("/", 1)[-1].lower()
    for rule in _FAMILY_RULES:
        if rule.pattern.search(name):
            return rule.reasoning
    return None


def merge_reasoning(primary: ModelReasoning | None, fallback: ModelReasoning | None) -> ModelReasoning | None:
    if primary is None or fallback is None:
        return primary or fallback
    return ModelReasoning(
        effort_levels=primary.effort_levels or fallback.effort_levels,
        thinking_toggle=primary.thinking_toggle or fallback.thinking_toggle,
        effort_flags=primary.effort_flags or ({} if primary.effort_levels else fallback.effort_flags),
        system_prompt_switch=primary.system_prompt_switch or fallback.system_prompt_switch,
        budget=primary.budget or fallback.budget,
        always_on=primary.always_on if primary.always_on is not None else fallback.always_on,
        thinking_types=primary.thinking_types or fallback.thinking_types,
        upstream_validates=(
            primary.upstream_validates if primary.upstream_validates is not None else fallback.upstream_validates
        ),
    )


def with_family_reasoning(metadata: ModelMetadata | None, model_id: str) -> ModelMetadata | None:
    family = family_reasoning(model_id)
    if family is None:
        return metadata
    if metadata is None:
        return ModelMetadata(reasoning=family, sources=[REASONING_TABLE_SOURCE])
    merged = merge_reasoning(metadata.reasoning, family)
    if merged == metadata.reasoning:
        return metadata
    return metadata.model_copy(update={"reasoning": merged, "sources": [*metadata.sources, REASONING_TABLE_SOURCE]})
