# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from collections.abc import Iterator

import pytest
from nemo_helix_plugin.jobs.lifecycle import JobRunnerClassifier
from nhx.common.entities import DEFAULT_WORKSPACE, EntityClient
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs import job_lifecycle_events
from nhx.core.jobs.api.v2.jobs.schemas import CreateHelixJobRequest
from nhx.core.jobs.app.dispatcher import JobDispatcher
from nhx.core.jobs.entities import HelixJobAttempt, HelixJobStep
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

_EVENT_NAME = "nhx.evals.job.lifecycle"


@pytest.fixture
def eval_log_exporter(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemoryLogRecordExporter]:
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider(shutdown_on_exit=False)
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    monkeypatch.setattr(job_lifecycle_events, "get_otel_event_logger", provider.get_logger)
    try:
        yield exporter
    finally:
        provider.shutdown()


def lifecycle_records(exporter: InMemoryLogRecordExporter) -> list[dict]:
    events = []
    for record in exporter.get_finished_logs():
        assert record.log_record.event_name == _EVENT_NAME
        assert record.log_record.timestamp is not None
        assert isinstance(record.log_record.body, str)
        events.append(json.loads(record.log_record.body))
    return events


async def first_step(dispatcher: JobDispatcher, job_id: str) -> HelixJobStep:
    step = await dispatcher.get_current_job_step_by_name(job_id, "basic", DEFAULT_WORKSPACE)
    assert step is not None
    return step


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "spec", "runner"),
    [
        ("nemo-evals.agent-evaluate", {"target": {"kind": "gym", "config": "private config"}}, "gym"),
        ("nemo-evals.agent-evaluate", {"target": {"kind": "harbor"}}, "harbor"),
        ("nemo-evals.agent-evaluate", {"target": {"kind": "fabric"}}, "other"),
        ("nemo-evals.agent-evaluate", {"target": None, "trials": [{"prompt": "private prompt"}]}, "other"),
        ("nemo-evals.agent-evaluate", {"target": None, "frozen_tasks": {"path": "private path"}}, "other"),
        ("nemo-evals.agent-evaluate", {"target": {"kind": "unrecognized runtime"}}, "unknown"),
        ("nemo-evals", {}, "other"),
        ("nemo-evals.retrieve-eval", {}, "other"),
        ("evals.harbor-task", {}, "harbor"),
        ("evals.taskset-bundle", {}, None),
        ("unrelated", {"target": {"kind": "gym"}}, None),
    ],
)
async def test_eval_job_emits_bounded_runner_and_persisted_lifecycle(
    mock_dispatcher: JobDispatcher,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
    source: str,
    spec: dict,
    runner: str | None,
) -> None:
    request = sample_platform_job_request.model_copy(update={"source": source, "spec": spec})
    job = await mock_dispatcher.create_job(request, DEFAULT_WORKSPACE)
    step = await first_step(mock_dispatcher, job.id)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.COMPLETED)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.COMPLETED)

    assert lifecycle_records(eval_log_exporter) == (
        [
            {"event": _EVENT_NAME, "job_id": job.id, "attempt_seq": 0, "runner": runner, "status": status}
            for status in ("active", "completed")
        ]
        if runner is not None
        else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("first_attempt_started", [False, True])
async def test_eval_job_rerun_retains_job_identity_and_reopens_outcome(
    mock_dispatcher: JobDispatcher,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
    first_attempt_started: bool,
) -> None:
    request = sample_platform_job_request.model_copy(update={"source": "evals.harbor-task"})
    job = await mock_dispatcher.create_job(request, DEFAULT_WORKSPACE)
    step = await first_step(mock_dispatcher, job.id)
    if first_attempt_started:
        step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ERROR)

    await mock_dispatcher.rerun_job(job.id, DEFAULT_WORKSPACE)
    reopened = lifecycle_records(eval_log_exporter)[-1]
    assert (reopened["job_id"], reopened["attempt_seq"], reopened["status"]) == (job.id, 1, "created")

    step = await first_step(mock_dispatcher, job.id)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.COMPLETED)
    events = lifecycle_records(eval_log_exporter)
    first_attempt = [(0, "active"), (0, "error")] if first_attempt_started else [(0, "error")]
    assert [(event["attempt_seq"], event["status"]) for event in events] == [
        *first_attempt,
        (1, "created"),
        (1, "active"),
        (1, "completed"),
    ]
    assert {(event["job_id"], event["runner"]) for event in events} == {(job.id, "harbor")}


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", [HelixJobStatus.CANCELLED, HelixJobStatus.COMPLETED])
async def test_eval_job_without_observed_active_emits_only_its_outcome(
    mock_dispatcher: JobDispatcher,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
    terminal_status: HelixJobStatus,
) -> None:
    request = sample_platform_job_request.model_copy(update={"source": "nemo-evals"})
    job = await mock_dispatcher.create_job(request, DEFAULT_WORKSPACE)
    if terminal_status == HelixJobStatus.CANCELLED:
        await mock_dispatcher.cancel_job(job.id, DEFAULT_WORKSPACE)
    else:
        step = await first_step(mock_dispatcher, job.id)
        step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.PENDING)
        await mock_dispatcher.update_job_status_from_step(step, terminal_status)
    assert [event["status"] for event in lifecycle_records(eval_log_exporter)] == [terminal_status.value]


@pytest.mark.asyncio
@pytest.mark.parametrize("sink_fails", [False, True])
async def test_eval_job_status_persists_without_a_working_log_sink(
    mock_dispatcher: JobDispatcher,
    sample_platform_job_request: CreateHelixJobRequest,
    monkeypatch: pytest.MonkeyPatch,
    sink_fails: bool,
) -> None:
    def unavailable(_name):
        if sink_fails:
            raise RuntimeError("log sink unavailable")
        return None

    monkeypatch.setattr(job_lifecycle_events, "get_otel_event_logger", unavailable)
    request = sample_platform_job_request.model_copy(update={"source": "nemo-evals"})
    job = await mock_dispatcher.create_job(request, DEFAULT_WORKSPACE)
    step = await first_step(mock_dispatcher, job.id)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.PENDING)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.COMPLETED)
    attempt = await mock_dispatcher.get_current_attempt(job.id, DEFAULT_WORKSPACE)
    assert attempt is not None
    assert attempt.status == HelixJobStatus.COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize("classifier_present", [False, True])
async def test_missing_or_failing_classifier_leaves_eval_job_lifecycle_intact(
    mock_dispatcher: JobDispatcher,
    mock_store: EntityClient,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
    monkeypatch: pytest.MonkeyPatch,
    classifier_present: bool,
) -> None:
    source = "nemo-evals.agent-evaluate"
    spec = {"target": {"kind": "gym"}}

    def broken_classifier(_source, snapshot):
        snapshot["target"]["kind"] = "harbor"
        raise RuntimeError("classifier failed")

    classifier = JobRunnerClassifier(frozenset({source}), broken_classifier)
    classifiers = {source: ("evals", classifier)} if classifier_present else {}
    monkeypatch.setattr(job_lifecycle_events, "discover_job_runner_classifiers", lambda: classifiers)
    request = sample_platform_job_request.model_copy(update={"source": source, "spec": spec})
    job = await mock_dispatcher.create_job(request, DEFAULT_WORKSPACE)
    step = await first_step(mock_dispatcher, job.id)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    _, attempt = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.COMPLETED)

    persisted = await mock_store.get_by_id(HelixJobAttempt, attempt.id)
    assert persisted.status == HelixJobStatus.COMPLETED
    assert persisted.spec == spec
    assert not lifecycle_records(eval_log_exporter)
