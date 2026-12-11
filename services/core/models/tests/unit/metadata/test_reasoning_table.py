# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nemo_helix_plugin.models.types import ModelReasoning, ReasoningBudget, SystemPromptSwitch
from nhx.core.models.metadata.reasoning_table import family_reasoning

TOGGLE = ModelReasoning(thinking_toggle="enable_thinking")


def _openai(*effort_levels: str) -> ModelReasoning:
    return ModelReasoning(effort_levels=list(effort_levels), upstream_validates=True)


NO_OFF_OPENAI = _openai("low", "medium", "high", "xhigh", "max")


@pytest.mark.parametrize(
    ("model_id", "expected"),
    [
        ("nemotron3-5-lightning", TOGGLE),
        (
            "nvidia/nemotron-3-super-120b-a12b",
            ModelReasoning(thinking_toggle="enable_thinking", effort_flags={"low": "low_effort", "high": None}),
        ),
        (
            "nvidia/NVIDIA-Nemotron-3-Ultra-550B-A55B-NVFP4",
            ModelReasoning(thinking_toggle="enable_thinking", effort_flags={"medium": "medium_effort", "high": None}),
        ),
        (
            "nvidia/Nemotron-3-Nano-Omni-30B-A3B-Reasoning-BF16",
            ModelReasoning(
                thinking_toggle="enable_thinking",
                budget=ReasoningBudget(field="reasoning_budget", in_chat_template=True),
            ),
        ),
        (
            "nvidia/llama-3.3-nemotron-super-49b-v1.5",
            ModelReasoning(system_prompt_switch=SystemPromptSwitch(on="/think", off="/no_think")),
        ),
        (
            "nvidia/Llama-3_1-Nemotron-Ultra-253B-v1",
            ModelReasoning(
                system_prompt_switch=SystemPromptSwitch(on="detailed thinking on", off="detailed thinking off")
            ),
        ),
        ("nvidia/OpenReasoning-Nemotron-32B", ModelReasoning(always_on=True)),
        ("nvidia/nemotron-3-8b-chat-4k-sft", None),
        ("Qwen/Qwen3-32B", TOGGLE),
        ("Qwen/Qwen2.5-72B-Instruct", ModelReasoning(always_on=False)),
        ("unsloth/Qwen3.5-9B-GGUF", TOGGLE),
        ("Qwen/Qwen3-235B-A22B-Instruct-2507", None),
        ("Qwen/Qwen3-235B-A22B-Thinking-2507", ModelReasoning(always_on=True)),
        ("Qwen/Qwen3-Next-80B-A3B-Instruct", None),
        ("Qwen/Qwen3-Next-80B-A3B-Thinking", ModelReasoning(always_on=True)),
        ("qwen/qwen3-coder-480b-a35b-instruct", None),
        ("Qwen/Qwen3-Embedding-8B", None),
        ("Qwen/Qwen3-Reranker-4B", None),
        ("nvidia/nemotron-3-embed-1b", None),
        ("nvidia/nemotron-3-content-safety", None),
        ("nvidia/Nemotron-3.5-Content-Safety", TOGGLE),
        ("o200k-base", None),
        ("mistralai/Mistral-Small-4-119B-2603", ModelReasoning(effort_levels=["none", "high"])),
        ("mistralai/mistral-large-4-0", ModelReasoning(effort_levels=["low", "medium", "high"], always_on=True)),
        ("mistralai/Mistral-Small-24B-Instruct-2501", None),
        ("meta/llama-3.3-70b-instruct", None),
        ("deepseek-ai/DeepSeek-R1-0528-Qwen3-8B", ModelReasoning(always_on=True)),
        (
            "deepseek-ai/DeepSeek-V4.1-Flash-1017",
            ModelReasoning(thinking_toggle="enable_thinking", effort_levels=["low", "medium", "high", "max"]),
        ),
        ("deepseek-ai/DeepSeek-V4-Flash-0731", ModelReasoning(effort_levels=["low", "high", "max"])),
        ("gpt-4o", ModelReasoning(always_on=False)),
        ("gpt-6-astra", NO_OFF_OPENAI),
        ("gpt-6.2-sol", NO_OFF_OPENAI),
        ("gpt-6.1-terra", _openai("none", "low", "medium", "high", "xhigh", "max")),
        ("gpt-6-sol", _openai("none", "low", "medium", "high", "xhigh", "max")),
        ("gpt-6.3-terra", ModelReasoning(upstream_validates=True)),
        ("gpt-5.6-terra", _openai("none", "low", "medium", "high", "xhigh")),
        ("gpt-5-mini", _openai("minimal", "low", "medium", "high")),
        ("gpt-5.2-chat-latest", _openai("minimal", "low", "medium", "high")),
        ("gpt-5.1", _openai("none", "minimal", "low", "medium", "high")),
        ("gpt-5.4-2026-03-05", _openai("none", "minimal", "low", "medium", "high", "xhigh")),
        ("gpt-5.4-nano", _openai("none", "low", "medium", "high", "xhigh")),
        ("gpt-5.4-pro", _openai("medium", "high", "xhigh")),
        ("gpt-5.2-pro", _openai("minimal", "low", "medium", "high", "xhigh")),
        ("gpt-5.5-pro", _openai("medium", "high", "xhigh")),
        ("o3", ModelReasoning(upstream_validates=True)),
    ],
)
def test_family_reasoning_matches_the_last_path_segment_case_insensitively(
    model_id: str, expected: ModelReasoning | None
) -> None:
    assert family_reasoning(model_id) == expected
