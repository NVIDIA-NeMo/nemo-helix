# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for publish_to_intake — the explicit Evaluator -> Intake publish step."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from nemo_evals.intake.publish import PublishError, _token_final_metrics, publish_to_intake
from nemo_evals.intake.row_adapter import row_result_to_agent_eval_result
from nemo_helix_plugin.intake.span_attributes import USAGE_SUPERSEDED_ATTRIBUTE
from nhx.testing.intake import InMemoryIntakeService
from nhx_evals_sdk.agent_eval.results import AgentEvalResult, AgentEvalSummary, RunMetadata
from nhx_evals_sdk.agent_eval.scores import AgentEvalScoreStatus, AgentEvalTaskScore
from nhx_evals_sdk.agent_eval.trials import (
    AgentEvalTrial,
    AgentEvalTrialStatus,
    AgentOutput,
    TrialError,
    TrialMeasurements,
)
from nhx_evals_sdk.metrics.protocol import MetricOutput
from nhx_evals_sdk.values.evidence import CandidateEvidence, EvidenceDescriptor
from nhx_evals_sdk.values.results import AggregatedMetricResult, EvaluationResult, RowScore
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, ArrayValue, KeyValueList
from pydantic import ValidationError

# --- fakes ------------------------------------------------------------------


# --- fixtures ---------------------------------------------------------------


def _trial(trial_id: str, task_id: str = "task-1") -> AgentEvalTrial:
    return AgentEvalTrial(
        id=trial_id,
        task_id=task_id,
        status=AgentEvalTrialStatus.COMPLETED,
        output=AgentOutput(output_text="answer"),
    )


def _score(
    trial_id: str,
    metric_type: str,
    outputs: list[MetricOutput],
    status: AgentEvalScoreStatus = AgentEvalScoreStatus.COMPLETED,
) -> AgentEvalTaskScore:
    return AgentEvalTaskScore(
        id=f"score-{trial_id}-{metric_type}",
        run_id="run-1",
        task_id="task-1",
        trial_id=trial_id,
        metric_type=metric_type,
        status=status,
        outputs=outputs,
    )


STARTED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _result(trials: list[AgentEvalTrial], scores: list[AgentEvalTaskScore]) -> AgentEvalResult:
    return AgentEvalResult(
        run_id="run-1",
        tasks=[],
        trials=trials,
        scores=scores,
        summary=AgentEvalSummary(),
        metadata=RunMetadata(started_at=STARTED_AT),
    )


def test_token_final_metrics_projects_recorded_token_usage() -> None:
    # Recorded token usage becomes ATIF final_metrics, which Intake promotes onto the root span.
    measurements = TrialMeasurements(prompt_tokens=120, completion_tokens=45, cache_read_tokens=30, cost_usd=0.134)
    assert _token_final_metrics(measurements) == {
        "total_prompt_tokens": 120,
        "total_completion_tokens": 45,
        "total_cached_tokens": 30,
        "total_cost_usd": 0.134,
    }


def test_token_final_metrics_carries_cost_without_token_counts() -> None:
    # A harness that reports spend but not usage still gets its cost onto the root span.
    assert _token_final_metrics(TrialMeasurements(cost_usd=0.5)) == {"total_cost_usd": 0.5}


def test_token_final_metrics_is_none_without_recorded_usage() -> None:
    # No recorded token usage → no final_metrics block (rather than zeros).
    assert _token_final_metrics(TrialMeasurements()) is None


# --- tests ------------------------------------------------------------------


async def test_publishes_trajectory_and_scores() -> None:
    result = _result(
        trials=[_trial("t-1")],
        scores=[
            _score("t-1", "accuracy", [MetricOutput(name="score", value=0.5), MetricOutput(name="passed", value=True)]),
            _score("t-1", "latency", [MetricOutput(name="p50", value=1.2)]),
        ],
    )
    intake = InMemoryIntakeService()
    client = intake.client()
    report = await publish_to_intake(result, client=client, experiment_id="exp-1")

    assert len(intake.atif_requests) == 1
    assert intake.atif_requests[0]["session_id"] == "run-1:t-1"
    assert intake.atif_requests[0]["evaluation_context"] == {
        "evaluation_name": "exp-1",
        "test_case_name": "task-1",
    }
    # 3 metric outputs across the two score records -> 3 evaluator-result rows.
    assert len(intake.evaluator_result_requests) == 3
    assert {call["name"] for call in intake.evaluator_result_requests} == {
        "accuracy.score",
        "accuracy.passed",
        "latency.p50",
    }
    # span_id resolved from the trace and threaded into every row.
    assert {call["span_id"] for call in intake.evaluator_result_requests} == {"span:run-1:t-1"}

    assert report.trial_count == 1
    assert report.evaluator_result_count == 3
    published = report.published_trials[0]
    assert (published.trial_id, published.session_id, published.span_id, published.evaluator_result_count) == (
        "t-1",
        "run-1:t-1",
        "span:run-1:t-1",
        3,
    )


async def test_an_agent_row_trial_publishes_its_runtime_as_the_trajectory_window() -> None:
    row = RowScore(
        row_index=0,
        item={"prompt": "2+2?"},
        sample={"output_text": "4", "response": {"choices": []}},
        metrics={},
        requests=[],
        runtime_sec=37.25,
    )
    result = row_result_to_agent_eval_result(
        EvaluationResult(row_scores=[row], aggregate_scores=AggregatedMetricResult(scores=[])),
        run_id="job-1",
        started_at=STARTED_AT,
    )
    intake = InMemoryIntakeService()
    client = intake.client()

    await publish_to_intake(result, client=client, experiment_id="exp-1")

    (step,) = intake.atif_requests[0]["steps"]
    invocation = step["extra"]["invocation"]
    assert invocation["start_timestamp"] == STARTED_AT.timestamp()
    assert invocation["end_timestamp"] - invocation["start_timestamp"] == 37.25


@pytest.mark.parametrize(
    ("request_body", "first_user_step"),
    [
        ({"input_message": "is this legit?"}, "is this legit?"),
        (
            {
                "messages": [
                    {"role": "user", "content": "first turn"},
                    {"role": "assistant", "content": "ok"},
                    {"role": "user", "content": "last turn"},
                ]
            },
            "first turn",
        ),
    ],
)
async def test_the_published_first_user_step_is_the_rows_input(
    request_body: dict[str, Any], first_user_step: str
) -> None:
    row = RowScore(
        row_index=0,
        item={"q": "a"},
        sample={"output_text": "4", "response": {}},
        metrics={},
        requests=[{"request": request_body, "response": {}}],
        generation_request_count=1,
        runtime_sec=1.0,
    )
    result = row_result_to_agent_eval_result(
        EvaluationResult(row_scores=[row], aggregate_scores=AggregatedMetricResult(scores=[])),
        run_id="job-1",
        started_at=STARTED_AT,
    )
    intake = InMemoryIntakeService()

    await publish_to_intake(result, client=intake.client(), experiment_id="exp-1")

    (body,) = intake.atif_requests
    assert next(step["message"] for step in body["steps"] if step["source"] == "user") == first_user_step
    assert result.trials[0].metadata["instruction"] == first_user_step


async def test_an_agent_row_publishes_its_input_ahead_of_its_output_idempotently() -> None:
    row = RowScore(
        row_index=0,
        item={"prompt": "2+2?"},
        sample={"output_text": "4", "response": {"choices": []}},
        metrics={},
        requests=[
            {
                "request": {"messages": [{"role": "user", "content": "2+2?"}]},
                "response": {},
            }
        ],
        generation_request_count=1,
        runtime_sec=1.0,
    )
    result = row_result_to_agent_eval_result(
        EvaluationResult(row_scores=[row], aggregate_scores=AggregatedMetricResult(scores=[])),
        run_id="job-1",
        started_at=STARTED_AT,
    )
    intake = InMemoryIntakeService()
    client = intake.client()

    await publish_to_intake(result, client=client, experiment_id="exp-1")
    await publish_to_intake(result, client=client, experiment_id="exp-1")

    first, again = intake.atif_requests
    assert [(step["source"], step["message"]) for step in first["steps"]] == [("user", "2+2?"), ("agent", "4")]
    assert again == first


async def test_a_row_trajectory_publishes_as_steps_intake_ingests_with_input_and_tool_span() -> None:
    from nhx.intake.spans.domain import SpanKind
    from nhx.intake.spans.ingest.atif import AtifIngestRequest
    from nhx.intake.spans.ingest.atif_mapping import trajectory_to_spans

    trajectory = {
        "schema_version": "ATIF-v1.7",
        "session_id": "agent-session",
        "agent": {"name": "agent", "version": "1"},
        "steps": [
            {"step_id": 1, "source": "user", "message": "capital of France?"},
            {
                "step_id": 2,
                "source": "agent",
                "message": "",
                "tool_calls": [{"tool_call_id": "c1", "function_name": "lookup", "arguments": {"q": "France"}}],
                "observation": {"results": [{"source_call_id": "c1", "content": "Paris"}]},
            },
            {"step_id": 3, "source": "agent", "message": "Paris"},
        ],
    }
    row = RowScore(
        row_index=0,
        item={"q": "France"},
        sample={"output_text": "Paris", "response": {}, "trajectory": trajectory},
        metrics={},
        requests=[
            {
                "request": {"messages": [{"role": "user", "content": "capital of France?"}]},
                "response": {},
            }
        ],
        generation_request_count=1,
        runtime_sec=1.0,
    )
    result = row_result_to_agent_eval_result(
        EvaluationResult(row_scores=[row], aggregate_scores=AggregatedMetricResult(scores=[])),
        run_id="job-1",
        started_at=STARTED_AT,
    )
    intake = InMemoryIntakeService()

    await publish_to_intake(result, client=intake.client(), experiment_id="exp-1")

    (recorded,) = intake.atif_requests
    body = {key: value for key, value in recorded.items() if key != "workspace"}
    spans = trajectory_to_spans(
        workspace="default",
        trajectory=AtifIngestRequest.model_validate(body).to_trajectory(),
        ingested_at=STARTED_AT,
    )
    (root,) = [span for span in spans if not span.external_parent_span_id]
    assert root.session_id == f"job-1:{result.trials[0].id}"
    assert root.input == "capital of France?"
    assert root.output == "Paris"
    assert [span.name for span in spans if span.kind == SpanKind.TOOL] == ["lookup"]


async def test_generated_and_failed_rows_publish_their_input_and_offline_rows_do_not() -> None:
    generated = RowScore(
        row_index=0,
        item={"q": "a"},
        sample={"output_text": "4", "response": {}},
        metrics={},
        requests=[
            {
                "request": {"messages": [{"role": "user", "content": "2+2?"}]},
                "response": {},
            }
        ],
        generation_request_count=1,
        runtime_sec=1.0,
    )
    failed = RowScore(
        row_index=1,
        item={"q": "b"},
        sample={"output_text": None, "response": {}, "inference_error": "boom"},
        metrics={},
        requests=[
            {
                "request": {"prompt": "3+3?"},
                "response": None,
                "error": "RuntimeError: boom",
            }
        ],
        generation_request_count=1,
        runtime_sec=1.0,
    )
    offline = RowScore(row_index=2, item={"q": "c"}, sample={"output_text": "x"}, metrics={}, requests=[])
    result = row_result_to_agent_eval_result(
        EvaluationResult(row_scores=[generated, failed, offline], aggregate_scores=AggregatedMetricResult(scores=[])),
        run_id="job-1",
        started_at=STARTED_AT,
    )
    intake = InMemoryIntakeService()

    report = await publish_to_intake(result, client=intake.client(), experiment_id="exp-1")

    assert report.trial_count == 3
    published = sorted([(step["source"], step["message"]) for step in body["steps"]] for body in intake.atif_requests)
    assert published == [
        [("agent", "x")],
        [("user", "2+2?"), ("agent", "4")],
        [("user", "3+3?")],
    ]


async def test_rows_sharing_a_test_case_publish_their_own_inputs() -> None:
    def row(index: int, value: str, *, generated: bool = True) -> RowScore:
        logged = {"request": {"prompt": value}, "response": {}}
        return RowScore(
            row_index=index,
            item={"input": value},
            sample={"output_text": value.upper(), "response": {}},
            metrics={},
            requests=[logged] if generated else [],
            generation_request_count=1 if generated else 0,
            runtime_sec=1.0 if generated else None,
        )

    result = row_result_to_agent_eval_result(
        EvaluationResult(
            row_scores=[row(0, "a"), row(1, "b"), row(2, "c", generated=False)],
            aggregate_scores=AggregatedMetricResult(scores=[]),
        ),
        run_id="job-1",
        started_at=STARTED_AT,
    )
    intake = InMemoryIntakeService()

    await publish_to_intake(result, client=intake.client(), experiment_id="exp-1")

    assert len({trial.task_id for trial in result.trials}) == 1
    published = sorted([(step["source"], step["message"]) for step in body["steps"]] for body in intake.atif_requests)
    assert published == [
        [("agent", "C")],
        [("user", "a"), ("agent", "A")],
        [("user", "b"), ("agent", "B")],
    ]


async def test_a_rejected_trajectory_keeps_the_input_in_its_fallback(tmp_path: Path) -> None:
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask

    intake = InMemoryIntakeService()
    intake.atif_rejects = lambda body: body["steps"][0]["message"] == "q"
    client = intake.client()
    result = _result([_trial_with_atif_trace(tmp_path)], [])
    result.tasks = [AgentEvalTask(id="task-1", intent="", inputs={"instruction": "real request"})]

    await publish_to_intake(result, client=client, experiment_id="exp-1")

    (fallback,) = intake.atif_requests
    assert [(step["source"], step["message"]) for step in fallback["steps"]] == [
        ("user", "real request"),
        ("agent", "a"),
    ]


async def test_a_row_whose_generation_failed_publishes_an_errored_trajectory() -> None:
    row = RowScore(
        row_index=0,
        item={"prompt": "2+2?"},
        sample={"output_text": None, "response": {}, "inference_error": "Row 0 failed inference: timed out"},
        metrics={},
        requests=[],
        runtime_sec=4.0,
    )
    result = row_result_to_agent_eval_result(
        EvaluationResult(row_scores=[row], aggregate_scores=AggregatedMetricResult(scores=[])),
        run_id="job-1",
        started_at=STARTED_AT,
    )
    intake = InMemoryIntakeService()
    client = intake.client()

    await publish_to_intake(result, client=client, experiment_id="exp-1")

    assert intake.atif_requests[0]["extra"]["error"] == {
        "type": "InferenceError",
        "message": "Row 0 failed inference: timed out",
    }


async def test_publish_revalidates_model_copy_corrupted_measurements_before_network_calls() -> None:
    trial = _trial("t-1").model_copy(update={"measurements": TrialMeasurements(prompt_tokens=8, completion_tokens=2)})
    result = _result([trial], [])
    corrupted_measurements = trial.measurements.model_copy(update={"prompt_tokens": -1})
    corrupted_trial = trial.model_copy(update={"measurements": corrupted_measurements})
    corrupted_result = result.model_copy(update={"trials": [corrupted_trial]})
    intake = InMemoryIntakeService()
    client = intake.client()

    with pytest.raises(ValidationError):
        await publish_to_intake(
            corrupted_result,
            client=client,
            experiment_id="exp-1",
        )

    assert intake.evaluation_lookups == []
    assert (intake.otlp_requests, intake.atif_requests, intake.evaluator_result_requests) == ([], [], [])


async def test_an_unknown_evaluation_fails_the_run_before_any_trial_is_written() -> None:
    # OTLP ingest does not check the evaluation exists the way ATIF ingest does, so without this
    # guard the primary path would write spans against an evaluation that cannot hold them.
    result = _result(
        trials=[_trial("t-1")],
        scores=[_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])],
    )
    intake = InMemoryIntakeService()
    intake.evaluation_exists = False
    client = intake.client()

    with pytest.raises(PublishError, match="does not exist"):
        await publish_to_intake(result, client=client, experiment_id="exp-1")

    assert intake.evaluation_lookups == [{"name": "exp-1", "workspace": "default"}]
    assert (intake.otlp_requests, intake.atif_requests, intake.evaluator_result_requests) == ([], [], [])


async def test_multiple_trials_each_get_their_own_session_and_span() -> None:
    result = _result(
        trials=[_trial("t-1"), _trial("t-2")],
        scores=[
            _score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)]),
            _score("t-2", "accuracy", [MetricOutput(name="score", value=0.0)]),
        ],
    )
    intake = InMemoryIntakeService()
    client = intake.client()
    report = await publish_to_intake(result, client=client, experiment_id="exp-1")

    assert len(intake.atif_requests) == 2
    assert report.trial_count == 2
    by_session = {call["session_id"]: call["span_id"] for call in intake.evaluator_result_requests}
    assert by_session == {"run-1:t-1": "span:run-1:t-1", "run-1:t-2": "span:run-1:t-2"}


async def test_trial_without_scores_still_ingests_trajectory() -> None:
    result = _result(trials=[_trial("t-1")], scores=[])
    intake = InMemoryIntakeService()
    client = intake.client()
    report = await publish_to_intake(result, client=client, experiment_id="exp-1")

    assert len(intake.atif_requests) == 1
    assert len(intake.evaluator_result_requests) == 0
    assert report.published_trials[0].evaluator_result_count == 0


async def test_explicit_workspace_overrides_client_default() -> None:
    result = _result(trials=[_trial("t-1")], scores=[])
    intake = InMemoryIntakeService()
    client = intake.client(workspace="default")
    report = await publish_to_intake(result, client=client, experiment_id="exp-1", workspace="ws-2")
    assert report.workspace == "ws-2"
    assert intake.atif_requests[0]["workspace"] == "ws-2"


async def test_missing_workspace_raises() -> None:
    result = _result(trials=[_trial("t-1")], scores=[])
    intake = InMemoryIntakeService()
    client = intake.client(workspace=None)
    with pytest.raises(ValueError, match="workspace"):
        await publish_to_intake(result, client=client, experiment_id="exp-1")


async def test_unresolvable_span_raises_publish_error() -> None:
    result = _result(
        trials=[_trial("t-1")],
        scores=[_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])],
    )
    intake = InMemoryIntakeService()
    intake.root_span_prefix = None
    client = intake.client()
    with pytest.raises(PublishError, match="No root span"):
        await publish_to_intake(result, client=client, experiment_id="exp-1")


async def test_ingest_failure_propagates() -> None:
    result = _result(trials=[_trial("t-1")], scores=[])
    intake = InMemoryIntakeService()
    intake.atif_failure = 400
    client = intake.client()
    with pytest.raises(PublishError, match="BadRequestError: HTTP 400"):
        await publish_to_intake(result, client=client, experiment_id="exp-1")


async def test_failed_and_non_finite_scores_publish_as_failed_rows() -> None:
    """Intake counts a failed attempt from an explicit FAILED row, so nothing is dropped any more."""
    result = _result(
        trials=[_trial("t-1")],
        scores=[
            _score(
                "t-1", "accuracy", [MetricOutput(name="score", value=1.0), MetricOutput(name="broken", value=math.nan)]
            ),
            _score("t-1", "judge", [MetricOutput(name="verdict", value=math.nan)], status=AgentEvalScoreStatus.FAILED),
        ],
    )
    intake = InMemoryIntakeService()
    client = intake.client()
    report = await publish_to_intake(result, client=client, experiment_id="exp-1")

    assert {(call["name"], call.get("status", "SCORED")) for call in intake.evaluator_result_requests} == {
        ("accuracy.score", "SCORED"),
        ("accuracy.broken", "FAILED"),
        ("judge.verdict", "FAILED"),
    }
    assert report.skipped == []
    assert report.published_trials[0].evaluator_result_count == 3


async def test_publishes_failed_outputs_from_retained_metric_declarations() -> None:
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask
    from nhx_evals_sdk.metrics.runner_rewards import GymRewardMetric

    result = _result(
        trials=[_trial("t-1")],
        scores=[
            _score("t-1", "judge", [], status=AgentEvalScoreStatus.FAILED),
            _score("t-1", "gym_reward", [], status=AgentEvalScoreStatus.FAILED),
        ],
    )
    result.tasks = [AgentEvalTask(id="task-1", intent="test", inputs={}, metrics=[GymRewardMetric()])]
    intake = InMemoryIntakeService()
    await publish_to_intake(
        result,
        client=intake.client(),
        experiment_id="exp-1",
        retained_output_names={
            ("task-1", "judge"): ["accuracy", "relevance"],
            ("other-task", "judge"): ["other"],
            ("task-1", "gym_reward"): ["stale"],
        },
    )

    assert {(row["name"], row["status"], row.get("value")) for row in intake.evaluator_result_requests} == {
        ("judge.accuracy", "FAILED", None),
        ("judge.relevance", "FAILED", None),
        ("gym_reward.reward", "FAILED", None),
    }


async def test_one_trial_failure_does_not_block_others_and_is_reported() -> None:
    # Partial uploads are acceptable (intake has no rollback), so a single trial's failure must NOT
    # abort the others — every trial that can land should land, leaving less for an idempotent retry.
    result = _result(
        trials=[_trial("t-1"), _trial("t-2")],
        scores=[
            _score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)]),
            _score("t-2", "accuracy", [MetricOutput(name="score", value=0.0)]),
        ],
    )
    intake = InMemoryIntakeService()
    intake.failing_evaluator_result_sessions = {"run-1:t-2"}
    client = intake.client()

    with pytest.raises(PublishError) as excinfo:
        await publish_to_intake(result, client=client, experiment_id="exp-1", max_concurrency=1)

    # The healthy trial still published despite the other failing.
    assert any(call["session_id"] == "run-1:t-1" for call in intake.evaluator_result_requests)
    assert all(call["session_id"] != "run-1:t-2" for call in intake.evaluator_result_requests)

    # The failure surfaces the affected trial and points the user at recovery.
    message = str(excinfo.value).lower()
    assert "t-2" in message
    assert "re-run" in message or "cached" in message or "publish" in message


def _reject_rich_trajectories(attempts: list[int]) -> Callable[[dict[str, object]], bool]:
    """Refuse any multi-step trajectory, the way a schema mismatch would, recording each attempt's step count."""

    def reject(body: dict[str, object]) -> bool:
        steps = body["steps"]
        assert isinstance(steps, list)
        attempts.append(len(steps))
        return len(steps) > 1

    return reject


def _trial_with_atif_trace(tmp_path: Path, trial_id: str = "t-1") -> AgentEvalTrial:
    trace = tmp_path / "trajectory.json"
    trace.write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.7",
                "session_id": "s",
                "agent": {"name": "codex", "version": "1.0"},
                "steps": [
                    {"step_id": 1, "source": "user", "message": "q", "timestamp": "2026-01-01T00:00:00+00:00"},
                    {"step_id": 2, "source": "agent", "message": "a", "timestamp": "2026-01-01T00:00:01+00:00"},
                ],
            }
        )
    )
    return AgentEvalTrial(
        id=trial_id,
        task_id="task-1",
        status=AgentEvalTrialStatus.COMPLETED,
        output=AgentOutput(output_text="a"),
        evidence=CandidateEvidence(
            descriptors={"trace": EvidenceDescriptor(kind="trace", format="atif", ref=str(trace))}
        ),
    )


@pytest.mark.asyncio
async def test_a_rejected_trajectory_falls_back_instead_of_failing_the_trial(tmp_path: Path) -> None:
    attempts: list[int] = []
    intake = InMemoryIntakeService()
    intake.atif_rejects = _reject_rich_trajectories(attempts)
    client = intake.client()
    trial = _trial_with_atif_trace(tmp_path)

    report = await publish_to_intake(
        _result([trial], [_score("t-1", "m", [MetricOutput(name="score", value=1.0)])]),
        client=client,
        experiment_id="eval-1",
        workspace="ws-1",
    )

    # The rich attempt is refused, the single-step retry lands, and the trial still publishes.
    assert attempts == [2, 1]
    assert report.trial_count == 1


async def test_a_trial_with_an_untimed_recorded_trajectory_publishes_its_runtime(tmp_path: Path) -> None:
    trace = tmp_path / "trajectory.json"
    trace.write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.7",
                "session_id": "s",
                "agent": {"name": "codex", "version": "1.0"},
                "steps": [
                    {"step_id": 1, "source": "user", "message": "q"},
                    {"step_id": 2, "source": "agent", "message": "a"},
                ],
            }
        )
    )
    trial = AgentEvalTrial(
        id="t-1",
        task_id="task-1",
        status=AgentEvalTrialStatus.COMPLETED,
        output=AgentOutput(output_text="a"),
        evidence=CandidateEvidence(
            descriptors={"trace": EvidenceDescriptor(kind="trace", format="atif", ref=str(trace))}
        ),
        measurements=TrialMeasurements(runtime_sec=12.5),
    )
    intake = InMemoryIntakeService()
    client = intake.client()

    await publish_to_intake(_result([trial], []), client=client, experiment_id="exp-1")

    *_, last_step = intake.atif_requests[0]["steps"]
    invocation = last_step["extra"]["invocation"]
    assert invocation["end_timestamp"] - invocation["start_timestamp"] == 12.5


# --- OTLP publish path ------------------------------------------------------

_OTLP_TRACE_ID = "0123456789abcdef0123456789abcdef"
_OTLP_SPAN_ID = "0102030405060708"


def _otlp_trial(
    trial_id: str = "t-1",
    *,
    span_id: str = _OTLP_SPAN_ID,
    extra_spans: list[dict] | None = None,
    operation: str | None = None,
):
    from nhx_evals_sdk.values.evidence import CandidateEvidence, EvidenceDescriptor

    spans: list[dict[str, Any]] = [
        {"traceId": _OTLP_TRACE_ID, "spanId": span_id, "name": "agent run"},
        *(extra_spans or []),
    ]
    if operation is not None:
        spans[0]["attributes"] = [{"key": "gen_ai.operation.name", "value": {"stringValue": operation}}]
    trace = EvidenceDescriptor(
        kind="trace", format="otlp", data={"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}
    )
    trial = _trial(trial_id)
    return trial.model_copy(update={"evidence": CandidateEvidence(descriptors={"trace": trace})})


async def test_a_trial_with_an_otlp_trace_publishes_otlp_and_skips_atif() -> None:
    intake = InMemoryIntakeService()
    client = intake.client()

    report = await publish_to_intake(
        _result([_otlp_trial()], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])]),
        client=client,
        experiment_id="exp-1",
        agent_name="a",
    )

    assert len(intake.otlp_requests) == 1
    assert intake.atif_requests == [], "the OTLP trace is the trial's trajectory; ATIF must not also be sent"
    assert intake.otlp_requests[0]["workspace"] == "default"
    assert isinstance(intake.otlp_requests[0]["body"], bytes)
    # The root span id comes off the payload, not from an Intake round trip.
    assert report.published_trials[0].span_id == _OTLP_SPAN_ID


async def test_the_published_otlp_payload_carries_the_stamped_identity() -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    intake = InMemoryIntakeService()

    client = intake.client()

    await publish_to_intake(
        _result([_otlp_trial()], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])]),
        client=client,
        experiment_id="exp-1",
        agent_name="a",
    )

    sent = ExportTraceServiceRequest()
    sent.ParseFromString(intake.otlp_requests[0]["body"])
    span = sent.resource_spans[0].scope_spans[0].spans[0]
    attributes = {attribute.key: attribute.value.string_value for attribute in span.attributes}
    assert attributes["gen_ai.conversation.id"] == "run-1:t-1"
    assert attributes["nemo.evaluation.name"] == "exp-1"
    assert attributes["nemo.test_case.name"] == "task-1"
    # The producer's ids survive the hex/base64 round trip, or scores attach to nothing.
    assert span.span_id.hex() == _OTLP_SPAN_ID
    assert span.trace_id.hex() == _OTLP_TRACE_ID


async def test_a_trial_without_an_otlp_trace_still_publishes_atif() -> None:
    intake = InMemoryIntakeService()
    client = intake.client()

    await publish_to_intake(
        _result([_trial("t-1")], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])]),
        client=client,
        experiment_id="exp-1",
        agent_name="a",
    )

    assert intake.otlp_requests == []
    assert len(intake.atif_requests) == 1


async def test_an_otlp_trace_with_no_single_root_falls_back_to_atif() -> None:
    # Nothing stands for the whole run, so there is no span to attach a trial score to.
    second_root = {"traceId": _OTLP_TRACE_ID, "spanId": "aabbccddeeff0011", "name": "other root"}
    intake = InMemoryIntakeService()
    client = intake.client()

    await publish_to_intake(
        _result(
            [_otlp_trial(extra_spans=[second_root])],
            [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])],
        ),
        client=client,
        experiment_id="exp-1",
        agent_name="a",
    )

    assert intake.otlp_requests == []
    assert len(intake.atif_requests) == 1


async def test_trial_totals_land_on_the_root_span_only() -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    child = {"traceId": _OTLP_TRACE_ID, "spanId": "aabbccddeeff0011", "parentSpanId": _OTLP_SPAN_ID, "name": "child"}
    trial = _otlp_trial(extra_spans=[child]).model_copy(
        update={
            "measurements": TrialMeasurements(
                prompt_tokens=120,
                completion_tokens=45,
                cache_read_tokens=30,
                cost_usd=0.134,
            ),
            "error": TrialError(type="Timeout", message="agent exceeded its budget"),
        }
    )
    intake = InMemoryIntakeService()
    client = intake.client()

    await publish_to_intake(
        _result([trial], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])]),
        client=client,
        experiment_id="exp-1",
        agent_name="a",
    )

    sent = ExportTraceServiceRequest()
    sent.ParseFromString(intake.otlp_requests[0]["body"])
    spans = {span.name: span for span in sent.resource_spans[0].scope_spans[0].spans}
    root = {attribute.key: attribute.value for attribute in spans["agent run"].attributes}
    assert root["gen_ai.usage.input_tokens"].int_value == 120
    assert root["gen_ai.usage.output_tokens"].int_value == 45
    assert root["gen_ai.usage.total_tokens"].int_value == 165
    assert root["gen_ai.usage.cached_tokens"].int_value == 30
    assert root["gen_ai.usage.cost"].double_value == pytest.approx(0.134)
    assert root["exception.type"].string_value == "Timeout"
    assert root["exception.message"].string_value == "agent exceeded its budget"

    # A rollup that sums across the trace would double-count these if every span carried them.
    child_keys = {attribute.key for attribute in spans["child"].attributes}
    assert not child_keys & {"gen_ai.usage.input_tokens", "gen_ai.usage.cost", "exception.type"}
    # Identity, by contrast, is on every span so any of them resolves back to the trial.
    assert "gen_ai.conversation.id" in child_keys


async def test_a_root_span_with_no_usable_id_falls_back_to_atif() -> None:
    # Intake drops a span whose id is absent or all zero, so scoring against that id would
    # point at a span it never stored.
    intake = InMemoryIntakeService()
    client = intake.client()

    await publish_to_intake(
        _result(
            [_otlp_trial(span_id="0000000000000000")],
            [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])],
        ),
        client=client,
        experiment_id="exp-1",
        agent_name="a",
    )

    assert intake.otlp_requests == []
    assert len(intake.atif_requests) == 1


async def test_a_span_without_a_start_time_is_given_the_runs() -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    # Intake stores a span with no start time against its own ingest clock, and start time is
    # part of the key it replaces on, so a re-publish would insert instead of replacing.
    intake = InMemoryIntakeService()
    client = intake.client()

    await publish_to_intake(
        _result([_otlp_trial()], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])]),
        client=client,
        experiment_id="exp-1",
        agent_name="a",
    )

    sent = ExportTraceServiceRequest()
    sent.ParseFromString(intake.otlp_requests[0]["body"])
    assert sent.resource_spans[0].scope_spans[0].spans[0].start_time_unix_nano == int(
        STARTED_AT.timestamp() * 1_000_000_000
    )


async def test_an_untimed_root_span_is_given_the_trials_runtime_as_its_end() -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    trial = _otlp_trial().model_copy(update={"measurements": TrialMeasurements(runtime_sec=45.0)})
    intake = InMemoryIntakeService()
    client = intake.client()

    await publish_to_intake(_result([trial], []), client=client, experiment_id="exp-1", agent_name="a")

    sent = ExportTraceServiceRequest()
    sent.ParseFromString(intake.otlp_requests[0]["body"])
    root = sent.resource_spans[0].scope_spans[0].spans[0]
    assert root.end_time_unix_nano - root.start_time_unix_nano == 45_000_000_000


async def test_a_root_span_with_its_own_end_keeps_it_over_the_trials_runtime() -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    spans = [{"traceId": _OTLP_TRACE_ID, "spanId": _OTLP_SPAN_ID, "name": "agent run", "endTimeUnixNano": "2000"}]
    trace = EvidenceDescriptor(
        kind="trace", format="otlp", data={"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}
    )
    trial = _trial("t-1").model_copy(
        update={
            "evidence": CandidateEvidence(descriptors={"trace": trace}),
            "measurements": TrialMeasurements(runtime_sec=45.0),
        }
    )
    intake = InMemoryIntakeService()
    client = intake.client()

    await publish_to_intake(_result([trial], []), client=client, experiment_id="exp-1", agent_name="a")

    sent = ExportTraceServiceRequest()
    sent.ParseFromString(intake.otlp_requests[0]["body"])
    assert sent.resource_spans[0].scope_spans[0].spans[0].end_time_unix_nano == 2000


async def test_a_failed_trial_marks_its_root_span_failed() -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    from opentelemetry.proto.trace.v1.trace_pb2 import Status

    # Status is a span field, not an attribute; recorded only as text the trace reads as a success.
    trial = _otlp_trial().model_copy(update={"error": TrialError(type="Timeout", message="over budget")})
    intake = InMemoryIntakeService()
    client = intake.client()

    await publish_to_intake(
        _result([trial], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])]),
        client=client,
        experiment_id="exp-1",
        agent_name="a",
    )

    sent = ExportTraceServiceRequest()
    sent.ParseFromString(intake.otlp_requests[0]["body"])
    status = sent.resource_spans[0].scope_spans[0].spans[0].status
    assert status.code == Status.STATUS_CODE_ERROR
    assert status.message == "over budget"


async def test_a_gym_rollout_whose_agent_never_ran_publishes_a_failed_root_span(tmp_path: Path) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.gym import discover_gym_tasks
    from nhx_evals_sdk.agent_eval.runtimes.gym.dataset import materialize_dataset
    from nhx_evals_sdk.agent_eval.runtimes.gym.results import trials_from_rollouts
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    from opentelemetry.proto.trace.v1.trace_pb2 import Status

    dataset = tmp_path / "ds.jsonl"
    dataset.write_text(
        "\n".join(json.dumps({"responses_create_params": {"input": question}}) for question in ("q0", "q1")) + "\n",
        encoding="utf-8",
    )
    tasks = discover_gym_tasks(dataset)
    index_map = materialize_dataset(tasks, tmp_path / "gym_input.jsonl")
    empty = {"output": [], "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}}
    answered = {
        "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "B"}]}],
        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    }
    rollouts = tmp_path / "rollouts.jsonl"
    rollouts.write_text(
        json.dumps({"_ng_task_index": 0, "_ng_rollout_index": 0, "response": empty, "reward": 0.0})
        + "\n"
        + json.dumps({"_ng_task_index": 1, "_ng_rollout_index": 0, "response": answered, "reward": 1.0})
        + "\n",
        encoding="utf-8",
    )
    trials = trials_from_rollouts(rollouts, tasks, index_map, run_id="run-1")
    intake = InMemoryIntakeService()

    await publish_to_intake(_result(trials, []), client=intake.client(), experiment_id="exp-1", agent_name="a")

    roots = []
    for request in intake.otlp_requests:
        sent = ExportTraceServiceRequest()
        sent.ParseFromString(request["body"])
        spans = [span for scope in sent.resource_spans[0].scope_spans for span in scope.spans]
        roots.extend(span for span in spans if not span.parent_span_id)
    assert sorted(root.status.code for root in roots) == [Status.STATUS_CODE_UNSET, Status.STATUS_CODE_ERROR]
    (failed,) = (root for root in roots if root.status.code == Status.STATUS_CODE_ERROR)
    assert "never called" in failed.status.message


async def test_a_partly_rejected_otlp_batch_fails_the_trial_instead_of_scoring_it() -> None:
    # Ingest answers 200 with a per-span error list, so a dropped span is invisible unless the
    # body is read -- including when the dropped span is the one the scores reference.
    intake = InMemoryIntakeService()
    intake.otlp_errors = ["span 0102030405060708: parent_span_id must not be all zero"]
    client = intake.client()

    with pytest.raises(PublishError, match="Intake rejected 1 span"):
        await publish_to_intake(
            _result([_otlp_trial()], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])]),
            client=client,
            experiment_id="exp-1",
            agent_name="a",
        )

    assert intake.evaluator_result_requests == [], "scores must not attach to a trace Intake only partly stored"


# --- OTLP caller identity ------------------------------------------------------


def _root_attributes(body: bytes) -> dict[str, AnyValue]:
    """The attributes of the request's root span, as the attribute-type/value pairs Intake reads."""
    sent = ExportTraceServiceRequest()
    sent.ParseFromString(body)
    roots = [
        span
        for resource in sent.resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
        if not span.parent_span_id
    ]
    (root,) = roots
    return {attribute.key: attribute.value for attribute in root.attributes}


async def test_caller_identity_overrides_the_published_root_span_only() -> None:
    # Intake reads a trace's agent from the root span's gen_ai.agent.name, so the publish
    # identity must reach that span or the trace comes back unattributed. Child spans keep
    # whatever identity they recorded: stamping them would relabel a subagent as its parent.
    child = {
        "traceId": _OTLP_TRACE_ID,
        "spanId": "aabbccddeeff0011",
        "parentSpanId": _OTLP_SPAN_ID,
        "name": "child",
        "attributes": [{"key": "gen_ai.agent.name", "value": {"stringValue": "subagent"}}],
    }
    intake = InMemoryIntakeService()

    await publish_to_intake(
        _result([_otlp_trial(extra_spans=[child])], []),
        client=intake.client(),
        experiment_id="exp-1",
        agent_name="eval-agent",
        agent_version="3.1.4",
        model_name="gpt-x",
    )

    sent = ExportTraceServiceRequest()
    sent.ParseFromString(_sent_bodies(intake)[0])
    spans = {span.name: span for span in sent.resource_spans[0].scope_spans[0].spans}
    root = {attribute.key: attribute.value.string_value for attribute in spans["agent run"].attributes}
    assert root["gen_ai.agent.name"] == "eval-agent"
    assert root["gen_ai.agent.version"] == "3.1.4"
    assert root["gen_ai.request.model"] == "gpt-x"

    child_attributes = {attribute.key: attribute.value.string_value for attribute in spans["child"].attributes}
    assert child_attributes["gen_ai.agent.name"] == "subagent"
    assert "gen_ai.agent.version" not in child_attributes
    assert "gen_ai.request.model" not in child_attributes


async def test_publishing_twice_leaves_the_cached_trace_bytes_untouched() -> None:
    # The evidence handle caches what it parsed, and a publish that stamped the cached messages
    # in place would change what every later reader of the cached evidence sees.
    trial = _otlp_trial()
    assert trial.evidence is not None
    handle = await trial.evidence.trace("trace", format="otlp")
    before = ExportTraceServiceRequest(resource_spans=await handle.resource_spans()).SerializeToString()
    intake = InMemoryIntakeService()

    result = _result([trial], [])
    await publish_to_intake(result, client=intake.client(), experiment_id="exp-1", agent_name="eval-agent")
    await publish_to_intake(result, client=intake.client(), experiment_id="exp-1", agent_name="eval-agent")

    after = ExportTraceServiceRequest(resource_spans=await handle.resource_spans()).SerializeToString()
    assert after == before


async def test_a_split_trace_carries_the_identity_on_the_root_request() -> None:
    # Request splitting repacks spans into several bodies; the identity must still arrive on
    # the request that carries the root span, wherever the packing put it.
    intake = InMemoryIntakeService()

    await publish_to_intake(
        _result([_large_otlp_trial(1000)], []),
        client=intake.client(),
        experiment_id="exp-1",
        agent_name="eval-agent",
        agent_version="3.1.4",
        model_name="gpt-x",
        max_otlp_request_bytes=2500,
    )

    bodies = _sent_bodies(intake)
    assert len(bodies) > 1, "the trace must actually be split for this test to say anything"
    root_bodies = [body for body in bodies if _OTLP_SPAN_ID in _span_ids(body)]
    (root_body,) = root_bodies
    root = _root_attributes(root_body)
    assert root["gen_ai.agent.name"].string_value == "eval-agent"
    assert root["gen_ai.agent.version"].string_value == "3.1.4"
    assert root["gen_ai.request.model"].string_value == "gpt-x"


# --- OTLP request budget ------------------------------------------------------

_CHILD_SPAN_IDS = ["1111111111111111", "2222222222222222", "3333333333333333"]


def _large_otlp_trial(child_payload_bytes: int, trial_id: str = "t-1") -> AgentEvalTrial:
    """A root span and three children, each child carrying ``child_payload_bytes`` of attribute text."""
    children = [
        {
            "traceId": _OTLP_TRACE_ID,
            "spanId": span_id,
            "parentSpanId": _OTLP_SPAN_ID,
            "name": f"child-{index}",
            "attributes": [{"key": "payload", "value": {"stringValue": "x" * child_payload_bytes}}],
        }
        for index, span_id in enumerate(_CHILD_SPAN_IDS)
    ]
    return _otlp_trial(trial_id, extra_spans=children)


def _sent_bodies(intake: InMemoryIntakeService) -> list[bytes]:
    bodies = []
    for request in intake.otlp_requests:
        body = request["body"]
        assert isinstance(body, bytes)
        bodies.append(body)
    return bodies


def _span_ids(body: bytes) -> list[str]:
    sent = ExportTraceServiceRequest()
    sent.ParseFromString(body)
    return [
        span.span_id.hex() for resource in sent.resource_spans for scope in resource.scope_spans for span in scope.spans
    ]


def _sent_span_ids(intake: InMemoryIntakeService) -> list[list[str]]:
    return [_span_ids(body) for body in _sent_bodies(intake)]


async def test_a_trace_over_the_default_budget_is_sent_as_several_requests() -> None:
    # Three ~2 MiB children: together over Intake's 5 MiB default body limit, each well under it.
    intake = InMemoryIntakeService()

    report = await publish_to_intake(
        _result(
            [_large_otlp_trial(2 * 1024 * 1024)], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])]
        ),
        client=intake.client(),
        experiment_id="exp-1",
        agent_name="a",
    )

    assert len(intake.otlp_requests) > 1
    assert all(len(body) <= 4 * 1024 * 1024 for body in _sent_bodies(intake))
    assert [span_id for batch in _sent_span_ids(intake) for span_id in batch] == [_OTLP_SPAN_ID, *_CHILD_SPAN_IDS]
    assert report.published_trials[0].span_id == _OTLP_SPAN_ID
    assert len(intake.evaluator_result_requests) == 1


async def test_a_trace_within_the_budget_is_sent_as_one_request() -> None:
    intake = InMemoryIntakeService()

    await publish_to_intake(
        _result([_large_otlp_trial(1000)], []),
        client=intake.client(),
        experiment_id="exp-1",
        agent_name="a",
        max_otlp_request_bytes=1024 * 1024,
    )

    assert _sent_span_ids(intake) == [[_OTLP_SPAN_ID, *_CHILD_SPAN_IDS]]


async def test_an_overridden_budget_splits_a_trace_the_default_would_send_whole() -> None:
    intake = InMemoryIntakeService()

    await publish_to_intake(
        _result([_large_otlp_trial(1000)], []),
        client=intake.client(),
        experiment_id="exp-1",
        agent_name="a",
        max_otlp_request_bytes=2500,
    )

    assert len(intake.otlp_requests) > 1
    assert all(len(body) <= 2500 for body in _sent_bodies(intake))
    assert [span_id for batch in _sent_span_ids(intake) for span_id in batch] == [_OTLP_SPAN_ID, *_CHILD_SPAN_IDS]


async def test_a_span_too_large_for_the_budget_fails_the_trial_before_any_of_it_is_sent() -> None:
    intake = InMemoryIntakeService()

    with pytest.raises(PublishError, match="max_otlp_request_bytes") as raised:
        await publish_to_intake(
            _result(
                [_large_otlp_trial(1000), _trial("t-2")],
                [
                    _score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)]),
                    _score("t-2", "accuracy", [MetricOutput(name="score", value=1.0)]),
                ],
            ),
            client=intake.client(),
            experiment_id="exp-1",
            agent_name="a",
            max_otlp_request_bytes=800,
        )

    assert intake.otlp_requests == [], "no part of an unsendable trace may land"
    assert {row["session_id"] for row in intake.evaluator_result_requests} == {"run-1:t-2"}
    assert raised.value.report is not None
    assert [trial.trial_id for trial in raised.value.report.published_trials] == ["t-2"]


async def test_a_rejection_in_a_later_request_fails_the_trial_before_its_scores() -> None:
    last_child = _CHILD_SPAN_IDS[-1]
    intake = InMemoryIntakeService()
    intake.otlp_rejects = lambda body: [f"span {last_child}: rejected"] if last_child in _span_ids(body) else []

    with pytest.raises(PublishError, match=r"OTLP request (\d+) of \1:"):
        await publish_to_intake(
            _result([_large_otlp_trial(1000)], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])]),
            client=intake.client(),
            experiment_id="exp-1",
            agent_name="a",
            max_otlp_request_bytes=2500,
        )

    sent = _sent_span_ids(intake)
    assert len(sent) > 1
    assert last_child not in sent[0], "the rejected span must arrive in a later request than the first"
    assert intake.evaluator_result_requests == []


@pytest.mark.parametrize("budget", [0, -1])
async def test_a_non_positive_otlp_budget_is_rejected_before_any_request(budget: int) -> None:
    intake = InMemoryIntakeService()

    with pytest.raises(ValueError, match="max_otlp_request_bytes must be positive"):
        await publish_to_intake(
            _result([_otlp_trial()], []),
            client=intake.client(),
            experiment_id="exp-1",
            agent_name="a",
            max_otlp_request_bytes=budget,
        )

    assert intake.evaluation_lookups == []
    assert intake.otlp_requests == []


@pytest.mark.parametrize("superseded", [True, False], ids=["gateway-recorded", "not gateway-recorded"])
async def test_a_gateway_recorded_trials_trajectory_says_its_usage_is_superseded(superseded: bool) -> None:
    """The gateway recorded the same calls in the session; Intake counts those instead of the trajectory's."""
    intake = InMemoryIntakeService()

    await publish_to_intake(
        _result([_trial("t-1")], []),
        client=intake.client(),
        experiment_id="exp-1",
        usage_superseded_by_gateway=superseded,
    )

    extra = intake.atif_requests[0].get("extra") or {}
    assert extra.get(USAGE_SUPERSEDED_ATTRIBUTE) is (True if superseded else None)


@pytest.mark.parametrize("superseded", [True, False], ids=["gateway-recorded", "not gateway-recorded"])
async def test_a_gateway_recorded_trials_otlp_root_says_its_usage_is_superseded(superseded: bool) -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    child = {"traceId": _OTLP_TRACE_ID, "spanId": "aabbccddeeff0011", "parentSpanId": _OTLP_SPAN_ID, "name": "child"}
    intake = InMemoryIntakeService()

    await publish_to_intake(
        _result([_otlp_trial(extra_spans=[child])], []),
        client=intake.client(),
        experiment_id="exp-1",
        usage_superseded_by_gateway=superseded,
    )

    sent = ExportTraceServiceRequest()
    sent.ParseFromString(intake.otlp_requests[0]["body"])
    spans = {
        span.name: {a.key: a.value for a in span.attributes} for span in sent.resource_spans[0].scope_spans[0].spans
    }
    assert (USAGE_SUPERSEDED_ATTRIBUTE in spans["agent run"]) is superseded
    if superseded:
        assert spans["agent run"][USAGE_SUPERSEDED_ATTRIBUTE].bool_value is True
    assert USAGE_SUPERSEDED_ATTRIBUTE not in spans["child"]


def _recorded_agent(span_id: str, *, input_text: str = "request", output_text: str = "intermediate") -> dict:
    return {
        "traceId": _OTLP_TRACE_ID,
        "spanId": span_id,
        "parentSpanId": _OTLP_SPAN_ID,
        "name": "nested agent",
        "attributes": [
            {"key": key, "value": {"stringValue": value}}
            for key, value in {
                "openinference.span.kind": "AGENT",
                "gen_ai.agent.name": "nested",
                "gen_ai.agent.version": "nested-v1",
                "input.value": input_text,
                "output.value": output_text,
            }.items()
        ],
    }


def _published_spans(intake: InMemoryIntakeService, index: int = 0):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    sent = ExportTraceServiceRequest.FromString(intake.otlp_requests[index]["body"])
    return [span for resource in sent.resource_spans for scope in resource.scope_spans for span in scope.spans]


def _attributes(span):
    return {attribute.key: attribute.value for attribute in span.attributes}


async def test_otlp_publication_forwards_identity_and_preserves_nested_agents() -> None:
    trial = _otlp_trial(extra_spans=[_recorded_agent("aabbccddeeff0011")], operation="invoke_agent")
    intake = InMemoryIntakeService()
    await publish_to_intake(
        _result([trial], []), client=intake.client(), experiment_id="exp-1", agent_name="declared", agent_version="v2"
    )
    root, child = map(_attributes, _published_spans(intake))
    assert root["gen_ai.agent.name"].string_value == "declared"
    assert root["gen_ai.agent.version"].string_value == "v2"
    assert child["gen_ai.agent.name"].string_value == "nested"
    assert child["gen_ai.agent.version"].string_value == "nested-v1"
    assert root["input.value"].string_value == "request"
    # Retained final output, not the nested agent's intermediate output.
    assert root["output.value"].string_value == "answer"


async def test_recorded_task_instruction_beats_descendants_and_never_exposes_grader_intent() -> None:
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask

    trial = _otlp_trial(extra_spans=[_recorded_agent("aabbccddeeff0011", input_text="internal request")])
    result = _result([trial], [])
    result.tasks = [AgentEvalTask(id="task-1", intent="private grader intent", inputs={"instruction": "real request"})]
    intake = InMemoryIntakeService()
    await publish_to_intake(result, client=intake.client(), experiment_id="exp-1")
    root = _attributes(_published_spans(intake)[0])
    assert root["input.value"].string_value == "real request"
    assert root["nemo.evaluation.boundary.input"].string_value == "task.instruction"
    body = intake.otlp_requests[0]["body"]
    assert isinstance(body, bytes)
    assert b"private grader intent" not in body


async def test_a_trials_own_instruction_beats_its_tasks() -> None:
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask

    trial = _otlp_trial().model_copy(update={"metadata": {"instruction": "trial request"}})
    result = _result([trial], [])
    result.tasks = [AgentEvalTask(id="task-1", intent="grader", inputs={"instruction": "task request"})]
    intake = InMemoryIntakeService()
    await publish_to_intake(result, client=intake.client(), experiment_id="exp-1")
    root = _attributes(_published_spans(intake)[0])
    assert root["input.value"].string_value == "trial request"


async def test_conflicting_descendant_boundaries_stay_unknown_with_diagnostic() -> None:
    trial = _otlp_trial(
        extra_spans=[
            _recorded_agent("aabbccddeeff0011", input_text="request A", output_text="answer A"),
            _recorded_agent("aabbccddeeff0022", input_text="request B", output_text="answer B"),
        ],
        operation="invoke_agent",
    ).model_copy(update={"output": AgentOutput(output_text=None)})
    intake = InMemoryIntakeService()
    await publish_to_intake(_result([trial], []), client=intake.client(), experiment_id="exp-1")
    root = _attributes(_published_spans(intake)[0])
    for direction in ("input", "output"):
        assert f"{direction}.value" not in root
        expected = "unknown:ambiguous_descendants" if direction == "input" else "unknown:not_recorded"
        assert root[f"nemo.evaluation.boundary.{direction}"].string_value == expected


@pytest.mark.parametrize("kind", ["LLM", "TOOL", "UNKNOWN"])
async def test_model_tool_and_unknown_spans_are_not_task_boundary_fallbacks(kind: str) -> None:
    child = _recorded_agent("aabbccddeeff0011")
    child["attributes"][0]["value"]["stringValue"] = kind
    trial = _otlp_trial(extra_spans=[child]).model_copy(update={"output": AgentOutput(output_text=None)})
    intake = InMemoryIntakeService()
    await publish_to_intake(_result([trial], []), client=intake.client(), experiment_id="exp-1")
    root = _attributes(_published_spans(intake)[0])
    assert "input.value" not in root
    assert "output.value" not in root
    assert root["nemo.evaluation.boundary.input"].string_value == "unknown:not_recorded"


async def test_empty_task_and_retained_answer_are_missing_but_explicit_empty_roots_win() -> None:
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask

    trial = _otlp_trial().model_copy(update={"output": AgentOutput(output_text="")})
    result = _result([trial], [])
    result.tasks = [AgentEvalTask(id="task-1", intent="grader", inputs={"instruction": ""})]
    intake = InMemoryIntakeService()
    await publish_to_intake(result, client=intake.client(), experiment_id="exp-1")
    attrs = _attributes(_published_spans(intake)[0])
    assert "input.value" not in attrs and "output.value" not in attrs
    assert attrs["nemo.evaluation.boundary.input"].string_value == "unknown:not_recorded"
    assert attrs["nemo.evaluation.boundary.output"].string_value == "unknown:not_recorded"

    trial = _otlp_trial()
    trial.evidence.descriptors["trace"].data["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"] = [
        {"key": key, "value": {"stringValue": ""}} for key in ("input.value", "output.value")
    ]
    result = _result([trial], [])
    result.tasks = [AgentEvalTask(id="task-1", intent="grader", inputs={"instruction": "nonempty task"})]
    intake = InMemoryIntakeService()
    await publish_to_intake(result, client=intake.client(), experiment_id="exp-1")
    attrs = _attributes(_published_spans(intake)[0])
    assert attrs["input.value"].string_value == attrs["output.value"].string_value == ""


async def test_arbitrary_chain_research_subagent_and_final_model_are_not_task_boundaries() -> None:
    research = _recorded_agent("aabbccddeeff0011", input_text="internal research", output_text="research notes")
    model = _recorded_agent("aabbccddeeff0022", output_text="FINAL")
    model["parentSpanId"] = research["spanId"]
    model["attributes"][0]["value"]["stringValue"] = "LLM"
    trial = _otlp_trial(extra_spans=[research, model]).model_copy(update={"output": AgentOutput(output_text=None)})
    source_root = trial.evidence.descriptors["trace"].data["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    source_root["name"] = "graph"
    source_root["attributes"] = [{"key": "openinference.span.kind", "value": {"stringValue": "CHAIN"}}]
    intake = InMemoryIntakeService()
    await publish_to_intake(_result([trial], []), client=intake.client(), experiment_id="exp-1")
    attrs = _attributes(_published_spans(intake)[0])
    assert "input.value" not in attrs and "output.value" not in attrs
    assert attrs["nemo.evaluation.boundary.input"].string_value == "unknown:not_recorded"
    assert attrs["nemo.evaluation.boundary.output"].string_value == "unknown:not_recorded"


@pytest.mark.parametrize(
    "recorded_kind",
    [
        AnyValue(),
        AnyValue(string_value=""),
        AnyValue(bytes_value=b""),
        AnyValue(bytes_value=b"LLM"),
        AnyValue(bool_value=False),
        AnyValue(int_value=7),
        AnyValue(double_value=0),
        AnyValue(array_value=ArrayValue()),
        AnyValue(kvlist_value=KeyValueList()),
        AnyValue(string_value="LLM"),
        AnyValue(string_value="AGENT"),
        AnyValue(string_value="UNKNOWN"),
        AnyValue(string_value="invalid"),
    ],
)
@pytest.mark.parametrize(
    ("scope", "operation"),
    [
        *[
            (scope, None)
            for scope in (
                "agent",
                "llm",
                "function",
                "tool",
                "retriever",
                "embedder",
                "reranker",
                "guardrail",
                "evaluator",
            )
        ],
        *[
            ("agent", operation)
            for operation in ("chat", "generate_content", "text_completion", "embeddings", "invoke_agent", "unknown")
        ],
    ],
)
def test_boundary_kind_matches_intake_for_all_wire_value_shapes(recorded_kind, scope, operation) -> None:
    from nemo_evals.intake.mapping import _boundary_kind
    from nhx.intake.spans.ingest.otlp import _span_to_domain
    from opentelemetry.proto.trace.v1.trace_pb2 import Span

    span = Span(trace_id=b"t" * 16, span_id=b"s" * 8, name="recorded")
    span.attributes.add(key="openinference.span.kind").value.CopyFrom(recorded_kind)
    span.attributes.add(key="nemo_relay.scope_type").value.string_value = scope
    if operation is not None:
        span.attributes.add(key="gen_ai.operation.name").value.string_value = operation
    normalized = _span_to_domain(
        workspace="default", span=span, resource_attributes={}, scope_data={}, ingested_at=STARTED_AT
    )
    assert _boundary_kind(_attributes(span)) == normalized.kind.value


@pytest.mark.parametrize(
    "recorded_kind",
    [
        {"intValue": "7"},
        {"boolValue": False},
        {"arrayValue": {"values": [{"stringValue": "AGENT"}]}},
        {"kvlistValue": {"values": [{"key": "kind", "value": {"stringValue": "AGENT"}}]}},
    ],
)
async def test_non_string_kind_does_not_fall_through_to_native_agent_input(recorded_kind) -> None:
    child = _recorded_agent("aabbccddeeff0011")
    child["attributes"][0]["value"] = recorded_kind
    child["attributes"].append({"key": "nemo_relay.scope_type", "value": {"stringValue": "agent"}})
    trial = _otlp_trial(extra_spans=[child], operation="invoke_agent")
    intake = InMemoryIntakeService()
    await publish_to_intake(_result([trial], []), client=intake.client(), experiment_id="exp-1")
    root = _attributes(_published_spans(intake)[0])
    assert "input.value" not in root
    assert root["nemo.evaluation.boundary.input"].string_value == "unknown:not_recorded"


async def test_equivalent_native_projected_inputs_agree_despite_attribute_order() -> None:
    children = [_recorded_agent("aabbccddeeff0011"), _recorded_agent("aabbccddeeff0022")]
    for child, fields in zip(children, [("z", "a"), ("a", "z")], strict=True):
        child["attributes"] = [{"key": "nemo_relay.scope_type", "value": {"stringValue": "agent"}}] + [
            {"key": f"nemo_relay.start.input.{field}", "value": {"intValue": "1" if field == "a" else "2"}}
            for field in fields
        ]
    trial = _otlp_trial(extra_spans=children, operation="invoke_agent")
    intake = InMemoryIntakeService()
    await publish_to_intake(_result([trial], []), client=intake.client(), experiment_id="exp-1")
    root = _attributes(_published_spans(intake)[0])
    assert root["input.value"].string_value == '{"a":1,"z":2}'
    assert root["nemo.evaluation.boundary.input"].string_value == "unambiguous_descendant"


async def test_designated_invocation_uses_topmost_agent_input_not_internal_agents() -> None:
    outer = _recorded_agent("aabbccddeeff0011", input_text="outer task", output_text="outer final")
    inner = _recorded_agent("aabbccddeeff0022", input_text="internal input", output_text="internal partial")
    inner["parentSpanId"] = outer["spanId"]
    trial = _otlp_trial(extra_spans=[outer, inner], operation="invoke_agent").model_copy(
        update={"output": AgentOutput(output_text=None)}
    )
    intake = InMemoryIntakeService()
    await publish_to_intake(_result([trial], []), client=intake.client(), experiment_id="exp-1")
    attrs = _attributes(_published_spans(intake)[0])
    assert attrs["input.value"].string_value == "outer task"
    assert "output.value" not in attrs
    assert attrs["nemo.evaluation.boundary.output"].string_value == "unknown:not_recorded"


@pytest.mark.parametrize(
    "ignored",
    [
        {"llm.input_messages.0.message.content": "not an LLM", "llm.output_messages.0.message.content": "not an LLM"},
        {"nemo_relay.start.input.instruction": "no scope", "nemo_relay.end.output": "no scope"},
    ],
)
@pytest.mark.parametrize("resource_scope", [False, True])
async def test_ignored_root_metadata_does_not_hide_a_missing_boundary(
    ignored: dict[str, str], resource_scope: bool
) -> None:
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask

    trial = _otlp_trial()
    resource = trial.evidence.descriptors["trace"].data["resourceSpans"][0]
    root = resource["scopeSpans"][0]["spans"][0]
    root["attributes"] = [
        {"key": key, "value": {"stringValue": value}}
        for key, value in {"openinference.span.kind": "CHAIN", **ignored}.items()
    ]
    if resource_scope:
        resource["resource"] = {"attributes": [{"key": "nemo_relay.scope_type", "value": {"stringValue": "agent"}}]}
    result = _result([trial], [])
    result.tasks = [AgentEvalTask(id="task-1", intent="grader", inputs={"instruction": "task request"})]
    intake = InMemoryIntakeService()
    await publish_to_intake(result, client=intake.client(), experiment_id="exp-1")
    attrs = _attributes(_published_spans(intake)[0])
    assert attrs["input.value"].string_value == "task request"
    assert attrs["output.value"].string_value == "answer"


async def test_single_descendant_intermediate_output_is_never_promoted_to_final_answer() -> None:
    trial = _otlp_trial(extra_spans=[_recorded_agent("aabbccddeeff0011")]).model_copy(
        update={"output": AgentOutput(output_text=None)}
    )
    intake = InMemoryIntakeService()
    await publish_to_intake(_result([trial], []), client=intake.client(), experiment_id="exp-1")
    root = _attributes(_published_spans(intake)[0])
    assert "output.value" not in root
    assert root["nemo.evaluation.boundary.output"].string_value == "unknown:not_recorded"


async def test_designated_invocation_recovers_native_agent_input_but_never_descendant_output() -> None:
    child = _recorded_agent("aabbccddeeff0011")
    native = {
        "nemo_relay.scope_type": "agent",
        "nemo_relay.start.input": "recorded native request",
        "nemo_relay.end.output": "recorded native answer",
    }
    child["attributes"] = [{"key": key, "value": {"stringValue": value}} for key, value in native.items()]
    trial = _otlp_trial(extra_spans=[child], operation="invoke_agent").model_copy(
        update={"output": AgentOutput(output_text=None)}
    )
    intake = InMemoryIntakeService()
    await publish_to_intake(_result([trial], []), client=intake.client(), experiment_id="exp-1")
    root, recorded = map(_attributes, _published_spans(intake))
    assert root["input.value"].string_value == "recorded native request"
    assert "output.value" not in root
    assert root["nemo.evaluation.boundary.output"].string_value == "unknown:not_recorded"
    assert {key: value.string_value for key, value in recorded.items() if key.startswith("nemo_relay.")} == native
    assert "gen_ai.agent.name" not in recorded


async def test_boundary_enrichment_uses_canonical_run_root_beside_an_earlier_event_mark() -> None:
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask

    trial = _otlp_trial(extra_spans=[_recorded_agent("aabbccddeeff0011", output_text="agent answer")])
    assert trial.evidence is not None
    data = trial.evidence.descriptors["trace"].data
    run_resource = data["resourceSpans"][0]
    run_resource["resource"] = {"attributes": [{"key": "input.value", "value": {"stringValue": "resource request"}}]}
    mark = {"traceId": "f" * 32, "spanId": "f" * 16, "name": "standalone mark"}
    data["resourceSpans"].insert(0, {"scopeSpans": [{"spans": [mark]}]})
    trial.output = AgentOutput(output_text="retained answer")
    result = _result([trial], [])
    result.tasks = [AgentEvalTask(id="task-1", intent="grader", inputs={"instruction": "task instruction"})]
    intake = InMemoryIntakeService()
    report = await publish_to_intake(result, client=intake.client(), experiment_id="exp-1")
    mark_span, run_span, _ = _published_spans(intake)
    run_attrs = _attributes(run_span)
    assert report.published_trials[0].span_id == run_span.span_id.hex() == _OTLP_SPAN_ID
    assert "input.value" not in run_attrs  # The selected root's explicit resource value wins.
    assert run_attrs["output.value"].string_value == "retained answer"
    assert run_attrs["nemo.evaluation.boundary.output"].string_value == "trial.output"
    assert "output.value" not in _attributes(mark_span)


async def test_unset_root_attribute_does_not_overwrite_recorded_resource_payload() -> None:
    trial = _otlp_trial()
    resource = trial.evidence.descriptors["trace"].data["resourceSpans"][0]
    resource["resource"] = {"attributes": [{"key": "input.value", "value": {"stringValue": "resource request"}}]}
    resource["scopeSpans"][0]["spans"][0]["attributes"] = [{"key": "input.value", "value": {}}]
    intake = InMemoryIntakeService()
    await publish_to_intake(_result([trial], []), client=intake.client(), experiment_id="exp-1")
    attrs = _attributes(_published_spans(intake)[0])
    assert attrs["input.value"].WhichOneof("value") is None
    assert "nemo.evaluation.boundary.input" not in attrs


async def test_descendant_resource_payload_is_not_mistaken_for_a_recorded_agent_input() -> None:
    child = _recorded_agent("aabbccddeeff0011")
    child["attributes"] = [item for item in child["attributes"] if item["key"] not in {"input.value", "output.value"}]
    trial = _otlp_trial(operation="invoke_agent").model_copy(update={"output": AgentOutput(output_text=None)})
    trial.evidence.descriptors["trace"].data["resourceSpans"].append(
        {
            "resource": {"attributes": [{"key": "input.value", "value": {"stringValue": "not a span payload"}}]},
            "scopeSpans": [{"spans": [child]}],
        }
    )
    intake = InMemoryIntakeService()
    await publish_to_intake(_result([trial], []), client=intake.client(), experiment_id="exp-1")
    attrs = _attributes(_published_spans(intake)[0])
    assert "input.value" not in attrs
    assert attrs["nemo.evaluation.boundary.input"].string_value == "unknown:not_recorded"


@pytest.mark.parametrize("scope", ["agent", "function", "tool"])
async def test_explicit_native_root_boundary_is_not_overwritten_by_retained_trial_output(scope: str) -> None:
    native = _recorded_agent(_OTLP_SPAN_ID)
    del native["parentSpanId"]
    native["attributes"] = [
        {"key": key, "value": {"stringValue": value}}
        for key, value in {
            "nemo_relay.scope_type": scope,
            "nemo_relay.start.input.instruction": "native input",
            "nemo_relay.end.output": "native output",
        }.items()
    ]
    trial = _trial("t-1").model_copy(
        update={
            "evidence": CandidateEvidence(
                descriptors={
                    "trace": EvidenceDescriptor(
                        kind="trace", format="otlp", data={"resourceSpans": [{"scopeSpans": [{"spans": [native]}]}]}
                    )
                }
            )
        }
    )
    intake = InMemoryIntakeService()
    await publish_to_intake(_result([trial], []), client=intake.client(), experiment_id="exp-1")
    root = _attributes(_published_spans(intake)[0])
    assert "input.value" not in root
    assert "output.value" not in root
    assert root["nemo_relay.end.output"].string_value == "native output"


@pytest.mark.parametrize(
    ("input_key", "output_key"),
    [("gen_ai.tool.call.arguments", "gen_ai.tool.call.result"), ("tool_arguments", "tool_response")],
)
async def test_explicit_tool_root_boundary_survives_trial_enrichment(input_key: str, output_key: str) -> None:
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask

    trial = _otlp_trial()
    assert trial.evidence is not None
    root = trial.evidence.descriptors["trace"].data["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    root["attributes"] = [
        {"key": key, "value": {"stringValue": value}}
        for key, value in {input_key: "recorded arguments", output_key: "recorded result"}.items()
    ]
    result = _result([trial], [])
    result.tasks = [AgentEvalTask(id="task-1", intent="grader", inputs={"instruction": "task request"})]
    intake = InMemoryIntakeService()
    await publish_to_intake(result, client=intake.client(), experiment_id="exp-1")
    attrs = _attributes(_published_spans(intake)[0])
    assert "input.value" not in attrs
    assert "output.value" not in attrs
    assert attrs[input_key].string_value == "recorded arguments"
    assert attrs[output_key].string_value == "recorded result"


@pytest.mark.parametrize("on_resource", [False, True])
async def test_explicit_root_boundary_survives_caller_identity_override(on_resource: bool) -> None:
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask

    attributes = [
        {"key": key, "value": {"stringValue": value}}
        for key, value in {
            "gen_ai.input.messages": "explicit input",
            "output.value": "explicit output",
            "agent.name": "recorded",
            "agent.version": "recorded-v1",
        }.items()
    ]
    root = {"traceId": _OTLP_TRACE_ID, "spanId": _OTLP_SPAN_ID, "name": "root"}
    resource = {"scopeSpans": [{"spans": [root]}]}
    if on_resource:
        resource["resource"] = {"attributes": attributes}
    else:
        root["attributes"] = attributes
    trial = _trial("t-1").model_copy(
        update={
            "evidence": CandidateEvidence(
                descriptors={
                    "trace": EvidenceDescriptor(kind="trace", format="otlp", data={"resourceSpans": [resource]})
                }
            )
        }
    )
    result = _result([trial], [])
    result.tasks = [AgentEvalTask(id="task-1", intent="grader", inputs={"instruction": "task request"})]
    intake = InMemoryIntakeService()
    await publish_to_intake(result, client=intake.client(), experiment_id="exp-1", agent_name="configured")
    attrs = _attributes(_published_spans(intake)[0])
    assert "input.value" not in attrs
    assert attrs["gen_ai.agent.name"].string_value == "configured"
    assert "gen_ai.agent.version" not in attrs
    if not on_resource:
        assert attrs["output.value"].string_value == "explicit output"
        assert attrs["agent.name"].string_value == "recorded"
    else:
        assert "output.value" not in attrs


@pytest.mark.parametrize("on_disk", [False, True])
async def test_publication_is_repeatable_without_mutating_source_capture(tmp_path: Path, on_disk: bool) -> None:
    trial = _otlp_trial(extra_spans=[_recorded_agent("aabbccddeeff0011")])
    assert trial.evidence is not None
    descriptor = trial.evidence.descriptors["trace"]
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(descriptor.data))
    original = path.read_bytes()
    if on_disk:
        trial.evidence.descriptors["trace"] = EvidenceDescriptor(kind="trace", format="otlp", ref=str(path))
    retained = trial.model_dump(mode="json")
    result = _result([trial], [])
    intake = InMemoryIntakeService()
    for _ in range(2):
        await publish_to_intake(result, client=intake.client(), experiment_id="exp-1")
    assert path.read_bytes() == original
    assert trial.model_dump(mode="json") == retained
    assert intake.otlp_requests[0]["body"] == intake.otlp_requests[1]["body"]


@pytest.mark.parametrize("outer_invocation", [False, True])
@pytest.mark.parametrize("retained_boundary", [False, True])
async def test_captured_native_trace_publication_round_trip_preserves_replay_boundary(
    outer_invocation: bool,
    retained_boundary: bool,
) -> None:
    """Replay the captured export through publication and Intake normalization, without running agents."""
    from base64 import b64decode

    from nhx.intake.spans.ingest.otlp import _span_to_domain
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask

    fixture = Path(__file__).resolve().parents[4] / "services/intake/tests/fixtures/relay_full_0_9_3.json"
    original = fixture.read_bytes()
    document = json.loads(original)[0]
    spans = document["resourceSpans"][0]["scopeSpans"][0]["spans"]
    captured_root = next(span for span in spans if "parentSpanId" not in span)
    if outer_invocation:
        # Reproduce a transport/invocation wrapper whose boundary was never captured.
        wrapper_id = "0102030405060708"
        captured_root["parentSpanId"] = wrapper_id
        spans.append(
            {
                "traceId": captured_root["traceId"],
                "spanId": wrapper_id,
                "name": "invoke",
                "attributes": [
                    {"key": "gen_ai.operation.name", "value": {"stringValue": "invoke_agent"}},
                ],
            }
        )
    trial = _trial("t-1").model_copy(
        update={
            "output": AgentOutput(output_text="hello back" if retained_boundary else None),
            "measurements": TrialMeasurements(prompt_tokens=11, completion_tokens=3),
            "evidence": CandidateEvidence(
                descriptors={"trace": EvidenceDescriptor(kind="trace", format="otlp", data=document)}
            ),
        }
    )
    result = _result([trial], [])
    result.tasks = [
        AgentEvalTask(id="task-1", intent="not a request", inputs={"instruction": "hello"} if retained_boundary else {})
    ]
    intake = InMemoryIntakeService()
    for _ in range(2):
        await publish_to_intake(
            result, client=intake.client(), experiment_id="exp-1", agent_name="registered", agent_version="v1"
        )
    published = _published_spans(intake)
    root = next(span for span in published if not span.parent_span_id)
    normalized = _span_to_domain(
        workspace="default", span=root, resource_attributes={}, scope_data={}, ingested_at=STARTED_AT
    )
    assert normalized.input == ("hello" if outer_invocation and retained_boundary else '{"instruction":"hello"}')
    assert normalized.output == ("" if outer_invocation and not retained_boundary else "hello back")
    if outer_invocation and not retained_boundary:
        assert normalized.attributes_string["nemo.evaluation.boundary.input"] == "unambiguous_descendant"
        assert normalized.attributes_string["nemo.evaluation.boundary.output"] == "unknown:not_recorded"
    assert normalized.attributes_string["gen_ai.agent.name"] == "registered"
    assert normalized.attributes_string["agent.version"] == "v1"
    nested = next(span for span in published if span.name == "nested-agent")
    nested_domain = _span_to_domain(
        workspace="default", span=nested, resource_attributes={}, scope_data={}, ingested_at=STARTED_AT
    )
    assert nested_domain.kind.value == "AGENT"
    assert nested_domain.attributes_string["gen_ai.agent.name"] == "nested-agent"
    # Preserve producer IDs, times, raw captures, and byte-stable republication.
    for source in spans:
        if source["name"] == "invoke":
            continue
        retained = next(span for span in published if span.name == source["name"])
        assert retained.trace_id == b64decode(source["traceId"])
        assert retained.span_id == b64decode(source["spanId"])
        if source is not captured_root:
            assert retained.parent_span_id == b64decode(source["parentSpanId"])
        assert retained.start_time_unix_nano == int(source["startTimeUnixNano"])
        assert retained.end_time_unix_nano == int(source["endTimeUnixNano"])
        attrs = _attributes(retained)
        for attribute in source["attributes"]:
            assert attrs[attribute["key"]].string_value == attribute["value"]["stringValue"]
    assert intake.otlp_requests[0]["body"] == intake.otlp_requests[1]["body"]
    assert fixture.read_bytes() == original


@pytest.mark.parametrize("tokens", [None, 0, 17])
async def test_otlp_trial_total_tokens_preserves_missing_and_recorded_values(tokens: int | None) -> None:
    measurements = (
        TrialMeasurements(prompt_tokens=tokens, completion_tokens=0, total_tokens=tokens)
        if tokens is not None
        else TrialMeasurements()
    )
    trial = _otlp_trial().model_copy(update={"measurements": measurements})
    intake = InMemoryIntakeService()
    await publish_to_intake(_result([trial], []), client=intake.client(), experiment_id="exp-1")
    root = _attributes(_published_spans(intake)[0])
    if tokens is None:
        assert "gen_ai.usage.total_tokens" not in root
    else:
        assert root["gen_ai.usage.total_tokens"].int_value == tokens


async def test_republishing_retained_otlp_preserves_ids_parents_and_links() -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    child_id = "1112131415161718"
    child = {
        "traceId": _OTLP_TRACE_ID,
        "spanId": child_id,
        "parentSpanId": _OTLP_SPAN_ID,
        "name": "model call",
        "links": [{"traceId": _OTLP_TRACE_ID, "spanId": _OTLP_SPAN_ID}],
    }
    result = _result([_otlp_trial(extra_spans=[child])], [])
    original = result.model_dump_json()
    intake = InMemoryIntakeService()
    client = intake.client()

    for _ in range(2):
        report = await publish_to_intake(result, client=client, experiment_id="exp-1", agent_name="a")
        assert report.published_trials[0].span_id == _OTLP_SPAN_ID

    for request in intake.otlp_requests:
        sent = ExportTraceServiceRequest.FromString(request["body"])
        root, published_child = sent.resource_spans[0].scope_spans[0].spans
        assert root.trace_id.hex() == published_child.trace_id.hex() == _OTLP_TRACE_ID
        assert root.span_id.hex() == published_child.parent_span_id.hex() == _OTLP_SPAN_ID
        assert published_child.span_id.hex() == child_id
        assert published_child.links[0].trace_id == root.trace_id
        assert published_child.links[0].span_id == root.span_id
    assert len(intake.otlp_requests) == 2
    assert result.model_dump_json() == original


# --- the agent's own trace ---------------------------------------------------


@pytest.fixture
def fast_agent_trace_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nemo_evals.intake.publish._AGENT_TRACE_POLL_SEC", 0.01)


@pytest.fixture
def short_agent_trace_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nemo_evals.intake.publish._AGENT_TRACE_GRACE_SEC", 0.02)


async def test_a_trial_the_agent_traced_is_scored_on_that_trace_and_publishes_none() -> None:
    intake = InMemoryIntakeService()
    agent_span = intake.add_agent_trace(eval_session_id="run-1:t-1", evaluation_name="exp-1", session_id="agent-s1")
    result = _result([_trial("t-1")], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])])

    report = await publish_to_intake(result, client=intake.client(), experiment_id="exp-1", find_agent_traces=True)

    assert intake.atif_requests == []
    assert intake.otlp_requests == []
    assert [(row["session_id"], row["span_id"]) for row in intake.evaluator_result_requests] == [
        ("agent-s1", agent_span)
    ]
    (published,) = report.published_trials
    assert (published.session_id, published.span_id, published.source) == ("agent-s1", agent_span, "agent")
    assert report.agent_trace_count == 1


async def test_only_the_trials_the_agent_traced_skip_their_own_trace(fast_agent_trace_polls: None) -> None:
    intake = InMemoryIntakeService()
    intake.add_agent_trace(eval_session_id="run-1:t-1", evaluation_name="exp-1", session_id="agent-s1")
    intake.add_agent_trace(eval_session_id="run-1:t-2", evaluation_name="other-eval", session_id="agent-s2")
    result = _result([_trial("t-1"), _trial("t-2")], [])

    report = await publish_to_intake(
        result, client=intake.client(), experiment_id="exp-1", find_agent_traces=True, agent_trace_wait_sec=0.05
    )

    assert [body["session_id"] for body in intake.atif_requests] == ["run-1:t-2"]
    assert {trial.trial_id: trial.source for trial in report.published_trials} == {"t-1": "agent", "t-2": "fallback"}
    assert report.agent_trace_count == 1


async def test_an_agent_trace_that_lands_late_is_still_found(
    fast_agent_trace_polls: None, short_agent_trace_grace: None
) -> None:
    intake = InMemoryIntakeService()
    intake.add_agent_trace(eval_session_id="run-1:t-1", evaluation_name="exp-1", session_id="agent-s1")
    asyncio.get_running_loop().call_later(
        0.05,
        lambda: intake.add_agent_trace(eval_session_id="run-1:t-2", evaluation_name="exp-1", session_id="agent-s2"),
    )

    report = await publish_to_intake(
        _result([_trial("t-1"), _trial("t-2")], []),
        client=intake.client(),
        experiment_id="exp-1",
        find_agent_traces=True,
        agent_trace_wait_sec=5,
    )

    assert [trial.source for trial in report.published_trials] == ["agent", "agent"]
    assert intake.atif_requests == []


async def test_with_no_agent_trace_the_wait_ends_and_the_eval_publishes_its_own(
    fast_agent_trace_polls: None, caplog: pytest.LogCaptureFixture
) -> None:
    intake = InMemoryIntakeService()

    report = await publish_to_intake(
        _result([_trial("t-1")], []),
        client=intake.client(),
        experiment_id="exp-1",
        find_agent_traces=True,
        agent_trace_wait_sec=0.05,
    )

    assert len(intake.agent_trace_lookups) > 1
    assert [body["session_id"] for body in intake.atif_requests] == ["run-1:t-1"]
    assert report.published_trials[0].source == "fallback"
    assert report.agent_trace_count == 0
    assert "No agent trace" in caplog.text


async def test_an_agent_that_tags_no_trace_is_given_up_on_after_the_grace_period(
    fast_agent_trace_polls: None, short_agent_trace_grace: None
) -> None:
    intake = InMemoryIntakeService()

    started = asyncio.get_running_loop().time()
    report = await publish_to_intake(
        _result([_trial("t-1"), _trial("t-2")], []),
        client=intake.client(),
        experiment_id="exp-1",
        find_agent_traces=True,
        agent_trace_wait_sec=5,
    )

    assert asyncio.get_running_loop().time() - started < 2
    assert [trial.source for trial in report.published_trials] == ["fallback", "fallback"]


async def test_of_several_agent_traces_for_a_trial_the_latest_is_scored() -> None:
    intake = InMemoryIntakeService()
    intake.add_agent_trace(
        eval_session_id="run-1:t-1",
        evaluation_name="exp-1",
        session_id="first-try",
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    latest = intake.add_agent_trace(
        eval_session_id="run-1:t-1",
        evaluation_name="exp-1",
        session_id="retry",
        started_at=datetime(2026, 1, 2, tzinfo=UTC),
    )

    report = await publish_to_intake(
        _result([_trial("t-1")], []), client=intake.client(), experiment_id="exp-1", find_agent_traces=True
    )

    assert report.published_trials[0].span_id == latest


async def test_agent_traces_are_not_sought_unless_asked() -> None:
    intake = InMemoryIntakeService()
    intake.add_agent_trace(eval_session_id="run-1:t-1", evaluation_name="exp-1", session_id="agent-s1")

    report = await publish_to_intake(_result([_trial("t-1")], []), client=intake.client(), experiment_id="exp-1")

    assert intake.agent_trace_lookups == []
    assert report.published_trials[0].source == "fallback"
    assert report.agent_trace_count is None


async def test_republishing_scores_onto_an_agent_trace_sends_the_same_rows() -> None:
    intake = InMemoryIntakeService()
    intake.add_agent_trace(eval_session_id="run-1:t-1", evaluation_name="exp-1", session_id="agent-s1")
    result = _result([_trial("t-1")], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])])

    for _ in range(2):
        await publish_to_intake(result, client=intake.client(), experiment_id="exp-1", find_agent_traces=True)

    first, second = intake.evaluator_result_requests
    assert first == second


async def test_a_trial_that_fell_back_keeps_its_own_trace_when_republished() -> None:
    intake = InMemoryIntakeService()
    result = _result([_trial("t-1")], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])])
    await publish_to_intake(
        result, client=intake.client(), experiment_id="exp-1", find_agent_traces=True, agent_trace_wait_sec=0
    )
    intake.add_agent_trace(eval_session_id="run-1:t-1", evaluation_name="exp-1", session_id="agent-s1")

    report = await publish_to_intake(result, client=intake.client(), experiment_id="exp-1", find_agent_traces=True)

    assert report.published_trials[0].source == "fallback"
    assert {row["session_id"] for row in intake.evaluator_result_requests} == {"run-1:t-1"}


async def test_a_failed_lookup_sends_only_its_own_trial_to_fallback(
    fast_agent_trace_polls: None, caplog: pytest.LogCaptureFixture
) -> None:
    intake = InMemoryIntakeService()
    intake.add_agent_trace(eval_session_id="run-1:t-1", evaluation_name="exp-1", session_id="agent-s1")
    intake.add_agent_trace(eval_session_id="run-1:t-2", evaluation_name="exp-1", session_id="agent-s2")
    intake.failing_agent_trace_lookups = {"run-1:t-2"}

    report = await publish_to_intake(
        _result([_trial("t-1"), _trial("t-2")], []),
        client=intake.client(),
        experiment_id="exp-1",
        find_agent_traces=True,
        agent_trace_wait_sec=0.05,
    )

    assert {trial.trial_id: trial.source for trial in report.published_trials} == {"t-1": "agent", "t-2": "fallback"}
    assert "agent trace lookup(s) failed" in caplog.text


@pytest.mark.parametrize("between_publishes", ["a newer trace lands", "its lookup fails"])
async def test_a_republished_trial_stays_on_the_agent_trace_it_was_first_scored_on(
    tmp_path: Path, fast_agent_trace_polls: None, between_publishes: str
) -> None:
    intake = InMemoryIntakeService()
    first = intake.add_agent_trace(
        eval_session_id="run-1:t-1",
        evaluation_name="exp-1",
        session_id="agent-s1",
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    result = _result([_trial("t-1")], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])])

    async def publish() -> Any:
        return await publish_to_intake(
            result,
            client=intake.client(),
            experiment_id="exp-1",
            find_agent_traces=True,
            agent_trace_wait_sec=0.05,
            agent_trace_bindings=tmp_path / "bindings.json",
        )

    await publish()
    if between_publishes == "a newer trace lands":
        intake.add_agent_trace(
            eval_session_id="run-1:t-1",
            evaluation_name="exp-1",
            session_id="agent-s2",
            started_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
    else:
        intake.failing_agent_trace_lookups = {"run-1:t-1"}
    report = await publish()

    assert (report.published_trials[0].span_id, report.published_trials[0].source) == (first, "agent")
    assert {row["session_id"] for row in intake.evaluator_result_requests} == {"agent-s1"}
    assert intake.atif_requests == []


async def test_a_trial_is_bound_to_its_agent_trace_before_any_score_is_written(tmp_path: Path) -> None:
    intake = InMemoryIntakeService()
    first = intake.add_agent_trace(
        eval_session_id="run-1:t-1",
        evaluation_name="exp-1",
        session_id="agent-s1",
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    result = _result([_trial("t-1")], [_score("t-1", "accuracy", [MetricOutput(name="score", value=1.0)])])
    bindings = tmp_path / "bindings.json"
    intake.failing_evaluator_result_sessions = {"agent-s1"}

    with pytest.raises(PublishError):
        await publish_to_intake(
            result, client=intake.client(), experiment_id="exp-1", find_agent_traces=True, agent_trace_bindings=bindings
        )
    intake.failing_evaluator_result_sessions = set()
    intake.add_agent_trace(
        eval_session_id="run-1:t-1",
        evaluation_name="exp-1",
        session_id="agent-s2",
        started_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    report = await publish_to_intake(
        result, client=intake.client(), experiment_id="exp-1", find_agent_traces=True, agent_trace_bindings=bindings
    )

    assert report.published_trials[0].span_id == first


async def test_slow_lookups_are_cut_off_at_the_deadline() -> None:
    intake = InMemoryIntakeService()
    intake.add_agent_trace(eval_session_id="run-1:t-1", evaluation_name="exp-1", session_id="agent-s1")
    intake.agent_trace_lookup_delay_sec = 5

    started = asyncio.get_running_loop().time()
    report = await publish_to_intake(
        _result([_trial("t-1")], []),
        client=intake.client(),
        experiment_id="exp-1",
        find_agent_traces=True,
        agent_trace_wait_sec=0.1,
    )

    assert asyncio.get_running_loop().time() - started < 2
    assert report.published_trials[0].source == "fallback"
