# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tag the agent's own ATIF trace with the dataset eval row that invoked it.

A dataset eval sends its identity with each row as request headers. This module turns them into
ATIF ``extra`` for that one invocation, so Relay writes them onto the trace the agent exports.
Intake files the trace under the Evaluation, and the eval scores it instead of publishing a trace
of its own.

Tagging is skipped unless every Intake the agent exports to is in the Evaluation's workspace:
Intake rejects a trace that names an Evaluation it cannot find, which would lose the agent's
telemetry. Skipped rows fall back to the eval's own trace.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from functools import lru_cache
from typing import Any

from nemo_fabric import FabricConfig
from nemo_helix_plugin.agents.eval_headers import (
    EVAL_SESSION_HEADER,
    EVAL_TEST_CASE_HEADER,
    EVAL_WORKSPACE_HEADER,
    EVALUATION_HEADER,
)
from nemo_helix_plugin.intake.span_attributes import EVAL_SESSION_ATTRIBUTE

logger = logging.getLogger(__name__)


def eval_atif_extra(headers: Mapping[str, str], *, export_workspaces: Sequence[str]) -> dict[str, Any] | None:
    """Return the ATIF ``extra`` that tags this invocation's trace for an eval row, or ``None``.

    ``headers`` must look names up case-insensitively, as Starlette's do. ``export_workspaces``
    holds one entry per Intake the agent exports ATIF to.
    """
    session_id = headers.get(EVAL_SESSION_HEADER, "").strip()
    evaluation_name = headers.get(EVALUATION_HEADER, "").strip()
    test_case_name = headers.get(EVAL_TEST_CASE_HEADER, "").strip()
    workspace = headers.get(EVAL_WORKSPACE_HEADER, "").strip()
    if not (session_id and evaluation_name and test_case_name and workspace):
        return None
    if not export_workspaces or any(exported != workspace for exported in export_workspaces):
        _warn_unmatched_workspace(workspace, tuple(export_workspaces))
        return None
    return {
        "evaluation_context": {"evaluation_name": evaluation_name, "test_case_name": test_case_name},
        EVAL_SESSION_ATTRIBUTE: session_id,
    }


@lru_cache(maxsize=64)
def _warn_unmatched_workspace(workspace: str, export_workspaces: tuple[str, ...]) -> None:
    """Log why rows go untagged; cached so an eval of many rows logs it once."""
    logger.warning(
        "Not tagging this agent's traces for an evaluation in workspace %r: the agent exports ATIF to %s. "
        "The eval publishes its own trace for these rows instead.",
        workspace,
        f"workspace(s) {sorted(set(export_workspaces))!r}" if export_workspaces else "no Intake",
    )


def with_atif_extra(config: FabricConfig, extra: Mapping[str, Any]) -> FabricConfig:
    """Return a copy of ``config`` whose Relay ATIF export also carries ``extra``.

    Keys in ``extra`` replace the agent's own keys of the same name. A config without Relay ATIF
    export is returned unchanged.
    """
    relay = config.relay
    if relay is None or relay.observability is None or relay.observability.atif is None:
        return config
    tagged = config.model_copy(deep=True)
    assert tagged.relay is not None and tagged.relay.observability is not None
    atif = tagged.relay.observability.atif
    if isinstance(atif, dict):
        atif["extra"] = {**(atif.get("extra") or {}), **extra}
    elif atif is not None:
        atif.extra = {**(atif.extra or {}), **extra}
    return tagged
