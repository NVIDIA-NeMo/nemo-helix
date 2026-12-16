# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from collections.abc import Iterator

import pytest
from nemo_helix_plugin.jobs.lifecycle import JOB_SUBMISSION_METADATA_KEY, JobSubmissionMetadata
from nhx.common.auth.client import AuthClient
from nhx.common.auth.models import Principal
from nhx.common.config import AuthConfig
from nhx.common.entities import DEFAULT_WORKSPACE
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs import job_lifecycle_events
from nhx.core.jobs.api.v2.jobs.endpoints import create_job
from nhx.core.jobs.api.v2.jobs.schemas import CreateHelixJobRequest, HelixJobResponse, UpdateHelixJobRequest
from nhx.core.jobs.app.dispatcher import JobDispatcher
from nhx.core.jobs.entities import HelixJobStep
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

_EVALS = Principal(id="service:evals", on_behalf_of="alice@example.com")
_EVENT = "nhx.evals.job.lifecycle"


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
        assert record.log_record.timestamp is not None
        assert isinstance(record.log_record.body, str)
        event = json.loads(record.log_record.body)
        assert record.log_record.event_name == event["event"]
        events.append(event)
    return events


class _AllowedAuthClient(AuthClient):
    async def on_behalf_of_has_permissions(self, workspace_id: str, permissions: list[str]) -> bool:
        return True


async def submit(
    dispatcher: JobDispatcher,
    request: CreateHelixJobRequest,
    principal: Principal = _EVALS,
    *,
    auth_enabled: bool = True,
) -> HelixJobResponse:
    auth_client = _AllowedAuthClient(principal=principal, config=AuthConfig(enabled=auth_enabled))
    return await create_job(DEFAULT_WORKSPACE, request, auth_client, dispatcher)


def with_attribution(request: CreateHelixJobRequest, job_type: str, runner: str | None) -> CreateHelixJobRequest:
    return request.model_copy(
        update={
            "source": "nemo-evals.agent-evaluate",
            "custom_fields": JobSubmissionMetadata(job_type=job_type, runner=runner).add_to_custom_fields(
                {"keep": "custom field"}
            ),
        }
    )


async def first_step(dispatcher: JobDispatcher, job_id: str) -> HelixJobStep:
    step = await dispatcher.get_current_job_step_by_name(job_id, "basic", DEFAULT_WORKSPACE)
    assert step is not None
    return step


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("job_type", "runner"),
    [("agent-evaluate", "gym"), ("taskset-task", "harbor"), ("evaluate", "other"), ("some-job", None)],
)
async def test_saved_submission_attribution_survives_replays_and_never_exports_config(
    mock_dispatcher: JobDispatcher,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
    job_type: str,
    runner: str | None,
) -> None:
    request = with_attribution(sample_platform_job_request, job_type, runner)
    job = await submit(mock_dispatcher, request)
    assert job.custom_fields == {"keep": "custom field"}
    step = await first_step(mock_dispatcher, job.id)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.COMPLETED)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.COMPLETED)

    attribution = {"plugin": "evals", "job_type": job_type}
    if runner is not None:
        attribution["runner"] = runner
    assert lifecycle_records(eval_log_exporter) == [
        {"event": _EVENT, "job_id": job.id, "attempt_seq": 0, "status": status, **attribution}
        for status in ("active", "completed")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("principal", "auth_enabled", "plugin"),
    [
        pytest.param(Principal(id="alice@example.com"), True, None, id="direct-user"),
        pytest.param(Principal(id="service:evals"), True, None, id="undelegated-service"),
        pytest.param(Principal(id="service-account:ci", on_behalf_of="alice@example.com"), True, None, id="account"),
        pytest.param(Principal(id="service:jobs", on_behalf_of="alice@example.com"), True, None, id="workload"),
        pytest.param(_EVALS, False, None, id="auth-off"),
        pytest.param(
            Principal(id="service:agents", on_behalf_of="alice@example.com"), True, "agents", id="other-service"
        ),
    ],
)
async def test_jobs_derive_plugin_from_authenticated_service_instead_of_the_requested_source(
    mock_dispatcher: JobDispatcher,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
    principal: Principal,
    auth_enabled: bool,
    plugin: str | None,
) -> None:
    request = with_attribution(sample_platform_job_request, "agent-evaluate", "gym")
    job = await submit(mock_dispatcher, request, principal, auth_enabled=auth_enabled)
    assert job.source == "nemo-evals.agent-evaluate"
    assert job.custom_fields == {"keep": "custom field"}
    step = await first_step(mock_dispatcher, job.id)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    events = lifecycle_records(eval_log_exporter)
    assert [event["plugin"] for event in events] == ([plugin] if plugin else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [None, {"job_type": "agent-evaluate", "runner": "gym", "plugin": "evals"}])
async def test_unattributed_jobs_and_forged_plugin_fields_do_not_emit_events(
    mock_dispatcher: JobDispatcher,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
    extra: dict | None,
) -> None:
    fields = {JOB_SUBMISSION_METADATA_KEY: extra} if extra is not None else {}
    request = sample_platform_job_request.model_copy(
        update={"source": "nemo-evals.agent-evaluate", "custom_fields": fields}
    )
    job = await submit(mock_dispatcher, request)
    step = await first_step(mock_dispatcher, job.id)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    assert not lifecycle_records(eval_log_exporter)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_attempt_started", [False, True])
async def test_attributed_rerun_keeps_job_identity_and_runner(
    mock_dispatcher: JobDispatcher,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
    first_attempt_started: bool,
) -> None:
    job = await submit(mock_dispatcher, with_attribution(sample_platform_job_request, "taskset-task", "harbor"))
    step = await first_step(mock_dispatcher, job.id)
    if first_attempt_started:
        step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ERROR)
    await mock_dispatcher.rerun_job(job.id, DEFAULT_WORKSPACE)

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
    assert {(event["job_id"], event["runner"], event["job_type"]) for event in events} == {
        (job.id, "harbor", "taskset-task")
    }


@pytest.mark.asyncio
async def test_replacing_a_definition_does_not_relabel_the_current_attempt_or_attribute_the_replacement(
    mock_dispatcher: JobDispatcher,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
) -> None:
    request = with_attribution(sample_platform_job_request, "agent-evaluate", "gym")
    job = await submit(mock_dispatcher, request)
    step = await first_step(mock_dispatcher, job.id)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    await mock_dispatcher.update_job(
        job.id,
        DEFAULT_WORKSPACE,
        UpdateHelixJobRequest(spec={"target": {"kind": "harbor"}}, platform_spec=request.platform_spec),
    )
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ERROR)
    await mock_dispatcher.rerun_job(job.id, DEFAULT_WORKSPACE)
    step = await first_step(mock_dispatcher, job.id)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.COMPLETED)

    assert [
        (event["attempt_seq"], event["status"], event["runner"]) for event in lifecycle_records(eval_log_exporter)
    ] == [
        (0, "active", "gym"),
        (0, "error", "gym"),
        (1, "created", "gym"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", [HelixJobStatus.CANCELLED, HelixJobStatus.COMPLETED])
async def test_attributed_job_without_observed_active_emits_only_its_outcome(
    mock_dispatcher: JobDispatcher,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
    terminal_status: HelixJobStatus,
) -> None:
    job = await submit(mock_dispatcher, with_attribution(sample_platform_job_request, "evaluate", "other"))
    if terminal_status == HelixJobStatus.CANCELLED:
        await mock_dispatcher.cancel_job(job.id, DEFAULT_WORKSPACE)
    else:
        step = await first_step(mock_dispatcher, job.id)
        step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.PENDING)
        await mock_dispatcher.update_job_status_from_step(step, terminal_status)
    assert [event["status"] for event in lifecycle_records(eval_log_exporter)] == [terminal_status.value]


@pytest.mark.asyncio
@pytest.mark.parametrize("sink_fails", [False, True])
async def test_attributed_job_status_persists_without_a_working_log_sink(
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
    job = await submit(mock_dispatcher, with_attribution(sample_platform_job_request, "evaluate", "other"))
    step = await first_step(mock_dispatcher, job.id)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.PENDING)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.COMPLETED)
    attempt = await mock_dispatcher.get_current_attempt(job.id, DEFAULT_WORKSPACE)
    assert attempt is not None
    assert attempt.status == HelixJobStatus.COMPLETED
