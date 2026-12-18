# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Typed messages of an agent session, independent of any harness or outside protocol.

Tool calls name the call only: never tool arguments or results, as with ``ChatCompletionStep``.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class SessionToolCall(BaseModel):
    """A tool call an assistant message made."""

    id: str
    name: str


class SessionMessage(BaseModel):
    """One message of a session, in the same shape whatever the harness."""

    id: str
    parent_id: str | None = None
    role: Literal["user", "assistant"]
    text: str = ""
    reasoning: str | None = None
    tool_calls: list[SessionToolCall] = Field(default_factory=list)
