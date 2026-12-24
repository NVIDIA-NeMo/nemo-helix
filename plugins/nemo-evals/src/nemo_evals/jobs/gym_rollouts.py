# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Validate recorded Gym results once, before the SDK parses and scores them."""

from collections.abc import Sequence
from typing import Any

from nhx_evals_sdk.agent_eval.reward_keys import GYM_OMITTED_KEY
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric
from nhx_evals_sdk.agent_eval.runtimes.gym.records import NG_FAILURE_CLASS, NG_ROLLOUT_INDEX, NG_TASK_INDEX
from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask
from sandboxed_gym.rollout_events import reliable_rollout_events

COLLECTOR_RECORD = "_nhx_collector_record"
ROLLOUT_ID = "_ng_rollout_id"
COUNT_AS_ZERO = "_ng_failure_counts_as_zero"


def require_scalar_metrics(tasks: Sequence[AgentEvalTask]) -> None:
    """Recorded runs use the scalar Gym reward contract."""
    default = GymRewardMetric()
    for task in tasks:
        if len(task.metrics) != 1 or type(task.metrics[0]) is not GymRewardMetric or task.metrics[0] != default:
            raise ValueError("Recorded rollouts require exactly one default GymRewardMetric per task")


def _matches(row: Any, index: int) -> bool:
    return (
        isinstance(row, dict)
        and type(row.get(NG_TASK_INDEX)) is int
        and row[NG_TASK_INDEX] == index
        and type(row.get(NG_ROLLOUT_INDEX)) is int
        and row[NG_ROLLOUT_INDEX] == 0
    )


def _validate_row(row: dict[str, Any], index: int) -> None:
    if not _matches(row, index):
        raise ValueError("invalid rollout identity")
    rollout_id = row.get(ROLLOUT_ID)
    if ROLLOUT_ID in row and (not isinstance(rollout_id, str) or not rollout_id):
        raise ValueError("invalid rollout identity")
    merged = row.get(COLLECTOR_RECORD)
    if merged is not None and (
        not _matches(merged, index) or rollout_id is None or merged.get(ROLLOUT_ID) != rollout_id
    ):
        raise ValueError("invalid collector identity")


def scoring_row(row: dict[str, Any]) -> dict[str, Any]:
    """Project the host reply into the SDK's scalar reward or failure sidecar."""
    if row.get("reward_components"):
        raise ValueError("Recorded rollouts do not support reward_components")
    result = row.copy()
    merged = result.pop(COLLECTOR_RECORD, None)
    # Only the matched collector can authorize a metric zero, never the reply alone.
    result.pop(COUNT_AS_ZERO, None)
    if row.get(GYM_OMITTED_KEY) is True:
        result[NG_FAILURE_CLASS] = "skipped"
    elif merged is None or not all(
        reliable_rollout_events(source) and source.get("mask_sample") is not True for source in (row, merged)
    ):
        result[NG_FAILURE_CLASS] = row.get(NG_FAILURE_CLASS) or "unconfirmed_collection"
    elif any(
        source.get(NG_FAILURE_CLASS) is not None or source.get("_ng_failure_record") is not None
        for source in (row, merged)
    ):
        failure = row.get(NG_FAILURE_CLASS) or merged.get(NG_FAILURE_CLASS)
        result[NG_FAILURE_CLASS] = failure or "unconfirmed_collection"
        if failure and failure == merged.get(NG_FAILURE_CLASS) and merged.get(COUNT_AS_ZERO) is True:
            result[COUNT_AS_ZERO] = True
    elif merged.get("reward") != row.get("reward"):
        raise ValueError("Conflicting collector reward")
    else:
        return result
    result.pop("reward", None)
    return result


def scoring_rows(rows, count):
    """Return one scoring copy per input and reject duplicate or foreign identities."""
    seen = set()
    ids = set()
    results = []
    for row in rows:
        index = row.get(NG_TASK_INDEX)
        if type(index) is not int or not 0 <= index < count or index in seen:
            raise ValueError("Invalid or duplicate task index")
        _validate_row(row, index)
        seen.add(index)
        rid = row.get(ROLLOUT_ID)
        if rid is not None:
            if rid in ids:
                raise ValueError("Duplicate rollout identity")
            ids.add(rid)
        results.append(scoring_row(row))
    if len(seen) != count:
        raise ValueError("Missing rollout identity")
    return results


def _call_summary(call):
    # Retain only the fields used by the delivery audit. The SDK already stores full captures.
    result = {k: call[k] for k in ("model_call_id", "model_ref", "model_operations") if k in call}
    for key in ("request", "response"):
        message = call.get(key)
        if message:
            result[key] = {
                "model": message.get("model"),
                "reasoning": {"effort": (message.get("reasoning") or {}).get("effort")},
            }
    return result


def audit_row(row):
    """Keep the evidence needed to check the SDK's verdict without copying model payloads."""
    keys = (
        "_ng_task_index",
        "_ng_rollout_index",
        "_ng_rollout_id",
        "_ng_failure_class",
        "_ng_failure_record",
        "_ng_failure_events",
        "_ng_failure_events_omitted",
        "_ng_failure_id",
        "_ng_omitted",
        "reward",
        "mask_sample",
        "replayed_saved_patch",
        "inconclusive_attempts",
        "evaluation_completed",
        "verification_attempts",
        "agent_error",
        "agent_failed",
        "verifier_timeout_s",
        "failure_kind",
        "verifier_error",
    )
    result = {k: row[k] for k in keys if k in row}
    response = row.get("response")
    if isinstance(response, dict):
        result["response"] = {
            "status": response.get("status"),
            "usage": response.get("usage"),
            "output": [] if response.get("output") == [] else None,
        }
    merged = row.get(COLLECTOR_RECORD)
    if merged is not None:
        collector = {k: merged[k] for k in keys if k in merged}
        capture = merged.get("ng_model_call_capture")
        if capture:
            collector["ng_model_call_capture"] = {
                "rollout_id": capture["rollout_id"],
                "gaps": bool(capture.get("gaps")),
                "calls": [{"payload_ref": c.get("payload_ref")} for c in capture["calls"]],
            }
        result[COLLECTOR_RECORD] = collector
    if "_nhx_startup_probe" in row:
        result["_nhx_startup_probe"] = row["_nhx_startup_probe"]
    if "_nhx_model_calls" in row:
        result["_nhx_model_calls"] = [_call_summary(c) for c in row["_nhx_model_calls"]]
    return result
