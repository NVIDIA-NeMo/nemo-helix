# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nemo_evals.jobs.gym_rollouts import COLLECTOR_RECORD, COUNT_AS_ZERO, require_scalar_metrics, scoring_rows
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric
from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask


def reply(**evidence):
    row = dict(_ng_task_index=0, _ng_rollout_index=0, _ng_rollout_id="r", reward=1)
    return row | {COLLECTOR_RECORD: row | evidence}


def test_matched_record_allows_recovered_diagnostics_but_never_a_masked_resend():
    event = dict(event_id="a", boundary="sandbox", failure_kind="provider_io_timeout", operation="upload")
    row = reply(_ng_failure_events={"a": event})
    (result,) = scoring_rows([row], 1)
    assert result["reward"] == 1 and COLLECTOR_RECORD not in result
    event.update(boundary="collection", failure_kind="transport_peer_drop", operation="scored_despite_failure")
    for item in (row, reply(_ng_failure_events_omitted=True), reply(mask_sample=True), result):
        (failure,) = scoring_rows([item | {COUNT_AS_ZERO: True}], 1)
        assert failure["_ng_failure_class"] == "unconfirmed_collection"
        assert "reward" not in failure and COUNT_AS_ZERO not in failure


def test_only_a_confirmed_failure_may_count_as_zero():
    row = reply(_ng_failure_class="agent", _ng_failure_counts_as_zero=True)
    (result,) = scoring_rows([row], 1)
    assert result[COUNT_AS_ZERO] and "reward" not in result
    (skipped,) = scoring_rows([dict(_ng_task_index=0, _ng_rollout_index=0, _ng_omitted=True)], 1)
    assert skipped["_ng_failure_class"] == "skipped" and "reward" not in skipped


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
