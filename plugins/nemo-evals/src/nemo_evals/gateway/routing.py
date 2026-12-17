# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The small subset of route metadata that can be published with a trial's gateway spans."""

import json
from collections.abc import Mapping

ROUTER_OUTCOME = "nemo.switchyard.router_outcome"
ROUTER_SESSION = "nemo.switchyard.session_id"
SELECTED_MODEL = "nemo.switchyard.selected_model"
JUDGE_SCORE = "nemo.switchyard.judge_score"
JUDGE_THRESHOLD = "nemo.switchyard.judge_threshold"


def route_label(value: object) -> str | None:
    """Only export bounded identifiers, never a judge response or a decision payload."""
    return value if isinstance(value, str) and value.strip() and value.isprintable() and len(value) <= 256 else None


def router_session(headers: Mapping[str, str], *, native: bool) -> str | None:
    """Agent-provided affinity labels can subdivide a trial, never identify it."""
    if session := route_label(headers.get("x-switchyard-session-id")):
        return session
    if native:  # The native host passes only the explicit Switchyard header and request ID.
        return None
    if session := route_label(headers.get("x-claude-code-session-id")):
        return session
    metadata = headers.get("x-codex-turn-metadata")
    if metadata and len(metadata) <= 1024:
        try:
            turn = json.loads(metadata)
        except (ValueError, RecursionError):
            turn = None
        if isinstance(turn, dict) and (session := route_label(turn.get("session_id"))):
            return session
    return route_label(headers.get("session-id")) or route_label(headers.get("session_id"))
