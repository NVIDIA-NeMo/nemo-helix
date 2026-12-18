# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json

import pytest
from nemo_agents_plugin.session_events import (
    MessagesSnapshot,
    RunError,
    SessionMessage,
    SessionToolCall,
    TextDelta,
    ToolCallEnd,
    session_event_adapter,
    session_event_sse,
)
from pydantic import ValidationError


def test_session_event_sse_frames_id_type_and_compact_data() -> None:
    frame = session_event_sse(TextDelta(message_id="m1", delta="hi"), event_id=3)

    assert frame == 'id: 3\nevent: text.delta\ndata: {"type":"text.delta","message_id":"m1","delta":"hi"}\n\n'


@pytest.mark.parametrize(
    "event",
    [
        RunError(run_id="r1", message="boom", code="timeout"),
        ToolCallEnd(tool_call_id="t1", name="search", status="failed", error_type="HTTPError", http_status=503),
        MessagesSnapshot(
            messages=[
                SessionMessage(id="u1", role="user", text="hi"),
                SessionMessage(
                    id="a1",
                    parent_id="u1",
                    role="assistant",
                    text="hello",
                    reasoning="greet",
                    tool_calls=[SessionToolCall(id="t1", name="search")],
                ),
            ]
        ),
    ],
)
def test_session_events_round_trip_through_their_sse_data(event: RunError | ToolCallEnd | MessagesSnapshot) -> None:
    data = session_event_sse(event, event_id=1).split("data: ", 1)[1]

    assert session_event_adapter.validate_python(json.loads(data)) == event


def test_session_event_adapter_rejects_unknown_types() -> None:
    with pytest.raises(ValidationError):
        session_event_adapter.validate_python({"type": "text.unknown", "message_id": "m1"})
