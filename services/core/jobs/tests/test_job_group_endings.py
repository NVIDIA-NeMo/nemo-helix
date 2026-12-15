# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nhx.core.jobs.job_groups import JobGroupControllerState, JobGroupMemberOutcome, JobGroupStatus
from pydantic import ValidationError


def tracking_members() -> JobGroupControllerState:
    state = JobGroupControllerState()
    for index in range(2):
        state.claim_member(index, f"reserved-{index}")
        state.record_job(index, f"job-{index}")
        state.record_attempt(index, f"job-{index}", f"attempt-{index}")
    return state


@pytest.mark.parametrize(
    "first,second,cancel,expected,message",
    [
        ("completed", "completed", False, "completed", "All members completed."),
        ("error", "completed", False, "error", "Member 0 failed."),
        ("completed", "cancelled", True, "cancelled", "Cancelled by user."),
        ("error", "cancelled", True, "cancelled", "Cancelled by user. Member 0 failed."),
        ("error", "error", True, "error", "Member 0 failed."),
        ("completed", "completed", True, "completed", "All members completed."),
        ("completed", "cancelled", False, "error", "Member 1 was cancelled without a user group cancellation."),
    ],
)
def test_group_endings(first, second, cancel, expected, message):
    state = tracking_members()
    state.finish_member(0, JobGroupMemberOutcome(first))
    if cancel:
        state.cancel()
    state.finish_member(1, JobGroupMemberOutcome(second))
    assert state.settle(2)
    assert state.status == expected
    assert state.status.terminal
    assert state.status_details == {"message": message}
    assert not state.settle(2)
    assert state.request_deletion()  # all three endings support deletion


@pytest.mark.parametrize("user_first", [True, False])
def test_first_stop_request_owns_cancellation_reason(user_first):
    state = tracking_members()
    if user_first:
        state.cancel()
    state.finish_member(0, JobGroupMemberOutcome.ERROR)
    assert state.cancel(failed_member_index=0) is (not user_first)
    if not user_first:
        assert not state.cancel()  # cannot claim already stopping fail-fast work
    state.finish_member(1, JobGroupMemberOutcome.CANCELLED)
    state.settle(2)
    assert state.status == (JobGroupStatus.CANCELLED if user_first else JobGroupStatus.ERROR)
    assert state.status_details == {
        "message": "Cancelled by user. Member 0 failed." if user_first else "Stopped after member 0 failed."
    }
    state.retry_unsuccessful_members()
    assert state.status == JobGroupStatus.PENDING
    assert state.status_details == {}
    assert state.cancellation_origin is None and state.failed_member_index is None
    assert not state.user_cancelled_member
    for index in range(2):
        state.claim_member(index, f"retry-{index}")
        state.record_attempt(index, f"job-{index}", f"retry-attempt-{index}")
        state.finish_member(index, JobGroupMemberOutcome.COMPLETED)
    state.settle(2)
    assert state.status == JobGroupStatus.COMPLETED


def test_user_cancel_does_not_relabel_an_already_recorded_member_cancellation():
    state = tracking_members()
    state.finish_member(0, JobGroupMemberOutcome.CANCELLED)
    state.cancel()
    state.finish_member(1, JobGroupMemberOutcome.COMPLETED)
    state.settle(2)
    assert state.status == JobGroupStatus.ERROR
    assert not state.user_cancelled_member
    assert state.retry_unsuccessful_members()
    assert list(state.pending_members(2)) == [0]


def test_cancel_after_all_member_outcomes_completed_does_not_change_ending():
    state = tracking_members()
    for index in range(2):
        state.finish_member(index, JobGroupMemberOutcome.COMPLETED)
    state.cancel()
    state.settle(2)
    assert state.status == JobGroupStatus.COMPLETED
    assert state.status_details == {"message": "All members completed."}


@pytest.mark.parametrize("status", ["pending", "active", "complete", "incomplete"])
def test_previous_persisted_group_schema_is_not_silently_migrated(status):
    with pytest.raises(ValidationError):
        JobGroupControllerState.model_validate({"schema_version": 7, "status": status})
