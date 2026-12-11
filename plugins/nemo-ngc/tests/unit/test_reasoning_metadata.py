# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from typing import Any

import pytest
from nemo_helix_plugin.models.types import ModelReasoning, ReasoningBudget
from nemo_ngc_plugin.metadata import parse_ngc_reasoning


def _spec(properties: dict[str, Any]) -> str:
    request = {"properties": {"model": {"type": "string"}, "messages": {"type": "array"}, **properties}}
    return json.dumps({"components": {"schemas": {"ChatResponse": {"properties": {}}, "ChatRequest": request}}})


@pytest.mark.parametrize(
    ("properties", "expected"),
    [
        pytest.param(
            {"reasoning_effort": {"enum": ["none", "low", "high"], "default": "high", "type": "string"}},
            ModelReasoning(effort_levels=["none", "low", "high"]),
            id="nemotron-3.5-super-vl",
        ),
        pytest.param(
            {"reasoning_budget": {"default": 16384, "maximum": 32768, "minimum": -1, "type": "integer"}},
            ModelReasoning(budget=ReasoningBudget(field="reasoning_budget", minimum=-1, maximum=32768)),
            id="nemotron-3.5-lightning",
        ),
        pytest.param(
            {
                "chat_template_kwargs": {
                    "type": "object",
                    "properties": {"enable_thinking": {"type": "boolean", "default": True}},
                }
            },
            ModelReasoning(thinking_toggle="enable_thinking"),
            id="nemotron-3.5-bolt",
        ),
        pytest.param(
            {
                "chat_template_kwargs": {
                    "type": "object",
                    "properties": {"enable_thinking": {"type": "boolean", "const": True, "enum": [True]}},
                }
            },
            ModelReasoning(always_on=True),
            id="step-5-preview",
        ),
        pytest.param(
            {"max_thinking_tokens": {"type": "integer", "minimum": 1, "default": 2048}},
            ModelReasoning(budget=ReasoningBudget(field="max_thinking_tokens", minimum=1)),
            id="nemotron-nano-9b-v2",
        ),
        pytest.param({"temperature": {"type": "number"}}, None, id="minimax-m3.1-flash"),
    ],
)
def test_parse_ngc_reasoning_reads_the_chat_request_schema(
    properties: dict[str, Any], expected: ModelReasoning | None
) -> None:
    assert parse_ngc_reasoning(_spec(properties)) == expected
