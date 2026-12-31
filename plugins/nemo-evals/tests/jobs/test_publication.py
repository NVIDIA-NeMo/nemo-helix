# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the agent-eval job's Intake publication step."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
import respx
from nemo_evals.api.schemas import MetricInline, TaskInputs
from nemo_evals.api.task_definitions.evaluator import ResolvedEvaluatorTaskDefinition
from nemo_evals.intake.publish import PublishReport, publish_to_intake
from nemo_evals.jobs.agent_evaluate import AsyncAgentEvalJob
from nemo_evals.jobs.agent_spec import (
    AgentEvalInputSpec,
    AgentEvalSpec,
    AgentEvalTaskInput,
    AgentTarget,
    FabricConfigSource,
    FabricRunnerTarget,
    GymAgentSource,
    GymRunnerTarget,
    HarborBuiltinAgentSource,
    HarborImportedAgentSource,
    HarborModelName,
    HarborRunnerTarget,
    ModelTarget,
    ResolvedTask,
    Target,
    target_agent_identity,
)
from nemo_evals.jobs.evaluate import AsyncEvaluateJob, EvaluateInputSpec, EvaluateSpec
from nemo_evals.jobs.publication import (
    EVAL_DURATION_KEY,
    PUBLISH_DURATION_KEY,
    TAGGING_RUN_ID_FILE_NAME,
    PublicationFailedError,
    PublicationOutcome,
    publish_agent_eval_result,
)
from nemo_evals.jobs.publication_spec import (
    IntakePublicationSpec,
    PublicationSpec,
    RowIntakePublicationSpec,
    RowPublicationSpec,
)
from nemo_evals.shared.metric_bundles.bundles import bundle_metric
from nemo_evals.shared.metric_bundles.hybrid import HybridMetricBundlePackager
from nemo_helix_plugin.agents.eval_headers import (
    EVAL_SESSION_HEADER,
    EVAL_TEST_CASE_HEADER,
    EVAL_WORKSPACE_HEADER,
    EVALUATION_HEADER,
    decode_eval_header,
)
from nemo_helix_plugin.intake.client import AsyncIntakeClient
from nemo_helix_plugin.job_context import JobContext, StoragePaths
from nemo_helix_plugin.job_results import LocalJobResults
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from nhx.testing.intake import INTAKE_TEST_BASE_URL, InMemoryIntakeService
from nhx_evals_sdk.agent_eval.results import AgentEvalResult, AgentEvalSummary, RunMetadata
from nhx_evals_sdk.agent_eval.scores import AgentEvalScoreStatus, AgentEvalTaskScore
from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial, AgentEvalTrialStatus, AgentOutput
from nhx_evals_sdk.enums import AgentFormat
from nhx_evals_sdk.execution.backends.local.backend import LocalBackend
from nhx_evals_sdk.execution.metric_execution import run_sync
from nhx_evals_sdk.metrics.exact_match import ExactMatchMetric
from nhx_evals_sdk.metrics.protocol import MetricOutput
from nhx_evals_sdk.values import GenericAgent, Model, RunConfigOnline, RunConfigOnlineModel, SecretRef
from nhx_evals_sdk.values.agents import NemoAgentToolkitAgent
from nhx_evals_sdk.values.dataset_schemas import FieldMapping
from nhx_evals_sdk.values.evidence import CandidateEvidence, EvidenceDescriptor
from nhx_evals_sdk.values.multi_metric_results import BenchmarkEvaluationResult  # noqa: F401
from nhx_evals_sdk.values.results import AggregatedMetricResult, EvaluationResult, RowScore
from pydantic import ValidationError
from pytest_mock import MockerFixture

STARTED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

_INLINE_METRIC = MetricInline.model_validate(
    bundle_metric(
        ExactMatchMetric(reference="{{item.question}}", candidate="{{item.question}}"),
        HybridMetricBundlePackager(),
    ).model_dump(mode="json")
)

#: Aliased because `_FakeTraces` defines a `list` method, which shadows the builtin in class scope.


def _response(status: int) -> httpx.Response:
    """A real httpx response; typed client errors read ``response.request`` in their constructor."""
    return httpx.Response(status, request=httpx.Request("GET", "http://platform/evaluations"))


# --- fakes ------------------------------------------------------------------


@pytest.fixture
def intake() -> Iterator[InMemoryIntakeService]:
    """In-memory Intake, also reachable from the fresh HTTP clients publication opens per event loop."""
    service = InMemoryIntakeService()
    service.evaluation_metadata = {"eval_config_fileset": "fs-1"}
    with respx.mock(assert_all_called=False) as router:
        router.route(host=urlsplit(INTAKE_TEST_BASE_URL).hostname).mock(side_effect=service)
        yield service


def _result(run_id: str = "run-1") -> AgentEvalResult:
    return AgentEvalResult(
        run_id=run_id,
        tasks=[],
        trials=[
            AgentEvalTrial(
                id="trial-1",
                task_id="task-1",
                status=AgentEvalTrialStatus.COMPLETED,
                output=AgentOutput(output_text="answer"),
            )
        ],
        scores=[
            AgentEvalTaskScore(
                id="score-1",
                run_id=run_id,
                task_id="task-1",
                trial_id="trial-1",
                metric_type="accuracy",
                status=AgentEvalScoreStatus.COMPLETED,
                outputs=[MetricOutput(name="score", value=1.0)],
            )
        ],
        summary=AgentEvalSummary(),
        metadata=RunMetadata(started_at=STARTED_AT),
    )


def _publish(
    client: AsyncIntakeClient | None,
    *,
    required: bool = True,
    agent_name: str | None = "a",
    run_id: str = "run-1",
    job_uid: str | None = None,
) -> PublicationOutcome:
    return publish_agent_eval_result(
        _result(run_id),
        spec=IntakePublicationSpec(evaluation_name="eval-1", agent_name=agent_name, required=required),
        target=None,
        workspace="default",
        intake=client,
        job_uid=job_uid,
    )


# --- identity resolution ----------------------------------------------------


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (AgentTarget(agent=NemoAgentToolkitAgent(name="my-agent", url="http://agent")), ("my-agent", None)),
        (ModelTarget(model=Model(name="gpt-4o", url="http://model")), (None, "gpt-4o")),
        (
            HarborRunnerTarget(source=HarborBuiltinAgentSource(name="oracle", model=HarborModelName(name="m"))),
            ("oracle", "m"),
        ),
        (HarborRunnerTarget(source=HarborImportedAgentSource(import_path="pkg:Agent")), ("pkg:Agent", None)),
        (
            GymRunnerTarget(
                source=GymAgentSource(component="simple_agent", config="conf/agent.yaml"), resources_server="mcqa"
            ),
            ("simple_agent", None),
        ),
        (FabricRunnerTarget(source=FabricConfigSource(config={}, model="p/m")), (None, "p/m")),
        (None, (None, None)),
    ],
)
def test_target_agent_identity(target: Target | None, expected: tuple[str | None, str | None]) -> None:
    assert target_agent_identity(target) == expected


# --- submit-time validation -------------------------------------------------


def _input_spec(target: Target | None, publication: PublicationSpec | None, **kwargs: Any) -> AgentEvalInputSpec:
    trials = None if target is not None else [_result().trials[0]]
    return AgentEvalInputSpec(
        tasks=[AgentEvalTaskInput(id="task-1", intent="do it")],
        target=target,
        trials=trials,
        publication=publication,
        **kwargs,
    )


def test_publication_is_optional() -> None:
    spec = _input_spec(ModelTarget(model=Model(name="m", url="http://m")), None)
    assert spec.publication is None


def test_publication_defaults_to_required(intake: InMemoryIntakeService) -> None:
    spec = _input_spec(
        AgentTarget(agent=NemoAgentToolkitAgent(name="a", url="http://a")),
        PublicationSpec(intake=IntakePublicationSpec(evaluation_name="eval-1")),
    )
    assert spec.publication is not None
    assert spec.publication.intake is not None
    assert spec.publication.intake.required is True


def test_agent_name_derived_from_agent_target_needs_no_override(intake: InMemoryIntakeService) -> None:
    spec = _input_spec(
        AgentTarget(agent=NemoAgentToolkitAgent(name="derived", url="http://a")),
        PublicationSpec(intake=IntakePublicationSpec(evaluation_name="eval-1")),
    )
    assert spec.publication is not None
    assert spec.publication.intake is not None
    assert spec.publication.intake.agent_name is None
    assert target_agent_identity(spec.target)[0] == "derived"


def test_agent_name_derived_from_gym_target_needs_no_override(intake: InMemoryIntakeService) -> None:
    spec = _input_spec(
        GymRunnerTarget(
            source=GymAgentSource(component="simple_agent", config="conf/agent.yaml"), resources_server="mcqa"
        ),
        PublicationSpec(intake=IntakePublicationSpec(evaluation_name="eval-1")),
    )
    assert spec.publication is not None
    assert spec.publication.intake is not None
    assert spec.publication.intake.agent_name is None
    assert target_agent_identity(spec.target)[0] == "simple_agent"


@pytest.mark.parametrize(
    "target",
    [
        ModelTarget(model=Model(name="gpt-4o", url="http://model")),
        FabricRunnerTarget(source=FabricConfigSource(config={})),
        None,
    ],
)
def test_undeducible_agent_name_is_rejected_at_submit(target: Target | None) -> None:
    with pytest.raises(ValidationError, match="agent_name` is required"):
        _input_spec(target, PublicationSpec(intake=IntakePublicationSpec(evaluation_name="eval-1")))


def test_blank_identity_fields_are_rejected() -> None:
    # An empty `agent_name` satisfies `is not None` in the identity validator, so it would skip the
    # derivation that validator exists to require and resolve back to "" at publish time.
    with pytest.raises(ValidationError):
        IntakePublicationSpec(evaluation_name="eval-1", agent_name="")
    with pytest.raises(ValidationError):
        IntakePublicationSpec(evaluation_name="eval-1", agent_version="")


@pytest.mark.parametrize(
    "target",
    [
        ModelTarget(model=Model(name="gpt-4o", url="http://model")),
        FabricRunnerTarget(source=FabricConfigSource(config={})),
        None,
    ],
)
def test_explicit_agent_name_satisfies_undeducible_targets(target: Target | None) -> None:
    spec = _input_spec(
        target, PublicationSpec(intake=IntakePublicationSpec(evaluation_name="eval-1", agent_name="explicit"))
    )
    assert spec.publication is not None


# --- publishing -------------------------------------------------------------


def test_publishes_and_reports_what_landed(intake: InMemoryIntakeService, mocker: MockerFixture) -> None:
    client = intake.client()
    with_http_client = mocker.spy(AsyncIntakeClient, "with_http_client")
    outcome = _publish(client)

    # Publication runs on a throwaway HTTP client so the injected one never binds to its event loop.
    assert with_http_client.call_count == 1
    assert outcome.status == HelixJobStatus.COMPLETED
    assert outcome.evaluation_name == "eval-1"
    assert outcome.trial_count == 1
    assert outcome.evaluator_result_count == 1
    assert outcome.error is None
    # One preflight read. Intake merges the metadata at write time.
    assert [lookup["name"] for lookup in intake.evaluation_lookups] == ["eval-1"]


def test_durations_are_stamped_without_dropping_existing_metadata(intake: InMemoryIntakeService) -> None:
    client = intake.client()
    _publish(client)

    metadata = intake.evaluation_metadata
    assert metadata["eval_config_fileset"] == "fs-1"
    assert "job_id" not in metadata
    assert "agent_eval_run_id" not in metadata
    assert float(metadata[EVAL_DURATION_KEY]) > 0
    assert float(metadata[PUBLISH_DURATION_KEY]) >= 0


def test_publication_preserves_metadata_added_during_ingest(
    intake: InMemoryIntakeService, mocker: MockerFixture
) -> None:
    async def publish(result: AgentEvalResult, **kwargs: Any) -> PublishReport:
        report = await publish_to_intake(result, **kwargs)
        intake.evaluation_metadata["producer"] = "studio"
        return report

    mocker.patch("nemo_evals.jobs.publication.publish_to_intake", side_effect=publish)
    _publish(intake.client())

    assert intake.evaluation_metadata["producer"] == "studio"


def test_job_link_identifies_the_run_when_jobs_share_an_evaluation(intake: InMemoryIntakeService) -> None:
    for run_id, job_uid in (("run-a", "job-a"), ("run-b", "job-b"), ("run-a", "job-a")):
        _publish(intake.client(), run_id=run_id, job_uid=job_uid)
        assert intake.evaluation_metadata["job_id"] == job_uid
        assert intake.evaluation_metadata["agent_eval_run_id"] == run_id
        assert intake.atif_requests[-1]["session_id"] == f"{run_id}:trial-1"


def test_failed_metadata_write_leaves_the_previous_job_scoped_to_its_run(intake: InMemoryIntakeService) -> None:
    _publish(intake.client(), run_id="run-a", job_uid="job-a")
    intake.patch_failure = 409
    outcome = _publish(intake.client(), run_id="run-b", job_uid="job-b")

    assert outcome.status == HelixJobStatus.COMPLETED
    assert intake.ingested_sessions == {("default", "run-a:trial-1"), ("default", "run-b:trial-1")}
    assert intake.evaluation_metadata["job_id"] == "job-a"
    assert intake.evaluation_metadata["agent_eval_run_id"] == "run-a"


def test_job_does_not_stamp_a_replacement_evaluation(intake: InMemoryIntakeService, mocker: MockerFixture) -> None:
    async def publish(result: AgentEvalResult, **kwargs: Any) -> PublishReport:
        report = await publish_to_intake(result, **kwargs)
        intake.evaluation_id = "replacement"
        intake.evaluation_metadata = {"owner": "studio"}
        return report

    mocker.patch("nemo_evals.jobs.publication.publish_to_intake", side_effect=publish)
    outcome = _publish(intake.client(), job_uid="job-a")

    assert outcome.status == HelixJobStatus.COMPLETED
    assert intake.evaluation_patches[0]["expected_id"] == "evaluation-eval-1"
    assert intake.evaluation_metadata == {"owner": "studio"}


def test_a_taskset_task_job_publishes_without_touching_the_shared_evaluation(intake: InMemoryIntakeService) -> None:
    # A taskset run's task Jobs share one Evaluation; each stamping its own duration would race.
    outcome = publish_agent_eval_result(
        _result(),
        spec=IntakePublicationSpec(evaluation_name="eval-1", agent_name="a", required=False),
        target=None,
        workspace="default",
        intake=intake.client(),
        job_uid="task-job-uid",
        record_durations=False,
    )
    assert outcome.status == HelixJobStatus.COMPLETED and outcome.trial_count == 1
    assert intake.evaluation_patches == []


def test_a_started_at_only_result_does_not_count_publish_time_as_run_time(intake: InMemoryIntakeService) -> None:
    # A row-eval result carries no `duration_sec`, so the run's length is derived from `started_at`.
    # Deriving it after the publish instead of before would fold the publish into the run.
    publish_sec = 0.3
    intake.atif_delay_sec = publish_sec
    client = intake.client()
    result = _result()
    result.metadata.started_at = datetime.now(UTC)

    publish_agent_eval_result(
        result,
        spec=IntakePublicationSpec(evaluation_name="eval-1", agent_name="a", required=True),
        target=None,
        workspace="default",
        intake=client,
    )

    metadata = intake.evaluation_metadata
    assert float(metadata[PUBLISH_DURATION_KEY]) >= publish_sec
    assert float(metadata[EVAL_DURATION_KEY]) < publish_sec / 2


def test_a_failed_metadata_patch_does_not_fail_the_publish(intake: InMemoryIntakeService) -> None:
    intake.patch_failure = httpx.ConnectError("patch failed")
    client = intake.client()
    outcome = _publish(client, required=True)

    # The metadata is informational and the trials already landed, so losing it must not turn a
    # successful publish into a failed job — which is what every caller-side handler would do.
    assert outcome.status == HelixJobStatus.COMPLETED
    assert outcome.trial_count == 1
    assert outcome.error is None


def test_rejected_metadata_patch_warns_without_an_unguarded_retry(
    intake: InMemoryIntakeService, caplog: pytest.LogCaptureFixture
) -> None:
    # Intake versions predating expected_id and metadata_updates reject unknown PATCH fields.
    intake.patch_failure = 422
    outcome = _publish(intake.client(), job_uid="job-a")

    assert outcome.status == HelixJobStatus.COMPLETED
    assert outcome.trial_count == 1
    (patch,) = intake.evaluation_patches
    assert patch["expected_id"] == "evaluation-eval-1"
    assert patch["metadata_updates"]["job_id"] == "job-a"
    assert intake.evaluation_metadata == {"eval_config_fileset": "fs-1"}
    assert any("expected_id" in message and "metadata_updates" in message for message in caplog.messages)


def test_outcome_does_not_leak_experiment_id(intake: InMemoryIntakeService) -> None:
    outcome = _publish(intake.client())
    assert "experiment_id" not in outcome.model_dump()


def test_stamps_the_run_start_time_so_republish_is_idempotent(intake: InMemoryIntakeService) -> None:
    client = intake.client()
    _publish(client)
    assert datetime.fromisoformat(intake.atif_requests[0]["steps"][0]["timestamp"]) == STARTED_AT


def test_missing_evaluation_fails_before_any_ingest(intake: InMemoryIntakeService) -> None:
    intake.evaluation_exists = False
    client = intake.client()
    with pytest.raises(PublicationFailedError) as excinfo:
        _publish(client)

    assert intake.atif_requests == []
    outcome = excinfo.value.outcome
    assert outcome.status == HelixJobStatus.ERROR
    assert "does not exist" in (outcome.error or "")


def test_required_failure_raises_with_partial_outcome(intake: InMemoryIntakeService) -> None:
    intake.atif_failure = httpx.ConnectError("ingest failed")
    client = intake.client()
    with pytest.raises(PublicationFailedError) as excinfo:
        _publish(client)

    outcome = excinfo.value.outcome
    assert outcome.status == HelixJobStatus.ERROR
    assert outcome.trial_count == 0
    assert intake.evaluation_patches == []


def test_optional_failure_returns_outcome_instead_of_raising(intake: InMemoryIntakeService) -> None:
    intake.atif_failure = httpx.ConnectError("ingest failed")
    client = intake.client()
    outcome = _publish(client, required=False)

    assert outcome.status == HelixJobStatus.ERROR
    assert outcome.error


def test_unexpected_failure_still_honours_required_false(intake: InMemoryIntakeService) -> None:
    # `required=False` promises the evaluation survives a failed publish. An error outside the known
    # taxonomy — a bug, a transport quirk, anything unforeseen — must not be the one case that
    # escapes and fails the job anyway.
    intake.evaluation_failure = ValueError("something nobody planned for")
    client = intake.client()
    outcome = _publish(client, required=False)

    assert outcome.status == HelixJobStatus.ERROR
    assert "ValueError" in (outcome.error or "")
    assert "something nobody planned for" in (outcome.error or "")


def test_unexpected_failure_fails_the_job_when_required(intake: InMemoryIntakeService) -> None:
    intake.evaluation_failure = ValueError("something nobody planned for")
    client = intake.client()
    with pytest.raises(PublicationFailedError) as excinfo:
        _publish(client)

    assert excinfo.value.outcome.status == HelixJobStatus.ERROR


def test_platformless_run_is_a_failure_not_a_crash() -> None:
    outcome = _publish(None, required=False)
    assert outcome.status == HelixJobStatus.ERROR
    assert "platformless" in (outcome.error or "")


def test_platformless_run_fails_the_job_when_required() -> None:
    with pytest.raises(PublicationFailedError):
        _publish(None)


# --- job wiring -------------------------------------------------------------


class _FakeEvaluator:
    """Stand-in for AgentEvaluator returning one completed trial per task."""

    def __init__(self, *, started_at: datetime | None = STARTED_AT) -> None:
        self._started_at = started_at
        self.loop: asyncio.AbstractEventLoop | None = None

    def run_sync(self, *, tasks: Sequence[AgentEvalTask], **kwargs: Any) -> AgentEvalResult:
        # Drives a real loop to completion the way `AgentEvaluator.run_sync` does, so publication
        # afterwards runs against an already-closed loop.
        return run_sync(lambda: self._run(tasks))

    async def _run(self, tasks: Sequence[AgentEvalTask]) -> AgentEvalResult:
        self.loop = asyncio.get_running_loop()
        return AgentEvalResult(
            run_id="run-1",
            tasks=list(tasks),
            trials=[
                AgentEvalTrial(
                    id=f"{task.id}:trial",
                    task_id=task.id,
                    status=AgentEvalTrialStatus.COMPLETED,
                    output=AgentOutput(output_text="4"),
                )
                for task in tasks
            ],
            scores=[
                AgentEvalTaskScore(
                    id=f"{task.id}:score",
                    run_id="run-1",
                    task_id=task.id,
                    trial_id=f"{task.id}:trial",
                    metric_type="accuracy",
                    status=AgentEvalScoreStatus.COMPLETED,
                    outputs=[MetricOutput(name="score", value=1.0)],
                )
                for task in tasks
            ],
            summary=AgentEvalSummary(),
            metadata=RunMetadata(started_at=self._started_at),
        )


def _job_context(tmp_path: Path, *, job_id: str | None = None) -> JobContext:
    storage = StoragePaths(ephemeral=tmp_path / "ephemeral", persistent=tmp_path / "persistent")
    storage.ephemeral.mkdir()
    storage.persistent.mkdir()
    return JobContext(
        workspace="default",
        storage=storage,
        results=LocalJobResults(root=storage.persistent / "results"),
        job_id=job_id,
    )


def _job_spec(*, required: bool = True) -> AgentEvalSpec:
    return AgentEvalSpec(
        tasks=[ResolvedTask(id="task-1", spec=ResolvedEvaluatorTaskDefinition(kind="evaluator", intent="Answer."))],
        target=FabricRunnerTarget(source=FabricConfigSource(config={}, model="p/m")),
        publication=PublicationSpec(
            intake=IntakePublicationSpec(evaluation_name="eval-1", agent_name="a", required=required)
        ),
    )


def test_job_does_not_publish_without_a_publication_spec(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    mocker.patch.object(AsyncAgentEvalJob, "_build_evaluator", return_value=_FakeEvaluator())
    client = intake.client()

    spec = AgentEvalSpec(
        tasks=[ResolvedTask(id="task-1", spec=ResolvedEvaluatorTaskDefinition(kind="evaluator", intent="Answer."))],
        target=FabricRunnerTarget(source=FabricConfigSource(config={})),
    )
    result = AsyncAgentEvalJob().run(spec.model_dump(), ctx=_job_context(tmp_path), async_client=client)

    assert "publication" not in result
    assert intake.atif_requests == []


def test_job_publishes_through_the_real_sync_bridge(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    evaluator = _FakeEvaluator()
    mocker.patch.object(AsyncAgentEvalJob, "_build_evaluator", return_value=evaluator)
    client = intake.client()
    ctx = _job_context(tmp_path)

    result = AsyncAgentEvalJob().run(_job_spec().model_dump(), ctx=ctx, async_client=client)

    # The evaluator drove a loop to completion first; publication then ran on a different one,
    # reusing the same injected SDK. That crossing is what raises "Event loop is closed" when the
    # client is bound to a dead loop (cf. nhx-1hr.2). It does not distinguish `run_sync` from a bare
    # `asyncio.run` — no loop is running at this point, so both behave the same here.
    ingest_loop = intake.atif_loops[0]
    assert evaluator.loop is not None
    assert evaluator.loop.is_closed()
    assert ingest_loop is not None
    assert ingest_loop is not evaluator.loop

    assert result["status"] == HelixJobStatus.COMPLETED
    assert result["publication"] == {
        "status": HelixJobStatus.COMPLETED,
        "evaluation_name": "eval-1",
        "trial_count": 1,
        "evaluator_result_count": 1,
        "skipped": [],
    }
    assert len(intake.atif_requests) == 1


def test_agent_evaluation_links_to_the_same_job_across_attempts(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    mocker.patch.object(AsyncAgentEvalJob, "_build_evaluator", return_value=_FakeEvaluator())
    mocker.patch("nemo_helix_plugin.jobs.client.AsyncJobsClient.update_attempt_status_details")
    job_uid = "b824b0ea-4745-43db-b30f-c7e85374ba4a"
    for attempt in ("attempt-1", "attempt-2"):
        attempt_path = tmp_path / attempt
        attempt_path.mkdir()
        ctx = _job_context(attempt_path, job_id="reusable-name")
        ctx.job_uid = job_uid
        ctx.attempt_id = attempt

        AsyncAgentEvalJob().run(_job_spec().model_dump(), ctx=ctx, async_client=intake.client())

        metadata = intake.evaluation_metadata
        assert intake.evaluation_patches[-1]["expected_id"] == "evaluation-eval-1"
        assert metadata["job_id"] == job_uid
        bundle = ctx.storage.persistent / "results" / "agent-eval-results"
        assert metadata["agent_eval_run_id"] == json.loads((bundle / "run.json").read_text())["run_id"]
        trial_id = json.loads((bundle / "trials.jsonl").read_text())["id"]
        assert intake.atif_requests[-1]["session_id"] == f"{metadata['agent_eval_run_id']}:{trial_id}"
        assert metadata["eval_config_fileset"] == "fs-1"
        assert EVAL_DURATION_KEY in metadata and PUBLISH_DURATION_KEY in metadata
    assert len(intake.evaluation_patches) == 2


def test_job_keeps_the_bundle_when_required_publication_fails(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    # Publication is the only step that can fail the job, so it runs last: the bundle and summary
    # artifacts must survive for a later re-publish.
    mocker.patch.object(AsyncAgentEvalJob, "_build_evaluator", return_value=_FakeEvaluator())
    intake.evaluation_exists = False
    client = intake.client()
    ctx = _job_context(tmp_path)

    with pytest.raises(PublicationFailedError):
        AsyncAgentEvalJob().run(_job_spec().model_dump(), ctx=ctx, async_client=client)

    assert (ctx.storage.persistent / "agent-eval" / "trials.jsonl").exists()
    assert (ctx.storage.persistent / "results" / "agent-eval-results").exists()


def test_job_completes_when_optional_publication_fails(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    mocker.patch.object(AsyncAgentEvalJob, "_build_evaluator", return_value=_FakeEvaluator())
    intake.evaluation_exists = False
    client = intake.client()

    result = AsyncAgentEvalJob().run(
        _job_spec(required=False).model_dump(),
        ctx=_job_context(tmp_path),
        async_client=client,
    )

    assert result["status"] == HelixJobStatus.COMPLETED
    assert result["publication"]["status"] == HelixJobStatus.ERROR
    assert "does not exist" in result["publication"]["error"]


def test_job_publication_requires_a_run_start_time(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    # Without `started_at` the trajectory would fall back to Intake's per-request ingest clock, and
    # re-publishing would duplicate spans instead of replacing them. Refuse rather than write rows
    # that can never be collapsed.
    mocker.patch.object(AsyncAgentEvalJob, "_build_evaluator", return_value=_FakeEvaluator(started_at=None))

    result = AsyncAgentEvalJob().run(
        _job_spec(required=False).model_dump(),
        ctx=_job_context(tmp_path),
        async_client=intake.client(),
    )

    assert result["publication"]["status"] == HelixJobStatus.ERROR
    assert "started_at" in result["publication"]["error"]


# --- dataset-driven (row) eval wiring ---------------------------------------


class _FakeRowEvaluator:
    """Stand-in for the row Evaluator, returning one scored row."""

    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None

    def run_sync(self, **kwargs: Any) -> EvaluationResult:
        # Drives a real loop to completion the way the row `Evaluator` does, so publication
        # afterwards runs against an already-closed loop.
        return run_sync(self._run)

    async def _run(self) -> EvaluationResult:
        self.loop = asyncio.get_running_loop()
        return EvaluationResult(
            row_scores=[
                RowScore(
                    row_index=0,
                    item={"question": "2+2?", "qid": "q-1"},
                    sample={"output_text": "4", "response": {}},
                    metrics={"exact_match": [MetricOutput(name="score", value=1.0)]},
                    requests=[],
                )
            ],
            aggregate_scores=AggregatedMetricResult(scores=[]),
        )


def _evaluate_spec(*, required: bool = True, **intake: Any) -> EvaluateSpec:
    return EvaluateSpec(
        metrics=[_INLINE_METRIC],
        dataset=[{"question": "2+2?", "qid": "q-1"}],
        target=Model(name="gpt-4o", url="http://model"),
        params=RunConfigOnlineModel(),
        publication=RowPublicationSpec(
            intake=RowIntakePublicationSpec(evaluation_name="eval-1", agent_name="a", required=required, **intake)
        ),
    )


def test_evaluate_job_does_not_publish_without_a_publication_spec(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=_FakeRowEvaluator())
    client = intake.client()

    spec = EvaluateSpec(metrics=[_INLINE_METRIC], dataset=[{"question": "2+2?"}])
    result = AsyncEvaluateJob().run(spec.model_dump(), ctx=_job_context(tmp_path, job_id="job-1"), async_client=client)

    assert "publication" not in result
    assert intake.atif_requests == []


def test_evaluate_job_persists_the_run_identity_it_published_under(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    # `EvaluationResult` carries no timings, so without this artifact a re-publish would have to mint
    # a new `started_at` — a different span `start_time` for the same session, which writes a second
    # trajectory rather than replacing the first.
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=_FakeRowEvaluator())
    client = intake.client()
    ctx = _job_context(tmp_path, job_id="job-1")

    AsyncEvaluateJob().run(_evaluate_spec().model_dump(), ctx=ctx, async_client=client)

    # Registered as its own artifact, like the sibling score files — a re-publish should not have to
    # unpack the artifacts directory to recover the identity it must reuse.
    registered = ctx.storage.persistent / "results" / "run-metadata"
    assert registered.exists()

    persisted = json.loads((ctx.storage.persistent / "artifacts" / "run-metadata.json").read_text())
    assert persisted["run_id"] == "job-1"
    published_session = intake.atif_requests[0]["session_id"]
    assert published_session.startswith(f"{persisted['run_id']}:")
    assert datetime.fromisoformat(intake.atif_requests[0]["steps"][0]["timestamp"]) == datetime.fromisoformat(
        persisted["started_at"]
    )


def test_evaluate_job_publishes_rows_through_the_real_sync_bridge(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    evaluator = _FakeRowEvaluator()
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=evaluator)
    client = intake.client()

    result = AsyncEvaluateJob().run(
        _evaluate_spec().model_dump(),
        ctx=_job_context(tmp_path, job_id="job-1"),
        async_client=client,
    )

    # The evaluator drove a loop to completion first; publication then ran on a different one,
    # reusing the same injected SDK. That crossing is what raises "Event loop is closed" when the
    # client is bound to a dead loop. It does not distinguish `run_sync` from a bare `asyncio.run` —
    # no loop is running at this point, so both behave the same here.
    ingest_loop = intake.atif_loops[0]
    assert evaluator.loop is not None
    assert evaluator.loop.is_closed()
    assert ingest_loop is not None
    assert ingest_loop is not evaluator.loop

    assert result["publication"]["status"] == HelixJobStatus.COMPLETED
    assert result["publication"]["trial_count"] == 1
    assert len(intake.atif_requests) == 1
    assert "job_id" not in intake.evaluation_metadata
    # The run identity is the job id, so re-publishing the same job replaces rather than duplicates.
    # The trial half is the row content hash, stable across runs and dataset reorderings.
    session_id = intake.atif_requests[0]["session_id"]
    assert session_id.startswith("job-1:")
    assert len(session_id.removeprefix("job-1:")) == 64


def test_evaluate_job_publishes_a_model_target_under_its_model_name_alone(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=_FakeRowEvaluator())
    client = intake.client()
    spec = EvaluateSpec(
        metrics=[_INLINE_METRIC],
        dataset=[{"question": "2+2?", "qid": "q-1"}],
        target=Model(name="gpt-4o", url="http://model"),
        params=RunConfigOnlineModel(),
        publication=RowPublicationSpec(intake=RowIntakePublicationSpec(evaluation_name="eval-1")),
    )

    result = AsyncEvaluateJob().run(spec.model_dump(), ctx=_job_context(tmp_path, job_id="job-1"), async_client=client)

    assert result["publication"]["status"] == HelixJobStatus.COMPLETED
    # No agent is invented: Intake reads a blank agent name as no agent, so `agent_names` stays
    # empty while the model identifies the run.
    agent = intake.atif_requests[0]["agent"]
    assert agent["name"] == ""
    assert agent["model_name"] == "gpt-4o"


def test_evaluate_job_uses_the_configured_test_case_id_column(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=_FakeRowEvaluator())
    client = intake.client()

    AsyncEvaluateJob().run(
        _evaluate_spec(test_case_id_field="qid").model_dump(),
        ctx=_job_context(tmp_path, job_id="job-1"),
        async_client=client,
    )

    assert intake.atif_requests[0]["session_id"] == "job-1:q-1"
    assert intake.atif_requests[0]["evaluation_context"]["test_case_name"] == "q-1"


def test_evaluate_job_without_a_job_id_cannot_publish(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    # A row result carries no run id of its own, so without a job id there is nothing stable to key
    # sessions on.
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=_FakeRowEvaluator())
    client = intake.client()

    result = AsyncEvaluateJob().run(
        _evaluate_spec(required=False).model_dump(),
        ctx=_job_context(tmp_path, job_id=None),
        async_client=client,
    )

    assert result["publication"]["status"] == HelixJobStatus.ERROR
    assert "job id" in result["publication"]["error"]
    assert intake.atif_requests == []


def test_evaluate_job_reports_a_bad_test_case_id_column(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=_FakeRowEvaluator())
    client = intake.client()

    result = AsyncEvaluateJob().run(
        _evaluate_spec(required=False, test_case_id_field="missing").model_dump(),
        ctx=_job_context(tmp_path, job_id="job-1"),
        async_client=client,
    )

    assert result["publication"]["status"] == HelixJobStatus.ERROR
    assert "missing" in result["publication"]["error"]
    assert intake.atif_requests == []


def test_row_model_target_publishes_without_an_agent_name() -> None:
    # A Model target names a model, not an agent. It publishes under its model name alone, so no
    # agent name is required, and none is invented.
    spec = EvaluateInputSpec(
        metrics=[_INLINE_METRIC],
        dataset=[{"question": "2+2?"}],
        target=Model(name="gpt-4o", url="http://model"),
        params=RunConfigOnlineModel(),
        publication=RowPublicationSpec(intake=RowIntakePublicationSpec(evaluation_name="eval-1")),
    )

    assert spec.publication is not None and spec.publication.intake is not None
    assert spec.publication.intake.agent_name is None
    assert target_agent_identity(spec.target) == (None, "gpt-4o")


def test_row_model_ref_target_publishes_without_an_agent_name() -> None:
    # Studio submits a model as a `workspace/name` ref, which names nothing until the service resolves it.
    spec = EvaluateInputSpec(
        metrics=[_INLINE_METRIC],
        dataset=[{"question": "2+2?"}],
        target="default/my-model",
        params=RunConfigOnlineModel(),
        publication=RowPublicationSpec(intake=RowIntakePublicationSpec(evaluation_name="eval-1")),
    )

    assert spec.publication is not None and spec.publication.intake is not None
    assert spec.publication.intake.agent_name is None


@pytest.mark.parametrize("name", ["", "   "])
def test_row_model_target_with_a_blank_name_and_no_agent_name_is_rejected_at_submit(name: str) -> None:
    # A model that names nothing leaves the run with neither an agent nor a model to attribute it to.
    with pytest.raises(ValidationError, match="agent_name` is required"):
        EvaluateInputSpec(
            metrics=[_INLINE_METRIC],
            dataset=[{"question": "2+2?"}],
            target=Model(name=name, url="http://model"),
            params=RunConfigOnlineModel(),
            publication=RowPublicationSpec(intake=RowIntakePublicationSpec(evaluation_name="eval-1")),
        )


def test_row_offline_evaluation_without_an_agent_name_is_rejected_at_submit() -> None:
    # No target at all means no identity of any kind, so the run would publish every trajectory unattributed.
    with pytest.raises(ValidationError, match="agent_name` is required"):
        EvaluateInputSpec(
            metrics=[_INLINE_METRIC],
            dataset=[{"question": "2+2?", "response": "4"}],
            publication=RowPublicationSpec(intake=RowIntakePublicationSpec(evaluation_name="eval-1")),
        )


def test_row_agent_target_derives_its_name() -> None:
    spec = EvaluateInputSpec(
        metrics=[_INLINE_METRIC],
        dataset=[{"question": "2+2?"}],
        target=NemoAgentToolkitAgent(name="my-agent", url="http://agent"),
        params=RunConfigOnline(),
        prompt_template="{{item.question}}",
        publication=RowPublicationSpec(intake=RowIntakePublicationSpec(evaluation_name="eval-1")),
    )
    assert target_agent_identity(spec.target) == ("my-agent", None)


# --- OTLP request budget ------------------------------------------------------


@pytest.mark.parametrize("spec_type", [IntakePublicationSpec, RowIntakePublicationSpec])
def test_otlp_request_budget_defaults_to_4_mib(spec_type: type[IntakePublicationSpec]) -> None:
    assert spec_type(evaluation_name="eval-1").max_otlp_request_bytes == 4 * 1024 * 1024


@pytest.mark.parametrize("spec_type", [IntakePublicationSpec, RowIntakePublicationSpec])
@pytest.mark.parametrize("budget", [0, -1])
def test_a_non_positive_otlp_request_budget_is_rejected(spec_type: type[IntakePublicationSpec], budget: int) -> None:
    with pytest.raises(ValidationError, match="max_otlp_request_bytes"):
        spec_type(evaluation_name="eval-1", max_otlp_request_bytes=budget)


def test_agent_publication_splits_otlp_traces_at_the_spec_budget(intake: InMemoryIntakeService) -> None:
    trace_id, root_id = "0123456789abcdef0123456789abcdef", "0102030405060708"
    spans = [{"traceId": trace_id, "spanId": root_id, "name": "agent run"}] + [
        {
            "traceId": trace_id,
            "spanId": f"{index:016x}",
            "parentSpanId": root_id,
            "name": f"child-{index}",
            "attributes": [{"key": "payload", "value": {"stringValue": "x" * 1000}}],
        }
        for index in range(1, 4)
    ]
    trace = EvidenceDescriptor(
        kind="trace", format="otlp", data={"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}
    )
    result = _result()
    result = result.model_copy(
        update={
            "trials": [
                result.trials[0].model_copy(update={"evidence": CandidateEvidence(descriptors={"trace": trace})})
            ]
        }
    )

    outcome = publish_agent_eval_result(
        result,
        spec=IntakePublicationSpec(evaluation_name="eval-1", agent_name="a", max_otlp_request_bytes=2500),
        target=None,
        workspace="default",
        intake=intake.client(),
    )

    assert outcome.status == HelixJobStatus.COMPLETED
    bodies = [request["body"] for request in intake.otlp_requests]
    assert len(bodies) > 1
    assert all(isinstance(body, bytes) and len(body) <= 2500 for body in bodies)


def test_evaluate_job_forwards_the_otlp_request_budget(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=_FakeRowEvaluator())
    forwarded = mocker.patch("nemo_evals.jobs.publication.publish_to_intake", wraps=publish_to_intake)

    AsyncEvaluateJob().run(
        _evaluate_spec(max_otlp_request_bytes=2_097_152).model_dump(),
        ctx=_job_context(tmp_path, job_id="job-1"),
        async_client=intake.client(),
    )

    assert forwarded.call_args.kwargs["max_otlp_request_bytes"] == 2_097_152


def test_spec_accepts_the_deprecated_evaluation_id_alias() -> None:
    spec = IntakePublicationSpec.model_validate({"evaluation_id": "eval-a"})
    assert spec.evaluation_name == "eval-a"
    assert IntakePublicationSpec.model_validate({"evaluation_name": "eval-a"}) == spec


def test_spec_serializes_evaluation_name_only() -> None:
    dumped = IntakePublicationSpec.model_validate({"evaluation_id": "eval-a"}).model_dump()
    assert dumped["evaluation_name"] == "eval-a"
    assert "evaluation_id" not in dumped


def test_spec_rejects_both_the_name_and_its_alias() -> None:
    with pytest.raises(ValueError, match="deprecated alias"):
        IntakePublicationSpec.model_validate({"evaluation_name": "a", "evaluation_id": "a"})


def test_outcome_reads_a_job_output_stored_before_the_rename() -> None:
    legacy = {"status": HelixJobStatus.COMPLETED, "evaluation_id": "eval-1"}
    outcome = PublicationOutcome.model_validate(legacy)
    assert outcome.evaluation_name == "eval-1"
    assert "evaluation_id" not in outcome.model_dump()


# --- the agent's own trace ---------------------------------------------------


_PLATFORM_AGENT_URL = "http://agent.test/apis/agents/v2/workspaces/default/agents/triage/-/v1/chat/completions"


def _agent_row_spec(dataset: list[dict[str, Any]], **intake: Any) -> EvaluateSpec:
    return EvaluateSpec(
        metrics=[_INLINE_METRIC],
        dataset=dataset,
        target=GenericAgent(
            url=_PLATFORM_AGENT_URL,
            name="triage",
            format=AgentFormat.GENERIC,
            body={"messages": [{"role": "user", "content": "{{question}}"}]},
            response_path="$.choices[0].message.content",
        ),
        params=RunConfigOnline(),
        prompt_template={"question": "{{item.question}}"},
        field_mapping=FieldMapping(input="question"),
        publication=RowPublicationSpec(intake=RowIntakePublicationSpec(evaluation_name="eval-1", **intake)),
    )


def _recording_agent(headers: list[httpx.Headers]) -> Callable[..., httpx.Response]:
    """An agent that records the headers of each request it answers."""

    def answer(request: httpx.Request) -> httpx.Response:
        headers.append(request.headers)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "4"}}]})

    return answer


@pytest.fixture
def agent_and_intake() -> Iterator[tuple[InMemoryIntakeService, list[httpx.Headers]]]:
    service = InMemoryIntakeService()
    headers: list[httpx.Headers] = []
    with respx.mock(assert_all_called=False) as router:
        router.route(host=urlsplit(INTAKE_TEST_BASE_URL).hostname).mock(side_effect=service)
        router.route(host="agent.test").mock(side_effect=_recording_agent(headers))
        yield service, headers


def _sent_rows(headers: list[httpx.Headers]) -> set[tuple[str, str]]:
    return {(decode_eval_header(h[EVAL_SESSION_HEADER]), decode_eval_header(h[EVAL_TEST_CASE_HEADER])) for h in headers}


@pytest.mark.parametrize(("test_case_id_field", "second_qid"), [(None, "q-2"), ("qid", "q-2"), ("qid", " café 2 ")])
def test_each_agent_row_is_told_the_session_its_scores_are_published_under(
    tmp_path: Path,
    agent_and_intake: tuple[InMemoryIntakeService, list[httpx.Headers]],
    test_case_id_field: str | None,
    second_qid: str,
) -> None:
    # Intake shows a row on the agent's trace only when the trace's tag is the session id of the row's
    # published copy. The real SDK path, field mapping and a repeated row included: the session id the
    # agent is sent must be the one publishing later computes for that row.
    service, headers = agent_and_intake
    dataset = [{"question": "2+2?", "qid": "q-1"}, {"question": "3+3?", "qid": second_qid}]
    if test_case_id_field is None:
        dataset.append(dict(dataset[0]))

    AsyncEvaluateJob().run(
        _agent_row_spec(dataset, test_case_id_field=test_case_id_field).model_dump(),
        ctx=_job_context(tmp_path, job_id="job-1"),
        async_client=service.client(),
    )

    assert len(headers) == len(dataset)
    assert {(decode_eval_header(h[EVALUATION_HEADER]), h[EVAL_WORKSPACE_HEADER]) for h in headers} == {
        ("eval-1", "default")
    }
    published = {(body["session_id"], body["evaluation_context"]["test_case_name"]) for body in service.atif_requests}
    assert len(published) == len(dataset)
    assert _sent_rows(headers) == published
    assert {row["session_id"] for row in service.evaluator_result_requests} == {session for session, _ in published}


def test_a_rerun_of_the_job_tags_and_publishes_each_row_under_its_first_session(
    tmp_path: Path, agent_and_intake: tuple[InMemoryIntakeService, list[httpx.Headers]]
) -> None:
    # A rerun shares the failed attempt's persistent storage. It must reuse the eval sessions, or the
    # Evaluation counts every row once per attempt.
    service, headers = agent_and_intake
    dataset = [{"question": "2+2?"}, {"question": "3+3?"}]
    ctx = _job_context(tmp_path, job_id="job-1")

    for _ in range(2):
        AsyncEvaluateJob().run(_agent_row_spec(dataset).model_dump(), ctx=ctx, async_client=service.client())

    first_attempt, rerun = headers[: len(dataset)], headers[len(dataset) :]
    assert _sent_rows(rerun) == _sent_rows(first_attempt)
    assert {body["session_id"] for body in service.atif_requests} == {
        session for session, _ in _sent_rows(first_attempt)
    }


def test_an_empty_stored_run_id_is_replaced_before_any_row_is_tagged(
    tmp_path: Path, agent_and_intake: tuple[InMemoryIntakeService, list[httpx.Headers]]
) -> None:
    # An attempt that crashed while storing its run id can leave the file empty. Reusing "" would turn the
    # headers off and publish every row under a session id with no job in it, shared by every such job.
    service, headers = agent_and_intake
    ctx = _job_context(tmp_path, job_id="job-1")
    (ctx.storage.persistent / TAGGING_RUN_ID_FILE_NAME).write_text("", encoding="utf-8")

    AsyncEvaluateJob().run(_agent_row_spec([{"question": "2+2?"}]).model_dump(), ctx=ctx, async_client=service.client())

    ((session, _),) = _sent_rows(headers)
    assert session.startswith("job-1.")
    assert {body["session_id"] for body in service.atif_requests} == {session}
    assert (ctx.storage.persistent / TAGGING_RUN_ID_FILE_NAME).read_text(encoding="utf-8") == session.split(":")[0]


def test_a_rows_eval_session_cannot_be_derived_from_the_job_and_row_ids(tmp_path: Path) -> None:
    # Anyone who can see the job knows its id and the dataset's row ids. A trace they tag must not be able
    # to take over a row in Intake, so the session id also carries a secret the job keeps.
    sent: list[set[tuple[str, str]]] = []
    for attempt in ("first", "second"):
        (tmp_path / attempt).mkdir()
        service = InMemoryIntakeService()
        headers: list[httpx.Headers] = []
        with respx.mock(assert_all_called=False) as router:
            router.route(host=urlsplit(INTAKE_TEST_BASE_URL).hostname).mock(side_effect=service)
            router.route(host="agent.test").mock(side_effect=_recording_agent(headers))
            AsyncEvaluateJob().run(
                _agent_row_spec([{"question": "2+2?"}]).model_dump(),
                ctx=_job_context(tmp_path / attempt, job_id="job-1"),
                async_client=service.client(),
            )
        sent.append(_sent_rows(headers))

    assert sent[0] != sent[1]


def test_rows_sent_to_a_model_carry_no_eval_headers(
    tmp_path: Path, mocker: MockerFixture, intake: InMemoryIntakeService
) -> None:
    mocker.patch("nemo_evals.jobs.job_evaluator.Evaluator", return_value=_FakeRowEvaluator())
    build = mocker.spy(LocalBackend, "__init__")

    AsyncEvaluateJob().run(
        _evaluate_spec().model_dump(), ctx=_job_context(tmp_path, job_id="job-1"), async_client=intake.client()
    )

    backend = build.call_args.args[0]
    assert backend.row_headers is None


@pytest.mark.parametrize(
    "target_update",
    [{"url": "http://agent.test/v1/chat/completions"}, {"api_key_secret": "agent-key"}],
    ids=["outside-the-platform", "own-credential"],
)
def test_agents_not_called_through_the_platform_route_get_no_eval_headers(
    tmp_path: Path,
    agent_and_intake: tuple[InMemoryIntakeService, list[httpx.Headers]],
    target_update: dict[str, Any],
) -> None:
    service, headers = agent_and_intake
    spec = _agent_row_spec([{"question": "2+2?"}])
    assert spec.target is not None
    spec.target = spec.target.model_copy(update=target_update)

    AsyncEvaluateJob().run(spec.model_dump(), ctx=_job_context(tmp_path, job_id="job-1"), async_client=service.client())

    assert len(headers) == 1
    assert EVAL_SESSION_HEADER not in headers[0]


@pytest.mark.parametrize(("job_id", "publish"), [(None, True), ("job-1", False)])
def test_agent_rows_carry_no_eval_headers_without_a_job_id_and_a_publication(
    tmp_path: Path,
    agent_and_intake: tuple[InMemoryIntakeService, list[httpx.Headers]],
    job_id: str | None,
    publish: bool,
) -> None:
    service, headers = agent_and_intake
    spec = _agent_row_spec([{"question": "2+2?"}], required=False)
    if not publish:
        spec.publication = None

    AsyncEvaluateJob().run(spec.model_dump(), ctx=_job_context(tmp_path, job_id=job_id), async_client=service.client())

    assert len(headers) == 1
    assert EVAL_SESSION_HEADER not in headers[0]


_REPEATED_QID = [{"question": "2+2?", "qid": "q-1"}, {"question": "3+3?", "qid": "q-1"}]


def test_a_repeated_test_case_id_sends_no_eval_headers_when_publication_is_optional(
    tmp_path: Path, agent_and_intake: tuple[InMemoryIntakeService, list[httpx.Headers]]
) -> None:
    service, headers = agent_and_intake
    spec = _agent_row_spec(_REPEATED_QID, test_case_id_field="qid", required=False)

    result = AsyncEvaluateJob().run(
        spec.model_dump(), ctx=_job_context(tmp_path, job_id="job-1"), async_client=service.client()
    )

    assert [EVAL_SESSION_HEADER in h for h in headers] == [False, False]
    assert "share test case id" in result["publication"]["error"]


def test_a_repeated_test_case_id_fails_a_required_publication_before_any_row_is_sent(
    tmp_path: Path, agent_and_intake: tuple[InMemoryIntakeService, list[httpx.Headers]]
) -> None:
    service, headers = agent_and_intake
    spec = _agent_row_spec(_REPEATED_QID, test_case_id_field="qid", required=True)

    with pytest.raises(PublicationFailedError, match="share test case id"):
        AsyncEvaluateJob().run(
            spec.model_dump(), ctx=_job_context(tmp_path, job_id="job-1"), async_client=service.client()
        )

    assert headers == []
    assert service.atif_requests == []


_ANSWER_METRIC = MetricInline.model_validate(
    bundle_metric(
        ExactMatchMetric(reference="4", candidate="{{sample.output_text}}"), HybridMetricBundlePackager()
    ).model_dump(mode="json")
)


def _agent_trial_spec(*, target_update: dict[str, Any] | None = None, publish: bool = True) -> AgentEvalSpec:
    """An agent evaluation of two tasks against a deployed agent."""
    agent = GenericAgent(
        url=_PLATFORM_AGENT_URL,
        name="triage",
        format=AgentFormat.GENERIC,
        body={"messages": [{"role": "user", "content": "{{instruction}}"}]},
        response_path="$.choices[0].message.content",
    )
    return AgentEvalSpec(
        tasks=[
            ResolvedTask(
                id=task_id,
                spec=ResolvedEvaluatorTaskDefinition(
                    kind="evaluator",
                    intent="Answer.",
                    inputs=TaskInputs.model_validate({"instruction": "2+2?"}),
                    metrics=[_ANSWER_METRIC],
                ),
            )
            for task_id in ("task-1", "task-2")
        ],
        target=AgentTarget(agent=agent.model_copy(update=target_update)),
        publication=PublicationSpec(intake=IntakePublicationSpec(evaluation_name="eval-1")) if publish else None,
    )


@pytest.mark.parametrize("job_id", ["job-1", None], ids=["platform-job", "local-run"])
def test_each_agent_eval_trial_is_told_the_session_its_scores_are_published_under(
    tmp_path: Path, agent_and_intake: tuple[InMemoryIntakeService, list[httpx.Headers]], job_id: str | None
) -> None:
    # As for dataset rows: Intake shows the trial on the agent's trace only when both name the same session.
    service, headers = agent_and_intake

    AsyncAgentEvalJob().run(
        _agent_trial_spec().model_dump(), ctx=_job_context(tmp_path, job_id=job_id), async_client=service.client()
    )

    assert {(decode_eval_header(h[EVALUATION_HEADER]), h[EVAL_WORKSPACE_HEADER]) for h in headers} == {
        ("eval-1", "default")
    }
    published = {(body["session_id"], body["evaluation_context"]["test_case_name"]) for body in service.atif_requests}
    assert {test_case for _, test_case in published} == {"task-1", "task-2"}
    assert len(headers) == 2
    assert _sent_rows(headers) == published
    assert {row["session_id"] for row in service.evaluator_result_requests} == {session for session, _ in published}


@pytest.mark.parametrize(
    ("job_id", "same_sessions"), [("job-1", True), (None, False)], ids=["rerun-of-a-job", "two-local-runs"]
)
def test_only_a_rerun_of_the_same_job_reuses_its_agent_eval_sessions(
    tmp_path: Path,
    agent_and_intake: tuple[InMemoryIntakeService, list[httpx.Headers]],
    job_id: str | None,
    same_sessions: bool,
) -> None:
    # A rerun must reuse the failed attempt's sessions, or the Evaluation counts every trial once per attempt.
    # Two local runs can share an output directory and are still two runs.
    service, headers = agent_and_intake
    ctx = _job_context(tmp_path, job_id=job_id)

    for _ in range(2):
        AsyncAgentEvalJob().run(_agent_trial_spec().model_dump(), ctx=ctx, async_client=service.client())

    first, second = _sent_rows(headers[:2]), _sent_rows(headers[2:])
    assert (first == second) is same_sessions
    assert {body["session_id"] for body in service.atif_requests} == {session for session, _ in first | second}


@pytest.mark.parametrize(
    ("target_update", "publish"),
    [
        ({"url": "http://agent.test/v1/chat/completions"}, True),
        ({"api_key_secret": SecretRef("agent-key")}, True),
        ({}, False),
    ],
    ids=["outside-the-platform", "own-credential", "no-publication"],
)
def test_agent_eval_trials_carry_no_eval_headers_unless_a_platform_agents_run_is_published(
    tmp_path: Path,
    agent_and_intake: tuple[InMemoryIntakeService, list[httpx.Headers]],
    target_update: dict[str, Any],
    publish: bool,
) -> None:
    service, headers = agent_and_intake
    ctx = _job_context(tmp_path, job_id="job-1")

    AsyncAgentEvalJob().run(
        _agent_trial_spec(target_update=target_update, publish=publish).model_dump(),
        ctx=ctx,
        async_client=service.client(),
    )

    assert len(headers) == 2
    assert all(EVAL_SESSION_HEADER not in h for h in headers)
    assert not (ctx.storage.persistent / TAGGING_RUN_ID_FILE_NAME).exists()
