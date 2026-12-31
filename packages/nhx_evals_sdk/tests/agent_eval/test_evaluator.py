# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from nhx_evals_sdk.agent_eval.evaluator import (
    AgentEvaluator,
    _failed_generation_trial,
    _live_response_usage_measurements,
    _metric_row,
    _new_run_id,
    _task_row,
    _trial_from_sample,
    _trial_sample,
    _warn_invalid_live_usage_counts,
)
from nhx_evals_sdk.agent_eval.results import AgentEvalResult, AgentEvalSummary
from nhx_evals_sdk.agent_eval.scores import (
    AgentEvalDiagnosticSeverity,
    AgentEvalScoreStatus,
    AgentEvalTaskScore,
)
from nhx_evals_sdk.agent_eval.tasks import (
    AgentEvalRunConfig,
    AgentEvalTask,
    SemanticReducer,
    SemanticView,
    ViewSignal,
)
from nhx_evals_sdk.agent_eval.trials import (
    AgentEvalTrial,
    AgentEvalTrialStatus,
    AgentOutput,
    RunnerInfo,
    TrialError,
    TrialMeasurements,
)
from nhx_evals_sdk.agent_inference import AgentInferenceContext, AgentInvocationResult, AgentInvocationStatus
from nhx_evals_sdk.enums import AgentFormat, ModelFormat
from nhx_evals_sdk.execution.values import EvaluationError, EvaluationPhase
from nhx_evals_sdk.inference import TokenBudgetExhaustedError
from nhx_evals_sdk.metrics.protocol import (
    BooleanValue,
    Metric,
    MetricDiagnostic,
    MetricInput,
    MetricOutput,
    MetricOutputSpec,
    MetricResult,
)
from nhx_evals_sdk.values import (
    Agent,
    GenericAgent,
    Model,
    NemoAgentToolkitAgent,
    ReasoningParams,
    RunConfigOnline,
    RunConfigOnlineModel,
)
from nhx_evals_sdk.values.evidence import CandidateEvidence, EvidenceDescriptor
from pydantic import ValidationError


def test_trial_from_sample_falls_back_to_reasoning_content(caplog) -> None:
    task = AgentEvalTask(id="task-1", intent="Answer.", inputs={"instruction": "Q?"})
    target = Model(name="reasoning-model", url="https://example/v1/chat/completions")
    response = {"choices": [{"message": {"content": None, "reasoning_content": "the reasoned answer"}}]}

    # Empty content falls back to reasoning_content; explicit content wins when present.
    fallback = _trial_from_sample(task, target, {"output_text": "  ", "response": response})
    assert fallback.output is not None
    assert fallback.output.output_text == "the reasoned answer"

    explicit = _trial_from_sample(task, target, {"output_text": "final answer", "response": response})
    assert explicit.output is not None
    assert explicit.output.output_text == "final answer"
    _trial_from_sample(task, target, {"output_text": None, "response": {}})
    assert len(caplog.messages) == 1
    assert "task-1:reasoning-model" in caplog.text and "reasoning_content" in caplog.text
    assert "the reasoned answer" not in caplog.text


def test_trial_from_sample_fallback_trace_has_trace_kind() -> None:
    task = AgentEvalTask(id="task-1", intent="Answer.", inputs={"instruction": "Q?"})
    target = Model(name="target", url="https://example/v1/chat/completions")

    trial = _trial_from_sample(task, target, {"output_text": "answer"})

    assert trial.evidence is not None
    trace = trial.evidence.require("trace", kind="trace")
    assert trace.format == "json"


def test_trial_from_sample_preserves_typed_trace_and_canonical_metadata() -> None:
    task = AgentEvalTask(id="task-1", intent="Answer.", inputs={"instruction": "Q?"})
    target = Model(name="canonical-target", url="https://example/v1/chat/completions")
    typed_trace = {
        "schema_version": "ATIF-v1.7",
        "steps": [{"source": "user", "message": "Q?"}],
    }

    trial = _trial_from_sample(
        task,
        target,
        {
            "output_text": "answer",
            "trajectory": [{"legacy": True}],
            "evidence": CandidateEvidence(
                descriptors={
                    "trace": EvidenceDescriptor(
                        kind="trace",
                        format="atif",
                        data=typed_trace,
                    )
                }
            ),
            "invocation_metadata": {
                "endpoint": "/generate/stream",
                "model_id": "spoofed-model",
                "target_name": "spoofed-target",
                "generated": False,
            },
        },
    )

    assert trial.evidence is not None
    trace = trial.evidence.require("trace", kind="trace")
    assert trace.format == "atif"
    assert trace.data == typed_trace
    assert trial.metadata["endpoint"] == "/generate/stream"
    assert trial.metadata["model_id"] == "canonical-target"
    assert trial.metadata["target_name"] == "canonical-target"
    assert trial.metadata["generated"] is True


@pytest.mark.parametrize(
    ("target", "usage", "expected"),
    [
        pytest.param(
            Model(name="chat-model", url="https://example/v1/chat/completions"),
            {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "total_tokens": 999,
                "prompt_tokens_details": {"cached_tokens": 3},
            },
            TrialMeasurements(prompt_tokens=10, completion_tokens=2, cache_read_tokens=3),
            id="openai-chat",
        ),
        pytest.param(
            Model(name="responses-model", url="https://example/v1/responses"),
            {
                "input_tokens": 8,
                "output_tokens": 4,
                "input_tokens_details": {"cached_tokens": 2},
            },
            TrialMeasurements(prompt_tokens=8, completion_tokens=4, cache_read_tokens=2),
            id="openai-responses",
        ),
        pytest.param(
            GenericAgent(
                name="anthropic-agent",
                url="https://example/agent",
                format=AgentFormat.GENERIC,
                body={"input": "{{ instruction }}"},
                response_path="$.answer",
            ),
            {
                "input_tokens": 5,
                "output_tokens": 2,
                "cache_creation_input_tokens": 1,
                "cache_read_input_tokens": 4,
            },
            TrialMeasurements(
                prompt_tokens=10,
                completion_tokens=2,
                cache_creation_tokens=1,
                cache_read_tokens=4,
            ),
            id="anthropic-agent",
        ),
    ],
)
def test_trial_from_sample_normalizes_live_usage(
    target: Model | Agent,
    usage: dict[str, Any],
    expected: TrialMeasurements,
) -> None:
    task = AgentEvalTask(id="task-1", intent="Answer.", inputs={"instruction": "Q?"})

    trial = _trial_from_sample(
        task,
        target,
        {"output_text": "answer", "response": {"usage": usage}},
    )

    assert trial.measurements == expected
    assert trial.measurements.total_tokens == expected.total_tokens
    assert trial.measurements.runtime_sec is None
    assert trial.measurements.cost_usd is None


def test_trial_from_sample_records_generation_runtime_as_a_measurement() -> None:
    task = AgentEvalTask(id="task-1", intent="Answer.", inputs={"instruction": "Q?"})
    target = GenericAgent(
        name="agent",
        url="https://example/agent",
        format=AgentFormat.GENERIC,
        body={"input": "{{ instruction }}"},
        response_path="$.answer",
    )

    trial = _trial_from_sample(
        task,
        target,
        {"output_text": "answer", "response": {"usage": {"prompt_tokens": 8, "completion_tokens": 2}}},
        runtime_sec=42.5,
    )

    assert trial.measurements == TrialMeasurements(prompt_tokens=8, completion_tokens=2, runtime_sec=42.5)


def test_failed_generation_trial_keeps_the_runtime_spent_before_failing() -> None:
    task = AgentEvalTask(id="task-1", intent="Answer.", inputs={"instruction": "Q?"})
    target = Model(url="https://example.test/v1/chat/completions", name="model", format=ModelFormat.OPEN_AI)

    trial = _failed_generation_trial(task, target, TimeoutError("timed out"), runtime_sec=60.0)

    assert trial.measurements == TrialMeasurements(runtime_sec=60.0)


def test_trial_from_sample_omits_ambiguous_prompt_cache_usage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    task = AgentEvalTask(id="task-1", intent="Answer.", inputs={"instruction": "Q?"})
    target = Model(name="target", url="https://example/v1/responses")

    trial = _trial_from_sample(
        task,
        target,
        {
            "output_text": "answer",
            "response": {
                "usage": {
                    "input_tokens": 8,
                    "output_tokens": 4,
                    "input_tokens_details": {"cached_tokens": 2},
                    "cache_read_input_tokens": 2,
                }
            },
        },
    )

    assert trial.measurements == TrialMeasurements(completion_tokens=4)
    assert "both inclusive cache details and separate cache fields" in caplog.text


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        pytest.param(
            {
                "input_tokens": 5,
                "output_tokens": 2,
                "input_tokens_details": {"cached_tokens": None},
                "cache_read_input_tokens": 4,
            },
            TrialMeasurements(prompt_tokens=9, completion_tokens=2, cache_read_tokens=4),
            id="null-inclusive-placeholder",
        ),
        pytest.param(
            {
                "input_tokens": 5,
                "output_tokens": 2,
                "input_tokens_details": {"cached_tokens": 4},
                "cache_read_input_tokens": None,
            },
            TrialMeasurements(prompt_tokens=5, completion_tokens=2, cache_read_tokens=4),
            id="null-separate-placeholder",
        ),
    ],
)
def test_live_response_usage_ignores_null_cache_format_placeholders(
    usage: dict[str, Any],
    expected: TrialMeasurements,
) -> None:
    assert _live_response_usage_measurements({"usage": usage}, trial_id="trial-1") == expected


def test_trial_from_sample_warns_and_preserves_independent_valid_usage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    task = AgentEvalTask(id="task-1", intent="Answer.", inputs={"instruction": "Q?"})
    target = Model(name="target", url="https://example/v1/chat/completions")

    trial = _trial_from_sample(
        task,
        target,
        {
            "output_text": "answer",
            "response": {
                "usage": {
                    "prompt_tokens": 8,
                    "completion_tokens": "bad",
                    "prompt_tokens_details": {"cached_tokens": -1},
                }
            },
        },
    )

    assert trial.measurements == TrialMeasurements(prompt_tokens=8)
    assert "completion_tokens='bad'" in caplog.text
    assert "prompt_tokens_details.cached_tokens=-1" in caplog.text


def test_live_response_usage_measurements_empty_when_usage_is_absent() -> None:
    assert _live_response_usage_measurements(None, trial_id="trial-1") == TrialMeasurements()
    assert _live_response_usage_measurements("not-a-mapping", trial_id="trial-1") == TrialMeasurements()
    assert _live_response_usage_measurements({}, trial_id="trial-1") == TrialMeasurements()
    assert _live_response_usage_measurements({"usage": None}, trial_id="trial-1") == TrialMeasurements()


def test_live_response_usage_measurements_omits_non_object_usage(caplog: pytest.LogCaptureFixture) -> None:
    assert _live_response_usage_measurements({"usage": "tokens"}, trial_id="trial-1") == TrialMeasurements()
    assert "usage='tokens'" in caplog.text


def test_live_response_usage_measurements_prefers_chat_aliases() -> None:
    measurements = _live_response_usage_measurements(
        {
            "usage": {
                "prompt_tokens": 10,
                "input_tokens": 1,
                "completion_tokens": 2,
                "output_tokens": 9,
                "total_tokens": 999,
            }
        },
        trial_id="trial-1",
    )

    assert measurements == TrialMeasurements(prompt_tokens=10, completion_tokens=2)


def test_live_response_usage_measurements_records_zero_usage() -> None:
    measurements = _live_response_usage_measurements(
        {"usage": {"prompt_tokens": 0, "completion_tokens": 0}},
        trial_id="trial-1",
    )

    assert measurements.prompt_tokens == 0
    assert measurements.completion_tokens == 0
    assert measurements.total_tokens == 0


def test_invalid_separate_cache_poisons_prompt_only(caplog: pytest.LogCaptureFixture) -> None:
    measurements = _live_response_usage_measurements(
        {"usage": {"input_tokens": 5, "output_tokens": 2, "cache_read_input_tokens": "bad"}},
        trial_id="trial-1",
    )

    assert measurements == TrialMeasurements(completion_tokens=2)
    assert "cache_read_input_tokens='bad'" in caplog.text


def test_separate_cache_without_prompt_does_not_invent_a_prompt_total() -> None:
    measurements = _live_response_usage_measurements(
        {"usage": {"output_tokens": 2, "cache_read_input_tokens": 4}},
        trial_id="trial-1",
    )

    assert measurements == TrialMeasurements(completion_tokens=2, cache_read_tokens=4)


def test_inclusive_cache_falls_back_from_chat_details_to_responses_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    measurements = _live_response_usage_measurements(
        {
            "usage": {
                "input_tokens": 8,
                "output_tokens": 1,
                "prompt_tokens_details": "not-an-object",
                "input_tokens_details": {"cached_tokens": 3},
            }
        },
        trial_id="trial-1",
    )

    assert measurements == TrialMeasurements(prompt_tokens=8, completion_tokens=1, cache_read_tokens=3)
    assert "prompt_tokens_details='not-an-object'" in caplog.text


def test_warn_invalid_live_usage_counts_skips_missing_and_null_values(
    caplog: pytest.LogCaptureFixture,
) -> None:
    usage = {"prompt_tokens": 8, "completion_tokens": None}

    _warn_invalid_live_usage_counts("trial-1", usage)

    assert caplog.text == ""
    assert usage == {"prompt_tokens": 8, "completion_tokens": None}


def test_warn_invalid_live_usage_counts_logs_malformed_fields(caplog: pytest.LogCaptureFixture) -> None:
    _warn_invalid_live_usage_counts(
        "trial-1",
        {
            "prompt_tokens": True,
            "prompt_tokens_details": [1],
            "input_tokens_details": {"cached_tokens": -1},
        },
    )

    assert "prompt_tokens=True" in caplog.text
    assert "prompt_tokens_details=[1]" in caplog.text
    assert "input_tokens_details.cached_tokens=-1" in caplog.text


def test_generated_run_ids_are_unique_within_the_same_second() -> None:
    with patch("nhx_evals_sdk.agent_eval.evaluator.datetime") as mock_datetime:
        mock_datetime.now.return_value.strftime.return_value = "20260628120000"

        first = _new_run_id()
        second = _new_run_id()

    assert first != second
    assert first.startswith("agent-eval-20260628120000-")


def test_metric_row_exposes_reference_but_task_row_hides_it() -> None:
    # ``reference`` is grader-only held-out ground truth: metrics must see it, the agent (via the
    # generation ``_task_row``) must not.
    task = AgentEvalTask(
        id="task-1",
        intent="Fix the bug.",
        inputs={"instruction": "Fix calculator.py."},
        reference={"test_calculator.py": "def test_add(): assert add(2, 3) == 5"},
    )
    trial = _candidate_trial()

    metric_row = _metric_row(task, trial)
    assert metric_row["reference"] == {"test_calculator.py": "def test_add(): assert add(2, 3) == 5"}

    task_row = _task_row(task)
    assert "reference" not in task_row


def test_metric_row_keeps_measurements_separate_from_trial_metadata() -> None:
    task = AgentEvalTask(id="task-1", intent="Fix it.", inputs={})
    trial = AgentEvalTrial(
        id="trial-1",
        task_id=task.id,
        status=AgentEvalTrialStatus.PARTIAL,
        output=None,
        measurements=TrialMeasurements(prompt_tokens=8, completion_tokens=2, runtime_sec=1.5),
        metadata={"prompt_tokens": 999, "provenance": "kept"},
    )

    assert _trial_sample(trial) == {}
    row = _metric_row(task, trial)
    assert row["trial"]["measurements"] == trial.measurements.model_dump(mode="json")
    assert row["trial"]["metadata"] == {"prompt_tokens": 999, "provenance": "kept"}
    assert trial.metadata == {"prompt_tokens": 999, "provenance": "kept"}


def test_metric_row_measurements_dump_does_not_alias_durable_trial_state() -> None:
    trial = AgentEvalTrial(
        id="trial-1",
        task_id="task-1",
        status=AgentEvalTrialStatus.PARTIAL,
        measurements=TrialMeasurements(prompt_tokens=8, completion_tokens=2),
    )
    original = trial.measurements.model_copy()

    row = _metric_row(AgentEvalTask(id="task-1", intent="Fix it.", inputs={}), trial)
    row["trial"]["measurements"]["prompt_tokens"] = -1

    assert trial.measurements == original


def test_metric_row_metadata_does_not_alias_durable_trial_state() -> None:
    trial = AgentEvalTrial(
        id="trial-1",
        task_id="task-1",
        status=AgentEvalTrialStatus.PARTIAL,
        metadata={"provenance": "kept"},
    )

    row = _metric_row(AgentEvalTask(id="task-1", intent="Fix it.", inputs={}), trial)
    row["trial"]["metadata"]["provenance"] = "changed"

    assert trial.metadata == {"provenance": "kept"}


class _ConstantMetric:
    @property
    def type(self) -> str:
        return "constant_metric"

    def output_spec(self) -> list[MetricOutputSpec]:
        return [MetricOutputSpec.continuous_score("score")]

    async def compute_scores(self, input: MetricInput) -> MetricResult:
        return MetricResult(outputs=[MetricOutput(name="score", value=0.75)])


class _MeasurementCaptureMetric(_ConstantMetric):
    def __init__(self) -> None:
        self.input: MetricInput | None = None

    async def compute_scores(self, input: MetricInput) -> MetricResult:
        self.input = input
        return await super().compute_scores(input)


class _EvidenceMetric:
    def __init__(self) -> None:
        self.inputs: list[MetricInput] = []

    @property
    def type(self) -> str:
        return "evidence_metric"

    def output_spec(self) -> list[MetricOutputSpec]:
        return [MetricOutputSpec.continuous_score("score")]

    async def compute_scores(self, input: MetricInput) -> MetricResult:
        self.inputs.append(input)
        return MetricResult(outputs=[MetricOutput(name="score", value=1.0)])


class _OtherMetric:
    @property
    def type(self) -> str:
        return "other_metric"

    def output_spec(self) -> list[MetricOutputSpec]:
        return [MetricOutputSpec.continuous_score("quality")]

    async def compute_scores(self, input: MetricInput) -> MetricResult:
        return MetricResult(outputs=[MetricOutput(name="quality", value=0.25)])


class _FailingMetric:
    @property
    def type(self) -> str:
        return "failing_metric"

    def output_spec(self) -> list[MetricOutputSpec]:
        return [MetricOutputSpec.continuous_score("score")]

    async def compute_scores(self, input: MetricInput) -> MetricResult:
        raise RuntimeError("missing final_state evidence")


class _DiagnosticMetric:
    @property
    def type(self) -> str:
        return "diagnostic_metric"

    def output_spec(self) -> list[MetricOutputSpec]:
        return [MetricOutputSpec.continuous_score("score")]

    async def compute_scores(self, input: MetricInput) -> MetricResult:
        return MetricResult(
            outputs=[MetricOutput(name="score", value=0.5)],
            diagnostics=[
                MetricDiagnostic(message="criterion C-001 passed", details={"verdict": "pass", "id": "C-001"})
            ],
        )


def _task(metric: Any | None = None, *, task_id: str = "task-1") -> AgentEvalTask:
    return AgentEvalTask(
        id=task_id,
        intent="Answer a professional benchmark prompt.",
        inputs={"instruction": "What is the answer?", "domain": "Finance MBA"},
        metrics=[metric or _ConstantMetric()],
        metadata={"benchmark": "Example", "domain": "Finance MBA"},
    )


def _candidate_trial() -> AgentEvalTrial:
    return AgentEvalTrial(
        id="trial-1",
        task_id="task-1",
        status=AgentEvalTrialStatus.COMPLETED,
        output=AgentOutput(output_text="Candidate answer"),
        metadata={"model_id": "candidate"},
    )


def _task_score(
    run_id: str,
    task_id: str,
    trial_id: str,
    metric_type: str,
    output_name: str,
    output_value: float,
) -> AgentEvalTaskScore:
    return AgentEvalTaskScore(
        id=f"{run_id}:{task_id}:{trial_id}:{metric_type}",
        run_id=run_id,
        task_id=task_id,
        trial_id=trial_id,
        metric_type=metric_type,
        status=AgentEvalScoreStatus.COMPLETED,
        outputs=[MetricOutput(name=output_name, value=output_value)],
    )


class _TaskRunner:
    def __init__(self) -> None:
        self.config: AgentEvalRunConfig | None = None

    def runner_info(self) -> RunnerInfo:
        return RunnerInfo(name="test_runner", kind="runner")

    async def run_tasks(
        self,
        tasks: Sequence[AgentEvalTask],
        config: AgentEvalRunConfig | None = None,
    ) -> list[AgentEvalTrial]:
        self.config = config
        return [
            AgentEvalTrial(
                id=f"{task.id}:runtime",
                task_id=task.id,
                status=AgentEvalTrialStatus.COMPLETED,
                output=AgentOutput(output_text="Runtime answer"),
                metadata={"model_id": "runtime"},
            )
            for task in tasks
        ]


class _FinalizingTaskRunner(_TaskRunner):
    def __init__(self, replacement: Any, events: list[str]) -> None:
        super().__init__()
        self.replacement = replacement
        self.events = events

    async def run_tasks(
        self,
        tasks: Sequence[AgentEvalTask],
        config: AgentEvalRunConfig | None = None,
    ) -> list[AgentEvalTrial]:
        self.events.append("run_tasks")
        return await super().run_tasks(tasks, config)

    def scoring_metrics(
        self,
        task: AgentEvalTask,
        trials: Sequence[AgentEvalTrial],
    ) -> Sequence[Metric]:
        self.events.append(f"finalize:{len(trials)}")
        return [self.replacement]


class _OrderingMetric(_ConstantMetric):
    def __init__(self, events: list[str]) -> None:
        self.events = events

    @property
    def type(self) -> str:
        return "finalized_metric"

    def output_spec(self) -> list[MetricOutputSpec]:
        return [MetricOutputSpec.continuous_score("finalized_score")]

    async def compute_scores(self, input: MetricInput) -> MetricResult:
        self.events.append("score")
        return MetricResult(outputs=[MetricOutput(name="finalized_score", value=0.75)])


class _MutableMetadataBox:
    """Arbitrary mutable metadata leaf with identity-only equality."""

    def __init__(self, value: str) -> None:
        self.value = value


@pytest.mark.asyncio
async def test_target_can_finalize_scoring_tasks_after_trials_and_before_scoring() -> None:
    events: list[str] = []
    metric = _OrderingMetric(events)
    box = _MutableMetadataBox("original")
    task = _task().model_copy(update={"metadata": {"box": box}})

    result = await AgentEvaluator().run(tasks=[task], target=_FinalizingTaskRunner(metric, events))

    assert events == ["run_tasks", "finalize:1", "score"]
    assert result.tasks[0].metrics == [metric]
    assert result.tasks[0].metadata["box"] is box
    assert "finalized_metric.finalized_score" in result.summary.scores.scores_by_name
    assert "constant_metric.score" not in result.summary.scores.scores_by_name


@pytest.mark.asyncio
async def test_non_provider_target_keeps_original_scoring_tasks() -> None:
    task = _task()

    result = await AgentEvaluator().run(tasks=[task], target=_TaskRunner())

    assert result.tasks == [task]


class _DuplicatingTaskRunner(_TaskRunner):
    def scoring_metrics(
        self,
        task: AgentEvalTask,
        trials: Sequence[AgentEvalTrial],
    ) -> Sequence[Metric]:
        return [_ConstantMetric(), _ConstantMetric()]


@pytest.mark.asyncio
async def test_finalized_tasks_are_revalidated_for_duplicate_metric_types() -> None:
    with pytest.raises(ValueError, match="duplicate task metric types"):
        await AgentEvaluator().run(tasks=[_task()], target=_DuplicatingTaskRunner())


@pytest.mark.asyncio
async def test_finalized_tasks_are_revalidated_for_view_references() -> None:
    events: list[str] = []
    task = _task().model_copy(
        update={
            "views": {
                "quality": SemanticView(
                    reducer=SemanticReducer.MEAN,
                    signals=[ViewSignal(metric="constant_metric", output="score")],
                )
            }
        }
    )

    # The replacement metric's type is "finalized_metric", so the view's signal no longer resolves.
    with pytest.raises(ValueError, match="references unknown"):
        await AgentEvaluator().run(tasks=[task], target=_FinalizingTaskRunner(_OrderingMetric(events), events))


class _TrialMovingTaskRunner(_TaskRunner):
    """Breaks the no-mutation convention by reassigning a trial to another task."""

    def scoring_metrics(
        self,
        task: AgentEvalTask,
        trials: Sequence[AgentEvalTrial],
    ) -> Sequence[Metric]:
        if task.id == "a":
            trials[0].task_id = "b"
        return list(task.metrics)


class _TrialSwappingTaskRunner(_TaskRunner):
    """Breaks the no-mutation convention while preserving one trial per task."""

    def __init__(self) -> None:
        super().__init__()
        self.trials_by_original_task: dict[str, AgentEvalTrial] = {}

    async def run_tasks(
        self,
        tasks: Sequence[AgentEvalTask],
        config: AgentEvalRunConfig | None = None,
    ) -> list[AgentEvalTrial]:
        trials = await super().run_tasks(tasks, config)
        self.trials_by_original_task = {trial.task_id: trial for trial in trials}
        return trials

    def scoring_metrics(
        self,
        task: AgentEvalTask,
        trials: Sequence[AgentEvalTrial],
    ) -> Sequence[Metric]:
        if task.id == "a":
            trial_a = self.trials_by_original_task["a"]
            trial_b = self.trials_by_original_task["b"]
            trial_a.task_id, trial_b.task_id = trial_b.task_id, trial_a.task_id
        return list(task.metrics)


@pytest.mark.asyncio
async def test_scoring_rejects_moved_trial_assignment() -> None:
    with pytest.raises(
        ValueError,
        match=r"must not mutate trials \(trial 'a:runtime' task_id 'a' -> 'b'\)",
    ):
        await AgentEvaluator().run(
            tasks=[_task(task_id="a"), _task(task_id="b")],
            target=_TrialMovingTaskRunner(),
        )


@pytest.mark.asyncio
async def test_scoring_rejects_balanced_trial_assignment_swap() -> None:
    with pytest.raises(
        ValueError,
        match=r"must not mutate trials \(trial 'a:runtime' task_id 'a' -> 'b'; trial 'b:runtime' task_id 'b' -> 'a'\)",
    ):
        await AgentEvaluator().run(
            tasks=[_task(task_id="a"), _task(task_id="b")],
            target=_TrialSwappingTaskRunner(),
        )


def test_run_rejects_trials_and_target_together() -> None:
    model = Model(url="https://model.test/v1/chat/completions", name="target", format=ModelFormat.OPEN_AI)

    with pytest.raises(ValueError, match="provide exactly one"):
        AgentEvaluator().run_sync(
            tasks=[_task()],
            trials=[_candidate_trial()],
            target=model,
        )


def test_run_rejects_neither_trials_nor_target() -> None:
    with pytest.raises(ValueError, match="provide exactly one"):
        AgentEvaluator().run_sync(tasks=[_task()])


@pytest.mark.asyncio
async def test_run_writes_nothing_until_persist_is_called(tmp_path: Path) -> None:
    # The point of the change: computing an evaluation and storing one are separate decisions, so a
    # run given a work_dir still leaves it empty until the caller asks for a bundle.
    result = await AgentEvaluator().run(
        tasks=[_task()],
        trials=[_candidate_trial()],
        config=AgentEvalRunConfig(work_dir=tmp_path, parallelism=1),
    )

    assert not (tmp_path / "run.json").exists()
    assert not (tmp_path / "report.html").exists()
    # work_dir comes from the config, so it is known at construction — never patched on afterwards.
    assert result.work_dir == tmp_path

    result.persist()
    assert (tmp_path / "run.json").is_file()


@pytest.mark.asyncio
async def test_scores_imported_trials_with_metric_and_persists_bundle(tmp_path: Path) -> None:
    result = await AgentEvaluator().run(
        tasks=[_task()],
        trials=[_candidate_trial()],
        config=AgentEvalRunConfig(work_dir=tmp_path, parallelism=1),
    )
    # run() no longer writes anything; persisting is the caller's call and defaults to the work_dir.
    location = result.persist()

    assert result.summary.score("constant_metric.score").mean == 0.75
    assert location.output_dir == tmp_path
    assert location.dashboard_path == tmp_path / "report.html"
    assert (tmp_path / "run.json").exists()
    assert (tmp_path / "scores.jsonl").exists()
    assert "run_id" not in json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))

    score_payload = json.loads((tmp_path / "scores.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert score_payload["id"] == f"{result.run_id}:task-1:trial-1:constant_metric"
    assert score_payload["run_id"] == result.run_id
    assert score_payload["status"] == "completed"
    assert score_payload["diagnostics"] == []

    run_payload = json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))
    assert run_payload == {
        "artifacts": {
            "metadata": "metadata.json",
            "scores": "scores.jsonl",
            "summary": "summary.json",
            "tasks": "tasks.jsonl",
            "trials": "trials.jsonl",
        },
        "dashboard_path": str(tmp_path / "report.html"),
        "output_dir": str(tmp_path),
        "run_id": result.run_id,
    }
    assert result.scores[0].metric_type == "constant_metric"
    assert result.scores[0].outputs[0].value == 0.75


@pytest.mark.asyncio
async def test_scores_partial_trials() -> None:
    result = await AgentEvaluator().run(
        tasks=[_task()],
        trials=[
            AgentEvalTrial(
                id="trial-1",
                task_id="task-1",
                status=AgentEvalTrialStatus.PARTIAL,
                output=AgentOutput(output_text="Partial answer"),
            )
        ],
    )

    assert result.summary.score("constant_metric.score").mean == 0.75


@pytest.mark.parametrize(
    ("measurements", "output", "expected_candidate_metadata"),
    [
        pytest.param(
            TrialMeasurements(prompt_tokens=8, completion_tokens=2, runtime_sec=1.5),
            AgentOutput(output_text="answer", response={"answer": 42}, metadata={"shared": "output"}),
            {"provenance": "kept", "shared": "output"},
            id="populated-output",
        ),
        pytest.param(
            TrialMeasurements(),
            None,
            {},
            id="empty-outputless",
        ),
        pytest.param(
            TrialMeasurements(prompt_tokens=0, completion_tokens=0, runtime_sec=0.0, cost_usd=0.0),
            AgentOutput(output_text="zero", metadata={"shared": "output"}),
            {"provenance": "kept", "shared": "output"},
            id="zero-output",
        ),
    ],
)
@pytest.mark.asyncio
async def test_metric_input_uses_only_canonical_trial_measurements(
    measurements: TrialMeasurements,
    output: AgentOutput | None,
    expected_candidate_metadata: dict[str, Any],
) -> None:
    metric = _MeasurementCaptureMetric()
    task = AgentEvalTask(id="task-1", intent="Answer.", inputs={}, metrics=[metric])
    evidence = (
        CandidateEvidence(descriptors={"trace": EvidenceDescriptor(kind="trace", format="json", data={})})
        if output is not None
        else None
    )
    trial = AgentEvalTrial(
        id="trial-1",
        task_id=task.id,
        status=AgentEvalTrialStatus.PARTIAL,
        output=output,
        evidence=evidence,
        measurements=measurements,
        metadata={"provenance": "kept", "shared": "trial"},
    )
    original_trial = trial.model_copy(deep=True)

    result = await AgentEvaluator().run(tasks=[task], trials=[trial])

    assert result.scores[0].status == AgentEvalScoreStatus.COMPLETED
    assert metric.input is not None
    assert metric.input.row.data["trial"]["measurements"] == trial.measurements.model_dump(mode="json")
    assert metric.input.row.data["trial"]["metadata"] == trial.metadata
    assert metric.input.candidate.metadata == expected_candidate_metadata
    assert metric.input.candidate.output_text == (output.output_text if output is not None else None)
    assert metric.input.candidate.response == (output.response if output is not None else None)
    assert metric.input.candidate.evidence == evidence
    assert trial == original_trial


@pytest.mark.asyncio
async def test_measurement_named_metadata_remains_opaque_in_metric_input() -> None:
    metric = _MeasurementCaptureMetric()
    task = AgentEvalTask(id="task-1", intent="Answer.", inputs={}, metrics=[metric])
    trial = AgentEvalTrial(
        id="trial-1",
        task_id=task.id,
        status=AgentEvalTrialStatus.PARTIAL,
        output=AgentOutput(output_text="answer"),
        measurements=TrialMeasurements(prompt_tokens=8),
        metadata={"prompt_tokens": 999},
    )

    await AgentEvaluator().run(tasks=[task], trials=[trial])

    assert metric.input is not None
    assert metric.input.candidate.metadata["prompt_tokens"] == 999
    assert metric.input.row.data["trial"]["metadata"]["prompt_tokens"] == 999
    assert metric.input.row.data["trial"]["measurements"]["prompt_tokens"] == 8


@pytest.mark.asyncio
async def test_run_revalidates_model_copy_corrupted_measurements_before_scoring() -> None:
    metric = _MeasurementCaptureMetric()
    task = AgentEvalTask(id="task-1", intent="Answer.", inputs={}, metrics=[metric])
    trial = AgentEvalTrial(
        id="trial-1",
        task_id=task.id,
        status=AgentEvalTrialStatus.PARTIAL,
        measurements=TrialMeasurements(prompt_tokens=8, completion_tokens=2),
    )
    corrupted_measurements = trial.measurements.model_copy(update={"prompt_tokens": -1})
    corrupted_trial = trial.model_copy(update={"measurements": corrupted_measurements})

    with pytest.raises(ValidationError):
        await AgentEvaluator().run(tasks=[task], trials=[corrupted_trial])

    assert metric.input is None


@pytest.mark.asyncio
async def test_run_uses_revalidated_model_copy_measurements_when_scoring() -> None:
    metric = _MeasurementCaptureMetric()
    task = AgentEvalTask(id="task-1", intent="Answer.", inputs={}, metrics=[metric])
    trial = AgentEvalTrial(
        id="trial-1",
        task_id=task.id,
        status=AgentEvalTrialStatus.PARTIAL,
    ).model_copy(update={"measurements": {"prompt_tokens": 8, "completion_tokens": 2}})

    result = await AgentEvaluator().run(tasks=[task], trials=[trial])

    assert result.scores[0].status == AgentEvalScoreStatus.COMPLETED
    assert metric.input is not None
    assert metric.input.row.data["trial"]["measurements"] == TrialMeasurements(
        prompt_tokens=8, completion_tokens=2
    ).model_dump(mode="json")
    assert result.trials[0].measurements == TrialMeasurements(prompt_tokens=8, completion_tokens=2)


@pytest.mark.asyncio
async def test_target_runtime_produces_trials_before_scoring() -> None:
    runtime = _TaskRunner()
    result = await AgentEvaluator().run(
        tasks=[_task()],
        target=runtime,
    )

    assert result.trials[0].id == "task-1:runtime"
    assert runtime.config is not None
    assert runtime.config.run_id == result.run_id
    assert result.summary.score("constant_metric.score").mean == 0.75


@pytest.mark.asyncio
async def test_live_model_generation_with_mocked_inference() -> None:
    async def fake_model_inference(
        model: Model,
        request: dict[str, Any],
        max_retries: int | None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del model, max_retries, kwargs
        assert request["messages"][0]["content"] == "What is the answer?"
        assert "prompt" not in request
        return {
            "choices": [{"message": {"role": "assistant", "content": "Generated model answer"}}],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "prompt_tokens_details": {"cached_tokens": 3},
            },
        }

    model = Model(url="https://model.test/v1/chat/completions", name="target-model", format=ModelFormat.OPEN_AI)
    result = await AgentEvaluator(inference_fn=fake_model_inference).run(
        tasks=[_task()],
        target=model,
        config=AgentEvalRunConfig(params=RunConfigOnlineModel(parallelism=1)),
    )

    assert result.trials[0].metadata["model_id"] == "target-model"
    assert result.trials[0].output is not None
    assert result.trials[0].output.output_text == "Generated model answer"
    measurements = result.trials[0].measurements
    assert measurements.runtime_sec is not None
    assert measurements == TrialMeasurements(
        prompt_tokens=10,
        completion_tokens=2,
        cache_read_tokens=3,
        runtime_sec=measurements.runtime_sec,
    )
    assert result.summary.score("constant_metric.score").mean == 0.75


@pytest.mark.asyncio
async def test_live_model_generation_preserves_reasoning_content_fallback() -> None:
    async def inference_fn(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"choices": [{"message": {"content": None, "reasoning_content": "reasoned answer"}}]}

    result = await AgentEvaluator(inference_fn=inference_fn).run(
        tasks=[_task()],
        target=Model(url="https://model.test/v1/chat/completions", name="target-model"),
        config=AgentEvalRunConfig(params=RunConfigOnlineModel(ignore_request_failure=True)),
    )
    assert result.trials[0].output is not None
    assert result.trials[0].output.output_text == "reasoned answer"


@pytest.mark.asyncio
async def test_live_model_generation_without_fallback_text_is_a_budget_error() -> None:
    async def inference_fn(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"choices": [{"message": {"content": None, "reasoning": "thought"}, "finish_reason": "length"}]}

    evaluator = AgentEvaluator(inference_fn=inference_fn)
    target = Model(url="https://model.test/v1/chat/completions", name="target-model")
    result = await evaluator.run(
        tasks=[_task()],
        target=target,
        config=AgentEvalRunConfig(params=RunConfigOnlineModel(ignore_request_failure=True)),
    )
    trial = result.trials[0]
    assert trial.status is AgentEvalTrialStatus.FAILED
    assert trial.error and trial.error.message and "max_tokens" in trial.error.message
    assert result.scores[0].status is AgentEvalScoreStatus.FAILED

    with pytest.raises(EvaluationError, match="max_tokens") as error:
        await evaluator.run(tasks=[_task()], target=target)
    assert error.value.phase is EvaluationPhase.SAMPLE_GENERATION
    assert isinstance(error.value.__cause__, TokenBudgetExhaustedError)


_REJECT_FALLBACK = {"allow_reasoning_fallback": False}


async def _run_live_message(
    message: dict[str, Any], *, agent: bool = False, finish_reason: str = "stop", **params: Any
) -> tuple[AgentEvalResult, _MeasurementCaptureMetric]:
    """Evaluate one task whose target answers with ``message``."""
    response = {
        "choices": [{"message": message, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 512, "note": "PRIVATE"},
    }

    async def inference_fn(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return response

    metric = _MeasurementCaptureMetric()
    target = (
        NemoAgentToolkitAgent(url="https://agent.test", name="target", format=AgentFormat.NEMO_AGENT_TOOLKIT)
        if agent
        else Model(url="https://model.test/v1/chat/completions", name="target")
    )
    result = await AgentEvaluator(inference_fn=inference_fn).run(
        tasks=[AgentEvalTask(id="task-1", intent="Answer.", inputs={"instruction": "Q?"}, metrics=[metric])],
        target=target,
        config=AgentEvalRunConfig(params=RunConfigOnlineModel(**params)),
    )
    return result, metric


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", [False, True])
@pytest.mark.parametrize("params", [{}, _REJECT_FALLBACK])
async def test_final_text_is_scored_in_both_fallback_modes(caplog, params: dict[str, Any], agent: bool) -> None:
    message = {"content": "final answer", "reasoning_content": "PRIVATE"}
    result, metric = await _run_live_message(message, agent=agent, **params)

    assert result.trials[0].status is AgentEvalTrialStatus.COMPLETED
    assert metric.input is not None and metric.input.candidate.output_text == "final answer"
    assert "final answer" not in caplog.text and "no final answer" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", [False, True])
@pytest.mark.parametrize("params", [{}, _REJECT_FALLBACK])
async def test_blank_reasoning_is_never_the_output(caplog, params: dict[str, Any], agent: bool) -> None:
    # There is no fallback to use or reject, so both modes keep the empty trial.
    result, metric = await _run_live_message({"content": None, "reasoning_content": "  "}, agent=agent, **params)

    assert result.trials[0].status is AgentEvalTrialStatus.COMPLETED
    assert metric.input is not None and metric.input.candidate.output_text is None
    assert "no final answer" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", [False, True])
async def test_reasoning_fallback_is_scored_with_a_warning_by_default(caplog, agent: bool) -> None:
    result, metric = await _run_live_message({"content": " ", "reasoning_content": "PRIVATE"}, agent=agent)

    assert result.trials[0].status is AgentEvalTrialStatus.COMPLETED
    assert metric.input is not None and metric.input.candidate.output_text == "PRIVATE"
    warnings = [message for message in caplog.messages if "no final answer" in message]
    assert len(warnings) == 1 and "task-1:target" in warnings[0]
    assert "PRIVATE" not in caplog.text


@pytest.mark.asyncio
async def test_default_token_budget_failure_keeps_token_usage() -> None:
    result, _ = await _run_live_message({"content": None}, finish_reason="length", ignore_request_failure=True)

    trial = result.trials[0]
    assert trial.status is AgentEvalTrialStatus.FAILED and trial.output is None
    assert (trial.measurements.prompt_tokens, trial.measurements.completion_tokens) == (10, 512)


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", [False, True])
@pytest.mark.parametrize("params", [{}, _REJECT_FALLBACK])
async def test_text_parts_are_scored_as_the_final_answer(caplog, params: dict[str, Any], agent: bool) -> None:
    parts = [{"type": "text", "text": "Par"}, {"type": "image_url", "image_url": {}}, {"type": "text", "text": "is"}]
    result, metric = await _run_live_message({"content": parts, "reasoning_content": "PRIVATE"}, agent=agent, **params)

    assert result.trials[0].status is AgentEvalTrialStatus.COMPLETED
    assert metric.input is not None and metric.input.candidate.output_text == "Paris"
    assert "no final answer" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", [False, True])
async def test_blank_text_parts_are_not_a_final_answer(agent: bool) -> None:
    message = {"content": [{"type": "text", "text": " "}], "reasoning_content": "thought"}

    result, metric = await _run_live_message(message, agent=agent)
    assert metric.input is not None and metric.input.candidate.output_text == "thought"

    with pytest.raises(EvaluationError, match="task-1:target"):
        await _run_live_message(message, agent=agent, allow_reasoning_fallback=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, _REJECT_FALLBACK])
@pytest.mark.parametrize("as_parts", [False, True])
async def test_inline_reasoning_is_removed_from_text_parts(as_parts: bool, params: dict[str, Any]) -> None:
    text = "<think>PRIVATE</think>Paris"
    content = [{"type": "text", "text": "<think>PRIVATE</th"}, {"type": "text", "text": "ink>Paris"}]
    _, metric = await _run_live_message(
        {"content": content if as_parts else text}, reasoning=ReasoningParams(end_token="</think>"), **params
    )

    assert metric.input is not None and metric.input.candidate.output_text == "Paris"


@pytest.mark.asyncio
@pytest.mark.parametrize("as_parts", [False, True])
@pytest.mark.parametrize(("text", "finish_reason"), [("<think>PRIVATE</think>", "stop"), ("<think>PRIVATE", "length")])
async def test_inline_reasoning_in_text_parts_can_be_rejected(text: str, finish_reason: str, as_parts: bool) -> None:
    result, metric = await _run_live_message(
        {"content": [{"type": "text", "text": text}] if as_parts else text},
        finish_reason=finish_reason,
        reasoning=ReasoningParams(end_token="</think>"),
        ignore_request_failure=True,
        allow_reasoning_fallback=False,
    )

    trial = result.trials[0]
    assert trial.status is AgentEvalTrialStatus.FAILED and trial.output is None
    assert metric.input is None
    assert "PRIVATE" not in trial.model_dump_json()


_IMAGE_PART = {"type": "image_url", "image_url": {"url": "https://image.test/a.png"}}


def _text_part(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "stored"),
    [
        pytest.param([_IMAGE_PART, _text_part("Paris")], [_IMAGE_PART, _text_part("Paris")], id="no-reasoning"),
        pytest.param(
            [_IMAGE_PART, _text_part("<think>thought</think>Paris")],
            [_IMAGE_PART, _text_part("Paris")],
            id="image-first",
        ),
        pytest.param(
            [_text_part("<think>thought</think>Par"), _IMAGE_PART, _text_part("is"), _IMAGE_PART],
            [_text_part("Par"), _IMAGE_PART, _text_part("is"), _IMAGE_PART],
            id="interleaved",
        ),
        pytest.param(
            [_text_part("<think>thought</th"), _IMAGE_PART, _text_part("ink>Paris")],
            [_IMAGE_PART, _text_part("Paris")],
            id="split-end-token",
        ),
    ],
)
async def test_removing_inline_reasoning_keeps_other_parts(
    content: list[dict[str, Any]], stored: list[dict[str, Any]]
) -> None:
    result, metric = await _run_live_message(
        {"content": content},
        reasoning=ReasoningParams(end_token="</think>"),
        allow_reasoning_fallback=False,
    )

    assert metric.input is not None and metric.input.candidate.output_text == "Paris"
    output = result.trials[0].output
    assert output is not None
    response: Any = output.response
    assert response["choices"][0]["message"]["content"] == stored


@pytest.mark.asyncio
async def test_inline_reasoning_next_to_another_part_can_be_rejected() -> None:
    with pytest.raises(EvaluationError, match="task-1:target"):
        await _run_live_message(
            {"content": [{"type": "text", "text": "<think>thought</think>"}, _IMAGE_PART]},
            reasoning=ReasoningParams(end_token="</think>"),
            allow_reasoning_fallback=False,
        )


@pytest.mark.asyncio
async def test_empty_text_part_at_the_length_limit_is_a_budget_error() -> None:
    with pytest.raises(EvaluationError) as error:
        await _run_live_message(
            {"content": [{"type": "text", "text": ""}]},
            finish_reason="length",
            reasoning=ReasoningParams(end_token="</think>"),
        )
    assert isinstance(error.value.__cause__, TokenBudgetExhaustedError)


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, _REJECT_FALLBACK])
async def test_text_parts_from_an_agent_invocation_are_scored(params: dict[str, Any]) -> None:
    async def inference_fn(*args: Any, **kwargs: Any) -> AgentInvocationResult:
        message = {"content": [{"type": "text", "text": "Paris"}], "reasoning_content": "thought"}
        return AgentInvocationResult(
            status=AgentInvocationStatus.COMPLETED, response={"choices": [{"message": message}]}
        )

    result = await AgentEvaluator(inference_fn=inference_fn).run(
        tasks=[_task()],
        target=NemoAgentToolkitAgent(url="https://agent.test", name="target", format=AgentFormat.NEMO_AGENT_TOOLKIT),
        config=AgentEvalRunConfig(params=RunConfigOnline(**params)),
    )

    output = result.trials[0].output
    assert output is not None and output.output_text == "Paris"


# The token budget check passes the last two model responses through, so the evaluator must reject them itself.
_REJECTED_RESPONSES = [
    pytest.param(False, {}, "stop", "TokenBudgetExhaustedError", id="model"),
    pytest.param(True, {}, "stop", "MissingFinalAnswerError", id="agent"),
    pytest.param(False, {"tool_calls": [{"id": "call-1"}]}, "tool_calls", "MissingFinalAnswerError", id="tool-call"),
    pytest.param(False, {}, "content_filter", "MissingFinalAnswerError", id="content-filter"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("agent", "extra", "finish_reason", "error_type"), _REJECTED_RESPONSES)
async def test_rejected_reasoning_fails_the_trial_without_scoring(
    caplog, agent: bool, extra: dict[str, Any], finish_reason: str, error_type: str
) -> None:
    result, metric = await _run_live_message(
        {"content": None, "reasoning_content": "PRIVATE", **extra},
        agent=agent,
        finish_reason=finish_reason,
        ignore_request_failure=True,
        **_REJECT_FALLBACK,
    )

    trial = result.trials[0]
    assert trial.status is AgentEvalTrialStatus.FAILED
    assert trial.output is None
    assert trial.error is not None and trial.error.type == error_type
    # The target did the work, so its token counts still reach the results.
    assert trial.measurements.prompt_tokens == 10
    assert trial.measurements.completion_tokens == 512
    assert trial.measurements.runtime_sec is not None
    assert metric.input is None
    assert result.scores[0].status is AgentEvalScoreStatus.FAILED
    warnings = [message for message in caplog.messages if "no final answer" in message]
    assert len(warnings) == 1 and "task-1:target" in warnings[0]
    assert "PRIVATE" not in caplog.text
    assert "PRIVATE" not in trial.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize(("agent", "extra", "finish_reason", "error_type"), _REJECTED_RESPONSES)
async def test_rejected_reasoning_aborts_a_strict_run(
    agent: bool, extra: dict[str, Any], finish_reason: str, error_type: str
) -> None:
    with pytest.raises(EvaluationError, match="task-1:target") as error:
        await _run_live_message(
            {"content": None, "reasoning_content": "PRIVATE", **extra},
            agent=agent,
            finish_reason=finish_reason,
            **_REJECT_FALLBACK,
        )

    assert error.value.phase is EvaluationPhase.SAMPLE_GENERATION
    assert type(error.value.__cause__).__name__ == error_type
    assert "PRIVATE" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("ignore_request_failure", [False, True])
@pytest.mark.parametrize(("agent", "extra", "finish_reason", "error_type"), _REJECTED_RESPONSES)
async def test_rejected_reasoning_without_a_content_key_is_not_exposed(
    caplog, agent: bool, extra: dict[str, Any], finish_reason: str, error_type: str, ignore_request_failure: bool
) -> None:
    async def run() -> AgentEvalResult:
        result, metric = await _run_live_message(
            {"reasoning_content": "PRIVATE", **extra},
            agent=agent,
            finish_reason=finish_reason,
            ignore_request_failure=ignore_request_failure,
            **_REJECT_FALLBACK,
        )
        assert metric.input is None
        return result

    if ignore_request_failure:
        trial = (await run()).trials[0]
        assert trial.status is AgentEvalTrialStatus.FAILED
        assert trial.error is not None and trial.error.type == error_type
        assert "PRIVATE" not in trial.model_dump_json()
        warnings = [message for message in caplog.messages if "no final answer" in message]
        assert len(warnings) == 1 and "task-1:target" in warnings[0]
    else:
        with pytest.raises(EvaluationError, match="task-1:target") as error:
            await run()
        assert type(error.value.__cause__).__name__ == error_type
        assert "PRIVATE" not in str(error.value)
    assert "PRIVATE" not in caplog.text


@pytest.mark.asyncio
async def test_rejecting_reasoning_keeps_the_evidence_of_a_failed_invocation() -> None:
    async def inference_fn(*args: Any, **kwargs: Any) -> AgentInvocationResult:
        return AgentInvocationResult(
            status=AgentInvocationStatus.FAILED,
            response={"choices": [{"message": {"content": None, "reasoning_content": "thought"}}]},
            evidence=CandidateEvidence(descriptors={"raw_stream": EvidenceDescriptor(kind="agent_stream", data="x")}),
        )

    # Strict mode: the invocation's own failure is recorded as before and does not abort the run.
    result = await AgentEvaluator(inference_fn=inference_fn).run(
        tasks=[_task()],
        target=NemoAgentToolkitAgent(url="https://agent.test", name="target", format=AgentFormat.NEMO_AGENT_TOOLKIT),
        config=AgentEvalRunConfig(params=RunConfigOnline(allow_reasoning_fallback=False)),
    )

    trial = result.trials[0]
    assert trial.status is AgentEvalTrialStatus.FAILED
    assert trial.output is not None and trial.output.output_text is None
    assert trial.evidence is not None and trial.evidence.require("raw_stream").data == "x"


@pytest.mark.asyncio
async def test_live_model_generation_completions_endpoint_prompts_with_instruction() -> None:
    # A bare /v1/completions endpoint uses the `{"prompt": ...}` request shape; the task instruction
    # is rendered into that wire field (there is no chat `messages` wrapper).
    async def fake_model_inference(
        model: Model,
        request: dict[str, Any],
        max_retries: int | None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del model, max_retries, kwargs
        assert request["prompt"] == "Use the task instruction."
        assert "messages" not in request
        return {"choices": [{"text": "Generated model answer"}]}

    task = AgentEvalTask(
        id="task-1",
        intent="Answer the instruction.",
        inputs={"instruction": "Use the task instruction."},
        metrics=[_ConstantMetric()],
    )
    model = Model(url="https://model.test/v1/completions", name="target-model", format=ModelFormat.OPEN_AI)

    await AgentEvaluator(inference_fn=fake_model_inference).run(
        tasks=[task],
        target=model,
        config=AgentEvalRunConfig(params=RunConfigOnlineModel(parallelism=1)),
    )


@pytest.mark.asyncio
async def test_metric_failure_records_failed_score_and_does_not_stop_other_metrics() -> None:
    task = _task(metric=_FailingMetric())
    other_task = AgentEvalTask(
        id="task-2",
        intent="Answer another prompt.",
        inputs={"instruction": "Another question?"},
        metrics=[_OtherMetric()],
    )
    trials = [
        _candidate_trial(),
        AgentEvalTrial(
            id="trial-2",
            task_id="task-2",
            status=AgentEvalTrialStatus.COMPLETED,
            output=AgentOutput(output_text="Other answer"),
        ),
    ]

    result = await AgentEvaluator().run(tasks=[task, other_task], trials=trials)

    failed = next(item for item in result.scores if item.metric_type == "failing_metric")
    completed = next(item for item in result.scores if item.metric_type == "other_metric")
    assert failed.status.value == "failed"
    assert failed.outputs == []
    assert failed.diagnostics[0].message == "missing final_state evidence"
    assert completed.status.value == "completed"
    assert completed.outputs[0].value == 0.25
    assert result.summary.metric_coverage["failing_metric"]["score"].failed == 1
    assert result.summary.metric_coverage["other_metric"]["quality"].scored == 1


@pytest.mark.asyncio
async def test_success_metric_diagnostics_are_persisted() -> None:
    # A successful metric's own diagnostics (e.g. per-criterion judge verdicts) must reach the score:
    # previously only the failure path recorded diagnostics and the success path dropped them.
    result = await AgentEvaluator().run(tasks=[_task(_DiagnosticMetric())], trials=[_candidate_trial()])

    (score,) = result.scores
    assert score.status.value == "completed"
    (diagnostic,) = score.diagnostics
    assert diagnostic.severity == AgentEvalDiagnosticSeverity.INFO
    assert diagnostic.message == "criterion C-001 passed"
    assert diagnostic.source == "diagnostic_metric"
    assert diagnostic.details == {"verdict": "pass", "id": "C-001"}


@pytest.mark.asyncio
async def test_ignored_judge_budget_error_preserves_sibling_agent_score() -> None:
    class WrappedJudge(_ConstantMetric):
        async def compute_scores(self, input: MetricInput) -> MetricResult:
            raise ValueError("PRIVATE wrapper") from TokenBudgetExhaustedError("increase max_tokens")

    task = _task(WrappedJudge())
    task.metrics.append(_OtherMetric())
    result = await AgentEvaluator().run(
        tasks=[task],
        trials=[_candidate_trial()],
        config=AgentEvalRunConfig(params=RunConfigOnlineModel(ignore_request_failure=True)),
    )
    failed, sibling = result.scores
    assert failed.status is AgentEvalScoreStatus.FAILED
    assert "increase max_tokens" in failed.diagnostics[0].message
    assert "PRIVATE" not in str(failed.diagnostics)
    assert sibling.status is AgentEvalScoreStatus.COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_fast", [False, True])
async def test_judge_budget_error_aborts_agent_scoring(fail_fast: bool) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class BlockedMetric(_OtherMetric):
        async def compute_scores(self, input: MetricInput) -> MetricResult:
            started.set()
            try:
                await asyncio.wait_for(asyncio.Event().wait(), timeout=5)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            pytest.fail("Expected scoring to be cancelled")

    class WrappedJudge(_ConstantMetric):
        async def compute_scores(self, input: MetricInput) -> MetricResult:
            await asyncio.wait_for(started.wait(), timeout=3)
            raise ValueError("wrapper") from TokenBudgetExhaustedError("increase max_tokens")

    task = _task(WrappedJudge())
    task.metrics.append(BlockedMetric())
    with pytest.raises(EvaluationError, match="increase max_tokens") as error:
        await AgentEvaluator().run(
            tasks=[task],
            trials=[_candidate_trial()],
            config=AgentEvalRunConfig(fail_fast=fail_fast, parallelism=2),
        )
    assert cancelled.is_set()
    assert error.value.phase is EvaluationPhase.METRIC_SCORING
    assert error.value.index == 0
    assert error.value.metric_key == "constant_metric"
    assert isinstance(error.value.__cause__, TokenBudgetExhaustedError)


@pytest.mark.asyncio
async def test_metric_failure_can_fail_fast_for_development() -> None:
    with pytest.raises(RuntimeError, match="missing final_state evidence"):
        await AgentEvaluator().run(
            tasks=[_task(metric=_FailingMetric())],
            trials=[_candidate_trial()],
            config=AgentEvalRunConfig(fail_fast=True),
        )


@pytest.mark.asyncio
async def test_cancelled_agent_scorer_releases_sibling(mocker) -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def score(*, trial, **kwargs):
        if trial.id == "cancelled":
            await started.wait()
            raise asyncio.CancelledError
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    mocker.patch("nhx_evals_sdk.agent_eval.evaluator._score_metric", side_effect=score)
    trial = _candidate_trial()
    with pytest.raises(RuntimeError, match="pipeline worker was cancelled unexpectedly"):
        await AgentEvaluator().run(tasks=[_task()], trials=[trial, trial.model_copy(update={"id": "cancelled"})])
    assert stopped.is_set()


def test_summary_reports_coverage_and_merges_views_into_scores() -> None:
    task = AgentEvalTask(
        id="task-1",
        intent="Answer a prompt.",
        inputs={"instruction": "Question?"},
        metrics=[_ConstantMetric(), _OtherMetric()],
        views={
            "outcome_correctness": SemanticView(
                reducer=SemanticReducer.MEAN,
                signals=[
                    ViewSignal(metric="constant_metric", output="score"),
                    ViewSignal(metric="other_metric", output="quality"),
                ],
            )
        },
    )
    scores = [
        _task_score("run-1", "task-1", "trial-1", "constant_metric", "score", 1.0),
        _task_score("run-1", "task-1", "trial-1", "other_metric", "quality", 0.0),
    ]

    summary = AgentEvalSummary.from_scores(scores, tasks=[task])

    assert summary.score("constant_metric.score").mean == 1.0
    assert summary.score("other_metric.quality").mean == 0.0
    assert summary.score("view.outcome_correctness").mean == 0.5
    assert summary.metric_coverage["constant_metric"]["score"].total == 1
    assert summary.metric_coverage["constant_metric"]["score"].scored == 1


class _BooleanCheckMetric:
    @property
    def type(self) -> str:
        return "check_metric"

    def output_spec(self) -> list[MetricOutputSpec]:
        return [MetricOutputSpec.boolean("passed")]

    async def compute_scores(self, input: MetricInput) -> MetricResult:  # pragma: no cover
        raise NotImplementedError


@pytest.mark.parametrize("wrap", [False, True], ids=["bool", "boolean_value"])
def test_summary_aggregates_boolean_outputs_as_pass_rates(wrap: bool) -> None:
    # A boolean output is a pass/fail flag. Its per-output aggregate must count every scored trial and
    # report the pass rate, agreeing with the pass@1 and semantic view computed from the same values.
    task = AgentEvalTask(
        id="task-1",
        intent="Answer a prompt.",
        inputs={"instruction": "Question?"},
        metrics=[_BooleanCheckMetric()],
        views={
            "passed": SemanticView(
                reducer=SemanticReducer.SINGLE,
                signals=[ViewSignal(metric="check_metric", output="passed")],
            )
        },
    )
    flags = [True, False, True, True]
    scores = [
        AgentEvalTaskScore(
            id=f"run-1:task-1:trial-{index}:check_metric",
            run_id="run-1",
            task_id="task-1",
            trial_id=f"trial-{index}",
            metric_type="check_metric",
            status=AgentEvalScoreStatus.COMPLETED,
            outputs=[MetricOutput(name="passed", value=BooleanValue(flag) if wrap else flag)],
        )
        for index, flag in enumerate(flags)
    ]

    summary = AgentEvalSummary.from_scores(scores, tasks=[task])

    passed = summary.score("check_metric.passed")
    assert (passed.count, passed.nan_count, passed.mean, passed.min, passed.max) == (4, 0, 0.75, 0.0, 1.0)
    assert summary.score("check_metric.passed.pass@1").mean == passed.mean
    assert summary.score("view.passed").mean == passed.mean


@pytest.mark.asyncio
async def test_live_agent_generation_preserves_trace_evidence_for_metrics() -> None:
    metric = _EvidenceMetric()

    async def fake_agent_inference(
        agent: Agent,
        request: dict[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        del agent, kwargs
        # A generic HTTP agent receives the task row directly — no chat/completions wrapper — so its
        # `body` template can reference task inputs such as `{{ instruction }}`.
        assert "messages" not in request
        assert request["instruction"] == "What is the answer?"
        return {
            "choices": [{"message": {"role": "assistant", "content": "Generated agent answer"}}],
            "trajectory": [{"tool": "search", "line": 3}],
            "usage": {
                "input_tokens": 5,
                "output_tokens": 2,
                "cache_creation_input_tokens": 1,
                "cache_read_input_tokens": 4,
            },
        }

    agent = GenericAgent(
        url="https://agent.test",
        name="target-agent",
        format=AgentFormat.GENERIC,
        body={"input": "{{ instruction }}"},
        response_path="$.answer",
    )
    result = await AgentEvaluator(inference_fn=fake_agent_inference).run(
        tasks=[_task(metric)],
        target=agent,
        config=AgentEvalRunConfig(params=RunConfigOnline(parallelism=1)),
    )

    assert result.trials[0].evidence is not None
    assert result.trials[0].evidence.require("trace").kind == "trace"
    assert result.trials[0].output is not None
    assert result.trials[0].output.output_text == "Generated agent answer"
    measurements = result.trials[0].measurements
    assert measurements.runtime_sec is not None
    assert measurements == TrialMeasurements(
        prompt_tokens=10,
        completion_tokens=2,
        cache_creation_tokens=1,
        cache_read_tokens=4,
        runtime_sec=measurements.runtime_sec,
    )
    assert metric.inputs[0].candidate.evidence == result.trials[0].evidence


@pytest.mark.asyncio
async def test_trial_headers_reach_each_agent_trials_request_over_the_defaults() -> None:
    """Each agent trial gets its own headers, replacing a default of the same name in any case."""
    sent: list[dict[str, str]] = []

    async def fake_agent_inference(
        agent: Agent, request: dict[str, Any], default_headers: dict[str, str] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        del agent, request, kwargs
        sent.append(default_headers or {})
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    def trial_headers(*, task_id: str, trial_id: str) -> dict[str, str]:
        return {"X-Task": task_id, "X-Trial": trial_id}

    result = await AgentEvaluator(
        inference_fn=fake_agent_inference,
        default_headers={"X-Shared": "all", "X-TRIAL": "default"},
        trial_headers=trial_headers,
    ).run(
        tasks=[_task(task_id="task-1"), _task(task_id="task-2")],
        target=GenericAgent(
            url="https://agent.test",
            name="target-agent",
            format=AgentFormat.GENERIC,
            body={"input": "{{ instruction }}"},
            response_path="$.answer",
        ),
        config=AgentEvalRunConfig(params=RunConfigOnline(parallelism=1)),
    )

    assert sent == [
        {"X-Shared": "all", "X-Task": trial.task_id, "X-Trial": trial.id}
        for trial in sorted(result.trials, key=lambda trial: trial.task_id)
    ]


@pytest.mark.asyncio
async def test_trial_headers_do_not_reach_model_requests() -> None:
    sent: list[dict[str, str] | None] = []

    async def fake_model_inference(
        model: Model,
        request: dict[str, Any],
        max_retries: int | None,
        default_headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del model, request, max_retries, kwargs
        sent.append(default_headers)
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    await AgentEvaluator(
        inference_fn=fake_model_inference,
        default_headers={"X-Shared": "all"},
        trial_headers=lambda *, task_id, trial_id: {"X-Trial": trial_id},
    ).run(
        tasks=[_task()],
        target=Model(url="https://model.test/v1/chat/completions", name="target-model", format=ModelFormat.OPEN_AI),
        config=AgentEvalRunConfig(params=RunConfigOnlineModel(parallelism=1)),
    )

    assert sent
    assert all(headers == {"X-Shared": "all"} for headers in sent)


@pytest.mark.asyncio
async def test_live_agent_typed_partial_invocation_preserves_non_trace_evidence() -> None:
    metric = _EvidenceMetric()

    async def fake_agent_inference(
        agent: Agent,
        request: dict[str, Any],
        **kwargs: Any,
    ) -> AgentInvocationResult:
        del agent, request, kwargs
        return AgentInvocationResult(
            status=AgentInvocationStatus.PARTIAL,
            response={"choices": [{"message": {"role": "assistant", "content": None}}]},
            evidence=CandidateEvidence(
                descriptors={
                    "stream_events": EvidenceDescriptor(
                        kind="agent_stream_events",
                        format="json",
                        data=[{"channel": "data", "payload": {"value": {"error": "auth required"}}}],
                    )
                }
            ),
            metadata={"stream_error": "auth required"},
        )

    agent = NemoAgentToolkitAgent(url="https://agent.test", name="target-agent", format=AgentFormat.NEMO_AGENT_TOOLKIT)
    result = await AgentEvaluator(inference_fn=fake_agent_inference).run(
        tasks=[_task(metric)],
        target=agent,
        config=AgentEvalRunConfig(params=RunConfigOnline(parallelism=1)),
    )

    trial = result.trials[0]
    assert trial.status is AgentEvalTrialStatus.PARTIAL
    assert trial.evidence is not None
    assert trial.evidence.require("stream_events").kind == "agent_stream_events"
    assert "trace" not in trial.evidence.names()
    assert metric.inputs[0].candidate.evidence == trial.evidence
    assert result.scores[0].status is AgentEvalScoreStatus.COMPLETED


@pytest.mark.asyncio
async def test_live_agent_typed_failed_invocation_retains_output_and_evidence() -> None:
    async def fake_agent_inference(
        agent: Agent,
        request: dict[str, Any],
        **kwargs: Any,
    ) -> AgentInvocationResult:
        del agent, request, kwargs
        return AgentInvocationResult(
            status=AgentInvocationStatus.FAILED,
            response={"choices": [{"message": {"role": "assistant", "content": "answer"}}]},
            output_text="answer",
            evidence=CandidateEvidence(
                descriptors={
                    "raw_stream": EvidenceDescriptor(
                        kind="agent_stream",
                        format="text",
                        data="data: answer\n",
                    ),
                    "translation_error": EvidenceDescriptor(
                        kind="error",
                        format="json",
                        data={"error": "invalid ATIF"},
                    ),
                }
            ),
        )

    agent = NemoAgentToolkitAgent(
        url="https://agent.test",
        name="target-agent",
        format=AgentFormat.NEMO_AGENT_TOOLKIT,
    )
    result = await AgentEvaluator(inference_fn=fake_agent_inference).run(
        tasks=[_task()],
        target=agent,
        config=AgentEvalRunConfig(params=RunConfigOnline(parallelism=1)),
    )

    trial = result.trials[0]
    assert trial.status is AgentEvalTrialStatus.FAILED
    assert trial.output is not None
    assert trial.output.output_text == "answer"
    assert trial.evidence is not None
    assert trial.evidence.require("raw_stream").data == "data: answer\n"
    assert trial.evidence.require("translation_error").kind == "error"


@pytest.mark.asyncio
async def test_generation_boundary_names_agent_eval_context() -> None:
    agent = NemoAgentToolkitAgent(url="https://agent.test", name="target-agent", format=AgentFormat.NEMO_AGENT_TOOLKIT)
    sample = {
        "output_text": "answer",
        "response": {"choices": [{"message": {"role": "assistant", "content": "answer"}}]},
    }

    with patch(
        "nhx_evals_sdk.agent_eval.evaluator._generate_sample",
        new_callable=AsyncMock,
        return_value=sample,
    ) as mock_generate:
        await AgentEvaluator(inference_fn=AsyncMock()).run(
            tasks=[_task()],
            target=agent,
            config=AgentEvalRunConfig(
                run_id="run-123",
                params=RunConfigOnline(parallelism=1),
            ),
        )

    assert mock_generate.await_args is not None
    assert mock_generate.await_args.kwargs["agent_eval_context"] == {
        "run_id": "run-123",
        "task_id": "task-1",
        "invocation_id": "run-123:task-1:target-agent",
    }
    assert "template_context" not in mock_generate.await_args.kwargs


@pytest.mark.asyncio
async def test_default_agent_invocation_receives_run_context_and_evidence_dir(tmp_path: Path) -> None:
    invocation = AgentInvocationResult(
        status=AgentInvocationStatus.COMPLETED,
        response={"choices": [{"message": {"role": "assistant", "content": "answer"}}]},
        output_text="answer",
    )
    agent = NemoAgentToolkitAgent(url="https://agent.test", name="target-agent", format=AgentFormat.NEMO_AGENT_TOOLKIT)
    prompt_template = {
        "input_message": "{{ item.instruction }}",
        "conversation_id": ("{{ agent_eval.run_id }}-{{ agent_eval.task_id }}-{{ agent_eval.invocation_id }}"),
    }

    with patch(
        "nhx_evals_sdk.agent_inference.invoke_agent",
        new_callable=AsyncMock,
        return_value=invocation,
    ) as mock_invoke:
        await AgentEvaluator().run(
            tasks=[_task()],
            target=agent,
            config=AgentEvalRunConfig(
                run_id="run-123",
                work_dir=tmp_path,
                prompt_template=prompt_template,
                params=RunConfigOnline(parallelism=1),
            ),
        )

    assert mock_invoke.await_args is not None
    assert mock_invoke.await_args.args[1] == {
        "input_message": "What is the answer?",
        "conversation_id": "run-123-task-1-run-123:task-1:target-agent",
    }
    assert mock_invoke.await_args.kwargs["evidence_dir"] == tmp_path / "evidence" / "000000-task-1"


@pytest.mark.asyncio
async def test_default_agent_evidence_dirs_are_confined_and_unique(tmp_path: Path) -> None:
    captured_dirs: list[Path] = []
    invocation = AgentInvocationResult(
        status=AgentInvocationStatus.COMPLETED,
        response={"choices": [{"message": {"role": "assistant", "content": "answer"}}]},
        output_text="answer",
    )

    async def fake_invoke(agent: Agent, request: dict[str, Any], **kwargs: Any) -> AgentInvocationResult:
        del agent, request
        evidence_dir = kwargs["evidence_dir"]
        assert isinstance(evidence_dir, Path)
        captured_dirs.append(evidence_dir)
        return invocation

    tasks = [
        _task(task_id=".."),
        _task(task_id="a/b"),
        _task(task_id="a?b"),
    ]
    agent = NemoAgentToolkitAgent(url="https://agent.test", name="target-agent", format=AgentFormat.NEMO_AGENT_TOOLKIT)

    with patch("nhx_evals_sdk.agent_inference.invoke_agent", side_effect=fake_invoke):
        await AgentEvaluator().run(
            tasks=tasks,
            target=agent,
            config=AgentEvalRunConfig(
                run_id="run-123",
                work_dir=tmp_path,
                params=RunConfigOnline(parallelism=1),
            ),
        )

    evidence_root = (tmp_path / "evidence").resolve()
    assert {path.name for path in captured_dirs} == {
        "task-000000",
        "000001-a-b",
        "000002-a-b",
    }
    assert len({path.resolve() for path in captured_dirs}) == len(tasks)
    assert all(path.resolve().parent == evidence_root for path in captured_dirs)


@pytest.mark.asyncio
async def test_agent_inference_factory_receives_per_task_context(tmp_path: Path) -> None:
    invocation = AgentInvocationResult(
        status=AgentInvocationStatus.COMPLETED,
        response={"choices": [{"message": {"role": "assistant", "content": "answer"}}]},
        output_text="answer",
    )
    agent = NemoAgentToolkitAgent(url="https://agent.test", name="target-agent", format=AgentFormat.NEMO_AGENT_TOOLKIT)

    contexts: list[AgentInferenceContext] = []

    async def inference_fn(agent, request, **kwargs):
        del agent, request, kwargs
        return invocation

    def factory(context: AgentInferenceContext):
        contexts.append(context)
        return inference_fn

    await AgentEvaluator(agent_inference_fn_factory=factory).run(
        tasks=[_task()],
        target=agent,
        config=AgentEvalRunConfig(
            run_id="run-123",
            work_dir=tmp_path,
            params=RunConfigOnline(parallelism=1),
        ),
    )

    assert len(contexts) == 1
    assert contexts[0].metadata == {
        "run_id": "run-123",
        "task_id": "task-1",
        "invocation_id": "run-123:task-1:target-agent",
    }
    assert contexts[0].evidence_dir == tmp_path / "evidence" / "000000-task-1"


def test_agent_evaluator_rejects_direct_inference_and_factory() -> None:
    async def inference_fn(agent, request, **kwargs):
        del agent, request, kwargs
        return {}

    invalid_kwargs: Any = {
        "inference_fn": inference_fn,
        "agent_inference_fn_factory": lambda context: inference_fn,
    }
    with pytest.raises(ValueError, match="inference_fn.*agent_inference_fn_factory"):
        # Deliberately bypass the overload contract to verify the runtime guard for
        # dynamically typed callers.
        AgentEvaluator(**invalid_kwargs)


@pytest.mark.asyncio
async def test_live_generation_ignore_request_failure_records_failed_trial() -> None:
    async def failing_model_inference(
        model: Model,
        request: dict[str, Any],
        max_retries: int | None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del model, request, max_retries, kwargs
        raise RuntimeError("inference boom")

    model = Model(url="https://model.test/v1/chat/completions", name="target-model", format=ModelFormat.OPEN_AI)

    result = await AgentEvaluator(inference_fn=failing_model_inference).run(
        tasks=[_task()],
        target=model,
        config=AgentEvalRunConfig(params=RunConfigOnlineModel(parallelism=1, ignore_request_failure=True)),
    )

    assert result.trials[0].status is AgentEvalTrialStatus.FAILED
    assert result.trials[0].output is None
    assert result.trials[0].metadata["error"] == "inference boom"
    assert result.trials[0].error == TrialError(type="RuntimeError", message="inference boom")
    assert result.scores[0].status is AgentEvalScoreStatus.FAILED
    assert result.summary.metric_coverage["constant_metric"]["score"].failed == 1
    assert result.summary.error_trial_ids == {"RuntimeError": [result.trials[0].id]}

    # Without ignore_request_failure the run aborts on the first failed request.
    with pytest.raises(RuntimeError, match="inference boom"):
        await AgentEvaluator(inference_fn=failing_model_inference).run(
            tasks=[_task()],
            target=model,
            config=AgentEvalRunConfig(params=RunConfigOnlineModel(parallelism=1)),
        )


@pytest.mark.asyncio
async def test_live_generation_records_runtime_for_completed_and_failed_trials() -> None:
    calls = 0

    async def slow_model_inference(
        model: Model,
        request: dict[str, Any],
        max_retries: int | None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        if calls > 1:
            raise RuntimeError("inference boom")
        return {"choices": [{"message": {"content": "answer"}}]}

    model = Model(url="https://model.test/v1/chat/completions", name="target-model", format=ModelFormat.OPEN_AI)

    result = await AgentEvaluator(inference_fn=slow_model_inference).run(
        tasks=[_task(task_id="ok"), _task(task_id="fail")],
        target=model,
        config=AgentEvalRunConfig(params=RunConfigOnlineModel(parallelism=1, ignore_request_failure=True)),
    )

    completed, failed = result.trials
    assert completed.status is AgentEvalTrialStatus.COMPLETED
    assert failed.status is AgentEvalTrialStatus.FAILED
    for trial in (completed, failed):
        assert trial.measurements.runtime_sec is not None and trial.measurements.runtime_sec >= 0.02
    assert completed.output is not None
    assert "runtime_sec" not in completed.output.metadata


@pytest.mark.asyncio
async def test_run_rejects_tasks_without_trials() -> None:
    other_task = AgentEvalTask(
        id="task-2",
        intent="Answer another prompt.",
        inputs={"instruction": "Another question?"},
        metrics=[_OtherMetric()],
    )

    with pytest.raises(ValueError, match=r"no trials produced for tasks: \['task-2'\]"):
        await AgentEvaluator().run(tasks=[_task(), other_task], trials=[_candidate_trial()])


class _ErroringTaskRunner(_TaskRunner):
    """A runner whose trials carry a typed error, as the Harbor adapter's do."""

    async def run_tasks(
        self,
        tasks: Sequence[AgentEvalTask],
        config: AgentEvalRunConfig | None = None,
    ) -> list[AgentEvalTrial]:
        trials = await super().run_tasks(tasks, config)
        return [trial.model_copy(update={"error": TrialError(type="RuntimeError", message="boom")}) for trial in trials]


@pytest.mark.asyncio
async def test_run_threads_trials_into_the_summary_error_rollup() -> None:
    """Guards the one line wiring ``trials=`` into ``from_scores``.

    Every other rollup test builds the summary directly, so dropping that argument would leave them
    all green while silently emptying the rollup for every real run.
    """
    result = await AgentEvaluator().run(tasks=[_task()], target=_ErroringTaskRunner())

    assert result.summary.error_trial_ids == {"RuntimeError": [trial.id for trial in result.trials]}
    assert result.summary.error_count == len(result.trials)


def test_metric_row_exposes_the_typed_trial_error() -> None:
    """The replacement for reading ``metadata["exception_type"]``.

    Harbor no longer writes that key at all (``test_harbor_runtime.py`` asserts its absence), so this
    is the only path by which a metric can grade on *how* a trial failed. A pre-``TrialError`` bundle
    still carries the old key in its metadata, but nothing reads it.
    """
    task = AgentEvalTask(id="task-1", intent="Fix it.", inputs={"instruction": "Q?"})
    trial = _candidate_trial().model_copy(
        update={"error": TrialError(type="RuntimeError", message="boom", traceback="Traceback...\n")}
    )

    row = _metric_row(task, trial)

    assert row["trial"]["error"] == {
        "type": "RuntimeError",
        "message": "boom",
        "traceback": "Traceback...\n",
        "occurred_at": None,
    }


def test_metric_row_error_is_none_for_a_trial_that_did_not_fail() -> None:
    # Always present, so a metric can read it unconditionally rather than probing for the key.
    row = _metric_row(AgentEvalTask(id="task-1", intent="Fix it.", inputs={}), _candidate_trial())

    assert row["trial"]["error"] is None
    assert row["trial"]["measurements"] == TrialMeasurements().model_dump(mode="json")


class _PreflightCountingMetric(_ConstantMetric):
    """Metric that records how many times its preflight ran."""

    preflight_calls: int = 0

    async def preflight(self) -> None:
        self.preflight_calls += 1


@pytest.mark.asyncio
async def test_run_preflights_metrics_before_scoring_imported_trials() -> None:
    """Agent-eval scores metrics directly, so it must run their preflight itself.

    An LLM judge detects its endpoint's structured-output encoding in preflight. Without this the
    judge scores using the provisional encoding new_hooks guessed, silently losing enforcement on
    an endpoint that does not honour it.
    """
    metric = _PreflightCountingMetric()

    await AgentEvaluator().run(
        tasks=[_task(metric)],
        trials=[_candidate_trial()],
        config=AgentEvalRunConfig(parallelism=1),
    )

    assert metric.preflight_calls == 1


@pytest.mark.asyncio
async def test_run_preflights_each_metric_once_across_tasks() -> None:
    """The same metric object is scored once per trial; preflight must not repeat per scoring."""
    metric = _PreflightCountingMetric()

    await AgentEvaluator().run(
        tasks=[_task(metric, task_id="task-1"), _task(metric, task_id="task-2")],
        trials=[
            _candidate_trial(),
            AgentEvalTrial(
                id="trial-2",
                task_id="task-2",
                status=AgentEvalTrialStatus.COMPLETED,
                output=AgentOutput(output_text="Candidate answer"),
                metadata={"model_id": "candidate"},
            ),
        ],
        config=AgentEvalRunConfig(parallelism=1),
    )

    assert metric.preflight_calls == 1


class _ProbingMetric(_ConstantMetric):
    """Metric whose preflight probes a remote endpoint, as an LLM judge's does."""

    preflight_calls: int = 0

    async def preflight(self) -> None:
        self.preflight_calls += 1
        raise RuntimeError("endpoint probe failed")


def _failed_trial(task_id: str = "task-1", trial_id: str = "trial-1") -> AgentEvalTrial:
    return AgentEvalTrial(
        id=trial_id,
        task_id=task_id,
        status=AgentEvalTrialStatus.FAILED,
        output=AgentOutput(output_text=""),
    )


@pytest.mark.asyncio
async def test_failed_trials_are_scored_without_preflighting_their_metric() -> None:
    """A run whose trials all failed must not probe the judge endpoint.

    Failed trials short-circuit to a failed score without invoking the metric, so preflighting is
    both a wasted remote call and a new way for the run to abort: preflight resolves the judge
    model, and that raises for an unresolved reference. Importing a batch of failed trials must
    still yield failed scores rather than an exception.
    """
    metric = _ProbingMetric()

    result = await AgentEvaluator().run(
        tasks=[_task(metric)],
        trials=[_failed_trial()],
        config=AgentEvalRunConfig(parallelism=1),
    )

    assert metric.preflight_calls == 0
    assert [score.status for score in result.scores] == [AgentEvalScoreStatus.FAILED]


@pytest.mark.asyncio
async def test_metric_is_preflighted_when_any_trial_is_scoreable() -> None:
    """One completed trial is enough to need the endpoint resolved."""
    metric = _PreflightCountingMetric()

    await AgentEvaluator().run(
        tasks=[_task(metric, task_id="task-1"), _task(metric, task_id="task-2")],
        trials=[
            _failed_trial(task_id="task-1", trial_id="trial-1"),
            AgentEvalTrial(
                id="trial-2",
                task_id="task-2",
                status=AgentEvalTrialStatus.COMPLETED,
                output=AgentOutput(output_text="Candidate answer"),
            ),
        ],
        config=AgentEvalRunConfig(parallelism=1),
    )

    assert metric.preflight_calls == 1


class _RecordingProgress:
    def __init__(self) -> None:
        self.events: list[object] = []

    async def planned(self, trials: int, /) -> None:
        self.events.append(("planned", trials))

    async def finished(self, trials: Sequence[AgentEvalTrial], /) -> None:
        self.events.extend(("finished", trial.task_id, trial.status.value) for trial in trials)

    async def stopped(self) -> None:
        self.events.append("stopped")


@pytest.mark.asyncio
async def test_a_model_target_reports_each_trial_as_it_is_generated() -> None:
    async def fake_model_inference(model: Model, request: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
        if request["messages"][0]["content"] == "fail":
            raise RuntimeError("endpoint down")
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    failing = _task(task_id="task-2").model_copy(update={"inputs": {"instruction": "fail"}})
    progress = _RecordingProgress()
    await AgentEvaluator(inference_fn=fake_model_inference, progress=progress).run(
        tasks=[_task(), failing],
        target=Model(url="https://model.test/v1/chat/completions", name="m", format=ModelFormat.OPEN_AI),
        config=AgentEvalRunConfig(params=RunConfigOnlineModel(parallelism=1, ignore_request_failure=True)),
    )

    assert progress.events == [
        ("planned", 2),
        ("finished", "task-1", "completed"),
        ("finished", "task-2", "failed"),
        "stopped",
    ]


@pytest.mark.asyncio
async def test_a_run_that_raises_still_tells_progress_it_stopped() -> None:
    async def failing_inference(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("endpoint down")

    progress = _RecordingProgress()
    with pytest.raises(RuntimeError, match="endpoint down"):
        await AgentEvaluator(inference_fn=failing_inference, progress=progress).run(
            tasks=[_task()],
            target=Model(url="https://model.test/v1/chat/completions", name="m", format=ModelFormat.OPEN_AI),
        )

    assert progress.events == [("planned", 1), "stopped"]


@pytest.mark.asyncio
async def test_no_trial_is_reported_after_the_run_says_it_stopped() -> None:
    """A failing generation cancels the others first, so none can report after ``stopped``."""
    release = asyncio.Event()

    async def inference(model: Model, request: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
        if request["messages"][0]["content"] == "fail":
            raise RuntimeError("endpoint down")
        await release.wait()
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    progress = _RecordingProgress()
    failing = _task(task_id="task-2").model_copy(update={"inputs": {"instruction": "fail"}})
    with pytest.raises(RuntimeError, match="endpoint down"):
        await AgentEvaluator(inference_fn=inference, progress=progress).run(
            tasks=[_task(), failing],
            target=Model(url="https://model.test/v1/chat/completions", name="m", format=ModelFormat.OPEN_AI),
            config=AgentEvalRunConfig(params=RunConfigOnlineModel(parallelism=2)),
        )
    release.set()
    await asyncio.sleep(0)

    assert progress.events == [("planned", 2), "stopped"]
