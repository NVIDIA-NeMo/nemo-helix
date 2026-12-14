# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from collections.abc import AsyncIterator
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nemo_helix_plugin.client.errors import ConflictError
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.types import HelixJobStepWithContext
from nhx.common.auth import AuthClient, Principal, get_auth_client
from nhx.common.config import AuthConfig
from nhx.common.entities import EntityConflictError, SyncEntityClient
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.api.v2.job_groups import endpoints
from nhx.core.jobs.controllers.job_group_admission import JobGroupAdmission, JobGroupAdmissionDeferred
from nhx.core.jobs.entities import HelixJob, HelixJobAttempt
from nhx.core.jobs.job_groups import HelixJobGroup, JobGroupControllerState, JobGroupMember, JobGroupSubmission

BASE = "/v2/workspaces/default/job-groups"


@pytest.fixture
async def admission_records(mock_store, sample_platform_job_request):
    group = await mock_store.create(
        HelixJobGroup(
            name="admissions",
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
    records = []
    for index in range(2):
        job = await mock_store.create(
            HelixJob(
                name=f"member-{index}",
                workspace="default",
                source="test",
                fileset="artifacts",
                spec={},
                platform_spec=sample_platform_job_request.platform_spec,
                status=HelixJobStatus.CREATED,
            ).with_group_parent(group.id)
        )
        attempt = await mock_store.create(
            HelixJobAttempt(name=f"attempt-{index}", workspace="default", job=job.id, platform_spec=job.platform_spec)
        )
        job.current_attempt_id = attempt.id
        job = await mock_store.update(job)
        group.controller_state.claim_member(index, attempt.name)
        group.controller_state.record_job(index, job.id)
        group.controller_state.record_attempt(index, job.id, attempt.id)
        records.append((job, attempt))
    group = await mock_store.update(group)
    return group, records


@pytest.fixture
async def admission_client(mock_store) -> AsyncIterator[tuple[AsyncClient, FastAPI]]:
    app = FastAPI()
    app.include_router(endpoints.router)
    app.dependency_overrides[endpoints.get_job_group_store] = lambda: mock_store
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="service:jobs"), config=AuthConfig(enabled=True)
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, app


async def test_admission_capacity_repeat_and_cancel(admission_client, admission_records, mock_store):
    client, _ = admission_client
    group, records = admission_records
    first, second = [f"{BASE}/{group.id}/admissions/{attempt.id}" for _, attempt in records]
    assert (await client.put(first)).status_code == 200
    saved = await mock_store.get_by_id(HelixJobGroup, group.id)
    assert (await client.put(first)).status_code == 200
    assert (await mock_store.get_by_id(HelixJobGroup, group.id)).db_version == saved.db_version
    assert (await client.put(second)).status_code == 409
    saved.controller_state.cancel()
    await mock_store.update(saved)
    assert (await client.put(first)).status_code == 409


@pytest.mark.parametrize("mutation", ["terminal", "not-current", "pending", "wrong-group", "wrong-workspace"])
async def test_admission_validates_attempt_and_owner(admission_client, admission_records, mock_store, mutation):
    client, _ = admission_client
    group, records = admission_records
    job, attempt = records[0]
    if mutation == "terminal":
        attempt.status = HelixJobStatus.ERROR
        await mock_store.update(attempt)
    elif mutation == "not-current":
        job.current_attempt_id = None
        await mock_store.update(job)
    elif mutation == "pending":
        job.status = HelixJobStatus.DELETION_PENDING
        await mock_store.update(job)
    path = f"{BASE}/{group.id}/admissions/{attempt.id}"
    if mutation == "wrong-group":
        path = f"{BASE}/other/admissions/{attempt.id}"
    if mutation == "wrong-workspace":
        path = path.replace("/default/", "/other/")
    assert (await client.put(path)).status_code == 409
    assert (await mock_store.get_by_id(HelixJobGroup, group.id)).controller_state.occupied_slots() == 0


async def test_cancel_wins_conflict_retry(admission_client, admission_records, mock_store, monkeypatch):
    client, _ = admission_client
    group, records = admission_records
    original = mock_store.update

    async def race(candidate):
        saved = await mock_store.get_by_id(HelixJobGroup, candidate.id)
        saved.controller_state.cancel()
        await original(saved)
        raise EntityConflictError("cancel won")

    monkeypatch.setattr(mock_store, "update", race)
    assert (await client.put(f"{BASE}/{group.id}/admissions/{records[0][1].id}")).status_code == 409
    assert (await mock_store.get_by_id(HelixJobGroup, group.id)).controller_state.occupied_slots() == 0


async def test_admission_requires_service(admission_client, admission_records):
    client, app = admission_client
    group, records = admission_records
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="human"), config=AuthConfig(enabled=True)
    )
    assert (await client.put(f"{BASE}/{group.id}/admissions/{records[0][1].id}")).status_code == 403


async def test_scheduler_calls_admission_api_without_store_writes(admission_records):
    group, records = admission_records
    job, attempt = records[0]
    store = Mock(spec=SyncEntityClient)
    store.get_by_id.return_value = job
    jobs = Mock(spec=JobsClient)
    admission = JobGroupAdmission(store, jobs)
    step = HelixJobStepWithContext(
        id="step",
        name="run",
        job=job.name,
        job_id=job.id,
        workspace=job.workspace,
        fileset=job.fileset,
        attempt_id=attempt.id,
    )
    admission.reserve(step, job_id=job.id, current_attempt_id=attempt.id)
    jobs.admit_job_group_attempt.assert_called_once_with(group=group.id, attempt=attempt.id, workspace=job.workspace)
    store.update.assert_not_called()
    response = httpx.Response(409, request=httpx.Request("PUT", "http://test"), json={"detail": "capacity"})
    jobs.admit_job_group_attempt.side_effect = ConflictError(response)
    with pytest.raises(JobGroupAdmissionDeferred):
        admission.reserve(step, job_id=job.id, current_attempt_id=attempt.id)
