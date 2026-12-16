# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Decide group work from stored observations; apply changes through the Jobs API."""

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from itertools import islice

from nemo_helix_plugin._spec_flags import deep_merge
from nemo_helix_plugin.client.errors import NemoHTTPError, NemoTransportError
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.group_types import (
    CreateJobGroupMemberRequest,
    JobGroupMemberChange,
    JobGroupMembersUpdateRequest,
)
from nemo_helix_plugin.jobs.types import AuthContext as SubmitterContext
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest
from nhx.common.api.filter import ComparisonOperation, FilterOperator
from nhx.common.auth import AuthClient, AuthContext
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.config import get_auth_config
from nhx.common.entities import ALL_WORKSPACES
from nhx.common.entities.client import EntityClient, EntityConflictError, EntityNotFoundError, EntityValidationError
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.api.v2.jobs.schemas import get_model_id
from nhx.core.jobs.entities import HelixJob, HelixJobAttempt
from nhx.core.jobs.job_groups import (
    HelixJobGroup,
    JobGroupMember,
    JobGroupMemberOutcome,
    JobGroupStatus,
    JobGroupTransitionError,
    log_unreadable_job_group,
)

logger = logging.getLogger(__name__)
NO_WRITE_RETRY = RetryPolicy(max_retries=0)
PAGE_SIZE = 16
MEMBERS_PER_PASS = 16
# A cancelled pass gets one bounded chance to report acknowledged member work.
REPORT_TIMEOUT_SECONDS = 5


def member_request(group: HelixJobGroup, member: JobGroupMember, name: str | None = None) -> CreateHelixJobRequest:
    submission = group.submission
    template = submission.template.model_copy(deep=True)
    timeout = member.timeout_seconds
    if timeout is None:
        timeout = submission.default_timeout_seconds
    for step in template.steps:
        if not group.secret_ids_recorded:
            step.secret_ids = {}
        step.config = deep_merge(step.config or {}, member.config_patch)
        if timeout is not None:
            step.lifecycle.staleness_timeout_seconds = timeout
    return CreateHelixJobRequest(
        name=name, source=submission.source, project=group.project, spec=submission.spec, platform_spec=template
    )


def operation_failure(exc: NemoHTTPError) -> str | None:
    """Only explicit operation refusals are terminal; unknown conflicts may be transient."""
    detail = exc.body.get("detail") if isinstance(exc.body, dict) else None
    if exc.status_code in (403, 422):
        return str(detail or exc)
    if (
        exc.status_code == 409
        and isinstance(detail, dict)
        and detail.get("code") == "operation_conflict"
        and isinstance(detail.get("message"), str)
    ):
        return detail["message"]
    return None


class MemberReports:
    """Ordered transitions for one pass, with a local projection for scheduling decisions.

    The projection is never saved. Publication only observes Attempt IDs from the
    persisted input, not IDs reported during this pass; refused reports are reread
    on the next pass rather than becoming authorization for further side effects.
    """

    def __init__(self, group: HelixJobGroup) -> None:
        self.group = group
        self.changes: list[JobGroupMemberChange] = []

    def record_job(self, index: int, job_id: str, reason: str | None = None) -> None:
        state = self.group.controller_state
        if reason is None:
            state.record_job(index, job_id)
        else:
            state.record_creation_failure(index, job_id, reason)
        self.changes.append(
            JobGroupMemberChange(index=index, retry_revision=state.retry_revision, job_id=job_id, reason=reason)
        )

    def record_attempt(self, index: int, job_id: str, attempt_id: str) -> None:
        state = self.group.controller_state
        state.record_attempt(index, job_id, attempt_id)
        self.changes.append(
            JobGroupMemberChange(index=index, retry_revision=state.retry_revision, job_id=job_id, attempt_id=attempt_id)
        )

    def finish(
        self, index: int, outcome: JobGroupMemberOutcome, reason: str | None = None, *, missing: bool = False
    ) -> None:
        state = self.group.controller_state
        member = state.member(index)
        cancel = outcome == JobGroupMemberOutcome.ERROR and self.group.submission.fail_fast
        self.changes.append(
            JobGroupMemberChange(
                index=index,
                retry_revision=state.retry_revision,
                job_id=member.job_id,
                attempt_id=member.attempt_id,
                outcome=outcome.value,
                reason=reason,
                missing_job=missing and member.attempt_id is None,
                cancel_on_failure=cancel,
            )
        )
        if missing:
            state.finish_missing_job(index, outcome, reason)
        else:
            state.finish_member(index, outcome, reason)
        if cancel and state.status in (JobGroupStatus.PENDING, JobGroupStatus.ACTIVE):
            state.cancel(failed_member_index=index)

    def claim(self, index: int) -> None:
        state = self.group.controller_state
        name = get_model_id("att")
        state.claim_member(index, name)
        self.changes.append(
            JobGroupMemberChange(index=index, retry_revision=state.retry_revision, phase="preparing", attempt_name=name)
        )


class JobGroupReconciler:
    def __init__(self, pass_budget_seconds: float = 10) -> None:
        self.pass_budget_seconds = pass_budget_seconds
        self.page = 1
        self.next_member_indexes: dict[str, int] = {}
        self.deletion_pages: dict[str, int] = {}

    async def step(self, *, stopped: Callable[[], bool], on_progress: Callable[[], None] | None = None) -> None:
        async with get_async_nemo_client(as_service="jobs", internal=True, retry=NO_WRITE_RETRY) as client:
            store = EntityClient(AsyncEntitiesClient.from_client(client))
            jobs_client = AsyncJobsClient.from_client(client)
            started = time.monotonic()
            async with asyncio.timeout(self.pass_budget_seconds):
                response = await store.list(
                    HelixJobGroup,
                    workspace=ALL_WORKSPACES,
                    filter_obj={
                        "controller_state.status": {
                            "$in": [
                                JobGroupStatus.PENDING,
                                JobGroupStatus.ACTIVE,
                                JobGroupStatus.CANCELLING,
                                JobGroupStatus.DELETION_PENDING,
                            ]
                        }
                    },
                    sort="created_at",
                    page=self.page,
                    page_size=PAGE_SIZE,
                    on_decode_error=log_unreadable_job_group,
                )
            self.page = self.page + 1 if self.page < response.pagination.total_pages else 1
            if on_progress is not None:
                on_progress()
            tasks = []
            try:
                for group in response.data:
                    if stopped():
                        break
                    tasks.append(
                        asyncio.create_task(self._reconcile_one(group, store, jobs_client, on_progress=on_progress))
                    )
                if tasks:
                    _, pending = await asyncio.wait(
                        tasks, timeout=max(0, self.pass_budget_seconds - (time.monotonic() - started))
                    )
                    if pending:
                        logger.info("JobGroup pass budget exhausted", extra={"unfinished_groups": len(pending)})
            finally:
                # Cancel once: a second cancellation could interrupt the bounded report
                # flush. Drain before reusing offsets, opening another pass or closing HTTP.
                for task in tasks:
                    if not task.done() and not task.cancelling():
                        task.cancel()
                draining = asyncio.gather(*tasks, return_exceptions=True)
                try:
                    await asyncio.shield(draining)
                except asyncio.CancelledError:
                    await draining
                    raise
                logger.debug(
                    "JobGroup pass completed",
                    extra={"groups": len(tasks), "duration_seconds": time.monotonic() - started},
                )

    async def _reconcile_one(
        self,
        group: HelixJobGroup,
        store: EntityClient,
        jobs_client: AsyncJobsClient,
        *,
        on_progress: Callable[[], None] | None,
    ) -> None:
        try:
            await self.reconcile_group(group, store, jobs_client, on_progress=on_progress)
        except (EntityConflictError, EntityNotFoundError):
            pass
        except Exception:
            logger.exception("Could not reconcile JobGroup", extra={"group": group.id})
        finally:
            if on_progress is not None:
                on_progress()

    async def reconcile_group(
        self,
        group: HelixJobGroup,
        store: EntityClient,
        jobs_client: AsyncJobsClient,
        *,
        on_progress: Callable[[], None] | None = None,
    ) -> None:
        state = group.controller_state
        if state.status == JobGroupStatus.DELETION_PENDING:
            await self.delete_group(group, store, jobs_client, on_progress=on_progress)
            return
        if state.status.terminal:
            return
        reports = MemberReports(group)
        try:
            await self._reconcile_members(group, store, jobs_client, reports, on_progress=on_progress)
        finally:
            # Side effects that returned an ID before interruption still get reported.
            # On timeout/lost response, deterministic names recover them next pass.
            report = asyncio.create_task(self._report_members(group, jobs_client, reports))
            try:
                await asyncio.shield(report)
            except asyncio.CancelledError:
                await report
                raise

    async def _reconcile_members(
        self,
        group: HelixJobGroup,
        store: EntityClient,
        jobs_client: AsyncJobsClient,
        reports: MemberReports,
        *,
        on_progress: Callable[[], None] | None,
    ) -> None:
        state = group.controller_state
        stopping = state.status == JobGroupStatus.CANCELLING
        member_count = len(group.submission.members)
        if stopping:
            for index in state.pending_members(member_count):
                reports.finish(index, JobGroupMemberOutcome.CANCELLED)
        in_flight = state.members_in_flight(member_count)
        if in_flight:
            next_index = self.next_member_indexes.get(group.id, 0)
            offset = next((position for position, index in enumerate(in_flight) if index >= next_index), 0)
            for index in (in_flight[offset:] + in_flight[:offset])[:MEMBERS_PER_PASS]:
                # Advance before awaiting: even an interrupted member has had its turn.
                # Submission indexes stay stable when earlier members leave in-flight.
                self.next_member_indexes[group.id] = (index + 1) % member_count
                await self.reconcile_member(group, index, store, jobs_client, reports, stopping=stopping)
                if on_progress is not None:
                    on_progress()
                if not stopping and state.status == JobGroupStatus.CANCELLING:
                    break
        if state.status in (JobGroupStatus.PENDING, JobGroupStatus.ACTIVE):
            available = state.available_claims(group.submission.max_concurrent_jobs, MEMBERS_PER_PASS)
            for index in islice(state.pending_members(member_count), available):
                reports.claim(index)

    async def _report_members(self, group: HelixJobGroup, jobs_client: AsyncJobsClient, reports: MemberReports) -> None:
        async with asyncio.timeout(REPORT_TIMEOUT_SECONDS):
            await self._send_reports(group, jobs_client, reports)

    async def _send_reports(self, group: HelixJobGroup, jobs_client: AsyncJobsClient, reports: MemberReports) -> None:
        # Even an empty report can settle a group left with all outcomes recorded.
        settled = group.controller_state.settle(len(group.submission.members))
        if reports.changes or settled:
            result = (
                await jobs_client.update_job_group_members(
                    group=group.id, workspace=group.workspace, body=JobGroupMembersUpdateRequest(reports.changes)
                )
            ).data()
            for report in result.results:
                if not report.accepted:
                    logger.info(
                        "JobGroup report refused; will reread",
                        extra={
                            "group": group.id,
                            "member_index": report.index,
                            "reason": report.reason,
                        },
                    )
            if JobGroupStatus(result.status).terminal:
                self.next_member_indexes.pop(group.id, None)

    async def find_owned_job(self, group: HelixJobGroup, job_id: str, store: EntityClient) -> HelixJob | None:
        try:
            job = await store.get_by_id(HelixJob, job_id)
        except EntityNotFoundError:
            return None
        if job.workspace != group.workspace or job.parent != group.id:
            raise JobGroupTransitionError("The recorded Job is owned by a different group or workspace.")
        return job

    async def recover_member_job(
        self,
        group: HelixJobGroup,
        index: int,
        store: EntityClient,
        reports: MemberReports,
    ) -> HelixJob | None:
        try:
            job = await store.get(HelixJob, group.member_job_name(index), workspace=group.workspace, parent=group.id)
        except EntityNotFoundError:
            return None
        reports.record_job(index, job.id)
        return job

    async def reconcile_member(
        self,
        group: HelixJobGroup,
        index: int,
        store: EntityClient,
        jobs_client: AsyncJobsClient,
        reports: MemberReports,
        *,
        stopping: bool,
    ) -> None:
        try:
            await self.progress_member(group, index, store, jobs_client, reports, stopping=stopping)
        except (EntityConflictError, NemoTransportError):
            logger.warning(
                "Could not progress JobGroup member; will retry", extra={"group": group.id, "member_index": index}
            )
        except NemoHTTPError as exc:
            reason = operation_failure(exc)
            if reason is not None:
                reports.finish(index, JobGroupMemberOutcome.ERROR, reason)
            else:
                logger.warning(
                    "Could not progress JobGroup member; will retry", extra={"group": group.id, "member_index": index}
                )
        except (JobGroupTransitionError, EntityValidationError) as exc:
            reports.finish(index, JobGroupMemberOutcome.ERROR, str(exc))

    async def progress_member(
        self,
        group: HelixJobGroup,
        index: int,
        store: EntityClient,
        jobs_client: AsyncJobsClient,
        reports: MemberReports,
        *,
        stopping: bool,
    ) -> None:
        member = group.controller_state.member(index)
        job = (
            await self.recover_member_job(group, index, store, reports)
            if member.job_id is None
            else await self.find_owned_job(group, member.job_id, store)
        )
        if job is None:
            if member.reason:
                reports.finish(index, JobGroupMemberOutcome.ERROR, member.reason, missing=True)
                return
            if stopping:
                reports.finish(index, JobGroupMemberOutcome.CANCELLED, missing=True)
                return
            if member.job_id is not None:
                reports.finish(
                    index,
                    JobGroupMemberOutcome.ERROR,
                    "The owned Job disappeared before the member finished.",
                    missing=True,
                )
                return
        elif job.status == HelixJobStatus.DELETION_PENDING:
            return
        elif job.status == HelixJobStatus.CREATION_PENDING and member.attempt_id is None:
            if stopping or member.reason:
                await jobs_client.delete_job(name=job.id, workspace=group.workspace)
                return
            if job.output_location is None and job.fileset_id is None:
                return
        if job is not None:
            await self.progress_attempt(group, index, job, store, jobs_client, reports, stopping=stopping)
            return
        async with self.delegated_jobs_client(group) as delegated:
            try:
                response = (
                    await delegated.create_job_group_member(
                        group=group.id,
                        index=index,
                        workspace=group.workspace,
                        body=CreateJobGroupMemberRequest(
                            job=member_request(group, group.submission.members[index]),
                            submitter=SubmitterContext.model_validate(self.auth_context(group).model_dump()),
                        ),
                    )
                ).data()
            except NemoHTTPError as exc:
                if exc.status_code not in (403, 409, 422):
                    raise
                job = await self.recover_member_job(group, index, store, reports)
                if job is None:
                    raise
                if exc.status_code != 409:
                    reports.record_job(index, job.id, operation_failure(exc))
                return
        reports.record_job(index, response.id)

    async def progress_attempt(
        self,
        group: HelixJobGroup,
        index: int,
        job: HelixJob,
        store: EntityClient,
        jobs_client: AsyncJobsClient,
        reports: MemberReports,
        *,
        stopping: bool,
    ) -> None:
        member = group.controller_state.member(index)
        if member.attempt_id is not None:
            await self.observe_attempt(
                group, index, member.attempt_id, job, store, jobs_client, reports, stopping=stopping
            )
            return
        if member.attempt_name is None:
            raise JobGroupTransitionError("The group member has no reserved Attempt name.")
        try:
            attempt_id = (
                await store.get(HelixJobAttempt, member.attempt_name, workspace=job.workspace, parent=job.id)
            ).id
        except EntityNotFoundError:
            if stopping:
                reports.finish(index, JobGroupMemberOutcome.CANCELLED)
                return
            async with self.delegated_jobs_client(group) as delegated:
                attempt_id = (
                    (
                        await delegated.prepare_job_attempt(
                            job=job.id, attempt=member.attempt_name, workspace=group.workspace
                        )
                    )
                    .data()
                    .id
                )
        reports.record_attempt(index, job.id, attempt_id)

    @asynccontextmanager
    async def delegated_jobs_client(self, group: HelixJobGroup) -> AsyncGenerator[AsyncJobsClient]:
        principal = self.auth_context(group).to_principal()
        auth = AuthClient(principal=principal, config=get_auth_config(), service_name="jobs")
        if auth.auth_enabled and not await self.can_create_jobs(group, auth):
            raise JobGroupTransitionError("Could not verify the submitter's current permission to create Jobs.")
        async with get_async_nemo_client(
            as_service="jobs",
            internal=True,
            on_behalf_of=principal,
            retry=NO_WRITE_RETRY,
        ) as scoped:
            yield AsyncJobsClient.from_client(scoped)

    @staticmethod
    def auth_context(group: HelixJobGroup) -> AuthContext:
        if group.auth_context is None:
            raise JobGroupTransitionError("The saved submitter identity is unavailable.")
        return group.auth_context.model_copy(update={"principal_groups": [], "principal_on_behalf_of_groups": None})

    @staticmethod
    async def can_create_jobs(group: HelixJobGroup, auth: AuthClient) -> bool:
        if auth.principal.on_behalf_of:
            return await auth.check_permissions(group.workspace, subject=["jobs.create"])
        return await auth.check_permissions(group.workspace, actor=["jobs.create"])

    async def observe_attempt(
        self,
        group: HelixJobGroup,
        index: int,
        attempt_id: str,
        job: HelixJob,
        store: EntityClient,
        jobs_client: AsyncJobsClient,
        reports: MemberReports,
        *,
        stopping: bool,
    ) -> None:
        try:
            attempt = await store.get_by_id(HelixJobAttempt, attempt_id)
        except EntityNotFoundError as exc:
            raise JobGroupTransitionError("The group Attempt no longer exists.") from exc
        if attempt.job != job.id or attempt.workspace != job.workspace:
            raise JobGroupTransitionError("The group Attempt no longer exists.")
        if attempt.status.is_terminal():
            if job.current_attempt_id != attempt.id:
                await jobs_client.publish_job_attempt(job=job.id, attempt=attempt.id, workspace=group.workspace)
            message = attempt.error_details.get("message") if attempt.error_details else None
            reports.finish(index, JobGroupMemberOutcome(attempt.status.value), str(message) if message else None)
        elif stopping:
            # The API saves the cancelling Step before rolling it up to this
            # current Attempt. The Job reconciler now owns backend termination;
            # repeating cancel only competes with its status update.
            if attempt.status != HelixJobStatus.CANCELLING or job.current_attempt_id != attempt.id:
                await jobs_client.cancel_job_attempt(job=job.id, attempt=attempt.id, workspace=group.workspace)
        elif attempt.status == HelixJobStatus.CREATED:
            await jobs_client.publish_job_attempt(job=job.id, attempt=attempt.id, workspace=group.workspace)

    async def delete_group(
        self,
        group: HelixJobGroup,
        store: EntityClient,
        jobs_client: AsyncJobsClient,
        *,
        on_progress: Callable[[], None] | None = None,
    ) -> None:
        page = self.deletion_pages.get(group.id, 1)
        jobs = await store.list(
            HelixJob,
            workspace=group.workspace,
            filter_operation=ComparisonOperation(field="parent", operator=FilterOperator.EQ, value=group.id),
            page=page,
            page_size=MEMBERS_PER_PASS,
        )
        self.deletion_pages[group.id] = page + 1 if page < jobs.pagination.total_pages else 1
        for job in jobs.data:
            try:
                await jobs_client.delete_job(name=job.id, workspace=group.workspace)
            except NemoHTTPError as exc:
                if exc.status_code not in (404, 409):
                    raise
            finally:
                if on_progress is not None:
                    on_progress()
        if jobs.pagination.total_results == 0:
            await jobs_client.finalize_job_group_deletion(
                group=group.id, workspace=group.workspace, query_params={"finalize": True}
            )
            self.deletion_pages.pop(group.id, None)
            self.next_member_indexes.pop(group.id, None)
