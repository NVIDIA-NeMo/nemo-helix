# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for evaluator job token-usage aggregation."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from nemo_evals.jobs.token_usage import (
    capture_agent_evaluation_usage,
    capture_evaluator_request_logs,
    capture_row_evaluation_requests,
    report_agent_evaluation_usage,
    report_row_evaluation_usage,
)
from nemo_helix_plugin.job_usage import LocalJobUsageReporter
from nhx_evals_sdk.agent_eval.results import AgentEvalResult, AgentEvalSummary, RunMetadata
from nhx_evals_sdk.agent_eval.trials import (
    AgentEvalTrial,
    AgentEvalTrialStatus,
    AgentOutput,
    TrialMeasurements,
)
from nhx_evals_sdk.inference import (
    requests_log_var,
    row_request_logs_var,
    setup_requests_log_var,
    start_row_requests_log,
)
from nhx_evals_sdk.values.results import AggregatedMetricResult, EvaluationResult, RowScore


def _request(input_tokens: object = 10, output_tokens: object = 4) -> dict:
    return {"response": {"usage": {"prompt_tokens": input_tokens, "completion_tokens": output_tokens}}}


def _row_result(requests: list[dict]) -> EvaluationResult:
    return EvaluationResult(
        row_scores=[RowScore(item={}, sample={}, metrics={}, requests=requests)],
        aggregate_scores=AggregatedMetricResult(scores=[]),
    )


def _agent_result(*measurements: TrialMeasurements) -> AgentEvalResult:
    trials = [
        AgentEvalTrial(
            id=f"trial-{index}",
            task_id="task",
            status=AgentEvalTrialStatus.COMPLETED,
            output=AgentOutput(output_text="ok"),
            measurements=value,
        )
        for index, value in enumerate(measurements)
    ]
    return AgentEvalResult(
        run_id="run",
        tasks=[],
        trials=trials,
        scores=[],
        summary=AgentEvalSummary(),
        metadata=RunMetadata(started_at=datetime.now(UTC)),
    )


def test_row_usage_sums_target_and_metric_requests() -> None:
    reporter = LocalJobUsageReporter()

    report_row_evaluation_usage(_row_result([_request(10, 4), _request(7, 3)]), reporter)

    assert reporter.latest is not None
    assert reporter.latest.input_tokens == 17
    assert reporter.latest.output_tokens == 7


def test_missing_request_dimension_keeps_that_total_unknown() -> None:
    reporter = LocalJobUsageReporter()

    report_row_evaluation_usage(_row_result([_request(10, 4), _request(None, 3)]), reporter)

    assert reporter.latest is not None
    assert reporter.latest.input_tokens is None
    assert reporter.latest.output_tokens == 7


def test_a_failed_call_logged_for_its_request_leaves_the_totals_known() -> None:
    reporter = LocalJobUsageReporter()
    failed = {"request": {"prompt": "q"}, "response": None, "error": "RuntimeError: down"}

    report_row_evaluation_usage(_row_result([_request(10, 4), failed]), reporter)

    assert reporter.latest is not None
    assert reporter.latest.input_tokens == 10
    assert reporter.latest.output_tokens == 4


def test_request_usage_includes_input_cache_tokens() -> None:
    reporter = LocalJobUsageReporter()
    request = {
        "response": {
            "usage": {
                "prompt_tokens": 10,
                "cache_read_input_tokens": 4,
                "cache_creation_input_tokens": 6,
                "completion_tokens": 3,
            }
        }
    }

    report_row_evaluation_usage(_row_result([request]), reporter)

    assert reporter.latest is not None
    assert reporter.latest.input_tokens == 20
    assert reporter.latest.output_tokens == 3


def test_invalid_request_cache_tokens_keep_input_unknown() -> None:
    reporter = LocalJobUsageReporter()
    request = {"response": {"usage": {"prompt_tokens": 10, "cache_read_input_tokens": True, "completion_tokens": 3}}}

    report_row_evaluation_usage(_row_result([request]), reporter)

    assert reporter.latest is not None
    assert reporter.latest.input_tokens is None
    assert reporter.latest.output_tokens == 3


def test_invalid_counts_are_missing_not_zero() -> None:
    reporter = LocalJobUsageReporter()

    report_row_evaluation_usage(_row_result([_request(True, 4), _request(-1, 3)]), reporter)

    assert reporter.latest is not None
    assert reporter.latest.input_tokens is None
    assert reporter.latest.output_tokens == 7


def test_agent_runner_usage_combines_trials_and_judge_requests() -> None:
    reporter = LocalJobUsageReporter()
    result = _agent_result(
        TrialMeasurements(prompt_tokens=20, completion_tokens=5),
        TrialMeasurements(prompt_tokens=30, completion_tokens=8),
    )

    report_agent_evaluation_usage(
        result,
        [_request(11, 2)],
        reporter,
        include_trial_measurements=True,
    )

    assert reporter.latest is not None
    assert reporter.latest.input_tokens == 61
    assert reporter.latest.output_tokens == 15


def test_agent_http_target_does_not_double_count_trial_measurements() -> None:
    reporter = LocalJobUsageReporter()
    result = _agent_result(TrialMeasurements(prompt_tokens=20, completion_tokens=5))

    report_agent_evaluation_usage(
        result,
        [_request(20, 5), _request(11, 2)],
        reporter,
        include_trial_measurements=False,
    )

    assert reporter.latest is not None
    assert reporter.latest.input_tokens == 31
    assert reporter.latest.output_tokens == 7


def test_agent_request_logs_report_when_run_raises_before_result() -> None:
    reporter = LocalJobUsageReporter()
    request_logs = [_request(13, 5)]

    with pytest.raises(RuntimeError, match="agent run failed"):
        with capture_agent_evaluation_usage(
            reporter,
            request_logs,
            include_trial_measurements=True,
        ):
            raise RuntimeError("agent run failed")

    assert reporter.latest is not None
    assert reporter.latest.input_tokens == 13
    assert reporter.latest.output_tokens == 5


def test_request_capture_restores_outer_log() -> None:
    outer: list[dict] = []
    token = requests_log_var.set(outer)
    try:
        with capture_evaluator_request_logs() as captured:
            assert requests_log_var.get() is captured
            captured.append(_request())
        assert requests_log_var.get() is outer
    finally:
        requests_log_var.reset(token)


def test_row_usage_adds_setup_requests_that_no_row_holds() -> None:
    reporter = LocalJobUsageReporter()

    with capture_row_evaluation_requests(reporter) as setup_requests:
        # A metric's structured-output probe, logged while it scores a row.
        setup_requests_log_var.get().append(_request(20, 1))
    assert reporter.latest is None
    report_row_evaluation_usage(_row_result([_request(10, 4)]), reporter, setup_requests=setup_requests)

    assert reporter.latest is not None
    assert reporter.latest.input_tokens == 30
    assert reporter.latest.output_tokens == 5


def test_an_aborted_row_evaluation_reports_the_calls_that_completed() -> None:
    reporter = LocalJobUsageReporter()

    with pytest.raises(RuntimeError, match="scoring failed"), capture_row_evaluation_requests(reporter):
        # One row finished, then a second row's metric probed its endpoint and failed to score.
        start_row_requests_log().append(_request(10, 4))
        second_row = start_row_requests_log()
        setup_requests_log_var.get().append(_request(20, 1))
        second_row.append({"request": {}, "response": None, "error": "RuntimeError: boom"})
        raise RuntimeError("scoring failed")

    assert reporter.latest is not None
    assert reporter.latest.input_tokens == 30
    assert reporter.latest.output_tokens == 5


def test_row_capture_ends_with_its_block() -> None:
    with capture_row_evaluation_requests(LocalJobUsageReporter()):
        pass

    assert setup_requests_log_var.get(None) is None
    assert row_request_logs_var.get(None) is None


def test_agent_request_capture_also_collects_setup_requests() -> None:
    with capture_evaluator_request_logs() as captured:
        # Agent scores keep no per-row log, so a setup call is counted with every other call.
        assert setup_requests_log_var.get() is captured
    assert setup_requests_log_var.get(None) is None
