# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Correlate one collector dispatch with its private on-disk evidence."""

import hashlib
import os
import secrets
from pathlib import Path
from typing import Any

ROLLOUT = "_ng_rollout_id"
TASK = "_ng_task_index"
INDEX = "_ng_rollout_index"
MERGED = "_nhx_collector_record"


class InvalidRolloutEvidence(ValueError):
    """The host proved a duplicate or an inconsistent rollout identity."""


def normalize(row: dict[str, Any], value: Any) -> dict[str, Any]:
    """Gym returns a typed failure instead of an ordinary response dictionary."""
    if isinstance(value, dict):
        return dict(value)
    from nemo_gym.rollouts.rollout_outcomes import RolloutFailureRecord

    if not isinstance(value, RolloutFailureRecord):
        raise InvalidRolloutEvidence("Unrecognized Gym outcome")
    failure = value.model_dump(mode="json")
    rid = value.episode_id.rollout_id
    if row.get(ROLLOUT, rid) != rid or value.episode_id.attempt != row.get("_ng_attempt_index", 0):
        raise InvalidRolloutEvidence("Conflicting failure identity")
    return {ROLLOUT: rid, "_ng_failure_record": failure, "_ng_failure_class": value.sidecar_failure_class}


def unconfirmed(record):
    events = record.get("_ng_failure_events", [])
    return (
        record.get("_ng_failure_class") is not None
        or record.get("_ng_failure_record") is not None
        or record.get("_ng_failure_events_omitted", False) is not False
        or not isinstance(events, list)
        or any(
            not isinstance(event, dict)
            or event.get("boundary")
            not in ("sandbox", "model", "harness", "agent", "resources_server", "environment", "collection")
            or not isinstance(event.get("failure_kind"), str)
            or not event.get("failure_kind")
            or (event.get("operation") is not None and not isinstance(event["operation"], str))
            or (
                event.get("boundary") == "collection"
                and event.get("operation") == "scored_despite_failure"
                and event.get("failure_kind") == "transport_peer_drop"
            )
            for event in events
        )
    )


def _reservation_key(value: str) -> str:
    """Keep caller-supplied identifiers out of paths while preserving duplicate detection."""
    return hashlib.sha256(value.encode("ascii")).hexdigest()


class RolloutEvidence:
    """One row per POST. Reserve before dispatch, including when the reply is lost."""

    def __init__(self, examples: list[dict]):
        if len(examples) != 1:
            raise InvalidRolloutEvidence("Recorded rollouts require one row per dispatch")
        row = examples[0]
        if any(type(row.get(k)) is not int or row[k] < 0 for k in (TASK, INDEX)):
            raise InvalidRolloutEvidence("Invalid rollout indices")
        slot = f"{row[TASK]}-{row[INDEX]}"
        rid = row.get(ROLLOUT, slot)
        if not isinstance(rid, str) or not rid or not rid.isascii() or not rid.replace("-", "").isalnum():
            raise InvalidRolloutEvidence("Invalid rollout ID")
        root = Path(os.environ.get("NHX_WORK_PATH", "/job/work")) / "collector"
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.directory = root / f"slot-{_reservation_key(slot)}"
        try:
            self.directory.mkdir(mode=0o700)
            (root / f"id-{_reservation_key(rid)}").mkdir(mode=0o700)
        except FileExistsError as error:
            raise InvalidRolloutEvidence("duplicate rollout dispatch") from error
        self.identity = {TASK: row[TASK], INDEX: row[INDEX], ROLLOUT: rid}
        examples[0] = {**row, **self.identity}
        self.record: dict[str, Any] | None = None

    def options(self) -> dict[str, Any]:
        return dict(
            record_output_dir=self.directory,
            record_shard=secrets.token_hex(16),
            record_sink=self.receive,
            scope_rollout_ids=False,
            route_failures_to_sidecar=True,
            retry_requests=False,
        )

    def check(self, row):
        for key, expected in self.identity.items():
            if type(row.get(key)) is not type(expected) or row[key] != expected:
                raise InvalidRolloutEvidence("Conflicting collector identity")

    def receive(self, kind, record):
        if self.record is not None or kind not in ("rollout", "failure", "omitted"):
            raise InvalidRolloutEvidence("Duplicate or invalid collector record")
        self.check(record)
        self.record = record

    def attach(self, row, result):
        self.check(row)
        self.check({**self.identity, **result})
        if MERGED in result:
            raise InvalidRolloutEvidence("Unexpected producer-supplied collector record")
        result.update(self.identity)
        if self.record is not None:
            result[MERGED] = self.record
        if self.record is None or unconfirmed(self.record) or unconfirmed(result):
            result["_ng_failure_class"] = result.get("_ng_failure_class") or "unconfirmed_collection"
            result.pop("reward", None)
        elif result.get("reward") != self.record.get("reward"):
            raise InvalidRolloutEvidence("Conflicting collector reward")
