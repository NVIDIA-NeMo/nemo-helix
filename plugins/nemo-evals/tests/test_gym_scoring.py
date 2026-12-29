# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nemo_evals.jobs.gym_scoring import COLLECTOR_RECORD, COUNT_AS_ZERO, require_scalar_metrics, scoring_rows
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric
from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask
from sandboxed_gym.rollout_events import RolloutOutcome, rollout_outcome


def reply(**evidence):
    row = dict(_ng_task_index=0, _ng_rollout_index=0, _ng_rollout_id="r", reward=1)
    return row | {COLLECTOR_RECORD: row | evidence}


def test_matched_record_allows_recovered_diagnostics_but_never_a_masked_resend():
    event = dict(event_id="a", boundary="sandbox", failure_kind="provider_io_timeout", operation="upload")
    row = reply(_ng_failure_events={"a": event})
    (result,) = scoring_rows([row], 1)
    assert result["reward"] == 1 and COLLECTOR_RECORD not in result
    # A kind added by a later Gym must not cost a completed rollout its reward.
    (unfamiliar,) = scoring_rows([reply(_ng_failure_events={"a": event | {"failure_kind": "added_later"}})], 1)
    assert unfamiliar["reward"] == 1
    event.update(boundary="collection", failure_kind="transport_peer_drop", operation="scored_despite_failure")
    for item in (row, reply(_ng_failure_events_omitted=True), reply(mask_sample=True), result):
        (failure,) = scoring_rows([item | {COUNT_AS_ZERO: True}], 1)
        assert failure["_ng_failure_class"] == "unconfirmed_collection"
        assert "reward" not in failure and COUNT_AS_ZERO not in failure


def test_only_a_confirmed_failure_may_count_as_zero():
    row = reply(_ng_failure_class="agent", _ng_failure_counts_as_zero=True)
    (result,) = scoring_rows([row], 1)
    assert result[COUNT_AS_ZERO] and "reward" not in result
    row[COLLECTOR_RECORD]["_ng_failure_events_omitted"] = True
    (unreliable,) = scoring_rows([row], 1)
    assert COUNT_AS_ZERO not in unreliable and "reward" not in unreliable
    (skipped,) = scoring_rows([dict(_ng_task_index=0, _ng_rollout_index=0, _ng_omitted=True)], 1)
    assert skipped["_ng_failure_class"] == "skipped" and "reward" not in skipped


NOT_SENT = {"_ng_failure_class": "transport", "_ng_failure_record": {"delivery": "not_sent"}}
LOST = {"_ng_failure_class": "transport", "_ng_failure_record": {"delivery": "possibly_delivered"}}


@pytest.mark.parametrize(
    "both, record, outcome, failure",
    [
        ({}, {}, RolloutOutcome.COMPLETED, None),
        (NOT_SENT, {}, RolloutOutcome.NOT_SENT, "transport"),
        (NOT_SENT, LOST, RolloutOutcome.FAILED, "transport"),
        (LOST, {}, RolloutOutcome.FAILED, "transport"),
        ({"_ng_failure_class": "agent"}, {}, RolloutOutcome.FAILED, "agent"),
        ({}, {"mask_sample": True}, RolloutOutcome.UNCONFIRMED, "unconfirmed_collection"),
        ({}, {"_ng_failure_events_omitted": True}, RolloutOutcome.UNCONFIRMED, "unconfirmed_collection"),
    ],
)
def test_each_outcome_scores_only_a_confirmed_completion(both, record, outcome, failure):
    row = reply() | both
    row[COLLECTOR_RECORD] = row[COLLECTOR_RECORD] | both | record
    assert rollout_outcome(row) is outcome
    (result,) = scoring_rows([row], 1)
    assert result.get("_ng_failure_class") == failure
    assert result.get("reward") == (1 if failure is None else None)


def test_a_reply_without_a_collector_record_is_unconfirmed():
    row = reply()
    del row[COLLECTOR_RECORD]
    assert rollout_outcome(row) is RolloutOutcome.UNCONFIRMED


@pytest.mark.parametrize(
    "rows",
    [[], [reply(), reply()], [reply(_ng_task_index=False)], [reply(_ng_rollout_id="foreign")], [reply(reward=0)]],
)
def test_collector_integrity_errors_abort_collection(rows):
    with pytest.raises(ValueError):
        scoring_rows(rows, 1)


def test_recorded_scoring_requires_one_default_gym_metric():
    task = AgentEvalTask(id="a", intent="test", inputs={}, metrics=[GymRewardMetric()])
    require_scalar_metrics([task])
    for metrics in ([], [object()], [GymRewardMetric(), GymRewardMetric()]):
        with pytest.raises(ValueError):
            require_scalar_metrics([task.model_copy(update={"metrics": metrics})])
