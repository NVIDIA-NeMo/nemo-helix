# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""A Gym job's status details count its rollouts as they finish: total, finished, failed and their reward."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from nemo_evals.jobs.gym_sandbox import collect_reporting
from nemo_evals.jobs.trial_counter import GymTrialCounter, TrialCounter
from nemo_evals.taskset_runs.trials import TRIAL_COUNTS_STATUS_KEY
from nhx_evals_sdk.agent_eval.runtimes.gym.records import (
    GYM_0_7_KEY,
    NG_ATTEMPT_INDEX,
    NG_FAILURE_CLASS,
    NG_ROLLOUT_INDEX,
    NG_TASK_INDEX,
)
from nhx_evals_sdk.agent_eval.runtimes.gym.results import AGENT_NEVER_RAN_ERROR_TYPE, EMPTY_CAPTURE_ERROR_TYPE
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial, AgentEvalTrialStatus, AgentOutput, TrialError


class Reports:
    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    async def __call__(self, details: dict[str, Any]) -> None:
        self.published.append(details)

    async def last(self) -> dict[str, Any]:
        """The newest report, once the ones already sent in the background have landed."""
        await asyncio.sleep(0)
        return self.published[-1][TRIAL_COUNTS_STATUS_KEY]


def _rollout(task: int, rollout: int, **fields: Any) -> dict[str, Any]:
    return {NG_TASK_INDEX: task, NG_ROLLOUT_INDEX: rollout, **fields}


async def test_planned_rollouts_start_pending() -> None:
    reports = Reports()
    await GymTrialCounter(reports, reward_key="reward").planned(6)

    assert (await reports.last()) == {
        "total": 6,
        "completed": 0,
        "phases": {"pending": 6},
        "rewarded": 0,
        "reward": None,
        "errors": {},
    }


async def test_finished_rollouts_count_as_succeeded_or_errored_with_their_reward() -> None:
    reports = Reports()
    counter = GymTrialCounter(reports, reward_key="score")
    await counter.planned(4)

    await counter.finished([_rollout(0, 0, score=1.0), _rollout(0, 1, score=0.0)])
    await counter.finished([_rollout(1, 0, **{NG_FAILURE_CLASS: "agent_error"})])

    assert (await reports.last()) == {
        "total": 4,
        "completed": 3,
        "phases": {"succeeded": 2, "errored": 1, "pending": 1},
        "rewarded": 2,
        "reward": 0.5,
        "errors": {"agent_error": 1},
    }


async def test_a_gym_0_7_reward_counts_live_as_it_will_in_the_results() -> None:
    reports = Reports()
    counter = GymTrialCounter(reports, reward_key="reward")

    await counter.planned(2)
    await counter.finished([_rollout(0, 0, reward=True, **{GYM_0_7_KEY: True}), _rollout(1, 0, reward=True)])

    report = await reports.last()
    assert report["rewarded"] == 1
    assert report["reward"] == 1.0


async def test_masked_rollout_is_excluded_from_live_rewards() -> None:
    reports = Reports()
    counter = GymTrialCounter(reports, reward_key="score")
    await counter.finished(
        [_rollout(0, 0, score=1.0, mask_sample=True, failure_kind="session_lost"), _rollout(1, 0, score=0.0)]
    )

    report = await reports.last()
    assert report["rewarded"] == 1
    assert report["reward"] == 0.0
    assert report["errors"] == {"session_lost": 1}


async def test_externally_scored_rollouts_succeed_without_a_reward_unless_they_hold_no_answer() -> None:
    reports = Reports()
    counter = GymTrialCounter(reports, reward_key="reward", scoring="external")
    answer = {"output": [{"type": "message", "content": [{"text": "212 Fahrenheit"}]}]}
    await counter.finished(
        [
            _rollout(0, 0, reward=0.0, mask_sample=True, response=answer),
            _rollout(1, 0, reward=0.0, mask_sample=True, response={"output": []}),
        ]
    )

    report = await reports.last()
    assert report["phases"] == {"succeeded": 1, "errored": 1}
    assert report["rewarded"] == 0
    assert report["errors"] == {EMPTY_CAPTURE_ERROR_TYPE: 1}


async def test_a_rollout_whose_agent_never_ran_counts_as_failed_like_its_final_trial() -> None:
    reports = Reports()
    never_ran = _rollout(0, 0, reward=0.0, response={"output": [], "usage": {"input_tokens": 0}})

    await GymTrialCounter(reports, reward_key="reward").finished([never_ran])

    assert (await reports.last())["phases"] == {"errored": 1}
    assert (await reports.last())["errors"] == {AGENT_NEVER_RAN_ERROR_TYPE: 1}
    assert (await reports.last())["rewarded"] == 0


async def test_a_retry_counts_as_a_trial_but_leaves_the_other_planned_rollouts_pending() -> None:
    reports = Reports()
    counter = GymTrialCounter(reports, reward_key="reward")
    await counter.planned(2)

    await counter.finished(
        [
            _rollout(0, 0, **{NG_FAILURE_CLASS: "transient", NG_ATTEMPT_INDEX: 0}),
            _rollout(0, 0, reward=1.0, **{NG_ATTEMPT_INDEX: 1}),
        ]
    )
    assert (await reports.last())["phases"] == {"errored": 1, "succeeded": 1, "pending": 1}
    assert (await reports.last())["total"] == 3

    await counter.stopped()
    assert (await reports.last())["phases"] == {"errored": 1, "succeeded": 1, "cancelled": 1}


async def test_a_status_write_that_never_returns_does_not_hold_up_collection() -> None:
    """Reports go out in the background, so a hung write can't eat into the collection deadline."""
    hang = asyncio.Event()

    async def hung(details: dict[str, Any]) -> None:
        await hang.wait()

    counter = GymTrialCounter(hung, reward_key="reward", publish_timeout=0.05)
    async with asyncio.timeout(0.02):
        await counter.planned(2)
        await counter.finished([_rollout(0, 0, reward=1.0)])

    await counter.stopped()  # waits for the reports, each bounded by the publish timeout


async def test_every_record_counts_as_a_trial_like_the_final_evaluation() -> None:
    """A sandboxed host restamps rollout indices per chunk, so repeats share them: identity can't dedupe records.

    A retried rollout therefore counts once per attempt, and the total can pass the plan, as the final
    evaluation counts it.
    """
    reports = Reports()
    counter = GymTrialCounter(reports, reward_key="reward")
    await counter.planned(2)

    await counter.finished([_rollout(0, 0, reward=1.0), _rollout(0, 0, reward=0.0)])
    await counter.finished([_rollout(1, 0, **{NG_FAILURE_CLASS: "transient"}), _rollout(1, 0, reward=1.0)])

    assert (await reports.last())["total"] == 4
    assert (await reports.last())["phases"] == {"succeeded": 3, "errored": 1}


async def test_rollouts_unfinished_when_collection_stops_count_as_cancelled() -> None:
    reports = Reports()
    counter = GymTrialCounter(reports, reward_key="reward")
    await counter.planned(3)
    await counter.finished(
        [
            _rollout(0, 0, reward=1.0),
            _rollout(0, 1, _ng_failure_class="cancelled", _ng_omitted_rollout=True, _ng_dispatch_drained=True),
        ]
    )
    assert (await reports.last())["phases"] == {"succeeded": 1, "pending": 2}

    await counter.stopped()

    assert (await reports.last())["phases"] == {"succeeded": 1, "cancelled": 2}
    assert (await reports.last())["errors"] == {}


@pytest.mark.parametrize("reward", [True, "1.0", float("nan"), None])
async def test_a_reward_that_is_not_a_finite_number_leaves_the_rollout_unrewarded(reward: object) -> None:
    reports = Reports()
    counter = GymTrialCounter(reports, reward_key="reward")

    await counter.finished([_rollout(0, 0, reward=reward)])

    assert ((await reports.last())["rewarded"], (await reports.last())["reward"]) == (0, None)


async def test_a_report_that_fails_never_fails_the_run(caplog: pytest.LogCaptureFixture) -> None:
    async def unreachable(details: dict[str, Any]) -> None:
        raise RuntimeError("jobs service down")

    counter = GymTrialCounter(unreachable, reward_key="reward")
    with caplog.at_level(logging.WARNING):
        await counter.finished([_rollout(0, 0, reward=1.0)])
        await counter.stopped()

    assert "Could not report progress" in caplog.text


async def test_sandboxed_collection_plans_the_batch_and_reports_each_chunk() -> None:
    reports = Reports()
    counter = GymTrialCounter(reports, reward_key="reward")
    examples = [{NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: index} for index in range(3)]

    async def arun_rollouts(batch: list[dict[str, Any]], *, on_results: Any) -> list[Any]:
        assert (await reports.last())["phases"] == {"pending": 3}
        results = [{**row, "reward": 1.0} for row in batch]
        await on_results(results[:2])
        assert (await reports.last())["phases"] == {"succeeded": 2, "pending": 1}
        await on_results(results[2:])
        return results

    results = await collect_reporting(arun_rollouts, examples, progress=counter)

    assert len(results) == 3
    assert (await reports.last())["phases"] == {"succeeded": 3}


async def test_sandboxed_collection_that_fails_cancels_the_rollouts_it_never_returned() -> None:
    reports = Reports()
    counter = GymTrialCounter(reports, reward_key="reward")

    async def arun_rollouts(batch: list[dict[str, Any]], *, on_results: Any) -> list[Any]:
        await on_results([{**batch[0], "reward": 1.0}])
        raise TimeoutError("collection_timeout_s exceeded")

    with pytest.raises(TimeoutError):
        await collect_reporting(
            arun_rollouts, [{NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: index} for index in range(2)], progress=counter
        )

    assert (await reports.last())["phases"] == {"succeeded": 1, "cancelled": 1}


async def test_sandboxed_collection_without_progress_calls_collect_as_before() -> None:
    async def arun_rollouts(batch: list[dict[str, Any]]) -> list[Any]:
        return batch

    assert await collect_reporting(arun_rollouts, [{"n": 1}], progress=None) == [{"n": 1}]


def _trial(task_id: str, status: AgentEvalTrialStatus, error: TrialError | None = None) -> AgentEvalTrial:
    return AgentEvalTrial(
        id=f"{task_id}:trial",
        task_id=task_id,
        status=status,
        output=AgentOutput(output_text="ok") if status is AgentEvalTrialStatus.COMPLETED else None,
        error=error,
    )


async def test_a_runner_trial_fails_when_it_reports_an_error_or_failed_status_like_the_final_outcome() -> None:
    reports = Reports()
    counter = TrialCounter(reports)
    await counter.planned(4)

    await counter.finished(
        [
            _trial("a", AgentEvalTrialStatus.COMPLETED),
            _trial("b", AgentEvalTrialStatus.FAILED),
            _trial("c", AgentEvalTrialStatus.PARTIAL, TrialError(type="AgentTimeoutError", message="slow")),
        ]
    )

    assert await reports.last() == {
        "total": 4,
        "completed": 3,
        "phases": {"succeeded": 1, "errored": 2, "pending": 1},
        "rewarded": 0,
        "reward": None,
        "errors": {"error": 1, "AgentTimeoutError": 1},
    }

    await counter.stopped()
    assert (await reports.last())["phases"] == {"succeeded": 1, "errored": 2, "cancelled": 1}


async def test_a_gym_record_without_a_task_index_is_not_counted_as_the_final_evaluation_skips_it() -> None:
    reports = Reports()
    counter = GymTrialCounter(reports, reward_key="reward")
    await counter.planned(1)

    await counter.finished([{"reward": 1.0}, {NG_TASK_INDEX: True, "reward": 1.0}, _rollout(0, 0, reward=1.0)])

    assert (await reports.last())["phases"] == {"succeeded": 1}


@pytest.mark.parametrize("scoring", ["gym", "external"])
async def test_execute_only_progress_selects_only_verified_scores(scoring):
    reports = Reports()
    counter = GymTrialCounter(reports, reward_key="score", scoring=scoring)
    answer = {
        "response": {"output": "Paris"},
        "execute_only": True,
        "score": 0.8,
        "reward_components": {"correctness": 0.6},
    }
    await counter.finished(
        [
            _rollout(0, 0, **answer),
            _rollout(1, 0, reward=0.0, **answer),
            _rollout(2, 0, _ng_failure_class="environment_protocol_violation", _ng_failure_type="InvalidRolloutResult"),
        ]
    )
    report = await reports.last()
    assert report["phases"] == {"succeeded": 2, "errored": 1}
    assert report["errors"] == {"environment_protocol_violation": 1}
    assert report["rewarded"] == (1 if scoring == "gym" else 0)
    assert report["reward"] == (0.8 if scoring == "gym" else None)
