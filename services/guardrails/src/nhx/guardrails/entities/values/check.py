# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check-related value objects for the Guardrails service."""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from ..enums import StatusEnum
from .chat import GuardrailChatCompletionRequest
from .common import GuardrailsDataOutput


class GuardrailCheckRequest(GuardrailChatCompletionRequest):
    """Currently only inherits, in the future we might add new fields."""

    ...


class RailStatus(BaseModel):
    status: StatusEnum = Field(..., description="Status of the individual rail.")
    reason: Optional[str] = Field(
        None, description="Why the rail blocked, when it blocked and its engine reports a reason."
    )


class GuardrailCheckResponse(BaseModel):
    status: StatusEnum = Field(
        ...,
        description="Overall status indicating if all rails passed or if any failed.",
    )
    rails_status: Dict[str, RailStatus] = Field(..., description="Dictionary mapping each rail to its status.")
    reason: Optional[str] = Field(
        None, description="Why the blocking rail blocked, when the check is blocked and the rail reports a reason."
    )
    tool_violations: Optional[List[Dict[str, Any]]] = Field(
        None,
        description="The tool calls or tool results a tool rail blocked, each with a `violation_type` to switch "
        "on. Present only when a tool rail blocked.",
    )
    guardrails_data: Optional[GuardrailsDataOutput] = Field(None, description="Additional data related to guardrails.")
