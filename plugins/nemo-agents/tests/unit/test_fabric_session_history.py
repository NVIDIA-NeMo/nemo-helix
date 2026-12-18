# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import Any

import pytest
from nemo_agents_plugin.fabric.session_history import session_messages

_EXPECTED = [
    {"id": "u1", "parent_id": None, "role": "user", "text": "add 1 and 2", "reasoning": None, "tool_calls": []},
    {
        "id": "a1",
        "parent_id": "u1",
        "role": "assistant",
        "text": "It is 3.",
        "reasoning": "Let me add.",
        "tool_calls": [{"id": "call_1", "name": "add"}],
    },
]

_LANGCHAIN = [
    {"type": "system", "content": "Be brief.", "id": "s1"},
    {"type": "human", "content": "add 1 and 2", "id": "u1"},
    {"type": "ai", "content": "Let me add.", "id": "a1", "tool_calls": [{"id": "call_1", "name": "add", "args": {}}]},
    {"type": "tool", "content": "3", "id": "t1", "tool_call_id": "call_1"},
    {"type": "ai", "content": [{"type": "text", "text": "It is 3."}], "id": "a2", "tool_calls": []},
]

_OPENAI = [
    {"role": "user", "content": "add 1 and 2", "id": "u1"},
    {
        "role": "assistant",
        "content": "Let me add.",
        "id": "a1",
        "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "add", "arguments": "{}"}}],
    },
    {"role": "tool", "content": "3", "tool_call_id": "call_1"},
    {"role": "assistant", "content": "It is 3."},
]


@pytest.mark.parametrize(
    "history",
    [
        _LANGCHAIN,
        [{"type": message["type"], "data": message} for message in _LANGCHAIN],
        _OPENAI,
    ],
)
def test_session_messages_fold_each_agent_reply_into_one_assistant_message(history: list[dict[str, Any]]) -> None:
    assert [message.model_dump() for message in session_messages(history)] == _EXPECTED


def test_session_messages_keep_reasoning_and_anthropic_tool_use_blocks() -> None:
    history = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "Greet them."},
                {"type": "tool_use", "id": "toolu_1", "name": "wave", "input": {}},
            ],
        },
        {"role": "assistant", "content": "Hello!", "reasoning_content": "Done."},
        {"role": "user", "content": "bye"},
    ]

    messages = session_messages(history)

    assert [(message.id, message.parent_id) for message in messages] == [
        ("message-0", None),
        ("message-1", "message-0"),
        ("message-3", "message-1"),
    ]
    assert messages[1].reasoning == "Greet them.\n\nDone."
    assert messages[1].text == "Hello!"
    assert [call.name for call in messages[1].tool_calls] == ["wave"]
