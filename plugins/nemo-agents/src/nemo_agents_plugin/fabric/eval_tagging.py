# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tag the agent's own ATIF trace with the dataset row or agent-eval trial that invoked it.

An eval sends its identity with each row or trial as request headers. This module turns them into
ATIF ``extra`` for that one invocation, so Relay writes them onto the trace the agent exports.
Intake files the trace under the Evaluation and shows the row or trial on it, with the scores from
the copy that the eval publishes.

Tagging is skipped unless every Intake the agent exports to is in the Evaluation's workspace.
Intake looks the Evaluation up in the workspace it ingests into, so an Intake elsewhere would drop
the tag or, holding an Evaluation of the same name, file the row under it. Intake shows a skipped
row on the eval's own copy of it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from functools import lru_cache
from typing import Any

from nemo_fabric import FabricConfig
from nemo_helix_plugin.agents.eval_headers import EVAL_HEADERS, decode_eval_header
from nemo_helix_plugin.intake.span_attributes import EVAL_SESSION_ATTRIBUTE

logger = logging.getLogger(__name__)


def eval_atif_extra(headers: Mapping[str, str], *, export_workspaces: Sequence[str]) -> dict[str, Any] | None:
    """Return the ATIF ``extra`` that tags this invocation's trace for an eval row, or ``None``.

    Header values arrive percent-encoded (``encode_eval_header``). ``headers`` must look names up
    case-insensitively, as Starlette's do. ``export_workspaces``
    holds one entry per Intake the agent exports ATIF to.
    """
    encoded = [headers.get(name, "").strip() for name in EVAL_HEADERS]
    if not all(encoded):
        return None
    session_id, evaluation_name, test_case_name, workspace = (decode_eval_header(value) for value in encoded)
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
        "Intake shows these rows on the eval's own copies of them.",
        workspace,
        f"workspace(s) {sorted(set(export_workspaces))!r}" if export_workspaces else "no Intake",
    )


def with_atif_extra(config: FabricConfig, extra: Mapping[str, Any]) -> FabricConfig:
    """Return a copy of ``config`` whose Relay ATIF export also carries ``extra``.

    Keys in ``extra`` replace the agent's own keys of the same name. A config without Relay ATIF
    export is returned unchanged.
    """
    tagged = config.model_copy(deep=True)
    relay = tagged.relay
    if relay is None or relay.observability is None or relay.observability.atif is None:
        return config
    atif = relay.observability.atif
    if isinstance(atif, dict):
        atif["extra"] = {**(atif.get("extra") or {}), **extra}
    else:
        atif.extra = {**(atif.extra or {}), **extra}
    return tagged
