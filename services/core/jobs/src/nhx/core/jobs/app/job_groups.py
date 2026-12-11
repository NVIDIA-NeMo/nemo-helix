# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Guarded group-record mutations. Controllers choose work; this layer applies it."""

from collections.abc import Callable

import base58
from nemo_helix_plugin.jobs.group_types import (
    JobGroupMemberChange,
    JobGroupMemberChangeResult,
    JobGroupMembersUpdateResponse,
)
from nhx.common.api.filter import ComparisonOperation, FilterOperator
from nhx.common.entities import EntityClient, EntityConflictError, EntityNotFoundError
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.entities import HelixJob, HelixJobAttempt
from nhx.core.jobs.job_groups import HelixJobGroup, JobGroupMemberOutcome, JobGroupStatus, JobGroupTransitionError


async def find_group(store: EntityClient, workspace: str, identifier: str) -> HelixJobGroup:
    try:
        group = await store.get_by_id(HelixJobGroup, identifier)
        if group.workspace == workspace:
            return group
    except EntityNotFoundError:
        pass
    group = await store.get(HelixJobGroup, name=identifier, workspace=workspace)
    if group.workspace != workspace:
        raise EntityNotFoundError(identifier)
    return group


async def mutate_group(
    store: EntityClient, workspace: str, identifier: str, change: Callable[[HelixJobGroup], bool]
) -> HelixJobGroup:
    """Apply to the latest version, retrying conflicts without replaying side effects."""
    group = await find_group(store, workspace, identifier)
    for _ in range(3):
        if not change(group):
            return group
        try:
            return await store.update(group)
        except EntityConflictError:
            group = await store.get_by_id(HelixJobGroup, group.id)
            if group.workspace != workspace:
                raise EntityNotFoundError(identifier)
    raise EntityConflictError("JobGroup changed concurrently")


def member_index(group: HelixJobGroup, change: JobGroupMemberChange) -> int:
    if change.index is not None:
        if change.index >= len(group.submission.members):
            raise JobGroupTransitionError("Member index is outside the submission")
        return change.index
    for index, member in group.controller_state.members.items():
        if member.job_id == change.job_id:
            return index
    if change.abandoned_creation:
        for index in range(len(group.submission.members)):
            if group.member_job_name(index) == change.job_name:
                return index
    raise JobGroupTransitionError("The Job is not recorded as a group member")


def apply_member_change(group: HelixJobGroup, index: int, change: JobGroupMemberChange) -> None:
    state = group.controller_state
    if state.retry_revision != change.retry_revision:
        raise JobGroupTransitionError("The group has been retried since this report")
    if state.status == JobGroupStatus.DELETION_PENDING:
        raise JobGroupTransitionError("JobGroup deletion is pending")
    member = state.member(index)
    if change.job_id is not None and member.job_id not in (None, change.job_id):
        raise JobGroupTransitionError("The member has a different Job")
    if change.phase is not None:
        if member.phase == "preparing" and member.attempt_name == change.attempt_name:
            return
        assert change.attempt_name is not None
        state.claim_member(index, change.attempt_name)
        return
    if change.abandoned_creation:
        if group.member_job_name(index) != change.job_name:
            raise JobGroupTransitionError("The Job name does not identify this member")
        if member.phase != "preparing" or member.attempt_id is not None:
            raise JobGroupTransitionError("The member is no longer awaiting creation")
        assert change.job_id is not None and change.job_name is not None
        state.record_abandoned_creation(change.job_id, job_name=change.job_name, group_id=group.id)
        return
    if change.outcome is not None:
        if member.attempt_id != change.attempt_id:
            raise JobGroupTransitionError("The report does not identify the member's current Attempt")
        if change.cancel_on_failure and not group.submission.fail_fast:
            raise JobGroupTransitionError("The submission does not enable fail-fast")
        outcome = JobGroupMemberOutcome(change.outcome)
        if member.outcome is not None:
            if member.outcome != outcome or member.reason != change.reason:
                raise JobGroupTransitionError("The member already has a different outcome")
        else:
            # Before an Attempt exists, absence of a Job is itself an observation.
            # A CAS retry must not finish a Job recorded after that observation.
            if member.attempt_id is None and member.job_id != change.job_id:
                raise JobGroupTransitionError("The report does not identify the member's current Job")
            if change.missing_job:
                state.finish_missing_job(index, outcome, change.reason)
            else:
                state.finish_member(index, outcome, change.reason)
        if change.cancel_on_failure and state.status in (JobGroupStatus.PENDING, JobGroupStatus.ACTIVE):
            state.cancel(failed_member_index=index)
        return
    if change.job_id is not None:
        if member.job_id != change.job_id:
            state.record_job(index, change.job_id)
        if change.reason is not None:
            if member.phase != "preparing":
                raise JobGroupTransitionError("Only a preparing member can record a creation failure")
            state.record_creation_failure(index, change.job_id, change.reason)
    if change.attempt_id is not None:
        if member.attempt_id == change.attempt_id:
            return
        job_id = change.job_id or member.job_id
        if job_id is None:
            raise JobGroupTransitionError("Record the Job before its Attempt")
        state.record_attempt(index, job_id, change.attempt_id)


async def admit_attempt(store: EntityClient, workspace: str, identifier: str, attempt_id: str) -> None:
    """Reserve a slot only for the published, current, recorded member Attempt."""
    attempt = await store.get_by_id(HelixJobAttempt, attempt_id)
    job = await store.get_by_id(HelixJob, attempt.job)
    if (
        job.parent != identifier
        or job.workspace != workspace
        or attempt.workspace != workspace
        or job.status in HelixJobStatus.lifecycle_pending()
        or job.current_attempt_id != attempt.id
    ):
        raise JobGroupTransitionError("The Attempt is no longer current for this group")
    if attempt.status.is_terminal():
        raise JobGroupTransitionError("The Attempt has settled")

    def reserve(group: HelixJobGroup) -> bool:
        return group.controller_state.admit_attempt(job.id, attempt.id, group.submission.max_concurrent_jobs)

    await mutate_group(store, workspace, identifier, reserve)


async def finalize_group_deletion(store: EntityClient, workspace: str, group_id: str) -> None:
    """Remove a deletion-pending group after the controller has drained its Jobs.

    This preserves the controller's existing list-then-delete protocol. The
    version fence protects group changes, not child inserts between these calls.
    """
    prefix = "platform-job-group-"
    try:
        canonical = group_id.startswith(prefix) and len(base58.b58decode(group_id[len(prefix) :])) == 16
    except ValueError:
        canonical = False
    if not canonical:
        raise JobGroupTransitionError("Finalization requires a canonical JobGroup ID, not a name")
    try:
        group = await store.get_by_id(HelixJobGroup, group_id)
    except EntityNotFoundError:
        return
    if group.workspace != workspace:
        raise EntityNotFoundError(group_id)
    if group.controller_state.status != JobGroupStatus.DELETION_PENDING:
        raise JobGroupTransitionError("JobGroup deletion is not pending")
    jobs = await store.list(
        HelixJob,
        workspace=workspace,
        filter_operation=ComparisonOperation(field="parent", operator=FilterOperator.EQ, value=group.id),
        page_size=1,
    )
    if jobs.data:
        raise JobGroupTransitionError("JobGroup still has member Jobs awaiting cleanup")
    try:
        await store.delete_by_id(HelixJobGroup, group.id, expected_db_version=group.db_version)
    except EntityNotFoundError:
        pass


async def report_members(
    store: EntityClient, workspace: str, identifier: str, changes: list[JobGroupMemberChange]
) -> JobGroupMembersUpdateResponse:
    results: list[JobGroupMemberChangeResult] = []

    def apply(group: HelixJobGroup) -> bool:
        results.clear()
        state = group.controller_state
        changed = False
        for change in changes:
            index = None
            saved = None
            # Snapshot group-level fields without copying thousands of members.
            previous = state.model_copy(update={"members": {}, "status_details": dict(state.status_details)})
            try:
                index = member_index(group, change)
                saved = state.members.get(index)
                apply_member_change(group, index, change)
            except JobGroupTransitionError as exc:
                # Model transitions replace member values. Restore just this report,
                # not the group snapshot (which may include concurrent admission).
                if index is not None:
                    if saved is None:
                        state.members.pop(index, None)
                    else:
                        state.members[index] = saved
                for field in type(state).model_fields:
                    if field != "members":
                        setattr(state, field, getattr(previous, field))
                results.append(
                    JobGroupMemberChangeResult(index=index, job_id=change.job_id, accepted=False, reason=str(exc))
                )
            else:
                changed |= state.members.get(index) != saved or state.model_copy(update={"members": {}}) != previous
                results.append(JobGroupMemberChangeResult(index=index, job_id=change.job_id, accepted=True))
        changed |= state.settle(len(group.submission.members))
        return changed

    group = await mutate_group(store, workspace, identifier, apply)
    return JobGroupMembersUpdateResponse(
        status=group.controller_state.status.value,
        retry_revision=group.controller_state.retry_revision,
        results=results,
    )
