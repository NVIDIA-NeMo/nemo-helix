# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Decide what a recorded Gym result proves, on workers where NeMo-Gym cannot be installed."""

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

COLLECTOR_RECORD = "_nhx_collector_record"

# Gym resent a request that may already have been delivered, so the rollout may have run twice.
_POSSIBLE_RERUN = ("collection", "transport_peer_drop", "scored_despite_failure")
# Gym answered, but could not confirm that the agent stopped.
_STILL_RUNNING = "harness_termination_unconfirmed"


def reliable_rollout_events(row: Mapping[str, Any]) -> bool:
    """Allow recovered diagnostics and reject incomplete reports or masked resends.

    Report schemas are not checked here. The host must validate them with Gym's own types and set
    ``_ng_failure_events_omitted`` on an invalid report, because Gym can save one unchecked.
    """
    events = row.get("_ng_failure_events", {})
    if row.get("_ng_failure_events_omitted", False) is not False or not isinstance(events, dict):
        return False
    return not any(
        not isinstance(event, Mapping)
        or (event.get("boundary"), event.get("failure_kind"), event.get("operation")) == _POSSIBLE_RERUN
        for event in events.values()
    )


class RolloutOutcome(StrEnum):
    """What the reply and the collector record prove together."""

    COMPLETED = "completed"
    NOT_SENT = "not_sent"
    FAILED = "failed"
    UNCONFIRMED = "unconfirmed"


def rollout_outcome(row: Mapping[str, Any]) -> RolloutOutcome:
    """Read the evidence once, for both slot reuse and scoring. The reply alone proves nothing."""
    record = row.get(COLLECTOR_RECORD)
    if not isinstance(record, dict):
        return RolloutOutcome.UNCONFIRMED
    sources = (row, record)
    if any(not reliable_rollout_events(source) or source.get("mask_sample") is True for source in sources):
        return RolloutOutcome.UNCONFIRMED
    failures = [source["_ng_failure_record"] for source in sources if source.get("_ng_failure_record") is not None]
    if failures or any(source.get("_ng_failure_class") is not None for source in sources):
        not_sent = record.get("_ng_failure_record") is not None and all(
            isinstance(failure, dict) and failure.get("delivery") == "not_sent" for failure in failures
        )
        return RolloutOutcome.NOT_SENT if not_sent else RolloutOutcome.FAILED
    if record.get("reward") != row.get("reward"):
        raise ValueError("Conflicting collector reward")
    return RolloutOutcome.COMPLETED


def failed_rollout_ended(row: Mapping[str, Any]) -> bool:
    """For a ``FAILED`` outcome, whether the collector recorded that the server answered and the agent stopped."""
    record = row[COLLECTOR_RECORD]
    failure = record.get("_ng_failure_record")
    if not isinstance(failure, dict) or failure.get("delivery") != "delivered":
        return False
    # Only the record can free the slot, but a warning in either source keeps it.
    for source in (row, record):
        kinds = [event.get("failure_kind") for event in source.get("_ng_failure_events", {}).values()]
        if _STILL_RUNNING in (source.get("_ng_failure_class"), *kinds):
            return False
    return True
