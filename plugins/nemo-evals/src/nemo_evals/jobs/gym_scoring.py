# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Turn recorded Gym results into the rows the SDK scores, rejecting any that cannot be trusted."""

from collections.abc import Sequence
from typing import Any

from nhx_evals_sdk.agent_eval.reward_keys import GYM_OMITTED_KEY
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric
from nhx_evals_sdk.agent_eval.runtimes.gym.records import NG_FAILURE_CLASS, NG_ROLLOUT_INDEX, NG_TASK_INDEX
from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask
from sandboxed_gym.rollout_events import COLLECTOR_RECORD, RolloutOutcome, rollout_outcome

ROLLOUT_ID = "_ng_rollout_id"
COUNT_AS_ZERO = "_ng_failure_counts_as_zero"


def require_scalar_metrics(tasks: Sequence[AgentEvalTask]) -> None:
    """Recorded runs use the scalar Gym reward contract."""
    default = GymRewardMetric()
    for task in tasks:
        if len(task.metrics) != 1 or type(task.metrics[0]) is not GymRewardMetric or task.metrics[0] != default:
            raise ValueError("Recorded rollouts require exactly one default GymRewardMetric per task")


def _identity(row: dict[str, Any]) -> list[tuple[type, Any]]:
    """The dispatched identity with its types, since ``False == 0`` in Python."""
    return [(type(row.get(key)), row.get(key)) for key in (NG_TASK_INDEX, NG_ROLLOUT_INDEX, ROLLOUT_ID)]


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
    else:
        outcome = rollout_outcome(row)
        if outcome is RolloutOutcome.COMPLETED:
            return result
        failure = row.get(NG_FAILURE_CLASS)
        if outcome is not RolloutOutcome.UNCONFIRMED:
            failure = failure or merged.get(NG_FAILURE_CLASS)
            if failure and failure == merged.get(NG_FAILURE_CLASS) and merged.get(COUNT_AS_ZERO) is True:
                result[COUNT_AS_ZERO] = True
        result[NG_FAILURE_CLASS] = failure or "unconfirmed_collection"
    result.pop("reward", None)
    return result


def scoring_rows(rows: list[dict[str, Any]], count: int) -> list[dict[str, Any]]:
    """Return one scoring copy per input and reject duplicate or foreign identities."""
    if len(rows) != count or {row.get(NG_TASK_INDEX) for row in rows} != set(range(count)):
        raise ValueError("Expected exactly one result per task")
    ids = [row[ROLLOUT_ID] for row in rows if ROLLOUT_ID in row]
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate rollout identity")
    for row in rows:
        merged = row.get(COLLECTOR_RECORD)
        if merged is not None and _identity(merged) != _identity(row):
            raise ValueError("Conflicting collector identity")
    return [scoring_row(row) for row in rows]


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
