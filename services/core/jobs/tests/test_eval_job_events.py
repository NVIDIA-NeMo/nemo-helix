# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from nemo_helix_plugin.jobs.lifecycle import JOB_SUBMISSION_METADATA_KEY, JobAttribution, JobSubmissionMetadata
from nemo_helix_plugin.jobs.types import HelixJobSortField, HelixJobStepWithContext
from nhx.common.auth import AuthContext
from nhx.common.auth.client import AuthClient
from nhx.common.auth.models import Principal
from nhx.common.config import AuthConfig
from nhx.common.entities import DEFAULT_WORKSPACE, EntityClient
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs import job_lifecycle_events
from nhx.core.jobs.api.v2.jobs.endpoints import create_job
from nhx.core.jobs.api.v2.jobs.schemas import (
    CreateHelixJobRequest,
    HelixJobResponse,
    HelixJobStepsListFilter,
    UpdateHelixJobRequest,
)
from nhx.core.jobs.app import dispatcher as dispatcher_module
from nhx.core.jobs.app.dispatcher import JobDispatcher
from nhx.core.jobs.controllers.concurrency_admission import ConcurrencyAdmission, round_robin_by_user
from nhx.core.jobs.entities import HelixJob, HelixJobStep, JobsUserConcurrencyLimit
from nhx.core.jobs.job_groups import HelixJobGroup, JobGroupControllerState, JobGroupMember, JobGroupSubmission
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

from services.core.jobs.tests.controllers.client_mocks import paginated_response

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


async def first_step(dispatcher: JobDispatcher, job_id: str, *, workspace: str = DEFAULT_WORKSPACE) -> HelixJobStep:
    step = await dispatcher.get_current_job_step_by_name(job_id, "basic", workspace)
    assert step is not None
    return step


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("job_type", "runner"),
    [("agent-evaluate", "gym"), ("taskset-task", "harbor"), ("evaluate", "other"), ("some-job", None)],
)
async def test_saved_submission_attribution_survives_replays_and_never_exports_config(
    mock_dispatcher: JobDispatcher,
    mock_store: EntityClient,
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
    active_job = await mock_store.get_by_id(HelixJob, job.id)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.COMPLETED)
    completed_job = await mock_store.get_by_id(HelixJob, job.id)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.COMPLETED)

    attribution = {"plugin": "evals", "job_type": job_type}
    if runner is not None:
        attribution["runner"] = runner
    assert lifecycle_records(eval_log_exporter) == [
        {
            "event": _EVENT,
            "job_id": job.id,
            "workspace": DEFAULT_WORKSPACE,
            "attempt_id": step.attempt_id,
            "attempt_seq": 0,
            "status": status,
            "job_version": version,
            **attribution,
        }
        for status, version in (("active", active_job.db_version), ("completed", completed_job.db_version))
    ]


@pytest.mark.asyncio
async def test_lifecycle_events_can_be_ordered_when_an_earlier_write_returns_last(
    mock_dispatcher: JobDispatcher,
    mock_store: EntityClient,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = await submit(mock_dispatcher, with_attribution(sample_platform_job_request, "agent-evaluate", "gym"))
    step = await first_step(mock_dispatcher, job.id)
    active_saved = asyncio.Event()
    release_active_response = asyncio.Event()
    update = EntityClient.update

    async def delay_active_response(store, entity):
        saved = await update(store, entity)
        if isinstance(saved, HelixJob) and saved.id == job.id and saved.status == HelixJobStatus.ACTIVE:
            active_saved.set()
            await release_active_response.wait()
        return saved

    # Separate API workers share the database but each has its own mutation lock.
    monkeypatch.setattr(dispatcher_module, "_get_job_mutation_lock", lambda *_: asyncio.Lock())
    monkeypatch.setattr(EntityClient, "update", delay_active_response)

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE))
        await active_saved.wait()
        active_job = await mock_store.get_by_id(HelixJob, job.id)
        await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ERROR)
        error_job = await mock_store.get_by_id(HelixJob, job.id)
        release_active_response.set()

    events = lifecycle_records(eval_log_exporter)
    assert [(event["job_id"], event["attempt_id"], event["status"]) for event in events] == [
        (job.id, step.attempt_id, "error"),
        (job.id, step.attempt_id, "active"),
    ]
    assert [event["job_version"] for event in events] == [error_job.db_version, active_job.db_version]
    assert max(events, key=lambda event: event["job_version"])["status"] == "error"


@pytest.mark.asyncio
async def test_eval_submitters_keep_separate_quotas_for_attributed_and_grant_bearing_jobs(
    mock_dispatcher: JobDispatcher,
    mock_jobs_client: MagicMock,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
) -> None:
    alice = "alice@example.com"
    bob = "bob@example.com"
    eval_request = sample_platform_job_request.model_copy(
        update={
            "source": "nemo-evals.retrieve-eval",
            "custom_fields": {
                JOB_SUBMISSION_METADATA_KEY: {
                    "job_type": "retrieve-eval",
                    "runner": "other",
                    "use_submitter_quota": True,
                }
            },
        }
    )
    harbor_request = with_attribution(sample_platform_job_request, "taskset-task", "harbor").model_copy(
        update={
            "source": "evals.harbor-task",
            "service_attributes": {"result_publish": {"result_type": "agent_eval"}},
        }
    )
    for request, user, name, running in (
        (eval_request, alice, "alice-first", True),
        (eval_request, alice, "alice-second", False),
        (eval_request, bob, "bob-first", True),
        (eval_request, bob, "bob-second", False),
        (harbor_request, alice, "alice-taskset", False),
        (harbor_request, bob, "bob-taskset", False),
    ):
        job = await submit(
            mock_dispatcher, request.model_copy(update={"name": name}), Principal(id="service:evals", on_behalf_of=user)
        )
        if running:
            step = await first_step(mock_dispatcher, job.id)
            await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)

    steps, _ = await mock_dispatcher.list_steps(
        filter=HelixJobStepsListFilter(),
        sort=HelixJobSortField.CREATED_AT_ASC,
        limit=25,
        offset=0,
        workspace=DEFAULT_WORKSPACE,
    )
    # The scheduler uses the SDK model after the Jobs API serializes the server step.
    by_job = {step.job: HelixJobStepWithContext.model_validate_json(step.model_dump_json()) for step in steps}
    assert all(step.auth_context and step.auth_context.principal_id == "service:evals" for step in by_job.values())
    mock_jobs_client.list_steps.return_value = paginated_response(
        [step for step in by_job.values() if step.status == HelixJobStatus.ACTIVE]
    )
    workspaces = MagicMock()
    workspaces.get_workspace.return_value.data.return_value.limits = None
    overrides = MagicMock()
    overrides.list.return_value = MagicMock(
        data=[
            JobsUserConcurrencyLimit(
                name=JobsUserConcurrencyLimit.name_for_user(user),
                workspace="system",
                user_id=user,
                max_concurrent_jobs=limit,
            )
            for user, limit in ((alice, 1), (bob, 2))
        ],
        pagination=MagicMock(total_pages=1),
    )
    admission = ConcurrencyAdmission(
        mock_jobs_client,
        workspaces,
        executor_limits={},
        max_active_jobs_per_workspace=10,
        max_active_jobs_per_user=1,
        system_entities=overrides,
    )
    admission.begin_pass()

    alice_decision = admission.check(by_job["alice-second"])
    assert not alice_decision.admitted and "custom limit" in (alice_decision.reason or "")
    assert admission.check(by_job["bob-second"]).admitted
    assert not admission.check(by_job["alice-taskset"]).admitted
    assert not admission.check(by_job["bob-taskset"]).admitted

    # Release the first reservation so the Harbor Job can claim the same user's slot.
    admission.release(by_job["bob-second"])
    assert admission.check(by_job["bob-taskset"]).admitted
    assert not admission.check(by_job["bob-second"]).admitted
    queue = [by_job[name] for name in ("alice-first", "alice-second", "bob-first", "bob-second")]
    assert [step.job for step in round_robin_by_user(queue)] == [
        "alice-first",
        "bob-first",
        "alice-second",
        "bob-second",
    ]
    harbor_step = await first_step(mock_dispatcher, "bob-taskset")
    await mock_dispatcher.update_job_status_from_step(harbor_step, HelixJobStatus.ACTIVE)
    events = lifecycle_records(eval_log_exporter)
    assert {(event["plugin"], event["job_type"], event["runner"]) for event in events} == {
        ("evals", "retrieve-eval", "other"),
        ("evals", "taskset-task", "harbor"),
    }
    assert all("use_submitter_quota" not in event for event in events)


@pytest.mark.asyncio
async def test_grantless_retrieval_jobs_use_the_original_delegating_services_quota(
    mock_dispatcher: JobDispatcher,
    mock_jobs_client: MagicMock,
    sample_platform_job_request: CreateHelixJobRequest,
) -> None:
    for name, actor in (("first", "service:caller-a"), ("second", "service:caller-a"), ("third", "service:caller-b")):
        request = sample_platform_job_request.model_copy(update={"name": name, "source": "nemo-evals.retrieve-eval"})
        await submit(mock_dispatcher, request, Principal(id=actor, on_behalf_of="alice@example.com"))

    steps, _ = await mock_dispatcher.list_steps(
        filter=HelixJobStepsListFilter(),
        sort=HelixJobSortField.CREATED_AT_ASC,
        limit=10,
        offset=0,
        workspace=DEFAULT_WORKSPACE,
    )
    by_job = {step.job: HelixJobStepWithContext.model_validate_json(step.model_dump_json()) for step in steps}
    mock_jobs_client.list_steps.return_value = paginated_response([])
    workspaces = MagicMock()
    workspaces.get_workspace.return_value.data.return_value.limits = None
    admission = ConcurrencyAdmission(
        mock_jobs_client,
        workspaces,
        executor_limits={},
        max_active_jobs_per_workspace=10,
        max_active_jobs_per_user=1,
    )
    admission.begin_pass()

    assert admission.check(by_job["first"]).admitted
    assert not admission.check(by_job["second"]).admitted
    assert admission.check(by_job["third"]).admitted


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
    first_attempt_id = step.attempt_id
    if first_attempt_started:
        step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ERROR)
    await mock_dispatcher.rerun_job(job.id, DEFAULT_WORKSPACE)

    step = await first_step(mock_dispatcher, job.id)
    retry_attempt_id = step.attempt_id
    assert retry_attempt_id != first_attempt_id
    step, _ = await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ACTIVE)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.COMPLETED)
    events = lifecycle_records(eval_log_exporter)
    first_attempt_statuses = ("active", "error") if first_attempt_started else ("error",)
    assert [(event["attempt_id"], event["attempt_seq"], event["status"]) for event in events] == [
        *((first_attempt_id, 0, status) for status in first_attempt_statuses),
        (retry_attempt_id, 1, "created"),
        (retry_attempt_id, 1, "active"),
        (retry_attempt_id, 1, "completed"),
    ]
    assert {(event["job_id"], event["runner"], event["job_type"]) for event in events} == {
        (job.id, "harbor", "taskset-task")
    }
    versions = [event["job_version"] for event in events]
    assert versions == sorted(set(versions))


@pytest.mark.asyncio
async def test_rerun_reports_the_saved_attempt_when_its_first_step_cannot_be_created(
    mock_dispatcher: JobDispatcher,
    mock_store: EntityClient,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
) -> None:
    job = await submit(mock_dispatcher, with_attribution(sample_platform_job_request, "agent-evaluate", "gym"))
    step = await first_step(mock_dispatcher, job.id)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ERROR)
    create = mock_store.create

    async def create_with_unavailable_step(entity):
        if isinstance(entity, HelixJobStep):
            raise RuntimeError("Step write unavailable")
        return await create(entity)

    with patch.object(mock_store, "create", side_effect=create_with_unavailable_step):
        with pytest.raises(RuntimeError, match="Step write unavailable"):
            await mock_dispatcher.rerun_job(job.id, DEFAULT_WORKSPACE)

    attempt = await mock_dispatcher.get_current_attempt(job.id, DEFAULT_WORKSPACE)
    assert attempt is not None
    assert (attempt.seq, attempt.status) == (1, HelixJobStatus.CREATED)
    assert not await mock_dispatcher.has_first_attempt_step(attempt)
    assert [
        (event["attempt_id"], event["attempt_seq"], event["status"], event["runner"])
        for event in lifecycle_records(eval_log_exporter)
    ] == [
        (step.attempt_id, 0, "error", "gym"),
        (attempt.id, 1, "created", "gym"),
    ]


@pytest.mark.asyncio
async def test_group_retry_reports_only_the_persisted_publication(
    mock_dispatcher: JobDispatcher,
    mock_store: EntityClient,
    sample_platform_job_request: CreateHelixJobRequest,
    eval_log_exporter: InMemoryLogRecordExporter,
) -> None:
    request = sample_platform_job_request.model_copy(update={"project": None})
    workspace = "system"
    auth_context = AuthContext(principal_id="alice")
    group = await mock_store.create(
        HelixJobGroup(
            name="evaluation-group",
            workspace=workspace,
            controller_state=JobGroupControllerState(),
            submission=JobGroupSubmission(
                source=request.source, template=request.platform_spec, members=[JobGroupMember()]
            ),
        )
    )
    member = await mock_dispatcher.create_group_member(request, workspace, group_id=group.id, auth_context=auth_context)
    job = await mock_store.get_by_id(HelixJob, member.id)
    initial = await mock_dispatcher.prepare_group_attempt(job, request, "first")
    await mock_dispatcher.publish_group_attempt(job, initial, auth_context)
    step = await first_step(mock_dispatcher, job.id, workspace=workspace)
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.ERROR)

    job = await mock_store.get_by_id(HelixJob, job.id)
    retry = await mock_dispatcher.prepare_group_attempt(job, request, "retry")
    # Seed a stored attributed attempt to exercise publication independently of submission.
    retry.submission_attribution = JobAttribution(plugin="evals", job_type="evaluate", runner="other")
    retry = await mock_store.update(retry)
    with patch.object(mock_store, "update", side_effect=RuntimeError("Job write unavailable")):
        with pytest.raises(RuntimeError, match="Job write unavailable"):
            await mock_dispatcher.publish_group_attempt(job, retry, auth_context)

    job = await mock_store.get_by_id(HelixJob, job.id)
    assert job.current_attempt_id == initial.id
    assert not lifecycle_records(eval_log_exporter)

    await mock_dispatcher.publish_group_attempt(job, retry, auth_context)
    job = await mock_store.get_by_id(HelixJob, job.id)
    await mock_dispatcher.publish_group_attempt(job, retry, auth_context)

    assert job.current_attempt_id == retry.id
    assert await mock_dispatcher.has_first_attempt_step(retry)
    assert lifecycle_records(eval_log_exporter) == [
        {
            "event": _EVENT,
            "job_id": job.id,
            "workspace": workspace,
            "attempt_id": retry.id,
            "attempt_seq": 1,
            "status": "created",
            "job_version": job.db_version,
            "plugin": "evals",
            "job_type": "evaluate",
            "runner": "other",
        }
    ]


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
