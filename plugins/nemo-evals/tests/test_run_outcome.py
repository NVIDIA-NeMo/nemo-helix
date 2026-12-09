# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""The run-outcome rollup: when a tolerated-failure run has in fact produced nothing usable."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from nemo_evals.api.schemas import AgentEvalResultSummary, TaskResultScores
from nemo_evals.jobs import run_outcome
from nemo_evals.jobs.run_outcome import (
    MAX_TASK_SCORES_BYTES,
    STATUS_DETAILS_KEY,
    TASK_RESULT_STATUS_KEY,
    RunOutcome,
    agent_eval_outcome,
    report_run_outcome,
    reportable_scores,
    row_eval_outcome,
)
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.job_context import JobContext, StoragePaths
from nemo_helix_plugin.job_results import LocalJobResults
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nhx_evals_sdk.agent_eval.results import AgentEvalMetricOutputCoverage, AgentEvalResult, AgentEvalSummary
from nhx_evals_sdk.agent_eval.scores import AgentEvalScoreStatus, AgentEvalTaskScore
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial, AgentEvalTrialStatus, AgentOutput, TrialError
from nhx_evals_sdk.values.protocol import MetricOutput
from nhx_evals_sdk.values.results import (
    AggregatedMetricResult,
    AggregateRangeScore,
    AggregateScore,
    EvaluationResult,
    Histogram,
    HistogramBin,
    Percentiles,
    RowScore,
)
from pytest_mock import MockerFixture


def _trial(trial_id: str, *, status: AgentEvalTrialStatus, error: TrialError | None = None) -> AgentEvalTrial:
    return AgentEvalTrial(
        id=trial_id,
        task_id="task-1",
        status=status,
        output=None if status is AgentEvalTrialStatus.FAILED else AgentOutput(output_text="4"),
        error=error,
    )


def _score(trial_id: str, *, status: AgentEvalScoreStatus, value: float = 1.0) -> AgentEvalTaskScore:
    return AgentEvalTaskScore(
        id=f"{trial_id}:m",
        run_id="run-1",
        task_id="task-1",
        trial_id=trial_id,
        metric_type="m",
        status=status,
        outputs=[] if status is AgentEvalScoreStatus.FAILED else [MetricOutput(name="score", value=value)],
    )


def _agent_result(trials: list[AgentEvalTrial], scores: list[AgentEvalTaskScore]) -> AgentEvalResult:
    return AgentEvalResult(run_id="run-1", tasks=[], trials=trials, scores=scores, summary=AgentEvalSummary())


def _row(*, value: float | None, inference_error: str | None = None, metric_error: str | None = None) -> RowScore:
    sample: dict[str, object] = {"output_text": None if inference_error else "4"}
    if inference_error is not None:
        sample["inference_error"] = inference_error
    return RowScore(
        item={},
        sample=sample,
        metrics={"m": [MetricOutput(name="m", value=value)]} if value is not None else {"m": []},
        requests=[],
        metric_errors={"m": metric_error} if metric_error is not None else None,
    )


def _row_result(rows: list[RowScore]) -> EvaluationResult:
    return EvaluationResult(row_scores=rows, aggregate_scores=AggregatedMetricResult(scores=[]))


class TestVerdict:
    def test_fails_only_when_units_exist_and_none_scored(self) -> None:
        assert RunOutcome(unit="trials", total=3, errored=3, scored=0).failed
        assert not RunOutcome(unit="trials", total=3, errored=2, scored=1).failed
        # An empty run is not a failed run: there was nothing to score, which is a different problem.
        assert not RunOutcome(unit="rows", total=0, errored=0, scored=0).failed

    def test_details_carry_the_verdict_and_message_under_the_status_key(self) -> None:
        outcome = RunOutcome(unit="rows", total=28, errored=28, scored=0)

        details = outcome.status_details()

        assert details == {
            STATUS_DETAILS_KEY: {
                "unit": "rows",
                "total": 28,
                "errored": 28,
                "scored": 0,
                "failed": True,
                "message": (
                    "No usable scores across 28 rows (28 reported errors). "
                    "See the job logs for the underlying request or metric failures."
                ),
            }
        }


class TestAgentEvalOutcome:
    def test_every_trial_failed_to_generate(self) -> None:
        """The Studio path: ``ignore_request_failure`` turns each dead agent call into a FAILED trial."""
        trials = [
            _trial("t1", status=AgentEvalTrialStatus.FAILED, error=TrialError(type="ConnectError")),
            _trial("t2", status=AgentEvalTrialStatus.FAILED, error=TrialError(type="ConnectError")),
        ]
        scores = [_score("t1", status=AgentEvalScoreStatus.FAILED), _score("t2", status=AgentEvalScoreStatus.FAILED)]

        outcome = agent_eval_outcome(_agent_result(trials, scores))

        assert outcome == RunOutcome(unit="trials", total=2, errored=2, scored=0)
        assert outcome.failed

    def test_trials_generated_but_every_judge_call_failed(self) -> None:
        """Trials completed, so nothing is 'errored', yet no score exists: still a failed run."""
        trials = [_trial("t1", status=AgentEvalTrialStatus.COMPLETED)]
        scores = [_score("t1", status=AgentEvalScoreStatus.FAILED)]

        outcome = agent_eval_outcome(_agent_result(trials, scores))

        assert outcome == RunOutcome(unit="trials", total=1, errored=0, scored=0)
        assert outcome.failed

    def test_a_completed_score_holding_only_nan_is_not_scored(self) -> None:
        """An LLM judge under ``ignore_request_failure`` returns NaN outputs with a COMPLETED status."""
        trials = [_trial("t1", status=AgentEvalTrialStatus.COMPLETED)]
        scores = [_score("t1", status=AgentEvalScoreStatus.COMPLETED, value=float("nan"))]

        outcome = agent_eval_outcome(_agent_result(trials, scores))

        assert outcome == RunOutcome(unit="trials", total=1, errored=0, scored=0)
        assert outcome.failed

    def test_one_scored_trial_keeps_the_run_completed(self) -> None:
        trials = [
            _trial("t1", status=AgentEvalTrialStatus.FAILED, error=TrialError(type="ConnectError")),
            _trial("t2", status=AgentEvalTrialStatus.COMPLETED),
        ]
        scores = [
            _score("t1", status=AgentEvalScoreStatus.FAILED),
            _score("t2", status=AgentEvalScoreStatus.PARTIAL),
        ]

        outcome = agent_eval_outcome(_agent_result(trials, scores))

        assert outcome == RunOutcome(unit="trials", total=2, errored=1, scored=1)
        assert not outcome.failed

    def test_duplicate_trial_ids_do_not_inflate_the_scored_count(self) -> None:
        """Gym can emit two trials with one id; a single usable score must not mark both as scored."""
        trials = [
            _trial("t1", status=AgentEvalTrialStatus.COMPLETED),
            _trial("t1", status=AgentEvalTrialStatus.FAILED, error=TrialError(type="ConnectError")),
        ]
        scores = [_score("t1", status=AgentEvalScoreStatus.COMPLETED), _score("t1", status=AgentEvalScoreStatus.FAILED)]

        outcome = agent_eval_outcome(_agent_result(trials, scores))

        assert outcome == RunOutcome(unit="trials", total=2, errored=1, scored=1)

    def test_an_errored_partial_trial_counts_as_errored_and_scored(self) -> None:
        """Harbor marks an errored trial PARTIAL so it still scores; it belongs in both counts."""
        trials = [_trial("t1", status=AgentEvalTrialStatus.PARTIAL, error=TrialError(type="TimeoutError"))]
        scores = [_score("t1", status=AgentEvalScoreStatus.COMPLETED)]

        outcome = agent_eval_outcome(_agent_result(trials, scores))

        assert outcome == RunOutcome(unit="trials", total=1, errored=1, scored=1)


class TestRowEvalOutcome:
    def test_every_row_is_a_nan_placeholder(self) -> None:
        rows = [
            _row(value=float("nan"), inference_error="boom", metric_error="boom"),
            _row(value=float("nan"), metric_error="judge down"),
        ]

        outcome = row_eval_outcome(_row_result(rows))

        assert outcome == RunOutcome(unit="rows", total=2, errored=2, scored=0)
        assert outcome.failed

    def test_a_row_with_a_finite_value_is_scored(self) -> None:
        rows = [_row(value=float("nan"), metric_error="boom"), _row(value=0.0)]

        outcome = row_eval_outcome(_row_result(rows))

        assert outcome == RunOutcome(unit="rows", total=2, errored=1, scored=1)
        assert not outcome.failed

    def test_non_numeric_outputs_count_as_scored(self) -> None:
        rows = [
            RowScore(item={}, sample={}, metrics={"label": [MetricOutput(name="label", value="spam")]}, requests=[])
        ]

        assert row_eval_outcome(_row_result(rows)).scored == 1

    def test_empty_result_is_not_failed(self) -> None:
        assert not row_eval_outcome(_row_result([])).failed


def _ctx(tmp_path: Path, job_id: str | None, attempt_id: str | None = None) -> JobContext:
    storage = StoragePaths(ephemeral=tmp_path / "e", persistent=tmp_path / "p")
    storage.ephemeral.mkdir()
    storage.persistent.mkdir()
    return JobContext(
        workspace="dev",
        storage=storage,
        results=LocalJobResults(root=storage.persistent / "r"),
        job_id=job_id,
        attempt_id=attempt_id,
    )


def _async_client() -> AsyncNemoClient:
    return AsyncNemoClient(base_url="http://platform.test", workspace="dev", http_client=httpx.AsyncClient())


class TestReportRunOutcome:
    def test_patches_the_job_status_details(self, tmp_path: Path, mocker: MockerFixture) -> None:
        update = mocker.patch.object(AsyncJobsClient, "update_attempt_status_details", AsyncMock())
        outcome = RunOutcome(unit="trials", total=2, errored=2, scored=0)

        report_run_outcome(outcome, ctx=_ctx(tmp_path, "job-1", "attempt-1"), async_client=_async_client())

        update.assert_awaited_once_with("job-1", "attempt-1", workspace="dev", body=outcome.status_details())

    @pytest.mark.parametrize("job_id", [None, "job-1"])
    def test_skips_without_a_platform_job_or_client(self, tmp_path: Path, mocker: MockerFixture, job_id) -> None:
        update = mocker.patch.object(AsyncJobsClient, "update_attempt_status_details", AsyncMock())
        outcome = RunOutcome(unit="rows", total=1, errored=0, scored=1)

        report_run_outcome(outcome, ctx=_ctx(tmp_path, job_id), async_client=None if job_id else _async_client())

        update.assert_not_awaited()

    def test_skips_platform_reporting_without_an_attempt_id(self, tmp_path: Path, mocker: MockerFixture) -> None:
        update = mocker.patch.object(AsyncJobsClient, "update_attempt_status_details", AsyncMock())
        warning = mocker.patch("nemo_evals.jobs.run_outcome.logger.warning")

        report_run_outcome(
            RunOutcome(unit="rows", total=1, errored=0, scored=1),
            ctx=_ctx(tmp_path, "job-1"),
            async_client=_async_client(),
        )

        update.assert_not_awaited()
        warning.assert_called_once_with(
            "Cannot report the evaluation outcome for job %r without an attempt ID",
            "job-1",
        )

    def test_is_best_effort(self, tmp_path: Path, mocker: MockerFixture) -> None:
        mocker.patch.object(
            AsyncJobsClient,
            "update_attempt_status_details",
            AsyncMock(side_effect=RuntimeError("down")),
        )

        report_run_outcome(
            RunOutcome(unit="rows", total=1, errored=0, scored=1),
            ctx=_ctx(tmp_path, "job-1", "attempt-1"),
            async_client=_async_client(),
        )


async def test_status_writes_land_in_order_and_a_superseded_pending_snapshot_is_dropped(monkeypatch):
    """A slow write still lands, an older snapshot never overwrites a newer one, and only the newest one waits.

    Without dropping, a backlog of writes the reporter gave up on would hold the job's process open at exit.
    """
    first_started = threading.Event()
    first_may_finish = threading.Event()
    landed: list[int] = []

    def write(details: dict[str, Any], **kwargs: Any) -> None:
        if details["n"] == 1:
            first_started.set()
            first_may_finish.wait(timeout=5)
        landed.append(details["n"])

    monkeypatch.setattr(run_outcome, "report_status_details", write)
    publish = run_outcome.status_details_writer(MagicMock(), None)

    for n in (1, 2, 3):
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):  # the reporter gives up waiting, as it does after 15s
                await publish({"n": n})
        if n == 1:
            assert await asyncio.to_thread(first_started.wait, 5)

    first_may_finish.set()
    async with asyncio.timeout(5):
        while len(landed) < 2:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)

    assert landed == [1, 3]


async def test_status_writes_run_on_a_daemon_thread_so_they_never_hold_the_process_at_exit(monkeypatch):
    threads: list[threading.Thread] = []
    monkeypatch.setattr(
        run_outcome, "report_status_details", lambda details, **kwargs: threads.append(threading.current_thread())
    )

    await run_outcome.status_details_writer(MagicMock(), None)({"n": 1})

    assert [thread.daemon for thread in threads] == [True]


async def test_a_status_write_returns_once_its_snapshot_lands_while_newer_ones_keep_arriving(monkeypatch):
    """Each caller waits for its own snapshot's write, not for the queue to empty."""
    started: dict[int, threading.Event] = {n: threading.Event() for n in range(1, 4)}
    may_finish: dict[int, threading.Event] = {n: threading.Event() for n in range(1, 4)}

    def write(details: dict[str, Any], **kwargs: Any) -> None:
        started[details["n"]].set()
        may_finish[details["n"]].wait(timeout=5)

    monkeypatch.setattr(run_outcome, "report_status_details", write)
    publish = run_outcome.status_details_writer(MagicMock(), None)

    first = asyncio.ensure_future(publish({"n": 1}))
    assert await asyncio.to_thread(started[1].wait, 5)
    second = asyncio.ensure_future(publish({"n": 2}))
    await asyncio.sleep(0)
    may_finish[1].set()
    async with asyncio.timeout(5):
        await first
    assert await asyncio.to_thread(started[2].wait, 5)
    third = asyncio.ensure_future(publish({"n": 3}))  # the queue is never empty from here until 3 lands
    may_finish[2].set()
    async with asyncio.timeout(5):
        await second
    assert not third.done()

    may_finish[3].set()
    async with asyncio.timeout(5):
        await third


# --- A taskset task's scores: the cap on what its member stores -------------------------------------------------


def _range_score(name: str, mean: float = 0.5, count: int = 30) -> AggregateRangeScore:
    """A range aggregate with every statistic the SDK fills in, as each pass@k aggregate carries."""
    return AggregateRangeScore(
        name=name,
        count=count,
        nan_count=1,
        sum=mean * count,
        mean=mean,
        min=0.0,
        max=1.0,
        median=0.5,
        std_dev=0.5,
        variance=0.25,
        sample_std_dev=0.5,
        sample_variance=0.25,
        percentiles=Percentiles(**{f"p{p}": p / 100 for p in range(10, 101, 10)}),
        histogram=Histogram(
            bins=[HistogramBin(lower_bound=i / 10, upper_bound=(i + 1) / 10, count=3) for i in range(10)]
        ),
    )


def _task_scores(scores: list[AggregateScore], coverage: dict[str, Any] | None = None) -> TaskResultScores:
    return TaskResultScores(
        scores=AggregatedMetricResult(scores=scores),
        summary=AgentEvalResultSummary(
            task_count=1, trial_count=30, score_count=60, error_count=0, metric_coverage=coverage or {}
        ),
    )


def _multi_attempt_scores() -> TaskResultScores:
    """``n_attempts=30`` over two reward keys: the SDK adds one pass@k aggregate per attempt per key."""
    keys = ("harbor_reward.reward", "harbor_reward.format_ok")
    names = [*keys, *(f"{key}.pass@{k}" for key in keys for k in range(1, 31))]
    coverage = {name: {"value": AgentEvalMetricOutputCoverage(total=30, scored=30)} for name in names}
    return _task_scores([_range_score(name) for name in names], coverage)


def test_scores_within_the_cap_are_stored_whole():
    scores = _task_scores([_range_score("harbor_reward.reward")])
    assert reportable_scores(scores) == scores


def test_a_multi_attempt_tasks_scores_are_stored_whole():
    """Every statistic, percentiles, histogram and coverage of ``n_attempts=30`` over two reward keys fit."""
    scores = _multi_attempt_scores()
    assert reportable_scores(scores) == scores


def test_scores_over_the_cap_are_not_stored():
    """The cap counts UTF-8 bytes: non-ASCII names under the cap in characters can be over it in bytes."""
    names = [f"{'é' * 6000}-{i}" for i in range(30)]
    scores = _task_scores([_range_score(name) for name in names])
    stored = scores.model_dump_json()
    assert len(stored) <= MAX_TASK_SCORES_BYTES < len(stored.encode())

    assert reportable_scores(scores) is None


def test_scores_that_dont_read_back_once_stored_are_not_stored():
    """A ``"nan"`` scalar validates as a float but is written as ``null``, which a scalar's ``value`` refuses."""
    scores = TaskResultScores.model_validate(
        {
            "scores": {"scores": [{"name": "elo", "nan_count": 0, "score_type": "scalar", "value": "nan"}]},
            "summary": {"task_count": 1, "trial_count": 1, "score_count": 1, "error_count": 0},
        }
    )
    assert reportable_scores(scores) is None


def test_the_outcome_and_a_tasks_scores_are_reported_in_one_update(monkeypatch: pytest.MonkeyPatch):
    reported: list[dict[str, Any]] = []
    monkeypatch.setattr(run_outcome, "report_status_details", lambda details, **kwargs: reported.append(details))
    outcome = RunOutcome(unit="trials", total=1, errored=0, scored=1)

    report_run_outcome(outcome, ctx=MagicMock(), async_client=None, extra={TASK_RESULT_STATUS_KEY: {"x": 1}})

    assert reported == [{STATUS_DETAILS_KEY: outcome.details(), TASK_RESULT_STATUS_KEY: {"x": 1}}]
