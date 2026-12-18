# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import datetime
import logging
import threading
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from kubernetes import client as kubernetes_client
from nemo_helix_plugin.client.errors import NemoHTTPError, NemoTransportError
from nemo_helix_plugin.jobs.constants import PERSISTENT_JOB_STORAGE_PATH_ENVVAR
from nhx.common.controller import Heartbeat, TrackLastExecutionTime
from nhx.common.entities import EntityConflictError, EntityNotFoundError
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.api.v2.jobs.schemas import HelixJobStepWithContext
from nhx.core.jobs.app.constants import STORAGE_SWEPT_AT
from nhx.core.jobs.app.providers import SubprocessExecutionProvider
from nhx.core.jobs.app.schemas import HelixJobEnvironmentVariable, HelixJobSpec, HelixJobStepSpec
from nhx.core.jobs.config import JobsStorageConfig
from nhx.core.jobs.controllers.backends import JobUpdate
from nhx.core.jobs.controllers.backends.exceptions import JobStorageError
from nhx.core.jobs.controllers.backends.kubernetes.common import (
    KubernetesObjectMetadata,
    reclaim_job_persistent_storage,
)
from nhx.core.jobs.controllers.backends.registry import BackendRegistry
from nhx.core.jobs.controllers.backends.test import MockDockerCPUJobBackend
from nhx.core.jobs.controllers.reconciler import RETENTION_PAGE_SIZE, JobReconciler
from nhx.core.jobs.entities import HelixJob, HelixJobAttempt, HelixJobStorageReclaim, JobStorageTarget
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from services.core.jobs.tests.controllers.client_mocks import data_response, paginated_response


@pytest.mark.parametrize("status", [HelixJobStatus.CANCELLED, HelixJobStatus.ERROR])
def test_job_reconciler_retries_terminal_child_cleanup_without_backend_sync(
    backend_registry, mock_nemo_client, mock_jobs_client, test_step_active, status
):
    step = test_step_active.model_copy(update={"status": status, "status_details": {"task_cleanup_pending": True}})
    # Active steps, terminal steps pending task cleanup, then stopped steps for storage retention.
    mock_jobs_client.list_steps.side_effect = [
        paginated_response([]),
        paginated_response([step]),
        paginated_response([]),
    ]
    reconciler = JobReconciler(backend_registry, mock_nemo_client)
    backend = backend_registry.get_backend(provider="cpu", profile="default")

    reconciler.step()

    assert backend.mock.sync_calls == []
    mock_jobs_client.update_job_step_status.assert_called_once()
    request = mock_jobs_client.update_job_step_status.call_args.kwargs
    assert request["body"].status == status
    assert request["body"].expected_step_id == step.id
    assert request["job"] == step.job
    assert request["workspace"] == step.workspace
    assert request["name"] == step.name


@pytest.mark.parametrize("status_code", [0, 422, 503])
def test_terminal_cleanup_query_failure_does_not_block_active_reconciliation(
    backend_registry, mock_nemo_client, mock_jobs_client, test_step_active, caplog, status_code
):
    """A failed ancillary cleanup fetch must not discard already-fetched active steps."""
    request = httpx.Request("GET", "http://localhost/apis/jobs/v2/workspaces/-/jobs/-/steps")
    if status_code:
        error = NemoHTTPError(httpx.Response(status_code, request=request))
    else:
        error = NemoTransportError(httpx.ConnectError("cleanup query unavailable", request=request))
    mock_jobs_client.list_steps.side_effect = [paginated_response([test_step_active]), error, paginated_response([])]
    reconciler = JobReconciler(backend_registry, mock_nemo_client)
    backend = backend_registry.get_backend(provider="cpu", profile="default")

    reconciler.step()

    assert reconciler.is_healthy
    assert len(backend.mock.sync_calls) == 1
    mock_jobs_client.update_job_step_status.assert_called_once()
    assert mock_jobs_client.update_job_step_status.call_args.kwargs["body"].status == HelixJobStatus.COMPLETED
    assert "Could not fetch terminal steps pending task cleanup" in caplog.text


def test_job_reconciler_syncs_active_job(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
    test_step_active: HelixJobStepWithContext,
):
    job_reconciler = JobReconciler(backend_registry, mock_nemo_client)

    # Mock the jobs list response
    mock_jobs_client.list_steps.return_value = paginated_response([test_step_active])

    # Get the test backend from the registry
    test_backend = job_reconciler._backend_registry.get_backend(provider="cpu", profile="default")
    assert isinstance(test_backend, MockDockerCPUJobBackend)

    # Run reconciler step
    job_reconciler.step()

    # Verify the typed Jobs client was called with the correct deepObject filter for
    # active/pending steps. The status list is encoded as a comma-joined filter value.
    mock_jobs_client.list_steps.assert_any_call(
        workspace="-",
        name="-",
        query_params={
            "filter[status]": "pending,active,cancelling,pausing",
            "sort": "updated_at",
        },
    )
    mock_jobs_client.list_steps.assert_any_call(
        workspace="-",
        name="-",
        query_params={
            "filter[status]": "cancelled,error",
            "filter[task_cleanup_pending]": "true",
            "sort": "updated_at",
        },
    )
    # Storage retention lists stopped steps once, without the task cleanup query.
    mock_jobs_client.list_steps.assert_any_call(
        workspace="-",
        name="-",
        query_params={
            "filter[status]": "paused,error,cancelled",
            "sort": "created_at",
            "page": 1,
            "page_size": RETENTION_PAGE_SIZE,
        },
    )
    # The tick's housekeeping also lists paused steps to retry lost resumes.
    assert mock_jobs_client.list_steps.call_count == 4

    # Test backend should have received one sync call for our test job
    assert len(test_backend.mock.sync_calls) == 1
    assert test_backend.mock.sync_calls[0]["step"].id == test_step_active.id

    # Verify the status update was called with the correct job ID and status
    mock_jobs_client.update_job_step_status.assert_called()
    update_call = mock_jobs_client.update_job_step_status.call_args
    assert update_call.kwargs["name"] == "test-step"
    assert update_call.kwargs["workspace"] == "default"
    assert update_call.kwargs["job"] == "test-job-id"
    assert update_call.kwargs["body"].status == HelixJobStatus.COMPLETED


def test_job_reconciler_logs_diagnostics_for_error_transition_in_debug_mode(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
    test_step_active: HelixJobStepWithContext,
):
    mock_jobs_client.list_steps.return_value = paginated_response([test_step_active])

    job_reconciler = JobReconciler(backend_registry, mock_nemo_client)
    test_backend = job_reconciler._backend_registry.get_backend(provider="cpu", profile="default")
    assert isinstance(test_backend, MockDockerCPUJobBackend)

    with (
        patch.object(test_backend, "sync", return_value=JobUpdate(status=HelixJobStatus.ERROR)),
        patch("nhx.core.jobs.controllers.reconciler.log_job_diagnostics_if_debug") as log_diagnostics,
    ):
        job_reconciler.step()

    log_diagnostics.assert_called_once_with(
        mock_nemo_client,
        test_step_active,
        logger=job_reconciler._logger,
        context="step transitioned to error during reconciliation",
    )


def test_job_reconciler_marks_itself_unhealthy_after_transport_failure(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
):
    job_reconciler = JobReconciler(backend_registry, mock_nemo_client)
    mock_jobs_client.list_steps.return_value = paginated_response([])
    job_reconciler.step()
    assert job_reconciler.is_healthy

    request = httpx.Request("GET", "http://localhost/apis/jobs/v2/workspaces/-/jobs/-/steps")
    mock_jobs_client.list_steps.side_effect = NemoTransportError(
        httpx.ConnectError("Connection refused", request=request)
    )
    job_reconciler.step()

    assert not job_reconciler.is_healthy


@pytest.mark.parametrize("has_steps", [False, True])
@pytest.mark.parametrize("reclaim_fails", [False, True])
def test_reconciler_tick_traces_work_and_correlates_summary_logs(
    backend_registry,
    mock_nemo_client,
    mock_jobs_client,
    test_step_active,
    monkeypatch,
    caplog,
    has_steps,
    reclaim_fails,
):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("nhx.core.jobs.controllers.reconciler.tracer", provider.get_tracer(__name__))
    mock_jobs_client.list_steps.return_value = paginated_response([test_step_active] if has_steps else [])
    reconciler = JobReconciler(backend_registry, mock_nemo_client)
    system_entities = MagicMock()
    system_entities.list.return_value = SimpleNamespace(data=[])
    if reclaim_fails:
        system_entities.list.side_effect = RuntimeError("storage listing failed")
    monkeypatch.setattr(reconciler, "_system_entities", system_entities)
    log_contexts = {}

    class CaptureContext(logging.Handler):
        def emit(self, record):
            log_contexts[record.getMessage()] = trace.get_current_span().get_span_context()

    logger = logging.getLogger("nhx.core.jobs.controllers.reconciler")
    handler = CaptureContext()
    logger.addHandler(handler)
    try:
        with caplog.at_level(logging.DEBUG, logger=logger.name):
            reconciler.step()
        spans = exporter.get_finished_spans()
        root = next(span for span in spans if span.name == "jobs_reconciler/step")
        assert root.parent is None
        children = [span for span in spans if span is not root]
        assert any(span.name == "jobs_reconciler/fetch_steps_for_reconciliation" for span in children)
        assert any(span.name == "jobs_reconciler/cleanup_backend_steps" for span in children)
        assert any(span.name == "jobs_reconciler/reconcile_job_step" for span in children) == has_steps
        assert all(span.context.trace_id == root.context.trace_id for span in children)
        by_name = {span.name: span for span in children}
        retention = by_name["jobs_reconciler/enforce_storage_retention"]
        for span in children:
            expected_parent = retention if span.name == "jobs_reconciler/reclaim_queued_storage" else root
            assert span.parent is not None
            assert span.parent.span_id == expected_parent.context.span_id
        for message, span_name in [
            ("Reconciler fetched job steps", "jobs_reconciler/fetch_summary"),
            ("Running job cleanup for expired job steps", "jobs_reconciler/cleanup_summary"),
        ]:
            context = log_contexts[message]
            assert context.is_valid
            assert context.trace_id == root.context.trace_id
            assert context.span_id == by_name[span_name].context.span_id
        assert by_name["jobs_reconciler/fetch_summary"].attributes["count"] == int(has_steps)
        assert "jobs_reconciler/reclaim_queued_storage" in by_name
        if reclaim_fails:
            context = log_contexts["Could not list job storage to reclaim"]
            assert context.trace_id == root.context.trace_id
            assert context.span_id == by_name["jobs_reconciler/reclaim_queued_storage"].context.span_id
        assert not trace.get_current_span().get_span_context().is_valid
    finally:
        logger.removeHandler(handler)
        provider.shutdown()


def test_reconciler_stopped_tick_does_not_emit_spans(backend_registry, mock_nemo_client, monkeypatch):
    tracer = MagicMock()
    monkeypatch.setattr("nhx.core.jobs.controllers.reconciler.tracer", tracer)
    stop_signal = threading.Event()
    stop_signal.set()
    reconciler = JobReconciler(backend_registry, mock_nemo_client, stop_signal=stop_signal)

    reconciler.step()

    tracer.start_as_current_span.assert_not_called()


def _aged_step(
    step: HelixJobStepWithContext, status: HelixJobStatus, age: datetime.timedelta
) -> HelixJobStepWithContext:
    aged = step.model_copy(deep=True)
    aged.status = status
    # The retention clock is stopped_at. A later updated_at must not extend the window.
    now = datetime.datetime.now(datetime.timezone.utc)
    aged.updated_at = now
    aged.status_details = {"stopped_at": (now - age).isoformat()}
    aged.step_spec.executor = SubprocessExecutionProvider(provider="subprocess", profile="default", command=["true"])
    return aged


def _storage_spec(*, uses_storage: bool = True, profile: str = "default") -> HelixJobSpec:
    environment = [HelixJobEnvironmentVariable(name=PERSISTENT_JOB_STORAGE_PATH_ENVVAR, value="/storage")]
    return HelixJobSpec(
        steps=[
            HelixJobStepSpec(
                name="train",
                executor=SubprocessExecutionProvider(provider="subprocess", profile=profile, command=["true"]),
                environment=environment if uses_storage else None,
            )
        ]
    )


def _job(
    pause_ttl_seconds: int | None = None,
    status_details: dict | None = None,
    attempt_id: str | None = None,
    uses_storage: bool = True,
):
    return SimpleNamespace(
        id="job-id",
        attempt_id=attempt_id,
        status_details=status_details or {},
        control=SimpleNamespace(pause_ttl_seconds=pause_ttl_seconds),
        platform_spec=_storage_spec(uses_storage=uses_storage),
    )


def _reconciler(backend_registry, mock_nemo_client, storage_config: JobsStorageConfig | None = None):
    system_entities = MagicMock()
    system_entities.list.return_value = SimpleNamespace(data=[])
    system_entities.find_one.return_value = HelixJobAttempt(
        name="retained-attempt", job="job-id", workspace="default", platform_spec=_storage_spec()
    )
    system_entities.update.side_effect = lambda entity: entity
    reconciler = JobReconciler(
        backend_registry,
        mock_nemo_client,
        storage_config=storage_config or JobsStorageConfig(),
        system_entity_client=system_entities,
    )
    return reconciler, system_entities


def test_storage_retention_uses_live_job_ttl(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
    test_step_paused: HelixJobStepWithContext,
    test_step_error: HelixJobStepWithContext,
):
    platform_defaults = JobsStorageConfig()
    reconciler, system_entities = _reconciler(backend_registry, mock_nemo_client, platform_defaults)
    backend = reconciler._backend_registry.get_backend(provider="subprocess", profile="default")
    paused_inside = _aged_step(test_step_paused, HelixJobStatus.PAUSED, datetime.timedelta(days=6))
    paused_default = _aged_step(test_step_paused, HelixJobStatus.PAUSED, datetime.timedelta(days=8))
    paused_extended = _aged_step(test_step_paused, HelixJobStatus.PAUSED, datetime.timedelta(days=8))
    paused_short = _aged_step(test_step_paused, HelixJobStatus.PAUSED, datetime.timedelta(hours=2))
    error_inside = _aged_step(test_step_error, HelixJobStatus.ERROR, datetime.timedelta(hours=3))
    error_default = _aged_step(test_step_error, HelixJobStatus.ERROR, datetime.timedelta(hours=5))
    zero_ttl = _aged_step(test_step_paused, HelixJobStatus.PAUSED, datetime.timedelta(seconds=1))
    short_failed = JobsStorageConfig(failed_storage_ttl_seconds=3600)
    error_short = _aged_step(test_step_error, HelixJobStatus.ERROR, datetime.timedelta(hours=2))
    cancelled = _aged_step(test_step_paused, HelixJobStatus.CANCELLED, datetime.timedelta(seconds=1))

    cases = [
        (paused_inside, _job(), platform_defaults, False, False),
        (paused_default, _job(), platform_defaults, True, True),
        (paused_extended, _job(pause_ttl_seconds=14 * 24 * 3600), platform_defaults, False, False),
        (
            paused_extended,
            _job(pause_ttl_seconds=14 * 24 * 3600),
            JobsStorageConfig(maximum_pause_ttl_seconds=5 * 24 * 3600),
            True,
            True,
        ),
        (paused_short, _job(pause_ttl_seconds=3600), platform_defaults, True, True),
        (error_inside, _job(), platform_defaults, False, False),
        (error_default, _job(), platform_defaults, True, False),
        (error_short, _job(), short_failed, True, False),
        (zero_ttl, _job(pause_ttl_seconds=0), platform_defaults, True, True),
        (cancelled, _job(), platform_defaults, True, False),
    ]

    for step, job, storage, should_reclaim, should_cancel in cases:
        reconciler._storage_config = storage
        reconciler._last_retention_at = None
        # Active steps, terminal steps pending task cleanup, then stopped steps for storage retention.
        mock_jobs_client.list_steps.side_effect = [
            paginated_response([]),
            paginated_response([]),
            paginated_response([step]),
        ]
        job.attempt_id = step.attempt_id
        mock_jobs_client.get_job.return_value = data_response(job)
        system_entities.get_by_id.return_value = SimpleNamespace(current_attempt_id=step.attempt_id, status=step.status)
        mock_jobs_client.update_job_attempt_status_details.reset_mock()
        mock_jobs_client.update_job_step_status.reset_mock()
        mock_jobs_client.cancel_job.reset_mock()
        system_entities.create.reset_mock()
        with patch.object(backend, "reclaim_persistent_storage") as reclaim:
            reconciler.step()
        # The reclaim pass removes the storage on a later tick, from the queued record.
        reclaim.assert_not_called()
        if should_reclaim:
            mark = mock_jobs_client.update_job_attempt_status_details.call_args.kwargs
            assert mark["body"].root["storage_reclaimed_at"]
            # The jobs API writes the mark only while the step is still current and stopped.
            assert mark["attempt"] == step.attempt_id
            assert mark["query_params"] == {"expected_step_id": step.id, "expected_step_status": step.status.value}
            (record,) = system_entities.create.call_args.args
            assert (record.job_id, record.job_workspace, record.job_name) == ("job-id", step.workspace, step.job)
            assert record.targets == [JobStorageTarget(provider="subprocess", profile="default")]
            # The step is marked so later passes skip it without looking up the job.
            body = mock_jobs_client.update_job_step_status.call_args.kwargs["body"]
            # Cancel moves a paused step to cancelling, so the mark carries that status.
            assert body.status == (HelixJobStatus.CANCELLING if should_cancel else step.status)
            assert body.expected_step_id == step.id
            assert "storage_swept_at" in body.status_details
        else:
            mock_jobs_client.update_job_attempt_status_details.assert_not_called()
            system_entities.create.assert_not_called()
            mock_jobs_client.update_job_step_status.assert_not_called()
        if should_cancel:
            mock_jobs_client.cancel_job.assert_called_once_with(name=step.job, workspace=step.workspace)
        else:
            mock_jobs_client.cancel_job.assert_not_called()


def test_retention_does_not_queue_storage_when_retry_publication_wins(
    backend_registry, mock_nemo_client, mock_jobs_client, test_step_error
):
    reconciler, system_entities = _reconciler(backend_registry, mock_nemo_client)
    expired = _aged_step(test_step_error, HelixJobStatus.ERROR, datetime.timedelta(days=30))
    system_entities.get_by_id.return_value = SimpleNamespace(
        current_attempt_id=expired.attempt_id, status=expired.status
    )
    system_entities.update.side_effect = EntityConflictError("Retry published a new current Attempt")

    _run_retention(reconciler, mock_jobs_client, expired, _job(attempt_id=expired.attempt_id))

    mock_jobs_client.update_job_attempt_status_details.assert_called_once()
    system_entities.update.assert_called_once()
    system_entities.create.assert_not_called()


def test_storage_retention_uses_the_attempts_original_profile(
    backend_registry, mock_nemo_client, mock_jobs_client, test_step_error
):
    reconciler, system_entities = _reconciler(backend_registry, mock_nemo_client)
    expired = _aged_step(test_step_error, HelixJobStatus.ERROR, datetime.timedelta(days=30))
    system_entities.get_by_id.return_value = SimpleNamespace(
        current_attempt_id=expired.attempt_id, status=expired.status
    )
    job = _job(attempt_id=expired.attempt_id)
    job.platform_spec = _storage_spec(profile="replacement")

    _run_retention(reconciler, mock_jobs_client, expired, job)

    system_entities.find_one.assert_called_once()
    assert system_entities.find_one.call_args.args == (HelixJobAttempt,)
    assert system_entities.find_one.call_args.kwargs["workspace"] == expired.workspace
    assert system_entities.find_one.call_args.kwargs["filter_operation"].to_dict() == {
        "$and": [{"id": {"$eq": expired.attempt_id}}, {"parent": {"$eq": job.id}}]
    }
    (record,) = system_entities.create.call_args.args
    assert record.targets == [JobStorageTarget(provider="subprocess", profile="default")]


def test_storage_retention_marks_steps_with_nothing_to_reclaim(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
    test_step_error: HelixJobStepWithContext,
):
    """Jobs without storage are marked once and then skipped."""
    reconciler, system_entities = _reconciler(backend_registry, mock_nemo_client)
    backend = reconciler._backend_registry.get_backend(provider="subprocess", profile="default")
    expired = _aged_step(test_step_error, HelixJobStatus.ERROR, datetime.timedelta(days=1))
    cases = [
        _job(attempt_id=expired.attempt_id, uses_storage=False),
    ]
    system_entities.find_one.return_value.platform_spec = _storage_spec(uses_storage=False)
    for job in cases:
        reconciler._last_retention_at = None
        # Active steps, terminal steps pending task cleanup, then stopped steps for storage retention.
        mock_jobs_client.list_steps.side_effect = [
            paginated_response([]),
            paginated_response([]),
            paginated_response([expired]),
        ]
        mock_jobs_client.get_job.return_value = data_response(job)
        mock_jobs_client.update_job_step_status.reset_mock()
        with patch.object(backend, "reclaim_persistent_storage") as reclaim:
            reconciler.step()
        reclaim.assert_not_called()
        system_entities.create.assert_not_called()
        mock_jobs_client.update_job_step_status.assert_called_once()
        # The update names the step, so it carries the step's ID to never land on a rerun's step.
        assert mock_jobs_client.update_job_step_status.call_args.kwargs["body"].expected_step_id == expired.id

    swept = expired.model_copy(deep=True)
    swept.status_details = {**swept.status_details, "storage_swept_at": "2026-10-01T00:00:00+00:00"}
    reconciler._last_retention_at = None
    mock_jobs_client.list_steps.side_effect = [
        paginated_response([]),
        paginated_response([]),
        paginated_response([swept]),
    ]
    mock_jobs_client.get_job.reset_mock()
    reconciler.step()
    mock_jobs_client.get_job.assert_not_called()


def test_storage_retention_runs_on_its_own_interval(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
):
    """Stopped steps are listed once per retention interval, not on every reconcile tick."""
    reconciler, _ = _reconciler(backend_registry, mock_nemo_client)
    mock_jobs_client.list_steps.side_effect = lambda **_: paginated_response([])

    reconciler.step()
    reconciler.step()

    statuses = [call.kwargs["query_params"]["filter[status]"] for call in mock_jobs_client.list_steps.call_args_list]
    assert statuses.count("paused,error,cancelled") == 1
    assert statuses.count("pending,active,cancelling,pausing") == 2


@pytest.mark.parametrize("already_queued", [False, True])
def test_deletion_reclaims_storage_from_historical_attempt_profiles(backend_registry, mock_nemo_client, already_queued):
    reconciler, store = _reconciler(backend_registry, mock_nemo_client)
    job = HelixJob(
        name="edited-job",
        workspace="default",
        source="test",
        fileset="results",
        status=HelixJobStatus.DELETION_PENDING,
        platform_spec=_storage_spec(uses_storage=False),
    )
    job._id = "platform-job-edited"
    historical = HelixJobAttempt(name="earlier", workspace=job.workspace, job=job.id, platform_spec=_storage_spec())
    attempt_page = SimpleNamespace(data=[historical], pagination=SimpleNamespace(total_pages=1))
    store.list.return_value = attempt_page
    if already_queued:
        store.get.return_value = HelixJobStorageReclaim(
            name=HelixJobStorageReclaim.name_for_job(job.id),
            workspace="system",
            job_id=job.id,
            job_workspace=job.workspace,
            job_name=job.name,
        )
    else:
        store.get.side_effect = EntityNotFoundError("no existing reclaim")

    backend = reconciler._backend_registry.get_backend(provider="subprocess", profile="default")
    with patch.object(backend, "reclaim_persistent_storage", side_effect=[False, True]) as reclaim:
        if already_queued:
            record = store.get.return_value
            record.targets = [JobStorageTarget(provider="subprocess", profile="default")]
            assert not reconciler._settle_pending_storage(job)
            store.list.assert_not_called()
            reclaim.assert_not_called()
            record.targets = []
        assert not reconciler._settle_pending_storage(job)
        assert reconciler._settle_pending_storage(job)

    assert store.list.call_count == 2
    assert store.list.call_args.args == (HelixJobAttempt,)
    assert store.list.call_args.kwargs["filter_operation"].value == job.id
    assert reclaim.call_count == 2
    reclaim.assert_called_with(job.workspace, job.name, job_id=job.id)
    store.create.assert_not_called()
    store.update.assert_called_once_with(job)


def test_pending_job_storage_resumes_after_one_profile_completed(backend_registry, mock_nemo_client):
    reconciler, store = _reconciler(backend_registry, mock_nemo_client)
    job = HelixJob(
        name="edited-job",
        workspace="default",
        source="test",
        fileset="results",
        status=HelixJobStatus.DELETION_PENDING,
        platform_spec=_storage_spec(),
    )
    job._id = "platform-job-edited"
    historical = HelixJobAttempt(
        name="earlier", workspace=job.workspace, job=job.id, platform_spec=_storage_spec(profile="earlier")
    )
    store.list.return_value = SimpleNamespace(data=[historical], pagination=SimpleNamespace(total_pages=1))
    store.get.side_effect = EntityNotFoundError("no existing reclaim")
    store.update.side_effect = lambda entity: entity.model_copy(deep=True)
    first, second = MagicMock(), MagicMock()
    second.reclaim_persistent_storage.side_effect = [JobStorageError("cleanup failed"), True]
    with patch.object(
        backend_registry,
        "get_backend",
        side_effect=lambda *, provider, profile: {"default": first, "earlier": second}[profile],
    ):
        assert reconciler._settle_pending_storage(job) is None
        saved = store.update.call_args.args[0].model_copy(deep=True)
        assert reconciler._settle_pending_storage(saved) is not None

    first.reclaim_persistent_storage.assert_called_once_with(job.workspace, job.name, job_id=job.id)
    assert second.reclaim_persistent_storage.call_count == 2
    assert store.update.call_count == 2


def test_deletion_reuses_confirmed_retention_cleanup_after_restart(backend_registry, tmp_path):
    from nemo_helix_plugin.entities.client import EntitiesClient
    from nhx.common.entities import SyncEntityClient
    from nhx.testing import ClientContext, create_test_client

    with create_test_client(client_type=ClientContext, tmp_dir=tmp_path) as ctx:
        store = SyncEntityClient(EntitiesClient.from_client(ctx.client)).as_service("jobs", internal=True)
        job = store.create(
            HelixJob(
                name="retention-handoff",
                workspace="default",
                source="test",
                fileset="results",
                status=HelixJobStatus.DELETION_PENDING,
                platform_spec=_storage_spec(),
            )
        )
        for profile in ("unavailable", "historical"):
            store.create(
                HelixJobAttempt(
                    name=profile, job=job.id, workspace=job.workspace, platform_spec=_storage_spec(profile=profile)
                )
            )
        confirmed = JobStorageTarget(provider="subprocess", profile="default")
        skipped = JobStorageTarget(provider="subprocess", profile="unavailable")
        store.create(
            HelixJobStorageReclaim(
                name=HelixJobStorageReclaim.name_for_job(job.id),
                workspace="system",
                job_id=job.id,
                job_workspace=job.workspace,
                job_name=job.name,
                targets=[confirmed, skipped],
            )
        )
        backend = MagicMock()
        backends = {"default": backend, "historical": MagicMock()}
        with patch.object(backend_registry, "get_backend", side_effect=lambda *, provider, profile: backends[profile]):
            reconciler = JobReconciler(backend_registry, ctx.client)
            assert reconciler._settle_pending_storage(job) is None
            backend.reclaim_persistent_storage.assert_not_called()
            reconciler._reclaim_queued_storage()

            saved = store.get_by_id(HelixJob, job.id)
            assert saved.storage_deletion_completed(confirmed)
            assert not saved.storage_deletion_completed(skipped)
            reconciler._cleanup_pending_jobs()
            saved = store.get_by_id(HelixJob, job.id)
            assert saved.status == HelixJobStatus.DELETION_PENDING
            backends["unavailable"] = MagicMock()
            restarted = JobReconciler(backend_registry, ctx.client)
            restarted._cleanup_pending_jobs()
            with pytest.raises(EntityNotFoundError):
                store.get_by_id(HelixJob, job.id)

        for target in backends.values():
            target.reclaim_persistent_storage.assert_called_once_with(job.workspace, job.name, job_id=job.id)


def test_deleted_job_storage_is_reclaimed_on_every_backend_then_cleared(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
):
    reconciler, system_entities = _reconciler(backend_registry, mock_nemo_client)
    record = HelixJobStorageReclaim(
        name=HelixJobStorageReclaim.name_for_job("job-123"),
        workspace="system",
        job_id="job-123",
        job_workspace="team",
        job_name="train-llama",
        targets=[
            JobStorageTarget(provider="subprocess", profile="default"),
            JobStorageTarget(provider="gpu", profile="not-configured"),
        ],
    )
    system_entities.list.side_effect = lambda entity_type, **kwargs: SimpleNamespace(
        data=[record] if entity_type is HelixJobStorageReclaim else []
    )
    system_entities.get_by_id.side_effect = lambda entity_type, entity_id: (
        record if entity_type is HelixJobStorageReclaim else None
    )
    mock_jobs_client.list_steps.side_effect = lambda **_: paginated_response([])
    backend = reconciler._backend_registry.get_backend(provider="subprocess", profile="default")

    with patch.object(backend, "reclaim_persistent_storage") as reclaim:
        reconciler.step()

    reclaim.assert_called_once_with("team", "train-llama", job_id=record.job_id)
    system_entities.delete_by_id.assert_called_once_with(
        HelixJobStorageReclaim, record.id, expected_db_version=record.db_version
    )


@pytest.mark.parametrize("shared_backend", [False, True])
@pytest.mark.parametrize("retry_failure", [False, True])
def test_reclaim_persists_progress_across_ticks_and_controller_restarts(
    backend_registry, mock_nemo_client, shared_backend, retry_failure
):
    """Exercise restart progress with a fake store, not database serialization or version locking."""
    reconciler, system_entities = _reconciler(backend_registry, mock_nemo_client)
    first = MagicMock()
    second = first if shared_backend else MagicMock()
    # A completed cleanup is consumed: another call would create a new workload.
    if shared_backend:
        first.reclaim_persistent_storage.side_effect = [
            False,
            True,
            JobStorageError("cleanup failed") if retry_failure else False,
            True,
        ]
    else:
        first.reclaim_persistent_storage.side_effect = [True, AssertionError("completed target restarted")]
        second.reclaim_persistent_storage.side_effect = [
            JobStorageError("cleanup failed") if retry_failure else False,
            False,
            True,
        ]
    reconciler._backend_registry = MagicMock()
    reconciler._backend_registry.get_backend.side_effect = lambda *, provider, profile: {
        "cpu": first,
        "gpu": second,
    }[provider]
    record = HelixJobStorageReclaim(
        name=HelixJobStorageReclaim.name_for_job("deleted-job"),
        workspace="system",
        job_id="deleted-job",
        job_workspace="team",
        job_name="train",
        targets=[
            JobStorageTarget(provider="cpu", profile="default"),
            JobStorageTarget(provider="gpu", profile="default"),
        ],
    )
    stored = {record.name: record}
    system_entities.list.side_effect = lambda entity_type, **kwargs: SimpleNamespace(
        data=list(stored.values()) if entity_type is HelixJobStorageReclaim else []
    )
    system_entities.get_by_id.side_effect = lambda entity_type, entity_id: (
        stored[record.name] if entity_type is HelixJobStorageReclaim else None
    )

    def persist(entity):
        stored[entity.name] = entity
        return entity

    system_entities.update.side_effect = persist
    system_entities.delete_by_id.side_effect = lambda *args, **kwargs: stored.clear()

    for _ in range(3):
        # Read the saved record rather than retaining progress only in controller memory.
        reconciler._reclaim_queued_storage()
        if not stored:
            break
        assert len(stored[record.name].targets) == 1
        system_entities.delete_by_id.assert_not_called()
        reconciler = JobReconciler(reconciler._backend_registry, mock_nemo_client, system_entity_client=system_entities)

    assert not stored
    system_entities.delete_by_id.assert_called_once_with(
        HelixJobStorageReclaim, record.id, expected_db_version=record.db_version
    )
    first.reclaim_persistent_storage.reset_mock()
    second.reclaim_persistent_storage.reset_mock()
    reconciler._reclaim_queued_storage()
    first.reclaim_persistent_storage.assert_not_called()
    second.reclaim_persistent_storage.assert_not_called()


@pytest.mark.parametrize("gpu_pvc", ["cpu-pvc", "gpu-pvc"])
def test_reclaim_drains_kubernetes_cleanup_workloads_for_shared_and_distinct_claims(
    backend_registry, mock_nemo_client, gpu_pvc
):
    reconciler, system_entities = _reconciler(backend_registry, mock_nemo_client)
    batch = MagicMock()
    workloads = {}
    batch.list_namespaced_job.return_value = SimpleNamespace(items=[])

    def read(*, name, namespace):
        if name not in workloads:
            raise kubernetes_client.ApiException(status=404)
        return workloads[name]

    batch.read_namespaced_job.side_effect = read

    def create(*, namespace, body):
        workloads[body.metadata.name] = body

    batch.create_namespaced_job.side_effect = create
    batch.delete_namespaced_job.side_effect = lambda *, name, **kwargs: workloads.pop(name)

    def backend(pvc_name):
        return SimpleNamespace(
            reclaim_persistent_storage=partial(
                reclaim_job_persistent_storage,
                namespace="jobs",
                batch_v1=batch,
                pvc_name=pvc_name,
                permissions_image="permissions:latest",
                execution_backend="kubernetes_job",
                execution_profile="default",
                job_metadata=KubernetesObjectMetadata(),
                pod_metadata=KubernetesObjectMetadata(),
            )
        )

    backends = {"cpu": backend("cpu-pvc"), "gpu": backend(gpu_pvc)}
    reconciler._backend_registry = MagicMock()
    reconciler._backend_registry.get_backend.side_effect = lambda *, provider, profile: backends[provider]
    # The backend contract takes workspace and job positionally, unlike the Kubernetes helper.
    for configured in backends.values():
        reclaim = configured.reclaim_persistent_storage
        configured.reclaim_persistent_storage = lambda workspace, job, *, job_id, reclaim=reclaim: reclaim(
            workspace=workspace, storage_key=job, job_id=job_id
        )
    record = HelixJobStorageReclaim(
        name=HelixJobStorageReclaim.name_for_job("deleted-job"),
        workspace="system",
        job_id="deleted-job",
        job_workspace="team",
        job_name="train",
        targets=[JobStorageTarget(provider=provider, profile="default") for provider in backends],
    )
    stored = {record.name: record}
    system_entities.list.side_effect = lambda entity_type, **kwargs: SimpleNamespace(
        data=list(stored.values()) if entity_type is HelixJobStorageReclaim else []
    )
    system_entities.get_by_id.side_effect = lambda entity_type, entity_id: (
        stored[record.name] if entity_type is HelixJobStorageReclaim else None
    )

    def persist(entity):
        stored[entity.name] = entity
        return entity

    system_entities.update.side_effect = persist
    system_entities.delete_by_id.side_effect = lambda *args, **kwargs: stored.clear()

    for _ in range(3):
        reconciler._reclaim_queued_storage()
        for workload in workloads.values():
            workload.status = kubernetes_client.V1JobStatus(
                conditions=[kubernetes_client.V1JobCondition(type="Complete", status="True")]
            )

    assert not stored
    assert not workloads
    claims = {
        call.kwargs["body"].spec.template.spec.volumes[0].persistent_volume_claim.claim_name
        for call in batch.create_namespaced_job.call_args_list
    }
    # Every storage claim must be reclaimed, but shared claims may be deduplicated.
    assert claims == {"cpu-pvc", gpu_pvc}
    batch.create_namespaced_job.reset_mock()
    batch.delete_namespaced_job.reset_mock()
    reconciler._reclaim_queued_storage()
    batch.create_namespaced_job.assert_not_called()
    batch.delete_namespaced_job.assert_not_called()


def test_reclaim_stops_if_completed_target_cannot_be_persisted(backend_registry, mock_nemo_client):
    reconciler, system_entities = _reconciler(backend_registry, mock_nemo_client)
    record = HelixJobStorageReclaim(
        name=HelixJobStorageReclaim.name_for_job("deleted-job"),
        workspace="system",
        job_id="deleted-job",
        job_workspace="team",
        job_name="train",
        targets=[
            JobStorageTarget(provider="cpu", profile="default"),
            JobStorageTarget(provider="gpu", profile="default"),
        ],
    )
    system_entities.list.side_effect = lambda entity_type, **kwargs: SimpleNamespace(
        data=[record] if entity_type is HelixJobStorageReclaim else []
    )
    system_entities.get_by_id.side_effect = lambda entity_type, entity_id: (
        record if entity_type is HelixJobStorageReclaim else None
    )
    system_entities.update.side_effect = EntityConflictError("concurrent update")
    backend = MagicMock()
    reconciler._backend_registry = MagicMock()
    reconciler._backend_registry.get_backend.return_value = backend

    reconciler._reclaim_queued_storage()

    backend.reclaim_persistent_storage.assert_called_once_with("team", "train", job_id=record.job_id)
    assert len(record.targets) == 2
    system_entities.delete_by_id.assert_not_called()


def _run_retention(reconciler, mock_jobs_client, step, job):
    reconciler._last_retention_at = None
    # Active steps, terminal steps pending task cleanup, then stopped steps for storage retention.
    mock_jobs_client.list_steps.side_effect = [
        paginated_response([]),
        paginated_response([]),
        paginated_response([step]),
    ]
    mock_jobs_client.get_job.return_value = data_response(job)
    reconciler.step()


def test_storage_retention_leaves_a_step_replaced_by_a_rerun_alone(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
    test_step_error: HelixJobStepWithContext,
):
    """A failed attempt's step is neither reclaimed nor marked once a rerun replaced it.

    Step names repeat across attempts, so a status update by name would land on the rerun's step.
    """
    reconciler, system_entities = _reconciler(backend_registry, mock_nemo_client)
    replaced = _aged_step(test_step_error, HelixJobStatus.ERROR, datetime.timedelta(days=1))

    _run_retention(reconciler, mock_jobs_client, replaced, _job(attempt_id="rerun-attempt"))

    mock_jobs_client.update_job_attempt_status_details.assert_not_called()
    system_entities.create.assert_not_called()
    mock_jobs_client.update_job_step_status.assert_not_called()
    mock_jobs_client.cancel_job.assert_not_called()


def test_storage_retention_marks_the_job_before_queueing_its_storage(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
    test_step_paused: HelixJobStepWithContext,
):
    """The mark makes a resume refuse the job, so it is written before the storage is handed off."""
    reconciler, system_entities = _reconciler(backend_registry, mock_nemo_client)
    calls = MagicMock()
    mock_jobs_client.update_job_attempt_status_details.side_effect = calls.mark
    system_entities.create.side_effect = calls.queue
    mock_jobs_client.cancel_job.side_effect = calls.cancel
    expired = _aged_step(test_step_paused, HelixJobStatus.PAUSED, datetime.timedelta(days=8))

    system_entities.get_by_id.return_value = SimpleNamespace(
        current_attempt_id=expired.attempt_id, status=expired.status
    )
    _run_retention(reconciler, mock_jobs_client, expired, _job(attempt_id=expired.attempt_id))

    assert [call[0] for call in calls.mock_calls] == ["mark", "queue", "cancel"]


def test_storage_retention_keeps_the_storage_of_a_job_resumed_meanwhile(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
    test_step_paused: HelixJobStepWithContext,
):
    """The jobs API refuses the mark when a resume or rerun took the job after the step was listed."""
    reconciler, system_entities = _reconciler(backend_registry, mock_nemo_client)
    request = httpx.Request("PATCH", "http://test")
    mock_jobs_client.update_job_attempt_status_details.side_effect = NemoHTTPError(httpx.Response(409, request=request))
    expired = _aged_step(test_step_paused, HelixJobStatus.PAUSED, datetime.timedelta(days=8))

    _run_retention(reconciler, mock_jobs_client, expired, _job(attempt_id=expired.attempt_id))

    mock_jobs_client.update_job_attempt_status_details.assert_called_once()
    system_entities.create.assert_not_called()
    mock_jobs_client.cancel_job.assert_not_called()
    mock_jobs_client.update_job_step_status.assert_not_called()


def test_storage_retention_queues_a_marked_job_again(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
    test_step_error: HelixJobStepWithContext,
):
    """An earlier pass may have marked the job and stopped before queueing its storage."""
    reconciler, system_entities = _reconciler(backend_registry, mock_nemo_client)
    system_entities.create.side_effect = EntityConflictError("already queued")
    expired = _aged_step(test_step_error, HelixJobStatus.ERROR, datetime.timedelta(days=1))
    marked = _job(attempt_id=expired.attempt_id, status_details={"storage_reclaimed_at": "2026-10-01T00:00:00+00:00"})

    system_entities.get_by_id.return_value = SimpleNamespace(
        current_attempt_id=expired.attempt_id, status=expired.status
    )
    _run_retention(reconciler, mock_jobs_client, expired, marked)

    mock_jobs_client.update_job_attempt_status_details.assert_not_called()
    system_entities.create.assert_called_once()
    mock_jobs_client.update_job_step_status.assert_called_once()


@pytest.mark.parametrize("outcome", [False, JobStorageError("cleanup failed")])
def test_queued_storage_stays_queued_until_it_is_gone(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
    outcome,
):
    """A backend still removing the storage, or failing to, keeps the record, which holds the job name."""
    reconciler, system_entities = _reconciler(backend_registry, mock_nemo_client)
    record = HelixJobStorageReclaim(
        name=HelixJobStorageReclaim.name_for_job("job-123"),
        workspace="system",
        job_id="job-123",
        job_workspace="team",
        job_name="train-llama",
        targets=[JobStorageTarget(provider="subprocess", profile="default")],
    )
    system_entities.list.side_effect = lambda entity_type, **kwargs: SimpleNamespace(
        data=[record] if entity_type is HelixJobStorageReclaim else []
    )
    system_entities.get_by_id.side_effect = lambda entity_type, entity_id: (
        record if entity_type is HelixJobStorageReclaim else None
    )
    mock_jobs_client.list_steps.side_effect = lambda **_: paginated_response([])
    backend = reconciler._backend_registry.get_backend(provider="subprocess", profile="default")

    with patch.object(backend, "reclaim_persistent_storage", side_effect=[outcome]):
        reconciler.step()

    system_entities.delete_by_id.assert_not_called()


def test_step_listing_reports_progress_for_each_step_received(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
    test_step_active: HelixJobStepWithContext,
):
    reconciler, _ = _reconciler(backend_registry, mock_nemo_client)
    reconciler.emit_heartbeat = MagicMock()
    mock_jobs_client.list_steps.side_effect = [paginated_response([test_step_active] * 3)]

    steps = reconciler._list_steps_with_status([HelixJobStatus.ACTIVE.value], on_progress=reconciler.emit_heartbeat)

    assert len(steps) == 3
    assert reconciler.emit_heartbeat.call_count == 3


class _CountingHeartbeat(Heartbeat):
    """Counts reported progress, so a test can tell whether any was reported without reading the clock."""

    def __init__(self) -> None:
        super().__init__()
        self.beats = 0

    def beat(self) -> None:
        super().beat()
        self.beats += 1


def test_retention_scan_reports_loop_progress_between_pages(
    backend_registry: BackendRegistry,
    mock_nemo_client,
    mock_jobs_client,
    test_step_error: HelixJobStepWithContext,
    monkeypatch: pytest.MonkeyPatch,
):
    """A multi-page retention scan stays healthy and reports progress to the loop after every page.

    ``Loop.is_healthy`` reads the time of the last heartbeat, so a scan that held the loop for all its
    pages without reporting would turn unhealthy once the scan outlasts three loop intervals.
    Counting heartbeats per page proves this without measuring a busy runner's wall clock.
    """
    swept = _aged_step(test_step_error, HelixJobStatus.ERROR, datetime.timedelta(days=1))
    swept.status_details = {**(swept.status_details or {}), STORAGE_SWEPT_AT: "2026-01-01T00:00:00+00:00"}
    total_pages = 20
    pages_fetched: list[int] = []
    beats_before_fetch: list[int] = []
    unhealthy_at_fetch: list[int] = []

    def list_steps(**kwargs):
        query = kwargs["query_params"]
        if HelixJobStatus.PAUSED.value not in query.get("filter[status]", ""):
            return paginated_response([])
        # Fail fast: with an unbounded budget a scan that never finishes would otherwise spin.
        assert len(pages_fetched) < total_pages, f"fetched past the last page: {pages_fetched + [query['page']]}"
        pages_fetched.append(query["page"])
        beats_before_fetch.append(heartbeat.beats)
        if not tracker.is_healthy:
            unhealthy_at_fetch.append(query["page"])
        response = paginated_response([swept])
        response.page.return_value.metadata["total_pages"] = total_pages
        return response

    mock_jobs_client.list_steps.side_effect = list_steps
    # Keep the whole scan in one step(), which is what would hold the loop, even on a stalled runner.
    monkeypatch.setattr("nhx.core.jobs.controllers.reconciler.RETENTION_BUDGET_SECONDS", float("inf"))
    reconciler, _ = _reconciler(backend_registry, mock_nemo_client)
    created: list[_CountingHeartbeat] = []

    def counting_heartbeat() -> _CountingHeartbeat:
        created.append(_CountingHeartbeat())
        return created[-1]

    # The heartbeat the tracker creates is the one Loop.is_healthy reads.
    with patch("nhx.common.controller.controller.Heartbeat", counting_heartbeat):
        tracker = TrackLastExecutionTime(reconciler)
    (heartbeat,) = created

    tracker.step()

    assert pages_fetched == list(range(1, total_pages + 1))
    # Each page must be followed by a beat: before the next fetch, or before step() returns for the last.
    beats_after_page = [*beats_before_fetch[1:], heartbeat.beats]
    stalled = [
        page
        for page, before, after in zip(pages_fetched, beats_before_fetch, beats_after_page, strict=True)
        if after <= before
    ]
    assert not stalled, f"no progress reported after retention pages {stalled}"
    assert not unhealthy_at_fetch, f"reconciler reported itself unhealthy while fetching pages {unhealthy_at_fetch}"


@pytest.mark.parametrize("borrowed", [False, True])
@pytest.mark.parametrize("pending_status", HelixJobStatus.lifecycle_pending())
def test_pending_cleanup_keeps_owner_until_files_settle_and_survives_restart(
    backend_registry, tmp_path, borrowed: bool, pending_status: HelixJobStatus
):
    import time_machine
    from nemo_helix_plugin.entities.client import EntitiesClient
    from nemo_helix_plugin.files.client import FilesClient
    from nemo_helix_plugin.files.types import CreateFilesetRequest
    from nhx.common.entities import EntityNotFoundError, SyncEntityClient
    from nhx.core.files.service import FilesService
    from nhx.core.jobs.app.test_helpers import TestConstants
    from nhx.core.jobs.entities import HelixJob, HelixJobAttempt, HelixJobStep
    from nhx.testing import ClientContext, create_test_client

    with create_test_client(FilesService, client_type=ClientContext, tmp_dir=tmp_path) as ctx:
        store = SyncEntityClient(EntitiesClient.from_client(ctx.client)).as_service("jobs", internal=True)
        files = FilesClient.from_client(ctx.client)
        job = store.create(
            HelixJob(
                name="recoverable",
                workspace="default",
                source="test",
                platform_spec=TestConstants.PLATFORM_SPEC,
                fileset="artifacts",
                output_location="artifacts" if borrowed else None,
                status=pending_status,
            )
        )
        allocation = files.create_fileset(workspace="default", body=CreateFilesetRequest(name="artifacts")).data()
        files.upload_file(workspace="default", name=allocation.name, path="result.txt", content=b"retained-output")
        job.fileset_id = None if borrowed else allocation.id
        job = store.update(job)
        attempt = store.create(
            HelixJobAttempt(name="initial", workspace="default", job=job.id, platform_spec=job.platform_spec)
        )
        store.create(HelixJobStep(name="basic", workspace="default", attempt_id=attempt.id))
        now = datetime.datetime.now(datetime.timezone.utc)
        if pending_status == HelixJobStatus.CREATION_PENDING:
            JobReconciler(backend_registry, ctx.client)._cleanup_pending_jobs()
            assert store.get_by_id(HelixJob, job.id).db_version == job.db_version
        future = now + datetime.timedelta(hours=1 if pending_status == HelixJobStatus.CREATION_PENDING else 0)
        with time_machine.travel(future, tick=False):
            first = JobReconciler(backend_registry, ctx.client)
            if not borrowed:
                with patch.object(
                    first._files, "delete_fileset_by_id", side_effect=RuntimeError("Files temporarily unavailable")
                ):
                    first._cleanup_pending_jobs()
                assert store.get_by_id(HelixJob, job.id).status == HelixJobStatus.DELETION_PENDING
                assert (
                    files.download_file(workspace="default", name=allocation.name, path="result.txt").read()
                    == b"retained-output"
                )
            # A replacement controller discovers ownership from persisted state.
            replacement = JobReconciler(backend_registry, ctx.client)
            replacement._cleanup_pending_jobs()
        with pytest.raises(EntityNotFoundError):
            store.get_by_id(HelixJob, job.id)
        with pytest.raises(EntityNotFoundError):
            store.get_by_id(HelixJobAttempt, attempt.id)
        if borrowed:
            assert (
                files.download_file(workspace="default", name=allocation.name, path="result.txt").read()
                == b"retained-output"
            )
        else:
            from nemo_helix_plugin.client.errors import NotFoundError

            with pytest.raises(NotFoundError):
                files.get_fileset_by_id(workspace="default", fileset_id=allocation.id)


def test_late_setup_child_is_cascaded_after_cleanup_fences_owner(backend_registry, tmp_path):
    import time_machine
    from nemo_helix_plugin.entities.client import EntitiesClient
    from nhx.common.entities import EntityNotFoundError, EntityValidationError, SyncEntityClient
    from nhx.core.jobs.app.test_helpers import TestConstants
    from nhx.core.jobs.entities import HelixJob, HelixJobAttempt
    from nhx.testing import ClientContext, create_test_client

    with create_test_client(client_type=ClientContext, tmp_dir=tmp_path) as ctx:
        store = SyncEntityClient(EntitiesClient.from_client(ctx.client)).as_service("jobs", internal=True)
        job = store.create(
            HelixJob(
                name="late-child",
                workspace="default",
                source="test",
                platform_spec=TestConstants.PLATFORM_SPEC,
                fileset="borrowed",
                output_location="borrowed",
                status=HelixJobStatus.CREATION_PENDING,
            )
        )
        cleaner = JobReconciler(backend_registry, ctx.client)
        settle = cleaner._settle_pending_storage
        late_ids: list[str] = []

        def late_insert(owner: HelixJob) -> HelixJob | None:
            assert owner.db_version > job.db_version
            late = store.create(
                HelixJobAttempt(name="late", workspace="default", job=job.id, platform_spec=job.platform_spec)
            )
            late_ids.append(late.id)
            return settle(owner)

        with time_machine.travel(
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1), tick=False
        ):
            with patch.object(cleaner, "_settle_pending_storage", side_effect=late_insert):
                cleaner._cleanup_pending_jobs()
        assert len(late_ids) == 1
        with pytest.raises(EntityNotFoundError):
            store.get_by_id(HelixJobAttempt, late_ids[0])
        with pytest.raises(EntityValidationError):
            store.create(
                HelixJobAttempt(name="after-deletion", workspace="default", job=job.id, platform_spec=job.platform_spec)
            )


@pytest.mark.parametrize("retry_after_store_failure", [False, True])
def test_deleted_legacy_job_is_removed_without_deleting_unverified_fileset(
    backend_registry, tmp_path, caplog: pytest.LogCaptureFixture, retry_after_store_failure: bool
):
    from nemo_helix_plugin.entities.client import EntitiesClient
    from nemo_helix_plugin.files.client import FilesClient
    from nemo_helix_plugin.files.types import CreateFilesetRequest
    from nemo_helix_plugin.jobs.client import JobsClient
    from nemo_helix_plugin.jobs.types import derive_job_fileset_name
    from nhx.common.entities import EntityNotFoundError, SyncEntityClient
    from nhx.core.files.service import FilesService
    from nhx.core.jobs.app.test_helpers import TestConstants
    from nhx.core.jobs.entities import HelixJob, HelixJobAttempt, HelixJobResult, HelixJobStep
    from nhx.core.jobs.service import JobsService
    from nhx.testing import ClientContext, create_test_client

    with create_test_client(JobsService, FilesService, client_type=ClientContext, tmp_dir=tmp_path) as ctx:
        store = SyncEntityClient(EntitiesClient.from_client(ctx.client)).as_service("jobs", internal=True)
        files = FilesClient.from_client(ctx.client)
        fileset_name = derive_job_fileset_name("legacy-job", "default")
        files.create_fileset(workspace="default", body=CreateFilesetRequest(name=fileset_name))
        files.upload_file(workspace="default", name=fileset_name, path="result.txt", content=b"legacy-result")
        job = store.create(
            HelixJob(
                name="legacy-job",
                workspace="default",
                source="test",
                platform_spec=TestConstants.PLATFORM_SPEC,
                fileset=fileset_name,
                status=HelixJobStatus.ERROR,
            )
        )
        attempt = store.create(
            HelixJobAttempt(
                name="legacy-attempt",
                workspace="default",
                job=job.id,
                platform_spec=job.platform_spec,
                status=HelixJobStatus.ERROR,
            )
        )
        step = store.create(
            HelixJobStep(name="basic", workspace="default", attempt_id=attempt.id, status=HelixJobStatus.ERROR)
        )
        result = store.create(
            HelixJobResult(
                name="artifacts",
                workspace="default",
                job=job.id,
                attempt_id=attempt.id,
                artifact_url=f"fileset://default/{fileset_name}#result.txt",
                artifact_storage_type="fileset",
            )
        )
        job.current_attempt_id = attempt.id
        job = store.update(job)
        assert job.fileset_id is None and job.output_location is None
        jobs = JobsClient(base_url=ctx.client.base_url, http_client=ctx.client._client)
        jobs.delete_job(name=job.id, workspace="default")
        assert jobs.get_job(name=job.id, workspace="default").data().status == HelixJobStatus.DELETION_PENDING

        with caplog.at_level(logging.WARNING, logger="nhx.core.jobs.controllers.reconciler"):
            if retry_after_store_failure:
                first = JobReconciler(backend_registry, ctx.client)
                with patch.object(
                    first._system_entities, "delete_by_id", side_effect=RuntimeError("entity store unavailable")
                ):
                    first._cleanup_pending_jobs()
                assert store.get_by_id(HelixJob, job.id).status == HelixJobStatus.DELETION_PENDING
                assert not any(
                    "Retaining unverified artifact Fileset" in record.getMessage() for record in caplog.records
                )
            replacement = JobReconciler(backend_registry, ctx.client)
            replacement._cleanup_pending_jobs()
            replacement._cleanup_pending_jobs()

        with pytest.raises(EntityNotFoundError):
            store.get_by_id(HelixJob, job.id)
        with pytest.raises(EntityNotFoundError):
            store.get_by_id(HelixJobAttempt, attempt.id)
        with pytest.raises(EntityNotFoundError):
            store.get_by_id(HelixJobStep, step.id)
        with pytest.raises(EntityNotFoundError):
            store.get_by_id(HelixJobResult, result.id)
        assert files.download_file(workspace="default", name=fileset_name, path="result.txt").read() == b"legacy-result"
        retained = [
            record for record in caplog.records if "Retaining unverified artifact Fileset" in record.getMessage()
        ]
        assert len(retained) == 1


@pytest.mark.parametrize("has_attempt", [False, True])
def test_missing_receipt_never_adopts_editable_fileset_ownership(backend_registry, mock_nemo_client, has_attempt):
    from nhx.core.jobs.app.test_helpers import TestConstants
    from nhx.core.jobs.entities import HelixJob

    owner = HelixJob(
        id="owner",
        name="owned-name",
        workspace="default",
        source="test",
        fileset="pre-existing",
        status=HelixJobStatus.CREATION_PENDING,
        current_attempt_id="attempt" if has_attempt else None,
        platform_spec=TestConstants.PLATFORM_SPEC,
    )
    controller = JobReconciler(backend_registry, mock_nemo_client)
    controller._files = MagicMock()
    controller._files.get_fileset.return_value = data_response(
        SimpleNamespace(id="unrelated-allocation", custom_fields={"job_id": owner.id})
    )
    assert controller._settle_pending_artifacts(owner).fileset_id is None
    controller._files.get_fileset.assert_not_called()
    controller._files.delete_fileset_by_id.assert_not_called()


def test_reclaim_queue_advances_past_retained_owners(backend_registry, mock_nemo_client):
    from nhx.core.jobs.app.test_helpers import TestConstants
    from nhx.core.jobs.entities import HelixJob

    entities = MagicMock()
    owner = HelixJob(
        name="retained",
        workspace="default",
        source="test",
        fileset="outputs",
        status=HelixJobStatus.CREATION_PENDING,
        platform_spec=TestConstants.PLATFORM_SPEC,
    )
    records = [
        HelixJobStorageReclaim(
            name=f"claim-{i}",
            workspace="system",
            job_id=f"job-{i}",
            job_workspace="default",
            job_name=f"name-{i}",
            targets=[],
        )
        for i in range(100)
    ]
    entities.list.side_effect = [SimpleNamespace(data=records), SimpleNamespace(data=[])]
    entities.get_by_id.return_value = owner
    controller = JobReconciler(backend_registry, mock_nemo_client, system_entity_client=entities)
    controller._reclaim_queued_storage()
    controller._reclaim_queued_storage()
    assert [call.kwargs["page"] for call in entities.list.call_args_list] == [1, 2]
    assert all(call.kwargs["sort"] == "created_at" for call in entities.list.call_args_list)
    assert controller._reclaim_page == 1


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("fail_projection", [False, True])
def test_abandoned_rerun_recovery_survives_restart_and_fences_late_start(
    backend_registry,
    tmp_path,
    published,
    fail_projection,
):
    import time_machine
    from nemo_helix_plugin.entities.client import EntitiesClient
    from nemo_helix_plugin.jobs.client import JobsClient
    from nhx.common.entities import SyncEntityClient
    from nhx.core.jobs.app.test_helpers import TestConstants
    from nhx.core.jobs.entities import HelixJob, HelixJobAttempt, HelixJobStep
    from nhx.core.jobs.service import JobsService
    from nhx.testing import ClientContext, create_test_client

    with create_test_client(JobsService, client_type=ClientContext, tmp_dir=tmp_path) as ctx:
        store = SyncEntityClient(EntitiesClient.from_client(ctx.client)).as_service("jobs", internal=True)
        job = store.create(
            HelixJob(
                name="interrupted-rerun",
                workspace="default",
                source="test",
                platform_spec=TestConstants.PLATFORM_SPEC,
                fileset="borrowed",
                output_location="borrowed",
                status=HelixJobStatus.ERROR,
            )
        )
        original = store.create(
            HelixJobAttempt(
                name="original",
                job=job.id,
                workspace="default",
                status=HelixJobStatus.ERROR,
                platform_spec=job.platform_spec,
            )
        )
        original_id = original.id
        job.current_attempt_id = original_id
        job = store.update(job)
        prepared = store.create(
            HelixJobAttempt(
                name="prepared",
                job=job.id,
                seq=1,
                workspace="default",
                platform_spec=job.platform_spec,
            )
        )
        held_job = job.model_copy(deep=True)
        if published:
            job.current_attempt_id = prepared.id
            job.status = HelixJobStatus.CREATED
            job = store.update(job)
        jobs = JobsClient(base_url=ctx.client.base_url, http_client=ctx.client._client)
        controller = JobReconciler(backend_registry, ctx.client)
        controller._jobs = jobs
        # Recent requests must be allowed to finish.
        controller._recover_unstarted_reruns()
        assert not store.list(HelixJobStep, workspace="default", filter_obj={"attempt_id": prepared.id}).data
        with time_machine.travel(
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1),
            tick=False,
        ):
            if fail_projection:
                with patch.object(
                    controller._jobs, "update_attempt_step_status", side_effect=RuntimeError("store down")
                ):
                    controller._recover_unstarted_reruns()
                assert store.get_by_id(HelixJobAttempt, prepared.id).status == HelixJobStatus.CREATED
                # The ERROR Step persists even if projecting it onto the Attempt fails.
                tombstone = store.get(HelixJobStep, "basic", parent=prepared.id, workspace="default")
                assert tombstone.status_details["task_cleanup_pending"]
                controller = JobReconciler(backend_registry, ctx.client)
                controller._jobs = jobs
                controller.step()
            else:
                controller._recover_unstarted_reruns()
            assert store.get_by_id(HelixJobAttempt, prepared.id).status == HelixJobStatus.ERROR
            if not published:
                assert store.get_by_id(HelixJob, job.id).current_attempt_id == original_id
            with pytest.raises(EntityConflictError):
                store.create(HelixJobStep(name="basic", attempt_id=prepared.id, workspace="default"))
            held_job.current_attempt_id = prepared.id
            with pytest.raises(EntityConflictError):
                store.update(held_job)
            jobs.delete_job(name=job.id, workspace="default")


def test_rerun_recovery_cannot_replace_a_concurrently_started_step(backend_registry, tmp_path):
    import time_machine
    from nemo_helix_plugin.entities.client import EntitiesClient
    from nhx.common.entities import SyncEntityClient
    from nhx.core.jobs.app.test_helpers import TestConstants
    from nhx.core.jobs.entities import HelixJob, HelixJobAttempt, HelixJobStep
    from nhx.testing import ClientContext, create_test_client

    with create_test_client(client_type=ClientContext, tmp_dir=tmp_path) as ctx:
        store = SyncEntityClient(EntitiesClient.from_client(ctx.client)).as_service("jobs", internal=True)
        job = store.create(
            HelixJob(
                name="live-rerun",
                workspace="default",
                source="test",
                platform_spec=TestConstants.PLATFORM_SPEC,
                fileset="borrowed",
                status=HelixJobStatus.CREATED,
            )
        )
        attempt = store.create(
            HelixJobAttempt(
                name="prepared",
                job=job.id,
                seq=1,
                workspace="default",
                platform_spec=job.platform_spec,
            )
        )
        controller = JobReconciler(backend_registry, ctx.client, system_entity_client=store)
        original_create = store.create

        def starter_wins(entity):
            original_create(HelixJobStep(name=entity.name, attempt_id=attempt.id, workspace="default"))
            return original_create(entity)

        with time_machine.travel(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)):
            with patch.object(store, "create", side_effect=starter_wins):
                controller._recover_unstarted_reruns()
        assert store.get(HelixJobStep, "basic", parent=attempt.id, workspace="default").status == HelixJobStatus.CREATED
        assert store.get_by_id(HelixJobAttempt, attempt.id).status == HelixJobStatus.CREATED


def test_rerun_recovery_excludes_initial_attempts_before_pagination(backend_registry, tmp_path):
    import time_machine
    from nemo_helix_plugin.entities.client import EntitiesClient
    from nemo_helix_plugin.jobs.client import JobsClient
    from nhx.common.entities import SyncEntityClient
    from nhx.core.jobs.app.test_helpers import TestConstants
    from nhx.core.jobs.entities import HelixJob, HelixJobAttempt
    from nhx.core.jobs.service import JobsService
    from nhx.testing import ClientContext, create_test_client

    with create_test_client(JobsService, client_type=ClientContext, tmp_dir=tmp_path) as ctx:
        store = SyncEntityClient(EntitiesClient.from_client(ctx.client)).as_service("jobs", internal=True)
        job = store.create(
            HelixJob(
                name="recovery-pagination",
                workspace="default",
                source="test",
                platform_spec=TestConstants.PLATFORM_SPEC,
                fileset="borrowed",
                output_location="borrowed",
                status=HelixJobStatus.ERROR,
            )
        )
        initial = [
            store.create(
                HelixJobAttempt(
                    name=f"initial-{i}", job=job.id, workspace="default", seq=0, platform_spec=job.platform_spec
                )
            )
            for i in range(100)
        ]
        rerun = store.create(
            HelixJobAttempt(name="rerun", job=job.id, workspace="default", seq=1, platform_spec=job.platform_spec)
        )
        with time_machine.travel(
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1), tick=False
        ):
            controller = JobReconciler(backend_registry, ctx.client)
            controller._jobs = JobsClient(base_url=ctx.client.base_url, http_client=ctx.client._client)
            controller._recover_unstarted_reruns()
        assert store.get_by_id(HelixJobAttempt, rerun.id).status == HelixJobStatus.ERROR
        assert all(store.get_by_id(HelixJobAttempt, attempt.id).status == HelixJobStatus.CREATED for attempt in initial)


@pytest.mark.parametrize(
    ("status", "details", "conflict", "resumed"),
    [
        (HelixJobStatus.PAUSED, {"pause_reason": "preempted"}, False, True),
        (HelixJobStatus.PAUSED, {"pause_reason": "preempted"}, True, True),  # 409: the user moved on
        (HelixJobStatus.PAUSED, {}, False, False),  # the user paused it
        (HelixJobStatus.PAUSED, {"pause_reason": "preempted", "user_paused": True}, False, False),
        (HelixJobStatus.PAUSING, {"pause_reason": "preempted"}, False, False),  # still saving its checkpoint
    ],
)
def test_only_a_step_paused_by_a_preemption_is_resumed(
    backend_registry, mock_nemo_client, mock_jobs_client, test_step_pausing, status, details, conflict, resumed
):
    if conflict:
        response = httpx.Response(409, request=httpx.Request("POST", "http://test"))
        mock_jobs_client.resume_job.side_effect = NemoHTTPError(response)
    reconciler = JobReconciler(backend_registry, mock_nemo_client)

    reconciler._resume_if_preempted(test_step_pausing, SimpleNamespace(status=status, status_details=details))

    assert mock_jobs_client.resume_job.called is resumed


def test_housekeeping_resumes_preempted_steps_whose_resume_was_lost(
    backend_registry, mock_nemo_client, mock_jobs_client, test_step_pausing
):
    preempted = SimpleNamespace(
        job="job-a", workspace="default", status=HelixJobStatus.PAUSED, status_details={"pause_reason": "preempted"}
    )
    by_user = SimpleNamespace(job="job-b", workspace="default", status=HelixJobStatus.PAUSED, status_details={})
    reconciler = JobReconciler(backend_registry, mock_nemo_client)
    reconciler._list_steps_with_status = lambda statuses, on_progress=None: [preempted, by_user]  # type: ignore[method-assign]

    reconciler._resume_preempted_steps()

    mock_jobs_client.resume_job.assert_called_once_with(name="job-a", workspace="default")
