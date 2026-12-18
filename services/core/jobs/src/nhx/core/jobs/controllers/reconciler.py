# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import contextvars
import datetime
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import cast

from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import NemoClientError, NemoHTTPError, NotFoundError
from nemo_helix_plugin.entities.client import EntitiesClient
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.group_types import JobGroupMemberChange, JobGroupMembersUpdateRequest
from nemo_helix_plugin.jobs.types import (
    HelixJobStatusUpdateRequest,
    HelixJobStepResponse,
    HelixJobStepWithContext,
    JobStatusDetailsQueryParams,
    JobStatusDetailsUpdate,
    ListStepsQueryParams,
)
from nhx.common.api.filter import ComparisonOperation, FilterOperator, LogicalOperation
from nhx.common.controller import Controller, HeartbeatMixin
from nhx.common.entities import SYSTEM_WORKSPACE, EntityConflictError, EntityNotFoundError, SyncEntityClient
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.common.observability import scoped_app_ctx, start_span_with_ctx
from nhx.core.jobs.app.constants import (
    JOB_TASK_CLEANUP_PENDING_KEY,
    PAUSE_REASON,
    PAUSE_REASON_PREEMPTED,
    STOPPED_AT,
    STORAGE_RECLAIMED_AT,
    STORAGE_SWEPT_AT,
    USER_PAUSED,
)
from nhx.core.jobs.app.ctx import JobBackendContext, JobContext
from nhx.core.jobs.app.lifecycle import (
    effective_pause_ttl_seconds,
    parse_timestamp,
    storage_targets,
    storage_window_expired,
)
from nhx.core.jobs.config import JobsStorageConfig
from nhx.core.jobs.config import config as jobs_config
from nhx.core.jobs.controllers.backends import extract_provider_profile
from nhx.core.jobs.controllers.backends.registry import BackendRegistry
from nhx.core.jobs.controllers.delegation_cleanup import JobDelegationCleanup
from nhx.core.jobs.controllers.diagnostics import log_job_diagnostics_if_debug
from nhx.core.jobs.entities import (
    STEP_SPEC_NAME_CONFIG_KEY,
    HelixJob,
    HelixJobAttempt,
    HelixJobStep,
    HelixJobStorageReclaim,
    JobStorageTarget,
)
from nhx.core.jobs.job_groups import HelixJobGroup
from opentelemetry import metrics, trace

tracer = trace.get_tracer(__name__)
meter = metrics.get_meter(__name__)
logger = logging.getLogger(__name__)

# A stopped-work sweep must yield to the next active/cancelling reconciliation tick.
RETENTION_PAGE_SIZE = 100
# At most half of a default tick, so a backlog of stopped steps cannot starve reconciliation.
RETENTION_BUDGET_SECONDS = 2.0


class JobReconciler(HeartbeatMixin, Controller):
    def __init__(
        self,
        backend_registry: BackendRegistry,
        nemo_client: NemoClient,
        stop_signal: threading.Event | None = None,
        storage_config: JobsStorageConfig | None = None,
        system_entity_client: SyncEntityClient | None = None,
        housekeeping_interval_seconds: int | None = None,
        max_concurrent_step_syncs: int | None = None,
    ) -> None:
        self._backend_registry = backend_registry
        self._nemo_client = nemo_client
        self._storage_config = storage_config or jobs_config.storage
        self._housekeeping_interval_seconds = (
            jobs_config.housekeeping_interval_seconds
            if housekeeping_interval_seconds is None
            else housekeeping_interval_seconds
        )
        self._max_concurrent_step_syncs = (
            jobs_config.max_concurrent_step_syncs if max_concurrent_step_syncs is None else max_concurrent_step_syncs
        )
        self._last_housekeeping_at: float | None = None
        # Typed Jobs client sharing the platform client's transport; every call passes
        # ``workspace=`` explicitly (incl. cross-workspace "-"), so the client's
        # default workspace is never relied upon.
        self._jobs = JobsClient.from_client(nemo_client)
        self._files = FilesClient.from_client(nemo_client)
        self._pending_job_page = 1
        self._reclaim_page = 1
        self._unstarted_rerun_page = 1
        self._unstarted_rerun_scan_in_progress = False
        self._stop_signal = stop_signal
        self._is_healthy = False
        self._logger = logger
        self._last_retention_at: float | None = None
        self._retention_page = 1
        self._retention_scan_in_progress = False
        self._retention_pending: deque[HelixJobStepWithContext] = deque()
        self._retention_end_page: int | None = None
        # Storage reclaim records outlive the jobs they describe, so they are read from the
        # entity store as the jobs service rather than through the jobs API.
        self._system_entities = system_entity_client or SyncEntityClient(
            EntitiesClient.from_client(nemo_client)
        ).as_service("jobs", internal=True)

        self._delegation_cleanup = JobDelegationCleanup(self._system_entities)

        self._step_reconciliation_total = meter.create_counter(
            name="nhx.jobs.reconciler.step.reconciliation.total",
            description="Total number of job reconciliation attempts",
        )
        self._step_reconciliation_errors = meter.create_counter(
            name="nhx.jobs.reconciler.step.reconciliation.errors",
            description="Number of job reconciliation errors",
        )

    @property
    def is_healthy(self) -> bool:
        return self._is_healthy

    def step(self):
        # Check stop signal before making any API calls
        if self._stop_signal and self._stop_signal.is_set():
            logger.debug("Stop signal received, skipping reconciliation step")
            return

        # Keep fetch, per-step reconciliation, cleanup, and their logs in one trace.
        with tracer.start_as_current_span("jobs_reconciler/step"):
            self._reconcile()

    def _reconcile(self) -> None:
        fetch_started_at = time.monotonic()
        with tracer.start_as_current_span("jobs_reconciler/fetch_steps_for_reconciliation"):
            try:
                statuses: list[str] = [
                    HelixJobStatus.PENDING.value,
                    HelixJobStatus.ACTIVE.value,
                    HelixJobStatus.CANCELLING.value,
                    HelixJobStatus.PAUSING.value,
                ]
                steps_to_reconcile = self.get_steps_for_reconciliation(statuses)
                self._is_healthy = True
                self.emit_heartbeat()
            except NemoClientError:
                self._is_healthy = False
                logger.exception("Could not fetch job steps for reconciliation", exc_info=True)
                return

        with tracer.start_as_current_span("jobs_reconciler/fetch_summary") as span:
            span.set_attribute("count", len(steps_to_reconcile))
            if len(steps_to_reconcile) > 0:
                logger.info(f"Got {len(steps_to_reconcile)} job steps to reconcile")
            else:
                logger.debug("No job steps to reconcile")
            logger.debug(
                "Reconciler fetched job steps",
                extra={"count": len(steps_to_reconcile), "duration_seconds": time.monotonic() - fetch_started_at},
            )
        if self._max_concurrent_step_syncs > 1 and len(steps_to_reconcile) > 1:
            self._reconcile_steps_concurrently(steps_to_reconcile)
        else:
            for step in steps_to_reconcile:
                self._reconcile_step(step)

        # Perform any necessary cleanup steps for expired jobs
        with tracer.start_as_current_span("jobs_reconciler/cleanup_summary"):
            logger.debug("Running job cleanup for expired job steps")
        for backend in self._backend_registry.get_all_backends():
            with tracer.start_as_current_span("jobs_reconciler/cleanup_backend_steps"):
                try:
                    backend.cleanup_steps(on_progress=self.emit_heartbeat)
                except Exception:
                    logger.exception("Could not complete cleanup steps for backend", exc_info=True)
                finally:
                    self.emit_heartbeat()

        due = self._housekeeping_due()
        with tracer.start_as_current_span("jobs_reconciler/housekeeping"):
            if due or self._unstarted_rerun_scan_in_progress:
                self._recover_unstarted_reruns()
            if due or self._delegation_cleanup.sweep_in_progress:
                self._delegation_cleanup.sweep(on_progress=self.emit_heartbeat)
            self._cleanup_pending_jobs()

        with tracer.start_as_current_span("jobs_reconciler/enforce_storage_retention"):
            self._enforce_storage_retention()

        if due:
            self._resume_preempted_steps()

    def _reconcile_steps_concurrently(self, steps: list[HelixJobStepWithContext]) -> None:
        """Sync steps on a bounded pool. Each task runs in its own copy of the caller's context.

        ``scoped_app_ctx`` and the active span live in ContextVars, which worker threads do not
        inherit, so each task must carry a copy of the tick's context for logs and spans to stay correlated.
        """
        workers = min(self._max_concurrent_step_syncs, len(steps))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="jobs-reconcile-step") as pool:
            futures = [pool.submit(contextvars.copy_context().run, self._reconcile_step, step) for step in steps]
        for future in futures:
            # _reconcile_step handles its own errors; this only catches a failure in the handler itself.
            if (error := future.exception()) is not None:
                logger.error("Job step reconciliation task failed", exc_info=error)

    def _reconcile_step(self, step: HelixJobStepWithContext) -> None:
        with start_span_with_ctx(
            tracer,
            "jobs_reconciler/reconcile_job_step",
            JobContext(id=step.job, step_name=step.name),
        ):
            try:
                provider, profile = extract_provider_profile(step)
                if step.status in (HelixJobStatus.CANCELLED, HelixJobStatus.ERROR):
                    self._update_step_status_with_timing(
                        step=step, provider=provider, profile=profile, status=step.status
                    )
                    return
                backend = self._backend_registry.get_backend(provider=provider, profile=profile)
                self._step_reconciliation_total.add(1)
                with scoped_app_ctx(
                    JobBackendContext(provider=provider, profile=profile, name=str(backend)),
                ):
                    sync_started_at = time.monotonic()
                    job_update = backend.sync(step)
                    logger.debug(
                        "Reconciler backend sync completed",
                        extra={
                            "job": step.job,
                            "step": step.name,
                            "workspace": step.workspace,
                            "provider": provider,
                            "profile": profile,
                            "from_status": step.status,
                            "to_status": job_update.status,
                            "duration_seconds": time.monotonic() - sync_started_at,
                        },
                    )
                    logger.info(f"Updating job step status from '{step.status}' to '{job_update.status}'")
                    if job_update.status == HelixJobStatus.ERROR and step.status != HelixJobStatus.ERROR:
                        log_job_diagnostics_if_debug(
                            self._nemo_client,
                            step,
                            logger=self._logger,
                            context="step transitioned to error during reconciliation",
                        )
                    updated = self._update_step_status_with_timing(
                        step=step,
                        provider=provider,
                        profile=profile,
                        status=job_update.status,
                        status_details=job_update.status_details,
                        error_details=job_update.error_details,
                    )
                    self._resume_if_preempted(step, updated)
            except NemoHTTPError as e:
                # In cases when attempting to update job step status results in a conflict (409),
                # log a warning and continue processing other steps.
                if e.status_code == 409:
                    logger.warning("Conflict updating job step: %s", e)
                    self._record_step_error("api_status_conflict")
                else:
                    logger.error("Could not reconcile job step: %s", e)
                    self._record_step_error("api_status_error")
            except Exception:
                logger.exception("Unexpected error when reconciling job step")
                log_job_diagnostics_if_debug(
                    self._nemo_client,
                    step,
                    logger=self._logger,
                    context="unexpected reconciliation error",
                )
                self._record_step_error("unknown")
            finally:
                # Working through the queue is progress whether or not an
                # individual step could be reconciled.
                self.emit_heartbeat()

    def _resume_if_preempted(self, step: HelixJobStepWithContext, updated: HelixJobStepResponse) -> None:
        """Resume a step that just paused because the scheduler preempted it (``max_preemptions`` bounds this)."""
        details = updated.status_details or {}
        if (
            updated.status != HelixJobStatus.PAUSED
            or details.get(PAUSE_REASON) != PAUSE_REASON_PREEMPTED
            or details.get(USER_PAUSED)
        ):
            return
        try:
            self._jobs.resume_job(name=step.job, workspace=step.workspace)
        except Exception as exc:  # e.g. 409: the job moved on. The housekeeping sweep retries the rest.
            logger.warning("Could not resume a preempted job step: %s", exc, extra={"job": step.job})

    def _resume_preempted_steps(self) -> None:
        """Retry resumes that failed or were lost, since the reconciler no longer scans paused steps."""
        try:
            paused = self._list_steps_with_status([HelixJobStatus.PAUSED.value])
        except Exception:
            logger.exception("Could not list paused job steps")
            return
        for step in paused:
            self._resume_if_preempted(step, step)

    def _record_step_error(self, error_type: str) -> None:
        self._step_reconciliation_errors.add(1, attributes={"error_type": error_type})

    def _housekeeping_due(self) -> bool:
        """Return True at most once per ``housekeeping_interval_seconds``, recording the pass when due."""
        now = time.monotonic()
        if (
            self._last_housekeeping_at is not None
            and now - self._last_housekeeping_at < self._housekeeping_interval_seconds
        ):
            return False
        self._last_housekeeping_at = now
        return True

    def _recover_unstarted_reruns(self) -> None:
        """Retire a rerun whose Attempt was saved without its first Step.

        Rerun creates an Attempt, publishes the Job's current_attempt_id, then
        creates the first Step in separate Entity Store writes. A crash between
        writes, or failed publication followed by failed compensation, can leave
        a CREATED Attempt with no Step. Normal reconciliation starts from Steps,
        so that Attempt would never finish and DELETE would reject the Job.

        After the creation deadline, fence the Job version and reserve the first
        Step's unique name with an ERROR record. A delayed publisher then loses
        its version check, or a delayed starter loses the Step-name race. If a
        real Step wins first, leave it alone. The existing terminal cleanup scan
        retries status projection from the persisted ERROR record after failures
        or controller replacement.

        Both standalone and grouped initial creation use pending-Job cleanup.
        """
        try:
            response = self._system_entities.list(
                HelixJobAttempt,
                workspace="-",
                filter_obj={"status": HelixJobStatus.CREATED.value, "seq": {"$gt": 0}},
                sort="created_at",
                page=self._unstarted_rerun_page,
                page_size=100,
            )
        except Exception:
            logger.exception("Could not list unstarted reruns")
            return
        recovered_any = False
        for attempt in response.data:
            if self._stop_signal and self._stop_signal.is_set():
                return
            if attempt.seq == 0 or attempt.created_at is None:
                continue
            created_at = attempt.created_at
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=datetime.timezone.utc)
            if (datetime.datetime.now(datetime.timezone.utc) - created_at).total_seconds() < (
                self._storage_config.creation_timeout_seconds
            ):
                continue
            try:
                steps = self._system_entities.list(
                    HelixJobStep,
                    workspace=attempt.workspace,
                    filter_obj={"attempt_id": attempt.id},
                    page_size=1,
                )
                if steps.data:
                    continue
                job = self._system_entities.get_by_id(HelixJob, attempt.job)
                if job.status in HelixJobStatus.lifecycle_pending():
                    continue
                # Invalidate an unpublished rerun's held Job version. If publication
                # wins this race, leave the Attempt for the next pass.
                self._system_entities.update(job)
                first_step = attempt.get_first_step()
                step = self._system_entities.create(
                    HelixJobStep(
                        name=first_step.name,
                        workspace=attempt.workspace,
                        attempt_id=attempt.id,
                        config={**(first_step.config or {}), STEP_SPEC_NAME_CONFIG_KEY: first_step.name},
                        status=HelixJobStatus.ERROR,
                        status_details={JOB_TASK_CLEANUP_PENDING_KEY: True},
                        error_details={"message": "Rerun did not publish its first Step before the creation deadline"},
                    )
                )
                # Parent-scoped Step uniqueness prevents a paused starter from
                # creating runnable work after recovery. The existing terminal
                # cleanup scan retries this update if the request fails.
                self._jobs.update_attempt_step_status(
                    job=job.id,
                    attempt=attempt.id,
                    name=step.name,
                    workspace=step.workspace,
                    body=HelixJobStatusUpdateRequest(
                        status=HelixJobStatus.ERROR,
                        expected_step_id=step.id,
                        error_details=step.error_details,
                    ),
                ).data()
                recovered_any = True
            except (EntityConflictError, EntityNotFoundError):
                pass
            except Exception:
                logger.exception("Could not recover unstarted rerun", extra={"attempt": attempt.id})
            finally:
                self.emit_heartbeat()
        if len(response.data) < 100:
            self._unstarted_rerun_page = 1
            self._unstarted_rerun_scan_in_progress = False
        else:
            self._unstarted_rerun_scan_in_progress = True
            if not recovered_any:
                self._unstarted_rerun_page += 1

    def _cleanup_pending_jobs(self) -> None:
        """The sole reconciler owns abandoned creation and accepted deletion."""
        if self._stop_signal and self._stop_signal.is_set():
            return
        try:
            response = self._system_entities.list(
                HelixJob,
                workspace="-",
                filter_obj={"status": {"$in": [status.value for status in HelixJobStatus.lifecycle_pending()]}},
                sort="created_at",
                page=self._pending_job_page,
                page_size=100,
            )
        except Exception:
            logger.exception("Could not list pending Jobs")
            return
        deleted_any = False
        for job in response.data:
            if self._stop_signal and self._stop_signal.is_set():
                return
            if job.status not in HelixJobStatus.lifecycle_pending():
                continue
            if job.status == HelixJobStatus.CREATION_PENDING:
                if job.created_at is None:
                    continue
                created_at = job.created_at
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=datetime.timezone.utc)
                age = (datetime.datetime.now(datetime.timezone.utc) - created_at).total_seconds()
                if age < self._storage_config.creation_timeout_seconds:
                    continue
            try:
                if job.status == HelixJobStatus.CREATION_PENDING:
                    if self._preserve_recoverable_group_setup(job):
                        continue
                    # Claim abandoned setup before cleanup; stale publication loses its version.
                    job.status = HelixJobStatus.DELETION_PENDING
                    job = self._system_entities.update(job)
                self._delegation_cleanup.cleanup_job(job, on_progress=self.emit_heartbeat)
                job = self._settle_pending_storage(job)
                if job is None:
                    continue
                job = self._settle_pending_artifacts(job)
                self._system_entities.delete_by_id(HelixJob, job.id, expected_db_version=job.db_version)
                deleted_any = True
                if job.output_location is None and job.fileset_id is None and job.current_attempt_id is not None:
                    logger.warning(
                        "Retaining unverified artifact Fileset after deleting Job without allocation receipt",
                        extra={"job": job.id, "workspace": job.workspace, "fileset": job.fileset},
                    )
            except EntityNotFoundError:
                pass
            except EntityConflictError:
                logger.info("Pending Job changed before cleanup", extra={"job": job.id})
            except Exception:
                logger.exception("Could not complete pending Job cleanup", extra={"job": job.id})
            finally:
                self.emit_heartbeat()
        if len(response.data) < 100:
            self._pending_job_page = 1
        elif not deleted_any:
            self._pending_job_page += 1

    def _preserve_recoverable_group_setup(self, job: HelixJob) -> bool:
        group_id = job.parent
        if group_id is None:
            return False
        try:
            group = self._system_entities.get_by_id(HelixJobGroup, group_id)
        except EntityNotFoundError:
            return False
        if group.workspace != job.workspace:
            return False
        if (
            job.fileset_id is not None or job.output_location is not None
        ) and group.controller_state.can_resume_job_setup(job.id, job_name=job.name, group_id=group.id):
            return True
        if group.controller_state.record_abandoned_creation(job.id, job_name=job.name, group_id=group.id):
            result = self._jobs.update_job_group_members(
                group=group.id,
                workspace=group.workspace,
                body=JobGroupMembersUpdateRequest(
                    [
                        JobGroupMemberChange(
                            retry_revision=group.controller_state.retry_revision,
                            job_id=job.id,
                            job_name=job.name,
                            abandoned_creation=True,
                        )
                    ]
                ),
            ).data()
            # A refused observation is not permission to delete newly advanced work.
            if not result.results or not result.results[0].accepted:
                return True
        return False

    def _settle_pending_storage(self, job: HelixJob) -> HelixJob | None:
        name = HelixJobStorageReclaim.name_for_job(job.id)
        try:
            record = self._system_entities.get(HelixJobStorageReclaim, name, workspace=SYSTEM_WORKSPACE)
        except EntityNotFoundError:
            record = None

        if record is not None and record.targets:
            return None

        settled = True
        storage_owner = job.id if job.parent is not None else job.name
        for target in self._storage_targets_for_deletion(job):
            if job.storage_deletion_completed(target):
                continue
            context = {"job": job.id, "provider": target.provider, "profile": target.profile}
            try:
                backend = self._backend_registry.get_backend(provider=target.provider, profile=target.profile)
            except KeyError:
                logger.warning(
                    "Restore the execution provider and profile with its original storage configuration to finish Job deletion",
                    extra=context,
                )
                settled = False
                continue
            try:
                if not backend.reclaim_persistent_storage(job.workspace, storage_owner, job_id=job.id):
                    settled = False
                    continue
            except Exception:
                logger.exception("Could not reclaim Job storage on execution profile", extra=context)
                settled = False
                continue
            finally:
                self.emit_heartbeat()
            job = self._system_entities.update(job.with_completed_storage_deletion(target))
        return job if settled else None

    def _storage_targets_for_deletion(self, job: HelixJob) -> list[JobStorageTarget]:
        targets = storage_targets(job.platform_spec)
        parent = ComparisonOperation(field="parent", operator=FilterOperator.EQ, value=job.id)
        page = 1
        while True:
            attempts = self._system_entities.list(
                HelixJobAttempt, workspace=job.workspace, filter_operation=parent, page=page, page_size=100
            )
            for attempt in attempts.data:
                targets.extend(target for target in storage_targets(attempt.platform_spec) if target not in targets)
            self.emit_heartbeat()
            if page >= attempts.pagination.total_pages:
                return targets
            page += 1

    def _settle_pending_artifacts(self, job: HelixJob) -> HelixJob:
        if job.output_location is not None:
            return job
        fileset_id = job.fileset_id
        if fileset_id is None:
            # Names and editable metadata cannot prove allocation ownership.
            # Retain unverified Filesets without blocking deletion of the Job.
            return job
        try:
            self._files.delete_fileset_by_id(fileset_id=fileset_id, workspace=job.workspace)
        except NotFoundError:
            pass
        return job

    def _enforce_storage_retention(self) -> None:
        """Reclaim queued storage every tick, and queue stopped jobs' storage on the retention interval."""
        if self._stop_signal and self._stop_signal.is_set():
            return
        with tracer.start_as_current_span("jobs_reconciler/reclaim_queued_storage"):
            self._reclaim_queued_storage()

        started = time.monotonic()
        if not self._retention_scan_in_progress:
            if (
                self._last_retention_at is not None
                and started - self._last_retention_at < self._storage_config.retention_interval_seconds
            ):
                return
            self._retention_scan_in_progress = True
            self._retention_page = 1
            self._retention_end_page = None
        while not (self._stop_signal and self._stop_signal.is_set()):
            if not self._retention_pending and not self._fetch_retention_page():
                return  # Resume this page next tick, not after the retention interval.
            while self._retention_pending:
                if self._stop_signal and self._stop_signal.is_set():
                    return
                step = self._retention_pending.popleft()
                if (step.status_details or {}).get(STORAGE_SWEPT_AT):
                    continue  # Costs no request, so it does not count against the budget.
                try:
                    self._retain_step_storage(step)
                except Exception:
                    # Do not let a failing row starve subsequent rows. Next scan retries it.
                    logger.exception(
                        "Could not enforce storage retention",
                        extra={"job": step.job, "step": step.name, "workspace": step.workspace},
                    )
                finally:
                    self.emit_heartbeat()
                # This is cooperative: a single HTTP operation keeps its existing timeout.
                if time.monotonic() - started >= RETENTION_BUDGET_SECONDS:
                    break
            if not self._retention_pending:
                if self._retention_page == self._retention_end_page:
                    self._retention_scan_in_progress = False
                    self._last_retention_at = time.monotonic()
                    return
                self._retention_page += 1
            if time.monotonic() - started >= RETENTION_BUDGET_SECONDS:
                return

    def _fetch_retention_page(self) -> bool:
        """Queue the current page of stopped steps. Return False if the listing failed."""
        query = cast(
            ListStepsQueryParams,
            {
                "filter[status]": "paused,error,cancelled",
                # Sweeping changes updated_at. Never use it as the traversal order.
                "sort": "created_at",
                "page": self._retention_page,
                "page_size": RETENTION_PAGE_SIZE,
            },
        )
        try:
            page = self._jobs.list_steps(name="-", workspace="-", query_params=query).page()
        except NemoClientError:
            logger.exception("Could not fetch paused and failed steps for storage retention")
            return False
        self._retention_pending.extend(page.items)
        if self._retention_end_page is None:
            # Freeze this scan's horizon: new arrivals must not indefinitely
            # postpone revisiting failed, unexpired or offset-skipped rows.
            self._retention_end_page = max(1, page.metadata["total_pages"])
        elif not page.items:
            self._retention_end_page = self._retention_page
        self.emit_heartbeat()
        return True

    def _reclaim_queued_storage(self) -> None:
        """Reclaim the storage of deleted and stopped jobs, and clear each record once it is gone.

        Runs every tick: a deleted job's record holds its name, and some backends remove storage
        in the background, so a record stays until a later tick finds the removal done.
        """
        try:
            reclaims = list(
                self._system_entities.list(
                    HelixJobStorageReclaim,
                    workspace=SYSTEM_WORKSPACE,
                    sort="created_at",
                    page=self._reclaim_page,
                    page_size=100,
                ).data
            )
            self._reclaim_page = self._reclaim_page + 1 if len(reclaims) == 100 else 1
        except Exception:
            logger.exception("Could not list job storage to reclaim")
            return
        for reclaim in reclaims:
            extra = {"job": reclaim.job_name, "workspace": reclaim.job_workspace}
            try:
                try:
                    owner = self._system_entities.get_by_id(HelixJob, reclaim.job_id)
                except EntityNotFoundError:
                    owner = None
                if not self._reclaim_storage(reclaim, owner):
                    continue
                if owner is not None and owner.status in HelixJobStatus.lifecycle_pending():
                    continue
                current = self._system_entities.get_by_id(HelixJobStorageReclaim, reclaim.id)
                self._system_entities.delete_by_id(
                    HelixJobStorageReclaim, current.id, expected_db_version=current.db_version
                )
                logger.info("Reclaimed job storage", extra=extra)
            except Exception:
                logger.exception("Could not reclaim job storage", extra=extra)
            finally:
                self.emit_heartbeat()

    def _reclaim_storage(self, reclaim: HelixJobStorageReclaim, owner: HelixJob | None) -> bool:
        """Persist each completed target before moving on to another one.

        Backends may consume their completed cleanup workload when returning True. Calling
        them again would start a new cleanup, so only unfinished targets may run on later ticks.
        This also lets provider aliases sharing a cleanup workload make forward progress.
        """
        for target in reclaim.targets:
            if owner is None or not owner.storage_deletion_completed(target):
                try:
                    backend = self._backend_registry.get_backend(provider=target.provider, profile=target.profile)
                except KeyError:
                    # The deletion pass still needs to reclaim this target if the owner exists.
                    logger.warning(
                        "Skipping storage reclaim for an execution profile this controller does not have",
                        extra={
                            "job": reclaim.job_name,
                            "workspace": reclaim.job_workspace,
                            "provider": target.provider,
                            "profile": target.profile,
                        },
                    )
                else:
                    if not backend.reclaim_persistent_storage(
                        reclaim.job_workspace, reclaim.job_name, job_id=reclaim.job_id
                    ):
                        continue
                    if owner is not None:
                        # Save the receipt before removing the target from the queue.
                        owner = self._system_entities.update(owner.with_completed_storage_deletion(target))
            reclaim = self._system_entities.update(
                reclaim.model_copy(update={"targets": [pending for pending in reclaim.targets if pending != target]})
            )
        return not reclaim.targets

    def _retain_step_storage(self, step: HelixJobStepWithContext) -> None:
        job = self._jobs.get_job(name=step.job, workspace=step.workspace).data()
        # An older attempt's stopped step must not reclaim storage from under a rerun. It is not
        # marked either: step names repeat across attempts, so the update could land on the rerun's.
        if job.attempt_id != step.attempt_id:
            return
        try:
            attempt = self._system_entities.find_one(
                HelixJobAttempt,
                workspace=step.workspace,
                filter_operation=LogicalOperation(
                    operator=FilterOperator.AND,
                    operations=[
                        ComparisonOperation(field="id", operator=FilterOperator.EQ, value=step.attempt_id),
                        ComparisonOperation(field="parent", operator=FilterOperator.EQ, value=job.id),
                    ],
                ),
            )
        except EntityNotFoundError:
            return
        targets = storage_targets(attempt.platform_spec)
        if not targets:
            self._mark_step_swept(step)
            return
        # A job already marked is queued again: an earlier pass may have marked it and stopped there.
        if not (job.status_details or {}).get(STORAGE_RECLAIMED_AT):
            if step.status == HelixJobStatus.CANCELLED:
                pass
            elif step.status == HelixJobStatus.PAUSED:
                ttl_seconds = effective_pause_ttl_seconds(job.control, self._storage_config)
                if not storage_window_expired(_storage_clock(step), ttl_seconds):
                    return
            elif step.status == HelixJobStatus.ERROR:
                ttl_seconds = self._storage_config.failed_storage_ttl_seconds
                if not storage_window_expired(_storage_clock(step), ttl_seconds):
                    return
            else:
                return
            if not self._mark_storage_reclaimed(step):
                return

        try:
            current = self._system_entities.get_by_id(HelixJob, job.id)
            if current.current_attempt_id != step.attempt_id or current.status not in {
                HelixJobStatus.PAUSED,
                HelixJobStatus.ERROR,
                HelixJobStatus.CANCELLED,
            }:
                return
            # Advance the Job version after marking the Attempt. A retry that missed
            # the mark either already published or now has a stale Job version.
            self._system_entities.update(current)
        except (EntityConflictError, EntityNotFoundError):
            return

        self._queue_storage_reclaim(job.id, step, targets)
        swept_status = step.status
        if step.status == HelixJobStatus.PAUSED:
            self._jobs.cancel_job(name=step.job, workspace=step.workspace)
            # Cancel moves the paused step to cancelling, and the sweep mark must not move it back.
            swept_status = HelixJobStatus.CANCELLING
        self._mark_step_swept(step, swept_status)

    def _mark_storage_reclaimed(self, step: HelixJobStepWithContext) -> bool:
        """Mark the job's storage reclaimed before reclaiming it. Return False if the job moved on.

        The jobs API writes the mark on the step's attempt only while it is the job's current
        attempt and the step has the status it was listed with. It checks under the job's lock,
        as resume and rerun do, so either they refuse the marked job, or one of them took the
        job first and the mark is refused.
        """
        try:
            self._jobs.update_job_attempt_status_details(
                job=step.job,
                attempt=step.attempt_id,
                workspace=step.workspace,
                body=JobStatusDetailsUpdate(
                    {STORAGE_RECLAIMED_AT: datetime.datetime.now(datetime.timezone.utc).isoformat()}
                ),
                query_params=JobStatusDetailsQueryParams(
                    expected_step_id=step.id, expected_step_status=HelixJobStatus(step.status).value
                ),
            )
        except NemoHTTPError as exc:
            if exc.status_code != 409:
                raise
            logger.info(
                "Kept the storage of a job that moved on",
                extra={"job": step.job, "step": step.name, "workspace": step.workspace},
            )
            return False
        return True

    def _queue_storage_reclaim(
        self, job_id: str, step: HelixJobStepWithContext, targets: list[JobStorageTarget]
    ) -> None:
        """Hand the job's storage to the reclaim pass, which runs every tick until the storage is gone."""
        try:
            self._system_entities.create(
                HelixJobStorageReclaim(
                    name=HelixJobStorageReclaim.name_for_job(job_id),
                    workspace=SYSTEM_WORKSPACE,
                    job_id=job_id,
                    job_workspace=step.workspace,
                    job_name=step.job,
                    targets=targets,
                )
            )
        except EntityConflictError:
            pass  # Already queued.

    def _mark_step_swept(self, step: HelixJobStepWithContext, status: HelixJobStatus | None = None) -> None:
        """Record on the step that the sweep is done with it, so later passes skip it without a lookup.

        ``status`` is the step's status now, when the sweep changed it since the step was listed.
        """
        self._jobs.update_job_step_status(
            name=step.name,
            workspace=step.workspace,
            job=step.job,
            body=HelixJobStatusUpdateRequest(
                status=status or step.status,
                status_details={STORAGE_SWEPT_AT: datetime.datetime.now(datetime.timezone.utc).isoformat()},
                # Rejected if a rerun has replaced the step since it was listed.
                expected_step_id=step.id,
            ),
        )

    def _update_step_status_with_timing(
        self,
        *,
        step: HelixJobStepWithContext,
        provider: str,
        profile: str,
        status: HelixJobStatus,
        status_details: dict | None = None,
        error_details: dict | None = None,
    ):
        started_at = time.monotonic()
        update_fields: dict = {"status": status, "expected_step_id": step.id}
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
                "Reconciler step status update failed",
                extra={
                    "job": step.job,
                    "step": step.name,
                    "workspace": step.workspace,
                    "provider": provider,
                    "profile": profile,
                    "from_status": step.status,
                    "to_status": status,
                    "duration_seconds": time.monotonic() - started_at,
                },
            )
            raise
        logger.debug(
            "Reconciler step status update succeeded",
            extra={
                "job": step.job,
                "step": step.name,
                "workspace": step.workspace,
                "provider": provider,
                "profile": profile,
                "from_status": step.status,
                "to_status": status,
                "duration_seconds": time.monotonic() - started_at,
            },
        )
        return response

    def get_steps_for_reconciliation(self, statuses: list[str]) -> list[HelixJobStepWithContext]:
        """Return the deduplicated list of steps to reconcile.

        Offset pagination sorted by ``updated_at`` and the separate terminal task-cleanup query can
        return the same ``step.id`` more than once in a single tick when a step updates mid-scan.
        Keep first-seen ordering with the newest snapshot so concurrent workers never sync the same
        step simultaneously.
        """
        steps_by_id: dict[str, HelixJobStepWithContext] = {}
        for step in self._list_steps_with_status(statuses, on_progress=self.emit_heartbeat):
            steps_by_id[step.id] = step
        cleanup_query = cast(
            ListStepsQueryParams,
            {
                "filter[status]": "cancelled,error",
                "filter[" + JOB_TASK_CLEANUP_PENDING_KEY + "]": "true",
                "sort": "updated_at",
            },
        )
        try:
            for step in self._jobs.list_steps(name="-", workspace="-", query_params=cleanup_query).items():
                steps_by_id[step.id] = step
        except NemoClientError:
            logger.exception("Could not fetch terminal steps pending task cleanup")
            self._record_step_error("task_cleanup_fetch")
        return list(steps_by_id.values())

    def _list_steps_with_status(
        self, statuses: list[str], on_progress: Callable[[], None] | None = None
    ) -> list[HelixJobStepWithContext]:
        """Return every step, across jobs and workspaces, in one of ``statuses``.

        ``on_progress`` is called for each step received. Pages arrive one request at a time, so a
        long listing keeps reporting progress instead of looking stalled.
        """
        # Iterate through all pages to get all steps.
        # deepObject query param: sent as ``filter[status]=pending,active,...``
        # (comma form), which the steps-list route splits back into a list. The
        # bracketed key isn't expressible as a TypedDict field, so cast the dict.
        query = cast(
            ListStepsQueryParams,
            {
                "filter[status]": ",".join(statuses),
                "sort": "updated_at",
            },
        )
        steps: list[HelixJobStepWithContext] = []
        for step in self._jobs.list_steps(
            name="-",  # Use "-" to indicate all jobs
            workspace="-",  # Cross-workspace query
            query_params=query,
        ).items():
            steps.append(step)
            if on_progress is not None:
                on_progress()
        return steps


def _storage_clock(step: HelixJobStepWithContext) -> datetime.datetime | None:
    """Prefer ``stopped_at``. Fall back to ``updated_at`` for steps stopped before it was written."""
    stopped_at = parse_timestamp((step.status_details or {}).get(STOPPED_AT))
    if stopped_at is not None:
        return stopped_at
    return step.updated_at
