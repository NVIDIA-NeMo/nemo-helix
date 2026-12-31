# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import contextvars
import logging
import threading
import time
import traceback
from collections import Counter
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, cast

from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import NemoClientError, NemoHTTPError, NemoTransportError
from nemo_helix_plugin.client.retry import is_retryable
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.types import (
    HelixJobStatusUpdateRequest,
    HelixJobStepWithContext,
    ListStepsQueryParams,
)
from nhx.common.controller import Controller, HeartbeatMixin
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.common.observability import create_observable_gauge, start_span_with_ctx
from nhx.core.jobs.app.ctx import JobBackendContext, JobContext
from nhx.core.jobs.app.lifecycle import active_ttl_anchor
from nhx.core.jobs.config import config as jobs_config
from nhx.core.jobs.controllers.admission import AdmissionController, AlwaysAdmit
from nhx.core.jobs.controllers.backends import JobUpdate, extract_provider_profile
from nhx.core.jobs.controllers.backends.base import STOPPED_STEP_STATUSES
from nhx.core.jobs.controllers.backends.exceptions import (
    AdmissionDeferred,
    ResourceAllocationError,
    SchedulingDeferred,
)
from nhx.core.jobs.controllers.backends.registry import BackendRegistry
from nhx.core.jobs.controllers.concurrency_admission import IN_FLIGHT_STATUSES, quota_key, round_robin_by_user
from nhx.core.jobs.controllers.diagnostics import log_job_diagnostics_if_debug
from nhx.core.jobs.controllers.job_group_admission import JobGroupAdmission, JobGroupAdmissionDeferred
from opentelemetry import metrics, trace
from opentelemetry.metrics import CallbackOptions, Observation

tracer = trace.get_tracer(__name__)
meter = metrics.get_meter(__name__)
logger = logging.getLogger(__name__)

DEFAULT_PROFILE = "default"
DEFAULT_PROVIDER = "cpu"
UNKNOWN_USER = "unknown"

# Step counts keyed by (workspace, user).
StepCounts = dict[tuple[str, str], int]


@dataclass(frozen=True)
class _BacklogSnapshot:
    timestamp: float
    oldest_age: float | None


def _count_by_workspace_and_user(steps: Iterable[HelixJobStepWithContext]) -> StepCounts:
    """Count steps per (workspace, user); steps without a principal count under ``unknown``."""
    counts: Counter[tuple[str, str]] = Counter()
    for step in steps:
        counts[(step.workspace, quota_key(step) or UNKNOWN_USER)] += 1
    return dict(counts)


class JobScheduler(HeartbeatMixin, Controller):
    def __init__(
        self,
        backend_registry: BackendRegistry,
        nemo_client: NemoClient,
        stop_signal: threading.Event | None = None,
        admission: AdmissionController | None = None,
        group_admission: JobGroupAdmission | None = None,
        max_concurrent_step_schedules: int | None = None,
    ) -> None:
        self._backend_registry = backend_registry
        self._admission = admission or AlwaysAdmit()
        self._group_admission = group_admission
        self._max_concurrent_step_schedules = (
            jobs_config.max_concurrent_step_schedules
            if max_concurrent_step_schedules is None
            else max_concurrent_step_schedules
        )
        # Dispatch workers release reservations concurrently and the counters are not atomic.
        self._admission_lock = threading.Lock()
        self._nemo_client = nemo_client
        # Typed Jobs client sharing the platform client's transport; every call passes
        # ``workspace=`` explicitly (incl. cross-workspace "-"), so the client's
        # default workspace is never relied upon.
        self._jobs = JobsClient.from_client(nemo_client)
        self._stop_signal = stop_signal
        self._is_healthy = False
        self._logger = logger

        self._step_scheduled_total = meter.create_counter(
            name="nhx.jobs.scheduler.step.scheduled.total",
            description="Total number of job scheduling attempts",
        )
        self._step_scheduling_errors = meter.create_counter(
            name="nhx.jobs.scheduler.step.scheduling.errors",
            description="Number of job scheduling errors",
        )

        # Snapshots refreshed each scheduling pass. The gauge callbacks only read them (never call the
        # API), and each refresh replaces the whole dict so the metric reader thread sees a consistent
        # view. Keys with no steps are absent, so their series stop being reported.
        self._queued_counts: StepCounts = {}
        self._running_counts: StepCounts = {}
        self._backlog_snapshot: _BacklogSnapshot | None = None
        create_observable_gauge(
            meter,
            subsystem="jobs.scheduler",
            name="queued",
            description="Number of job steps queued or resuming, waiting for capacity, by workspace and user",
            callbacks=[self._observe_queued],
        )
        create_observable_gauge(
            meter,
            subsystem="jobs.scheduler",
            name="running",
            description="Number of job steps currently running, by workspace and user",
            callbacks=[self._observe_running],
        )
        meter.create_observable_gauge(
            "nhx.jobs.scheduler.backlog.oldest_age",
            callbacks=[self._observe_backlog_oldest_age],
            unit="s",
            description="Age of the oldest schedulable job step at the last successful scan, or zero for an empty scan",
        )
        meter.create_observable_gauge(
            "nhx.jobs.scheduler.backlog.snapshot_timestamp",
            callbacks=[self._observe_backlog_snapshot_timestamp],
            unit="s",
            description="Unix timestamp of the last successful scan for schedulable job steps",
        )

    @property
    def is_healthy(self) -> bool:
        """Whether the last attempt to fetch steps for scheduling succeeded."""
        return self._is_healthy

    @staticmethod
    def _observations(counts: StepCounts) -> Iterator[Observation]:
        """Turn per-(workspace, user) counts into gauge observations."""
        for (workspace, user), count in counts.items():
            yield Observation(count, {"workspace": workspace, "user": user})

    def _observe_queued(self, options: CallbackOptions) -> Iterator[Observation]:
        """Gauge callback for the queued snapshot."""
        return self._observations(self._queued_counts)

    def _observe_running(self, options: CallbackOptions) -> Iterator[Observation]:
        """Gauge callback for the running snapshot."""
        return self._observations(self._running_counts)

    def _observe_backlog_oldest_age(self, options: CallbackOptions) -> Iterator[Observation]:
        snapshot = self._backlog_snapshot
        if snapshot is not None and snapshot.oldest_age is not None:
            yield Observation(snapshot.oldest_age)

    def _observe_backlog_snapshot_timestamp(self, options: CallbackOptions) -> Iterator[Observation]:
        snapshot = self._backlog_snapshot
        if snapshot is not None:
            yield Observation(snapshot.timestamp)

    def _refresh_backlog_snapshot(self, steps: Iterable[HelixJobStepWithContext]) -> None:
        timestamp = time.time()
        oldest_age: float | None = 0.0
        for step in steps:
            anchor = active_ttl_anchor(step)
            if anchor is None:
                # We cannot identify the oldest step if a candidate has no timestamp.
                oldest_age = None
                break
            oldest_age = max(oldest_age, timestamp - anchor.timestamp())
        self._backlog_snapshot = _BacklogSnapshot(timestamp=timestamp, oldest_age=oldest_age)

    def _refresh_running_counts(self) -> None:
        """Recount in-flight steps for the ``running`` gauge; keep the last value if the fetch fails."""
        query = cast(
            ListStepsQueryParams,
            {"filter[status]": ",".join(s.value for s in IN_FLIGHT_STATUSES)},
        )
        try:
            steps = list(self._jobs.list_steps(name="-", workspace="-", query_params=query).items())
        except NemoClientError:
            logger.warning("Could not count running job steps for metrics", exc_info=True)
            return
        self._running_counts = _count_by_workspace_and_user(steps)

    def step(self):
        """Run one scheduling pass: fetch schedulable steps, refresh gauges, and dispatch each step."""
        # Check stop signal before making any API calls
        if self._stop_signal and self._stop_signal.is_set():
            logger.debug("Stop signal received, skipping scheduling step")
            return

        steps = []
        fetch_started_at = time.monotonic()
        with tracer.start_as_current_span("jobs_scheduler/fetch_steps_for_scheduling"):
            try:
                steps = self.get_steps_for_scheduling()
                self._is_healthy = True
                self.emit_heartbeat()
            except NemoClientError:
                self._is_healthy = False
                logger.exception("Could not fetch job steps for scheduling", exc_info=True)
                return

        self._refresh_backlog_snapshot(steps)
        self._queued_counts = _count_by_workspace_and_user(
            # Resumed steps deferred by admission stay RESUMING (they cannot move to QUEUED),
            # so count them as waiting too or they would be invisible to both gauges.
            s
            for s in steps
            if HelixJobStatus(s.status) in (HelixJobStatus.QUEUED, HelixJobStatus.RESUMING)
        )
        self._refresh_running_counts()

        if len(steps) > 0:
            logger.info(f"Got {len(steps)} job steps to schedule")
        else:
            logger.debug("No job steps to schedule")
        logger.debug(
            "Scheduler fetched job steps",
            extra={"count": len(steps), "duration_seconds": time.monotonic() - fetch_started_at},
        )
        # Deduplicate step IDs across offset pages (preserving first occurrence) so two
        # workers cannot dispatch the same step concurrently.
        seen_step_ids: set[str] = set()
        unique_steps: list[HelixJobStepWithContext] = []
        for step in steps:
            step_key = step.id or f"{step.workspace}/{step.job}/{step.attempt_id}/{step.name}"
            if step_key not in seen_step_ids:
                seen_step_ids.add(step_key)
                unique_steps.append(step)
        steps = unique_steps
        # Snapshot current load once per pass for admission controllers that count in-flight work.
        begin_pass = getattr(self._admission, "begin_pass", None)
        if len(steps) > 0 and callable(begin_pass):
            begin_pass()
        # Round-robin across users so one user's backlog cannot starve others when capacity is scarce.
        ordered = round_robin_by_user(steps)
        if self._max_concurrent_step_schedules > 1 and len(ordered) > 1:
            self._schedule_steps_concurrently(ordered)
            return
        for step in ordered:
            self._run_step(step, self._admit(step))

    def _admit(self, step: HelixJobStepWithContext) -> AdmissionDeferred | None:
        """Check admission for ``step``; return the deferral to record, or ``None`` if it is admitted."""
        try:
            with self._admission_lock:
                decision = self._admission.check(step)
        except Exception:
            # Admission reads capacity state that can fail transiently; a step that is
            # only waiting must be retried, not failed.
            logger.exception(
                "Admission check failed; deferring step",
                extra={"job": step.job, "step": step.name, "workspace": step.workspace},
            )
            return AdmissionDeferred("Admission check failed; will retry")
        finally:
            self.emit_heartbeat()
        if not decision.admitted:
            return AdmissionDeferred(decision.reason or "Waiting for capacity")
        return None

    def _fetch_job_for_step(self, step: HelixJobStepWithContext):
        try:
            job = self._jobs.get_job(name=step.job_id or step.job, workspace=step.workspace).data()
        except NemoTransportError as exc:
            if is_retryable(self._nemo_client.retry or RetryPolicy(), exc.error):
                raise SchedulingDeferred("Job lookup temporarily unavailable") from exc
            raise
        except NemoHTTPError as exc:
            if is_retryable(self._nemo_client.retry or RetryPolicy(), exc.http_response):
                raise SchedulingDeferred("Job lookup temporarily unavailable") from exc
            raise
        if job.status in HelixJobStatus.lifecycle_pending():
            raise SchedulingDeferred("Job creation or deletion is pending")
        return job

    def _reserve_group_in_order(
        self, step: HelixJobStepWithContext
    ) -> tuple[SchedulingDeferred | None, Any, Exception | None]:
        """Resolve JobGroup admission in scheduler order so a deferral frees capacity immediately."""
        assert self._group_admission is not None
        try:
            job = self._fetch_job_for_step(step)
            self._group_admission.reserve(step, job_id=job.id, current_attempt_id=job.attempt_id)
            return None, job, None
        except SchedulingDeferred as error:
            if isinstance(error, JobGroupAdmissionDeferred):
                with self._admission_lock:
                    self._admission.release(step)
            return error, None, None
        except Exception as error:
            return None, None, error

    def _schedule_steps_concurrently(self, steps: list[HelixJobStepWithContext]) -> None:
        """Admit steps (including JobGroup reservations) serially in order, then dispatch on a bounded pool."""
        workers = min(self._max_concurrent_step_schedules, len(steps))
        work: list[tuple[HelixJobStepWithContext, SchedulingDeferred | None, object | None, Exception | None]] = []
        for step in steps:
            deferral: SchedulingDeferred | None = self._admit(step)
            prefetched_job: object | None = None
            pre_error: Exception | None = None
            if deferral is None and self._group_admission is not None:
                deferral, prefetched_job, pre_error = self._reserve_group_in_order(step)
            work.append((step, deferral, prefetched_job, pre_error))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="jobs-schedule-step") as pool:
            self._dispatch(pool, work)

    def _dispatch(
        self,
        pool: ThreadPoolExecutor,
        work: list[tuple[HelixJobStepWithContext, SchedulingDeferred | None, object | None, Exception | None]],
    ) -> None:
        """Run the steps on ``pool``, each in a copy of the caller's context."""
        futures = [
            pool.submit(
                contextvars.copy_context().run,
                self._run_step,
                step,
                deferral,
                prefetched_job=prefetched_job,
                pre_error=pre_error,
            )
            for step, deferral, prefetched_job, pre_error in work
        ]
        # Drain every future before returning from the scheduling pass.
        for future in futures:
            future.result()

    def _run_step(
        self,
        step: HelixJobStepWithContext,
        deferral: SchedulingDeferred | None,
        *,
        prefetched_job: object | None = None,
        pre_error: Exception | None = None,
    ) -> bool:
        """Process one step; a failure in its own error handling must not stop the rest of the pass."""
        try:
            return self._process_step(step, deferral, prefetched_job=prefetched_job, pre_error=pre_error)
        except Exception:
            logger.exception(
                "Job step scheduling failed",
                extra={"job": step.job, "step": step.name, "workspace": step.workspace},
            )
            return False

    def _process_step(
        self,
        step: HelixJobStepWithContext,
        deferral: SchedulingDeferred | None,
        *,
        prefetched_job: object | None = None,
        pre_error: Exception | None = None,
    ) -> bool:
        """Dispatch one step, or record ``deferral`` if admission did not admit it.

        Returns True if a JobGroup deferral released the step's admission reservation.
        """
        released = False
        with start_span_with_ctx(tracer, "jobs_scheduler/schedule_step", JobContext(id=step.job, step_name=step.name)):
            try:
                if pre_error is not None:
                    raise pre_error
                if deferral is not None:
                    raise deferral
                update = self._schedule_admitted_step(step, prefetched_job=prefetched_job)
                self._persist_scheduled_step(step, update)
            except ResourceAllocationError as error:
                self._handle_resource_allocation_error(step, error)
            except SchedulingDeferred as error:
                released = isinstance(error, JobGroupAdmissionDeferred)
                self._handle_scheduling_deferral(step, error)
            except Exception as error:
                self._handle_unexpected_scheduling_error(step, error)
            finally:
                # Completing any queue item is scheduler progress.
                self.emit_heartbeat()
        return released

    def _schedule_admitted_step(
        self, step: HelixJobStepWithContext, *, prefetched_job: object | None = None
    ) -> JobUpdate:
        started_at = time.monotonic()
        try:
            if prefetched_job is not None:
                update = self.schedule_step(step, _prefetched_job=prefetched_job, _group_reserved=True)
            else:
                update = self.schedule_step(step)
        except JobGroupAdmissionDeferred:
            with self._admission_lock:
                self._admission.release(step)
            raise
        logger.debug(
            "Scheduled job step",
            extra={
                "job": step.job,
                "step": step.name,
                "workspace": step.workspace,
                "duration_seconds": time.monotonic() - started_at,
                "status": update.status,
            },
        )
        return update

    def _persist_scheduled_step(self, step: HelixJobStepWithContext, update: JobUpdate) -> None:
        try:
            self._update_step_status_with_timing(
                step=step,
                phase="schedule",
                status=update.status,
                status_details=update.status_details,
                error_details=update.error_details,
            )
        except NemoHTTPError as error:
            # Stopgap: a stale PENDING write must not mark a step that another controller already advanced as ERROR.
            if not self._should_ignore_conflicting_pending_update(step, update, error):
                raise
            logger.info(
                "Ignoring stale pending update for job step that already advanced",
                extra={"job": step.job, "step": step.name, "workspace": step.workspace},
            )

    def _handle_resource_allocation_error(
        self,
        step: HelixJobStepWithContext,
        error: ResourceAllocationError,
    ) -> None:
        logger.info(
            "Could not schedule job step due to resource constraints; marking it as error",
            extra={"job": step.job, "step": step.name, "workspace": step.workspace, "reason": error.message},
        )
        log_job_diagnostics_if_debug(
            self._nemo_client,
            step,
            logger=self._logger,
            context="resource allocation error during scheduling",
        )
        self._step_scheduling_errors.add(1, attributes={"error_type": "resource_allocation"})
        self._update_step_status_with_timing(
            step=step,
            phase="resource_allocation_error",
            status=HelixJobStatus.ERROR,
            status_details={"message": error.message},
            error_details={"message": error.message},
        )

    def _handle_scheduling_deferral(
        self,
        step: HelixJobStepWithContext,
        error: SchedulingDeferred,
    ) -> None:
        logger.debug(
            "Scheduling deferred for job step",
            extra={"job": step.job, "step": step.name, "workspace": step.workspace, "reason": error.message},
        )
        deferred_status = self._deferred_status(step, error)
        # Skip a write already recorded so load does not scale with queue depth x poll rate; queued and
        # resuming steps are re-sent so the dispatcher can retry job and attempt propagation.
        if (
            HelixJobStatus(step.status) == deferred_status
            and deferred_status not in (HelixJobStatus.QUEUED, HelixJobStatus.RESUMING)
            and (step.status_details or {}).get("message") == error.message
        ):
            return
        try:
            self._update_step_status_with_timing(
                step=step,
                phase="scheduling_deferred",
                status=deferred_status,
                status_details={"message": error.message},
            )
        except Exception:
            logger.exception(
                "Could not persist scheduling deferral details",
                extra={"job": step.job, "step": step.name, "workspace": step.workspace},
            )

    def _handle_unexpected_scheduling_error(
        self,
        step: HelixJobStepWithContext,
        error: Exception,
    ) -> None:
        logger.exception("Could not schedule job step")
        log_job_diagnostics_if_debug(
            self._nemo_client,
            step,
            logger=self._logger,
            context="unexpected scheduling error",
        )
        self._step_scheduling_errors.add(1, attributes={"error_type": "unknown"})
        self._update_step_status_with_timing(
            step=step,
            phase="unexpected_error",
            status=HelixJobStatus.ERROR,
            status_details={"message": str(error)},
            error_details={"message": str(error), "error": traceback.format_exc()},
        )

    @staticmethod
    def _deferred_status(step: HelixJobStepWithContext, error: SchedulingDeferred) -> HelixJobStatus:
        """Status to persist for a deferred step.

        Admission deferrals queue the step. Backend deferrals, and steps with no valid
        transition to ``queued`` (e.g. ``resuming``), keep their current status.
        """
        current = HelixJobStatus(step.status)
        if isinstance(error, AdmissionDeferred) and current.can_transition_to(HelixJobStatus.QUEUED):
            return HelixJobStatus.QUEUED
        return current

    def _update_step_status_with_timing(
        self,
        *,
        step: HelixJobStepWithContext,
        phase: str,
        status: HelixJobStatus,
        status_details: dict[str, object] | None = None,
        error_details: dict[str, object] | None = None,
    ):
        started_at = time.monotonic()
        update_fields: dict = {"status": status}
        if status_details is not None:
            update_fields["status_details"] = status_details
        if error_details is not None:
            update_fields["error_details"] = error_details
        try:
            response = self._jobs.update_attempt_step_status(
                name=step.name,
                workspace=step.workspace,
                job=step.job,
                attempt=step.attempt_id,
                body=HelixJobStatusUpdateRequest(**update_fields),
            ).data()
        except Exception:
            logger.warning(
                "Scheduler step status update failed",
                extra={
                    "job": step.job,
                    "step": step.name,
                    "workspace": step.workspace,
                    "phase": phase,
                    "from_status": step.status,
                    "to_status": status,
                    "duration_seconds": time.monotonic() - started_at,
                },
            )
            raise
        logger.debug(
            "Scheduler step status update succeeded",
            extra={
                "job": step.job,
                "step": step.name,
                "workspace": step.workspace,
                "phase": phase,
                "from_status": step.status,
                "to_status": status,
                "duration_seconds": time.monotonic() - started_at,
            },
        )
        return response

    def get_steps_for_scheduling(self) -> list[HelixJobStepWithContext]:
        """
        Return the oldest set of steps to schedule. We using the
        set of pending steps as our queue for what to schedule next.
        """
        # The steps-list route parses ``filter`` as a deepObject query param, so
        # the schedulable statuses are sent as a comma-joined list (comma form),
        # which the server splits back into a list.
        steps = []
        query = cast(
            ListStepsQueryParams,
            {
                "filter[status]": ",".join(
                    s.value for s in (HelixJobStatus.CREATED, HelixJobStatus.QUEUED, HelixJobStatus.RESUMING)
                ),
                "sort": "created_at",
            },
        )
        for step in self._jobs.list_steps(
            name="-",  # Use "-" to indicate all jobs
            workspace="-",  # Cross-workspace query
            query_params=query,
        ).items():
            steps.append(step)
        return steps

    def schedule_step(
        self,
        step: HelixJobStepWithContext,
        *,
        _prefetched_job: Any = None,
        _group_reserved: bool = False,
    ) -> JobUpdate:
        """Hand the step to its provider/profile backend and return the resulting status update."""
        job = _prefetched_job if _prefetched_job is not None else self._fetch_job_for_step(step)
        provider, profile = extract_provider_profile(step)
        backend = self._backend_registry.get_backend(profile=profile, provider=provider)
        if self._group_admission is not None and not _group_reserved:
            self._group_admission.reserve(step, job_id=job.id, current_attempt_id=job.attempt_id)
        self._step_scheduled_total.add(1, attributes={"provider": provider, "profile": profile})
        with start_span_with_ctx(
            tracer,
            "job_scheduler/schedule_step_with_backend",
            JobBackendContext(provider=provider, profile=profile, name=str(backend)),
        ):
            assert step.step_spec is not None
            return backend.schedule(step.step_spec.executor, step)

    def _should_ignore_conflicting_pending_update(
        self,
        step: HelixJobStepWithContext,
        update: JobUpdate,
        error: NemoHTTPError,
    ) -> bool:
        if error.status_code != 409 or update.status != HelixJobStatus.PENDING:
            return False

        current_step = self._jobs.get_attempt_step(
            name=step.name,
            workspace=step.workspace,
            job=step.job,
            attempt=step.attempt_id,
        ).data()
        original_status = HelixJobStatus(step.status)
        current_status = HelixJobStatus(current_step.status)
        if current_status in STOPPED_STEP_STATUSES:
            # The step was cancelled, paused or failed while the backend was starting it.
            # Nothing syncs a stopped step again, so stop the workload the way the reconciler
            # stops a cancelling one. The stopped status stands; the PENDING write is dropped.
            provider, profile = extract_provider_profile(step)
            backend = self._backend_registry.get_backend(profile=profile, provider=provider)
            backend.stop_after_placement_conflict(step, update)
            return True
        return current_status != original_status and original_status.can_transition_to(current_status)
