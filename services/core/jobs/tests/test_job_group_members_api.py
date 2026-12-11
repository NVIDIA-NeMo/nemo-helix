# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nemo_helix_plugin.client.client import AsyncNemoClient
from nhx.common.auth import AuthClient, Principal, get_auth_client
from nhx.common.config import AuthConfig
from nhx.common.entities import EntityConflictError
from nhx.core.jobs.api.v2.job_groups import endpoints
from nhx.core.jobs.job_groups import (
    HelixJobGroup,
    JobGroupControllerState,
    JobGroupMember,
    JobGroupMemberOutcome,
    JobGroupStatus,
    JobGroupSubmission,
)

BASE = "/v2/workspaces/default/job-groups"


@pytest.fixture
async def report_group(mock_store, sample_platform_job_request):
    return await mock_store.create(
        HelixJobGroup(
            name="reports",
            workspace="default",
            controller_state=JobGroupControllerState(),
            submission=JobGroupSubmission(
                source="test",
                template=sample_platform_job_request.platform_spec,
                members=[JobGroupMember(), JobGroupMember()],
                max_concurrent_jobs=1,
            ),
        )
    )


@pytest.fixture
async def report_client(mock_store) -> AsyncIterator[tuple[AsyncClient, FastAPI]]:
    app = FastAPI()
    app.include_router(endpoints.router)
    app.dependency_overrides[endpoints.get_job_group_store] = lambda: mock_store
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="service:jobs"), config=AuthConfig(enabled=True)
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        app.dependency_overrides[endpoints.get_nemo_client] = lambda: AsyncNemoClient(
            base_url="http://test", http_client=client
        )
        yield client, app


def change(index=0, **kwargs):
    return {"index": index, "retry_revision": 0, **kwargs}


async def test_reports_are_batched_idempotent_and_refuse_per_member(
    report_client, report_group, mock_store, monkeypatch
):
    client, _ = report_client
    update = AsyncMock(wraps=mock_store.update)
    monkeypatch.setattr(mock_store, "update", update)
    path = f"{BASE}/{report_group.id}/members"
    reports = [change(phase="preparing", attempt_name="a"), change(4, phase="preparing", attempt_name="b")]
    first = await client.patch(path, json=reports)
    assert first.status_code == 200, first.text
    assert [r["accepted"] for r in first.json()["results"]] == [True, False]
    assert update.await_count == 1
    assert (await client.patch(path, json=reports)).json() == first.json()
    assert update.await_count == 1


async def test_conflict_reapplies_report_without_losing_admission(report_client, report_group, mock_store, monkeypatch):
    client, _ = report_client
    state = report_group.controller_state
    for i in range(2):
        state.claim_member(i, f"attempt-{i}")
        state.record_job(i, f"job-{i}")
        state.record_attempt(i, f"job-{i}", f"attempt-{i}")
    report_group = await mock_store.update(report_group)
    original_update = mock_store.update
    calls = 0

    async def race(group):
        nonlocal calls
        calls += 1
        if calls == 1:
            fresh = await mock_store.get_by_id(HelixJobGroup, group.id)
            fresh.controller_state.admit_attempt("job-0", "attempt-0", 1)
            await original_update(fresh)
            raise EntityConflictError("concurrent admission")
        return await original_update(group)

    monkeypatch.setattr(mock_store, "update", race)
    response = await client.patch(
        f"{BASE}/{report_group.id}/members",
        json=[
            change(1, job_id="job-1", attempt_id="attempt-1", outcome="completed"),
            change(job_id="job-0", attempt_id="attempt-0"),
        ],
    )
    assert response.status_code == 200, response.text
    assert all(r["accepted"] for r in response.json()["results"])
    saved = await mock_store.get_by_id(HelixJobGroup, report_group.id)
    assert saved.member_state(0).phase == "admitted"
    assert saved.member_state(1).outcome == JobGroupMemberOutcome.COMPLETED
    assert calls == 2


async def test_failed_report_is_atomic_and_does_not_record_partial_job(report_client, report_group, mock_store):
    client, _ = report_client
    report_group.controller_state.claim_member(0, "reserved")
    await mock_store.update(report_group)
    response = await client.patch(f"{BASE}/{report_group.id}/members", json=[change(job_id="job", outcome="completed")])
    assert not response.json()["results"][0]["accepted"]
    saved = await mock_store.get_by_id(HelixJobGroup, report_group.id)
    assert saved.member_state(0).job_id is None
    assert saved.member_state(0).phase == "preparing"


async def test_stale_retry_and_attempt_reports_cannot_finish_new_work(report_client, report_group, mock_store):
    client, _ = report_client
    state = report_group.controller_state
    state.claim_member(0, "old")
    state.finish_member(0, JobGroupMemberOutcome.ERROR)
    state.finish_member(1, JobGroupMemberOutcome.CANCELLED)
    state.settle(2)
    state.retry_unsuccessful_members()
    state.claim_member(0, "new")
    state.record_job(0, "job")
    state.record_attempt(0, "job", "new-id")
    await mock_store.update(report_group)
    response = await client.patch(
        f"{BASE}/{report_group.id}/members",
        json=[
            change(outcome="error"),
            change(retry_revision=1, outcome="cancelled"),
            change(retry_revision=1, attempt_id="old-id", outcome="error"),
        ],
    )
    assert not any(r["accepted"] for r in response.json()["results"])
    assert (await mock_store.get_by_id(HelixJobGroup, report_group.id)).member_state(0).phase == "tracking"


async def test_abandoned_unrecorded_job_uses_canonical_name(report_client, report_group, mock_store):
    client, _ = report_client
    report_group.controller_state.claim_member(0, "reserved")
    await mock_store.update(report_group)
    response = await client.patch(
        f"{BASE}/{report_group.id}/members",
        json=[
            {
                "retry_revision": 0,
                "job_id": "generated-job-id",
                "job_name": report_group.member_job_name(0),
                "abandoned_creation": True,
            }
        ],
    )
    assert response.json()["results"][0]["accepted"]
    saved = await mock_store.get_by_id(HelixJobGroup, report_group.id)
    assert saved.member_state(0).job_id == "generated-job-id"
    assert "deadline" in saved.member_state(0).reason


async def test_cancel_prevents_claims_and_terminal_reports_repeat(report_client, report_group, mock_store):
    client, _ = report_client
    report_group.controller_state.cancel()
    await mock_store.update(report_group)
    path = f"{BASE}/{report_group.id}/members"
    refused = await client.patch(path, json=[change(phase="preparing", attempt_name="a")])
    assert not refused.json()["results"][0]["accepted"]
    reports = [change(outcome="cancelled"), change(1, outcome="cancelled")]
    first = await client.patch(path, json=reports)
    assert first.json()["status"] == JobGroupStatus.CANCELLED.value
    assert (await client.patch(path, json=reports)).json() == first.json()


@pytest.mark.parametrize(
    "payload",
    [
        {},
        change(phase="preparing"),
        change(outcome="completed", missing_job=True),
        change(job_id="j", abandoned_creation=True),
        change(outcome="cancelled", cancel_on_failure=True),
    ],
)
async def test_invalid_report_shapes_rejected(report_client, report_group, payload):
    client, _ = report_client
    assert (await client.patch(f"{BASE}/{report_group.id}/members", json=[payload])).status_code == 422


@pytest.mark.parametrize("missing_job", [True, False])
async def test_stale_pre_attempt_outcome_cannot_finish_a_concurrently_recorded_job(
    report_client, report_group, mock_store, monkeypatch, missing_job
):
    client, _ = report_client
    report_group.controller_state.claim_member(0, "reserved")
    report_group.controller_state.cancel()
    await mock_store.update(report_group)
    update = mock_store.update
    calls = 0

    async def record_job_before_update(group):
        nonlocal calls
        calls += 1
        fresh = await mock_store.get_by_id(HelixJobGroup, group.id)
        fresh.controller_state.record_job(0, "new-job")
        await update(fresh)
        raise EntityConflictError("creation completed after the observation")

    monkeypatch.setattr(mock_store, "update", record_job_before_update)
    response = await client.patch(
        f"{BASE}/{report_group.id}/members", json=[change(outcome="cancelled", missing_job=missing_job)]
    )
    assert response.status_code == 200, response.text
    assert not response.json()["results"][0]["accepted"]
    saved = await mock_store.get_by_id(HelixJobGroup, report_group.id)
    assert saved.member_state(0).job_id == "new-job"
    assert saved.member_state(0).outcome is None
    assert saved.controller_state.status == JobGroupStatus.CANCELLING
    assert calls == 1


async def test_missing_job_outcome_repeats_after_clearing_identity(
    report_client, report_group, mock_store, monkeypatch
):
    client, _ = report_client
    report_group.controller_state.claim_member(0, "reserved")
    report_group.controller_state.record_job(0, "missing-job")
    report_group.controller_state.cancel()
    await mock_store.update(report_group)
    update = AsyncMock(wraps=mock_store.update)
    monkeypatch.setattr(mock_store, "update", update)
    report = [change(job_id="missing-job", outcome="cancelled", missing_job=True)]
    path = f"{BASE}/{report_group.id}/members"
    first = await client.patch(path, json=report)
    assert first.json()["results"][0]["accepted"]
    assert (await mock_store.get_by_id(HelixJobGroup, report_group.id)).member_state(0).job_id is None
    assert (await client.patch(path, json=report)).json() == first.json()
    assert update.await_count == 1


@pytest.mark.parametrize("same_batch", [True, False])
async def test_repeated_error_applies_fail_fast_and_prevents_further_claims(
    report_client, report_group, mock_store, monkeypatch, same_batch
):
    client, _ = report_client
    report_group.submission.fail_fast = True
    state = report_group.controller_state
    state.claim_member(0, "reserved")
    state.record_job(0, "job")
    state.record_attempt(0, "job", "attempt")
    await mock_store.update(report_group)
    path = f"{BASE}/{report_group.id}/members"
    error = change(job_id="job", attempt_id="attempt", outcome="error", reason="failed")
    stop = {**error, "cancel_on_failure": True}
    claim = change(1, phase="preparing", attempt_name="must-not-run")
    if not same_batch:
        assert (await client.patch(path, json=[error])).json()["results"][0]["accepted"]
    reports = [error, stop, claim] if same_batch else [stop, claim]
    response = await client.patch(path, json=reports)
    assert response.json()["status"] == JobGroupStatus.CANCELLING.value
    assert [r["accepted"] for r in response.json()["results"]] == ([True, True, False] if same_batch else [True, False])
    update = AsyncMock(wraps=mock_store.update)
    monkeypatch.setattr(mock_store, "update", update)
    assert (await client.patch(path, json=[stop])).json()["results"][0]["accepted"]
    update.assert_not_awaited()


async def test_fail_fast_rollup_exposes_reason_and_retry_clears_it(report_client, report_group, mock_store):
    client, _ = report_client
    report_group.submission.fail_fast = True
    await mock_store.update(report_group)
    path = f"{BASE}/{report_group.id}"
    response = await client.patch(
        path + "/members",
        json=[
            change(outcome="error", reason="invalid secret", cancel_on_failure=True),
            change(1, outcome="cancelled"),
        ],
    )
    assert response.json()["status"] == "error"
    detail = (await client.get(path)).json()
    assert detail["status_details"] == {"message": "Stopped after member 0 failed."}
    assert (await client.get(BASE)).json()["data"][0]["status_details"] == detail["status_details"]
    retried = await client.post(path + "/retry")
    assert retried.json()["status"] == "pending"
    assert retried.json()["status_details"] == {}
    saved = await mock_store.get_by_id(HelixJobGroup, report_group.id)
    assert saved.controller_state.cancellation_origin is None
    assert saved.controller_state.failed_member_index is None
    assert not saved.controller_state.user_cancelled_member


async def test_successful_report_rollup_exposes_completed_response(report_client, report_group, mock_store):
    client, _ = report_client
    for index in range(2):
        report_group.controller_state.claim_member(index, f"reserved-{index}")
        report_group.controller_state.record_job(index, f"job-{index}")
        report_group.controller_state.record_attempt(index, f"job-{index}", f"attempt-{index}")
    await mock_store.update(report_group)
    path = f"{BASE}/{report_group.id}"
    response = await client.patch(
        path + "/members",
        json=[
            change(index, job_id=f"job-{index}", attempt_id=f"attempt-{index}", outcome="completed")
            for index in range(2)
        ],
    )
    assert response.json()["status"] == "completed"
    assert (await client.get(path)).json()["status_details"] == {"message": "All members completed."}
    assert (await client.post(path + "/retry")).status_code == 409
    assert (await client.delete(path)).status_code == 202


async def test_user_cancel_after_failure_rollup_mentions_both(report_client, report_group):
    client, _ = report_client
    path = f"{BASE}/{report_group.id}"
    assert (await client.patch(path + "/members", json=[change(outcome="error")])).status_code == 200
    requested = await client.post(path + "/cancel")
    assert requested.json()["status_details"] == {"message": "Cancellation requested by user."}
    assert (await client.patch(path + "/members", json=[change(1, outcome="cancelled")])).json()[
        "status"
    ] == "cancelled"
    assert (await client.get(path)).json()["status_details"] == {"message": "Cancelled by user. Member 0 failed."}


async def test_refused_report_rolls_back_stop_metadata_and_cancellation_attribution(
    report_client, report_group, mock_store, monkeypatch
):
    from nhx.core.jobs.app import job_groups as service
    from nhx.core.jobs.job_groups import JobGroupTransitionError

    client, _ = report_client
    report_group.controller_state.cancel()
    report_group = await mock_store.update(report_group)
    original = service.apply_member_change

    def reject_after_transition(group, index, report):
        original(group, index, report)
        if index == 0:
            group.controller_state.status_details = {"message": "must roll back"}
            group.controller_state.cancellation_origin = "fail_fast"
            group.controller_state.failed_member_index = 1
            raise JobGroupTransitionError("refused after transition")

    monkeypatch.setattr(service, "apply_member_change", reject_after_transition)
    response = await client.patch(
        f"{BASE}/{report_group.id}/members",
        json=[change(outcome="cancelled"), change(1, outcome="error")],
    )
    assert response.status_code == 200
    assert [result["accepted"] for result in response.json()["results"]] == [False, True]
    saved = await mock_store.get_by_id(HelixJobGroup, report_group.id)
    expected = report_group.controller_state.model_copy(deep=True)
    expected.finish_member(1, JobGroupMemberOutcome.ERROR)
    assert saved.controller_state == expected
    assert saved.db_version == report_group.db_version + 1


async def test_duplicate_cancelled_outcome_does_not_gain_user_attribution(report_client, report_group, mock_store):
    client, _ = report_client
    path = f"{BASE}/{report_group.id}"
    report = change(outcome="cancelled")
    assert (await client.patch(path + "/members", json=[report])).json()["results"][0]["accepted"]
    assert (await client.post(path + "/cancel")).status_code == 202
    repeated = await client.patch(path + "/members", json=[report, change(1, outcome="error")])
    assert repeated.json()["status"] == "error"
    saved = await mock_store.get_by_id(HelixJobGroup, report_group.id)
    assert not saved.controller_state.user_cancelled_member


async def test_concurrent_user_cancel_keeps_origin_when_failfast_report_reapplied(
    report_client, report_group, mock_store, monkeypatch
):
    client, _ = report_client
    report_group.submission.fail_fast = True
    await mock_store.update(report_group)
    update = mock_store.update
    calls = 0

    async def cancel_before_report_commit(group):
        nonlocal calls
        calls += 1
        if calls == 1:
            fresh = await mock_store.get_by_id(HelixJobGroup, group.id)
            fresh.controller_state.cancel()
            await update(fresh)
            raise EntityConflictError("user cancel won")
        return await update(group)

    monkeypatch.setattr(mock_store, "update", cancel_before_report_commit)
    response = await client.patch(
        f"{BASE}/{report_group.id}/members",
        json=[
            change(outcome="error", cancel_on_failure=True),
            change(1, outcome="cancelled"),
        ],
    )
    assert response.json()["status"] == "cancelled"
    saved = await mock_store.get_by_id(HelixJobGroup, report_group.id)
    assert saved.controller_state.cancellation_origin == "user"
    assert saved.controller_state.failed_member_index is None
    assert saved.controller_state.status_details == {"message": "Cancelled by user. Member 0 failed."}
    assert calls == 2


async def test_reports_require_service_actor(report_client, report_group):
    client, app = report_client
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="admin@example.com"), config=AuthConfig(enabled=True)
    )
    assert (
        await client.patch(f"{BASE}/{report_group.id}/members", json=[change(outcome="cancelled")])
    ).status_code == 403
