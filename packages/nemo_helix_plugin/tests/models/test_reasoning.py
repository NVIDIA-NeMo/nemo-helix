# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from typing import Any

import pytest
from nemo_helix_plugin.models.reasoning import apply_reasoning
from nemo_helix_plugin.models.types import ModelReasoning, ReasoningBudget, SystemPromptSwitch

TOGGLE = ModelReasoning(thinking_toggle="enable_thinking")
EFFORT_WITH_OFF = ModelReasoning(effort_levels=["none", "low", "high"], thinking_toggle="enable_thinking")
LIGHTNING_ON_NGC = ModelReasoning(
    thinking_toggle="enable_thinking", budget=ReasoningBudget(field="reasoning_budget", minimum=-1, maximum=32768)
)
VALIDATES = ModelReasoning(effort_levels=["low", "high"], upstream_validates=True)
SUPER = ModelReasoning(thinking_toggle="enable_thinking", effort_flags={"low": "low_effort", "high": None})
OMNI = ModelReasoning(
    thinking_toggle="enable_thinking", budget=ReasoningBudget(field="reasoning_budget", in_chat_template=True)
)
THINK_SWITCH = ModelReasoning(system_prompt_switch=SystemPromptSwitch(on="/think", off="/no_think"))


@pytest.mark.parametrize(
    ("controls", "body", "expected_body", "expected_notes"),
    [
        pytest.param(
            TOGGLE,
            {"reasoning": {"enabled": False}},
            {"chat_template_kwargs": {"enable_thinking": False}},
            [],
            id="off",
        ),
        pytest.param(EFFORT_WITH_OFF, {"reasoning": {"effort": "none"}}, {"reasoning_effort": "none"}, [], id="none"),
        pytest.param(
            EFFORT_WITH_OFF,
            {"reasoning": {"effort": "low"}},
            {"reasoning_effort": "low", "chat_template_kwargs": {"enable_thinking": True}},
            [],
            id="effort",
        ),
        pytest.param(
            ModelReasoning(always_on=False),
            {"reasoning": {"enabled": True}},
            {},
            ["the model has no known way to turn reasoning on"],
            id="no-way-to-turn-on",
        ),
        pytest.param(ModelReasoning(always_on=True), {"reasoning": {"enabled": True}}, {}, [], id="already-on"),
        pytest.param(
            TOGGLE,
            {"reasoning": {"effort": "medium"}},
            {"chat_template_kwargs": {"enable_thinking": True}},
            ["the model does not accept reasoning effort 'medium' (supported: none)"],
            id="unsupported-effort",
        ),
        pytest.param(
            LIGHTNING_ON_NGC,
            {"reasoning": {"enabled": True, "max_tokens": 100_000}},
            {"chat_template_kwargs": {"enable_thinking": True}, "reasoning_budget": 32768},
            [],
            id="budget-clamped",
        ),
        pytest.param(
            TOGGLE,
            {"reasoning": {"enabled": False}, "chat_template_kwargs": {"enable_thinking": True}},
            {"chat_template_kwargs": {"enable_thinking": True}},
            [],
            id="client-fields-win",
        ),
        pytest.param(
            ModelReasoning(always_on=True),
            {"reasoning": {"enabled": False}},
            {},
            ["the model always reasons and cannot turn it off"],
            id="always-on",
        ),
        pytest.param(
            None,
            {"reasoning": {"effort": "high"}},
            {"reasoning": {"effort": "high"}},
            [],
            id="unknown-model-passes-through",
        ),
        pytest.param(VALIDATES, {"reasoning": {"effort": "xhigh"}}, {"reasoning_effort": "xhigh"}, [], id="validated"),
        pytest.param(
            ModelReasoning(upstream_validates=True),
            {"reasoning": {"enabled": False}},
            {"reasoning_effort": "none"},
            [],
            id="validated-off",
        ),
        pytest.param(
            VALIDATES,
            {"reasoning": {"enabled": False}},
            {},
            ["the model has no known way to turn reasoning off"],
            id="validated-off-without-none-level",
        ),
        pytest.param(
            ModelReasoning(effort_levels=["none", "low", "medium", "high"]),
            {"reasoning": {"enabled": True}},
            {"reasoning_effort": "medium"},
            [],
            id="on-for-effort-only-model",
        ),
        pytest.param(
            ModelReasoning(effort_levels=["none", "low", "high"]),
            {"reasoning": {"enabled": True}},
            {"reasoning_effort": "low"},
            [],
            id="on-without-a-medium-level",
        ),
        pytest.param(
            SUPER,
            {"reasoning": {"effort": "low"}},
            {"chat_template_kwargs": {"enable_thinking": True, "low_effort": True}},
            [],
            id="effort-flag",
        ),
        pytest.param(
            SUPER,
            {"reasoning": {"effort": "high"}},
            {"chat_template_kwargs": {"enable_thinking": True, "low_effort": False}},
            [],
            id="default-effort-clears-other-flags",
        ),
        pytest.param(
            OMNI,
            {"reasoning": {"max_tokens": 2048}},
            {"chat_template_kwargs": {"enable_thinking": True, "reasoning_budget": 2048}},
            [],
            id="budget-turns-thinking-on",
        ),
        pytest.param(
            TOGGLE,
            {"reasoning": {"enabled": True}, "chat_template_kwargs": None},
            {"chat_template_kwargs": {"enable_thinking": True}},
            [],
            id="null-template-kwargs-replaced",
        ),
        pytest.param(
            THINK_SWITCH,
            {"messages": [{"role": "user", "content": "hi"}], "reasoning": {"enabled": False}},
            {"messages": [{"role": "system", "content": "/no_think"}, {"role": "user", "content": "hi"}]},
            [],
            id="system-switch-added",
        ),
        pytest.param(
            THINK_SWITCH,
            {"messages": [{"role": "system", "content": "Be brief."}], "reasoning": {"enabled": True}},
            {"messages": [{"role": "system", "content": "/think\nBe brief."}]},
            [],
            id="system-switch-prepended",
        ),
        pytest.param(
            THINK_SWITCH,
            {"messages": [{"role": "system", "content": "/think Be brief."}], "reasoning": {"enabled": False}},
            {"messages": [{"role": "system", "content": "/think Be brief."}]},
            ["the system message already says '/think', so the reasoning switch was not added"],
            id="system-switch-client-wins",
        ),
        pytest.param(
            THINK_SWITCH,
            {
                "messages": [{"role": "system", "content": "Docs: https://x.dev/thinking-guide and x.dev/think"}],
                "reasoning": {"enabled": False},
            },
            {
                "messages": [
                    {"role": "system", "content": "/no_think\nDocs: https://x.dev/thinking-guide and x.dev/think"}
                ]
            },
            [],
            id="system-switch-ignores-lookalike-text",
        ),
    ],
)
def test_apply_reasoning(
    controls: ModelReasoning | None, body: dict[str, Any], expected_body: dict[str, Any], expected_notes: list[str]
) -> None:
    assert apply_reasoning(body, controls) == expected_notes
    assert body == expected_body


@pytest.mark.parametrize(
    ("controls", "max_tokens"),
    [(OMNI, -5), (ModelReasoning(budget=ReasoningBudget(field="max_thinking_tokens", minimum=1)), 0)],
    ids=["negative", "below-model-minimum"],
)
def test_apply_reasoning_rejects_a_budget_it_cannot_honor(controls: ModelReasoning, max_tokens: int) -> None:
    with pytest.raises(ValueError):
        apply_reasoning({"reasoning": {"max_tokens": max_tokens}}, controls)


@pytest.mark.parametrize(
    ("budget", "native"),
    [
        (ReasoningBudget(field="reasoning_budget", minimum=1024), {"reasoning_budget": 4096}),
        (
            ReasoningBudget(field="thinking_budget", minimum=1024, in_chat_template=True),
            {"chat_template_kwargs": {"thinking_budget": 4096}},
        ),
    ],
    ids=["request-field", "template-kwarg"],
)
def test_apply_reasoning_keeps_the_callers_own_budget_over_a_cap_below_the_minimum(
    budget: ReasoningBudget, native: dict[str, Any]
) -> None:
    body = {"reasoning": {"max_tokens": 100}, **native}

    apply_reasoning(body, ModelReasoning(budget=budget))

    assert body == native
