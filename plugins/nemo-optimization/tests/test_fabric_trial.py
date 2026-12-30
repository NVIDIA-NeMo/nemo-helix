# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from nemo_optimization.backends.optuna.study_driver import StudyDriverError, run_numeric_study
from nemo_optimization.candidate import CandidateEvaluationError, CandidateEvaluationResult
from nemo_optimization.fabric_evaluator import (
    FabricCandidateEvaluator,
    _bounded_diagnostics,
    _model_from_fabric,
    build_agent_eval_tasks,
    reduce_agent_eval_scores,
)
from nhx_evals_sdk.agent_eval.results import AgentEvalResult, AgentEvalSummary
from nhx_evals_sdk.agent_eval.runtimes.fabric.runtime import FabricAgentRuntime
from nhx_evals_sdk.agent_eval.scores import (
    AgentEvalDiagnostic,
    AgentEvalDiagnosticSeverity,
    AgentEvalScoreStatus,
    AgentEvalTaskScore,
)
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig, AgentEvalTask
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial, AgentEvalTrialStatus
from nhx_evals_sdk.enums import ModelFormat
from nhx_evals_sdk.execution.values import EvaluationError, EvaluationPhase
from nhx_evals_sdk.inference import TokenBudgetExhaustedError
from nhx_evals_sdk.metrics.protocol import MetricOutput
from nhx_evals_sdk.metrics.tunable_rag_evaluator import TunableRagEvaluatorMetric
from nhx_evals_sdk.values.evidence import (
    EVIDENCE_FORMAT_ATIF,
    EVIDENCE_TRACE,
    CandidateEvidence,
    EvidenceDescriptor,
)
from nhx_evals_sdk.values.models import Model


def test_bounded_diagnostics_truncates_large_values() -> None:
    rendered = _bounded_diagnostics(["x" * 2_000])

    assert len(rendered) == 1_000
    assert rendered.endswith("... [truncated]")


def test_timeout_survives_real_evaluator_and_study(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def timed_out_tasks(
        self: FabricAgentRuntime, tasks: Sequence[AgentEvalTask], config: AgentEvalRunConfig | None = None
    ) -> list[AgentEvalTrial]:
        del self, config
        try:
            await asyncio.wait_for(asyncio.sleep(60), timeout=0.01)
        except TimeoutError as exc:
            return [
                AgentEvalTrial(
                    id=f"{task.id}:fabric",
                    task_id=task.id,
                    status=AgentEvalTrialStatus.FAILED,
                    metadata={"error_type": type(exc).__name__, "error": str(exc)},
                )
                for task in tasks
            ]
        raise AssertionError("Expected an actual asyncio timeout")

    monkeypatch.setattr(FabricAgentRuntime, "run_tasks", timed_out_tasks)
    dataset = tmp_path / "rows.json"
    dataset.write_text('[{"id": "timeout-row", "question": "q?"}]', encoding="utf-8")
    payload = _payload(dataset)
    payload["eval"]["evaluators"] = {"tools": {"_type": "tool_call_count", "tool_name": "test"}}
    evaluator = FabricCandidateEvaluator(
        payload=payload, metric_names=["average_score"], output_dir=tmp_path / "out", experiment_id="timeout-test"
    )

    with pytest.raises(StudyDriverError, match="TimeoutError.*timeout_s=30") as exc_info:
        run_numeric_study(payload, tmp_path / "out", evaluator, seed=0)

    assert exc_info.value.trial_count == 1
    bundle = tmp_path / "out" / "agent_eval" / "trial-000" / "rep-000"
    assert (bundle / "run.json").is_file()


def _payload(dataset: Path) -> dict[str, Any]:
    return {
        "schema_version": "fabric.agent/v1alpha1",
        "metadata": {"name": "demo"},
        "harness": {"adapter_id": "nvidia.fabric.hermes"},
        "models": {
            "default": {"provider": "openai", "model": "agent", "base_url": "http://agent/v1", "temperature": 0.0},
            "judge": {"provider": "openai", "model": "judge", "base_url": "http://judge/v1"},
        },
        "optimizer": {
            "numeric": {"enabled": True, "n_trials": 1},
            "eval_metrics": {"average_score": {"direction": "maximize"}},
            "search_space": {
                "temperature": {
                    "type": "fabric",
                    "path": "models.default.temperature",
                    "values": [0.0, 0.2],
                }
            },
        },
        "eval": {
            "general": {
                "dataset": {"file_path": str(dataset)},
                "max_concurrency": 1,
            },
            "fabric": {
                "profiles": [{"schema_version": "fabric.profile/v1alpha1", "metadata": {"name": "base"}}],
                "capture_trajectory": True,
                "timeout_s": 30,
            },
            "evaluators": {
                "accuracy": {
                    "_type": "tunable_rag_evaluator",
                    "llm_name": "judge",
                    "default_scoring": True,
                    "judge_llm_prompt": "",
                }
            },
        },
    }


def test_build_agent_eval_tasks_from_json_dataset(tmp_path: Path) -> None:
    dataset = tmp_path / "rows.json"
    dataset.write_text('[{"id": "1", "question": "q?", "answer": "a"}]\n', encoding="utf-8")

    tasks = build_agent_eval_tasks(_payload(dataset))

    assert len(tasks) == 1
    assert tasks[0].id == "1"
    assert tasks[0].inputs == {"instruction": "q?"}
    assert tasks[0].reference == {"answer": "a"}
    metric = tasks[0].metrics[0]
    assert isinstance(metric, TunableRagEvaluatorMetric)
    assert isinstance(metric.model, Model)
    assert metric.model.format == ModelFormat.OPEN_AI


def test_model_from_fabric_maps_providers_to_model_format() -> None:
    payload = {
        "models": {
            "openai_judge": {
                "provider": "openai",
                "model": "gpt",
                "base_url": "http://judge/v1",
            },
            "nim_judge": {
                "provider": "nim",
                "model": "nim-model",
                "url": "http://nim/v1",
            },
            "nvidia_judge": {
                "provider": "nvidia",
                "model": "nv-model",
                "base_url": "http://nv/v1",
            },
        }
    }
    assert _model_from_fabric(payload, "openai_judge").format == ModelFormat.OPEN_AI
    assert _model_from_fabric(payload, "nim_judge").format == ModelFormat.NVIDIA_NIM
    assert _model_from_fabric(payload, "nvidia_judge").format == ModelFormat.OPEN_AI


def test_model_from_fabric_rejects_unknown_provider() -> None:
    payload = {
        "models": {
            "judge": {
                "provider": "anthropic",
                "model": "claude",
                "base_url": "http://judge/v1",
            }
        }
    }
    with pytest.raises(CandidateEvaluationError, match="unsupported provider 'anthropic'"):
        _model_from_fabric(payload, "judge")


def test_build_agent_eval_tasks_accepts_body_label(tmp_path: Path) -> None:
    dataset = tmp_path / "rows.json"
    dataset.write_text(
        '[{"id": "mail-1", "body": "Send password now", "label": "phishing"}]\n',
        encoding="utf-8",
    )

    tasks = build_agent_eval_tasks(_payload(dataset))

    assert tasks[0].inputs == {"instruction": "Send password now"}
    assert tasks[0].reference == {"answer": "phishing"}


def test_build_agent_eval_tasks_composes_subject_and_body(tmp_path: Path) -> None:
    dataset = tmp_path / "rows.json"
    dataset.write_text(
        json.dumps(
            [
                {
                    "id": "mail-1",
                    "subject": "Urgent",
                    "body": "Click this link",
                    "label": "phishing",
                }
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    tasks = build_agent_eval_tasks(_payload(dataset))

    assert tasks[0].inputs == {"instruction": "Urgent\n\nClick this link"}
    assert tasks[0].reference == {"answer": "phishing"}


def test_build_agent_eval_tasks_preserves_judge_api_key_env(tmp_path: Path) -> None:
    dataset = tmp_path / "rows.json"
    dataset.write_text('[{"id": "1", "question": "q?", "answer": "a"}]\n', encoding="utf-8")
    payload = _payload(dataset)
    payload["models"]["judge"]["api_key_env"] = "NVIDIA_API_KEY"

    tasks = build_agent_eval_tasks(payload)

    metric = tasks[0].metrics[0]
    assert isinstance(metric, TunableRagEvaluatorMetric)
    assert isinstance(metric.model, Model)
    assert metric.model.api_key_secret is not None
    assert metric.model.api_key_secret.root == "NVIDIA_API_KEY"


def test_build_agent_eval_tasks_passes_judge_inference_params(tmp_path: Path) -> None:
    dataset = tmp_path / "rows.json"
    dataset.write_text('[{"id": "1", "question": "q?", "answer": "a"}]\n', encoding="utf-8")
    payload = _payload(dataset)
    payload["eval"]["evaluators"]["accuracy"]["inference"] = {
        "max_tokens": 256,
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
    }

    tasks = build_agent_eval_tasks(payload)

    metric = tasks[0].metrics[0]
    assert isinstance(metric, TunableRagEvaluatorMetric)
    assert metric.inference is not None
    assert metric.inference.model_dump(exclude_none=True) == {
        "max_tokens": 256,
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
    }


def test_build_agent_eval_tasks_leaves_judge_inference_unset_by_default(tmp_path: Path) -> None:
    dataset = tmp_path / "rows.json"
    dataset.write_text('[{"id": "1", "question": "q?", "answer": "a"}]\n', encoding="utf-8")

    tasks = build_agent_eval_tasks(_payload(dataset))

    metric = tasks[0].metrics[0]
    assert isinstance(metric, TunableRagEvaluatorMetric)
    assert metric.inference is None


@pytest.mark.parametrize(
    ("model_limit", "inference", "expected"),
    [
        ({"max_tokens": 512}, None, {"max_tokens": 512}),
        ({"max_completion_tokens": 512}, None, {"max_completion_tokens": 512}),
        ({"max_tokens": 512}, {"top_p": 0.5}, {"max_tokens": 512, "top_p": 0.5}),
        ({"max_tokens": 512}, {"max_tokens": None}, {"max_tokens": 512}),
        ({"max_tokens": 512}, {"max_tokens": 256}, {"max_tokens": 256}),
        ({"max_tokens": 512}, {"max_completion_tokens": 256}, {"max_completion_tokens": 256}),
        ({"max_completion_tokens": 512}, {"max_tokens": 256}, {"max_tokens": 256}),
        # The client merges extra_body into the request, so a limit there counts too.
        ({"max_tokens": 512}, {"extra_body": {"max_completion_tokens": 256}}, {"max_completion_tokens": 256}),
        ({"max_completion_tokens": 512}, {"extra_body": {"max_tokens": 256}}, {"max_tokens": 256}),
        ({"max_tokens": 512}, {"extra_body": {"max_tokens": 256}}, {"max_tokens": 256}),
        ({"max_tokens": 512}, {"extra_body": {"max_tokens": None}}, {"max_tokens": 512}),
        ({}, {"extra_body": {"max_completion_tokens": 256}}, {"max_completion_tokens": 256}),
    ],
)
def test_build_agent_eval_tasks_resolves_judge_completion_limit(
    tmp_path: Path, model_limit: dict[str, int], inference: dict[str, Any] | None, expected: dict[str, Any]
) -> None:
    dataset = tmp_path / "rows.json"
    dataset.write_text('[{"id": "1", "question": "q?", "answer": "a"}]\n', encoding="utf-8")
    payload = _payload(dataset)
    payload["models"]["judge"].update(model_limit)
    if inference is not None:
        payload["eval"]["evaluators"]["accuracy"]["inference"] = inference

    metric = build_agent_eval_tasks(payload)[0].metrics[0]

    assert isinstance(metric, TunableRagEvaluatorMetric)
    # Check the whole request body, so neither extra_body nor the metric's default can add a second limit.
    request = metric._build_request("q?", "a", "a")
    body = {**request, **request.pop("extra_body", {})}
    settings = {key: body[key] for key in ("max_tokens", "max_completion_tokens", "top_p") if key in body}
    assert settings == expected


@pytest.mark.parametrize("model_limit", [{"max_tokens": 0}, {"max_tokens": 512, "max_completion_tokens": 512}])
def test_build_agent_eval_tasks_rejects_invalid_judge_model_limit(tmp_path: Path, model_limit: dict[str, int]) -> None:
    dataset = tmp_path / "rows.json"
    dataset.write_text('[{"id": "1", "question": "q?", "answer": "a"}]\n', encoding="utf-8")
    payload = _payload(dataset)
    payload["models"]["judge"].update(model_limit)

    with pytest.raises(CandidateEvaluationError, match="Judge model 'judge' completion limit is invalid"):
        build_agent_eval_tasks(payload)


@pytest.mark.parametrize(
    "inference",
    [
        "enable_thinking=false",
        {"max_tokens": 0},
        {"max_tokens": 256, "extra_body": {"max_completion_tokens": 256}},
    ],
)
def test_build_agent_eval_tasks_rejects_invalid_judge_inference(tmp_path: Path, inference: object) -> None:
    dataset = tmp_path / "rows.json"
    dataset.write_text('[{"id": "1", "question": "q?", "answer": "a"}]\n', encoding="utf-8")
    payload = _payload(dataset)
    payload["eval"]["evaluators"]["accuracy"]["inference"] = inference

    with pytest.raises(CandidateEvaluationError, match="tunable_rag_evaluator inference"):
        build_agent_eval_tasks(payload)


def test_reduce_agent_eval_scores_averages_requested_output() -> None:
    scores = [
        AgentEvalTaskScore(
            id="s1",
            run_id="r",
            task_id="1",
            trial_id="t1",
            metric_type="tunable-rag-evaluator",
            status=AgentEvalScoreStatus.COMPLETED,
            outputs=[MetricOutput(name="average_score", value=0.25)],
        ),
        AgentEvalTaskScore(
            id="s2",
            run_id="r",
            task_id="2",
            trial_id="t2",
            metric_type="tunable-rag-evaluator",
            status=AgentEvalScoreStatus.COMPLETED,
            outputs=[MetricOutput(name="average_score", value=0.75)],
        ),
    ]

    assert reduce_agent_eval_scores(scores, ["average_score"]) == {"average_score": 0.5}


def test_reduce_agent_eval_scores_skips_failed_task_scores(caplog: pytest.LogCaptureFixture) -> None:
    """One failed dataset row must not fail the Optuna trial reduction."""
    scores = [
        AgentEvalTaskScore(
            id="s1",
            run_id="r",
            task_id="ok",
            trial_id="t1",
            metric_type="tunable-rag-evaluator",
            status=AgentEvalScoreStatus.COMPLETED,
            outputs=[MetricOutput(name="average_score", value=1.0)],
        ),
        AgentEvalTaskScore(
            id="s2",
            run_id="r",
            task_id="urgent-your-account-has-been-suspended",
            trial_id="t2",
            metric_type="tunable-rag-evaluator",
            status=AgentEvalScoreStatus.FAILED,
            outputs=[],
            diagnostics=[
                AgentEvalDiagnostic(severity=AgentEvalDiagnosticSeverity.ERROR, message="judge request timed out")
            ],
        ),
    ]

    assert reduce_agent_eval_scores(scores, ["average_score"]) == {"average_score": 1.0}
    assert "judge request timed out" in caplog.text


def test_reduce_agent_eval_scores_rejects_when_all_failed() -> None:
    scores = [
        AgentEvalTaskScore(
            id="s1",
            run_id="r",
            task_id="1",
            trial_id="t1",
            metric_type="tunable-rag-evaluator",
            status=AgentEvalScoreStatus.FAILED,
            outputs=[],
            diagnostics=[
                AgentEvalDiagnostic(severity=AgentEvalDiagnosticSeverity.ERROR, message="judge request timed out")
            ],
        ),
    ]
    with pytest.raises(CandidateEvaluationError, match="judge request timed out"):
        reduce_agent_eval_scores(scores, ["average_score"])


def test_reduce_agent_eval_scores_rejects_missing_metric() -> None:
    with pytest.raises(CandidateEvaluationError, match="did not produce"):
        reduce_agent_eval_scores([], ["average_score"])


@pytest.mark.parametrize("value", [None, "0.5", True, float("nan"), 10**400])
def test_reduce_agent_eval_scores_rejects_invalid_metric_values(value: object) -> None:
    scores = [
        AgentEvalTaskScore(
            id="s1",
            run_id="r",
            task_id="1",
            trial_id="t1",
            metric_type="tunable-rag-evaluator",
            status=AgentEvalScoreStatus.COMPLETED,
            outputs=[MetricOutput(name="average_score", value=value)],
        )
    ]

    with pytest.raises(CandidateEvaluationError, match="Metric output 'average_score' must"):
        reduce_agent_eval_scores(scores, ["average_score"])


def test_reasoning_for_metric_logs_and_skips_invalid_metric_values(caplog: pytest.LogCaptureFixture) -> None:
    result = CandidateEvaluationResult(
        aggregate_metrics={"average_score": 0.75},
        scores=(
            AgentEvalTaskScore(
                id="invalid",
                run_id="r",
                task_id="invalid",
                trial_id="t1",
                metric_type="tunable-rag-evaluator",
                status=AgentEvalScoreStatus.COMPLETED,
                outputs=[
                    MetricOutput(name="average_score", value=None),
                    MetricOutput(name="reasoning", value="Not a numeric score."),
                ],
            ),
            AgentEvalTaskScore(
                id="valid",
                run_id="r",
                task_id="valid",
                trial_id="t2",
                metric_type="tunable-rag-evaluator",
                status=AgentEvalScoreStatus.COMPLETED,
                outputs=[
                    MetricOutput(name="average_score", value=0.75),
                    MetricOutput(name="reasoning", value="Valid score."),
                ],
            ),
        ),
    )

    assert [row.task_id for row in result.reasoning_for_metric("average_score")] == ["valid"]
    assert "Skipping invalid evaluator reasoning" in caplog.text
    assert "task 'invalid'" in caplog.text


@pytest.mark.parametrize("runtime_failed", [False, True])
def test_fabric_trial_evaluator_invokes_agent_evaluator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runtime_failed: bool, caplog: pytest.LogCaptureFixture
) -> None:
    dataset = tmp_path / "rows.json"
    dataset.write_text('[{"id": "1", "question": "q?", "answer": "a"}]\n', encoding="utf-8")
    captured: dict[str, Any] = {}

    class FakeRuntime:
        def __init__(self, **kwargs: Any) -> None:
            captured["runtime"] = kwargs

    class FakeAgentEvaluator:
        def run_sync(self, *, tasks, target, config):  # noqa: ANN001
            captured["tasks"] = tasks
            captured["target"] = target
            captured["config"] = config
            trial = AgentEvalTrial(
                id="1:fabric",
                task_id="1",
                status=AgentEvalTrialStatus.COMPLETED,
                evidence=CandidateEvidence(
                    descriptors={
                        EVIDENCE_TRACE: EvidenceDescriptor(
                            kind=EVIDENCE_TRACE,
                            format=EVIDENCE_FORMAT_ATIF,
                            ref="/tmp/trace.atif.json",
                        )
                    }
                ),
                output={"output_text": "answer"},
            )
            score = AgentEvalTaskScore(
                id="s",
                run_id="r",
                task_id="1",
                trial_id="1:fabric",
                metric_type="tunable-rag-evaluator",
                status=AgentEvalScoreStatus.COMPLETED,
                outputs=[
                    MetricOutput(name="average_score", value=0.9),
                    MetricOutput(name="reasoning", value="The answer is correct."),
                ],
            )
            if runtime_failed:
                trial.status = AgentEvalTrialStatus.FAILED
                trial.metadata = {"error_type": "TimeoutError", "error": ""}
                score.status = AgentEvalScoreStatus.FAILED
                score.outputs = []
            return AgentEvalResult(
                run_id="r",
                tasks=list(tasks),
                trials=[trial],
                scores=[score],
                summary=AgentEvalSummary.from_scores([score], tasks=tasks),
                # The real evaluator carries the config's work_dir onto the result; the trial
                # evaluator persists into it, so the fake has to do the same to stay faithful.
                work_dir=config.work_dir,
            )

    monkeypatch.setattr("nemo_optimization.fabric_evaluator.FabricAgentRuntime", FakeRuntime)
    monkeypatch.setattr("nemo_optimization.fabric_evaluator.AgentEvaluator", FakeAgentEvaluator)

    evaluator = FabricCandidateEvaluator(
        payload=_payload(dataset),
        metric_names=["average_score"],
        output_dir=tmp_path / "out",
        experiment_id="exp-test",
    )

    def evaluate() -> CandidateEvaluationResult:
        return evaluator.evaluate(
            trial_number=7,
            suggestions={"models.default.temperature": 0.2},
            trial_overlay={"metadata": {"name": "trial-007"}},
            rep=0,
        )

    if runtime_failed:
        with pytest.raises(CandidateEvaluationError, match="TimeoutError.*timeout_s=30"):
            evaluate()
        assert "TimeoutError" in caplog.text
        assert (tmp_path / "out" / "agent_eval" / "trial-007" / "rep-000" / "run.json").is_file()
        return
    result = evaluate()

    assert isinstance(result, CandidateEvaluationResult)
    assert result.aggregate_metrics == {"average_score": 0.9}
    assert len(result.scores) == 1
    assert result.reasoning_for_metric("average_score")[0].reasoning == "The answer is correct."
    assert captured["runtime"]["trajectory_extra"] == {
        "nemo.optimizer.experiment_id": "exp-test",
        "nemo.optimizer.trial_number": 7,
        "nemo.optimizer.rep": 0,
        "name": "trial-007",
    }
    assert "profiles" not in captured["runtime"]
    assert captured["runtime"]["config"]["models"]["default"]["temperature"] == 0.2
    assert "optimizer" not in captured["runtime"]["config"]
    assert "eval" not in captured["runtime"]["config"]
    assert (tmp_path / "out" / "trial_trace_map.json").is_file()
    # Storing is now an explicit persist() call, so assert the per-trial bundle still lands.
    bundle = tmp_path / "out" / "agent_eval" / "trial-007" / "rep-000"
    assert (bundle / "run.json").is_file()
    assert not (bundle / "report.html").exists()  # write_dashboard=False
    trace_map = json.loads((tmp_path / "out" / "trial_trace_map.json").read_text(encoding="utf-8"))
    assert trace_map[0]["experiment_id"] == "exp-test"
    assert trace_map[0]["row_id"] == "1"


def test_fabric_trial_evaluator_fails_the_candidate_when_a_judge_exhausts_its_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dataset = tmp_path / "rows.json"
    dataset.write_text('[{"id": "1", "question": "q?", "answer": "a"}]\n', encoding="utf-8")
    errors: list[Exception] = []

    class FakeRuntime:
        def __init__(self, **kwargs: Any) -> None:
            pass

    class FakeAgentEvaluator:
        def run_sync(self, *, tasks, target, config):  # noqa: ANN001
            raise errors[0]

    monkeypatch.setattr("nemo_optimization.fabric_evaluator.FabricAgentRuntime", FakeRuntime)
    monkeypatch.setattr("nemo_optimization.fabric_evaluator.AgentEvaluator", FakeAgentEvaluator)
    evaluator = FabricCandidateEvaluator(
        payload=_payload(dataset),
        metric_names=["average_score"],
        output_dir=tmp_path / "out",
        experiment_id="exp-test",
    )

    def evaluate() -> CandidateEvaluationResult:
        return evaluator.evaluate(
            trial_number=1, suggestions={"models.default.temperature": 0.2}, trial_overlay={}, rep=0
        )

    budget_error = EvaluationError(0, "increase max_tokens", phase=EvaluationPhase.METRIC_SCORING)
    budget_error.__cause__ = TokenBudgetExhaustedError("increase max_tokens")
    errors.append(budget_error)
    with pytest.raises(CandidateEvaluationError, match="increase max_tokens"):
        evaluate()

    # Any other evaluation error still stops the study.
    errors[0] = EvaluationError(0, "bad dataset", phase=EvaluationPhase.METRIC_SCORING)
    with pytest.raises(EvaluationError, match="bad dataset"):
        evaluate()


def test_fabric_trial_evaluator_rejects_a_removed_run_hook(tmp_path: Path) -> None:
    """A config written for the retired per-task hook must fail at construction, not run hook-less.

    Silently dropping ``eval.run_hook`` would score an agent whose MCP binding was never set up
    and report it as the tuned configuration's result.
    """
    dataset = tmp_path / "rows.json"
    dataset.write_text('[{"id": "1", "question": "q?", "answer": "a"}]\n', encoding="utf-8")
    payload = _payload(dataset)
    payload["eval"]["run_hook"] = {"type": "mcp_run_binding", "bindings": []}

    with pytest.raises(CandidateEvaluationError, match="eval.run_hook is no longer supported"):
        FabricCandidateEvaluator(
            payload=payload, metric_names=["average_score"], output_dir=tmp_path / "out", experiment_id="exp"
        )


def test_build_metrics_rejects_a_tool_call_count_evaluator_without_a_tool_name() -> None:
    from nemo_optimization.fabric_evaluator import _build_metrics

    with pytest.raises(CandidateEvaluationError, match="requires a non-empty tool_name"):
        _build_metrics({}, {"evaluators": {"once": {"_type": "tool_call_count", "expected_calls": 1}}})


def test_build_metrics_rejects_a_negative_tool_call_count_expectation() -> None:
    from nemo_optimization.fabric_evaluator import _build_metrics

    with pytest.raises(CandidateEvaluationError, match="non-negative integer"):
        _build_metrics(
            {}, {"evaluators": {"once": {"_type": "tool_call_count", "tool_name": "t", "expected_calls": -1}}}
        )


@pytest.mark.parametrize("value", [1.9, "1", True])
def test_build_metrics_rejects_a_non_integer_tool_call_count_expectation(value: object) -> None:
    from nemo_optimization.fabric_evaluator import _build_metrics

    with pytest.raises(CandidateEvaluationError, match="non-negative integer"):
        _build_metrics(
            {}, {"evaluators": {"once": {"_type": "tool_call_count", "tool_name": "t", "expected_calls": value}}}
        )


def test_resolve_mcp_server_paths_absolutizes_only_bundle_files(tmp_path: Path) -> None:
    from nemo_optimization.fabric_evaluator import resolve_mcp_server_paths

    (tmp_path / "mcps").mkdir()
    (tmp_path / "mcps" / "server.py").write_text("print(1)\n", encoding="utf-8")
    config: dict[str, Any] = {
        "mcp": {
            "servers": {
                "bundled": {
                    "transport": "stdio",
                    "url": "python3",
                    "args": ["mcps/server.py", "--verbose", "missing.py"],
                },
                "script": {"transport": "stdio", "url": "mcps/server.py"},
                "remote": {"transport": "http", "url": "mcps/server.py"},
            }
        }
    }
    resolve_mcp_server_paths(config, root=tmp_path)

    servers = config["mcp"]["servers"]
    assert servers["bundled"]["url"] == "python3"  # a command on PATH is not a bundle file
    assert servers["bundled"]["args"] == [str(tmp_path.resolve() / "mcps" / "server.py"), "--verbose", "missing.py"]
    assert servers["script"]["url"] == str(tmp_path.resolve() / "mcps" / "server.py")
    assert servers["remote"]["url"] == "mcps/server.py"  # only stdio servers are launched from a path


def test_build_metrics_accepts_tool_argument_matches_input_and_rejects_bad_normalize() -> None:
    from nemo_optimization.fabric_evaluator import _build_metrics
    from nhx_evals_sdk.agent_eval.metrics import ToolArgumentMatchesInputMetric

    (metric,) = _build_metrics(
        {},
        {"evaluators": {"v": {"_type": "tool_argument_matches_input", "tool_name": "t", "input_key": "email"}}},
    )
    assert isinstance(metric, ToolArgumentMatchesInputMetric)
    assert (metric.tool_name, metric.argument, metric.input_key, metric.normalize) == (
        "t",
        "text",
        "email",
        "whitespace",
    )
    with pytest.raises(CandidateEvaluationError, match="tool_argument_matches_input evaluator is invalid"):
        _build_metrics(
            {}, {"evaluators": {"v": {"_type": "tool_argument_matches_input", "tool_name": "t", "normalize": "fuzzy"}}}
        )
    with pytest.raises(CandidateEvaluationError, match="requires a non-empty tool_name"):
        _build_metrics({}, {"evaluators": {"v": {"_type": "tool_argument_matches_input"}}})
