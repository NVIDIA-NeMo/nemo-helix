# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Members are readable Jobs, but user lifecycle controls belong to their group."""

from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nhx.common.auth import AuthClient, AuthContext, Principal, get_auth_client
from nhx.common.config import AuthConfig
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.api.dependencies import dep_dispatcher
from nhx.core.jobs.api.v2.jobs.endpoints import router
from nhx.core.jobs.api.v2.jobs.rerun import router as rerun_router
from nhx.core.jobs.entities import HelixJob, HelixJobStep
from nhx.core.jobs.job_groups import HelixJobGroup, JobGroupControllerState, JobGroupMember, JobGroupSubmission

BASE = "/v2/workspaces/default/jobs"


@pytest.fixture
async def member(mock_dispatcher, sample_platform_job_request):
    group = await mock_dispatcher.store.create(
        HelixJobGroup(
            name="group",
            workspace="default",
            controller_state=JobGroupControllerState(),
            submission=JobGroupSubmission(
                source="test", template=sample_platform_job_request.platform_spec, members=[JobGroupMember()]
            ),
        )
    )
    response = await mock_dispatcher.create_group_member(
        sample_platform_job_request, "default", group_id=group.id, auth_context=AuthContext(principal_id="alice")
    )
    job = await mock_dispatcher.store.get_by_id(HelixJob, response.id)
    attempt = await mock_dispatcher.prepare_group_attempt(job, sample_platform_job_request, "first")
    await mock_dispatcher.publish_group_attempt(job, attempt, AuthContext(principal_id="alice"))
    return await mock_dispatcher.store.get_by_id(HelixJob, job.id)


@pytest.fixture
async def member_mutation_client(mock_dispatcher) -> AsyncIterator[tuple[AsyncClient, FastAPI]]:
    app = FastAPI()
    app.include_router(router)
    app.include_router(rerun_router)
    app.dependency_overrides[dep_dispatcher] = lambda: mock_dispatcher
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="bob"), config=AuthConfig(enabled=True)
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, app


@pytest.mark.parametrize(
    "method,suffix,body",
    [
        ("POST", "/cancel", None),
        ("POST", "/cancel-if-current/attempt-1", None),
        ("POST", "/pause", None),
        ("POST", "/resume", None),
        ("PATCH", "/control", {}),
        ("DELETE", "", None),
        ("PATCH", "/steps/step1/status", {"status": "error"}),
        ("PATCH", "/attempts/current/steps/step1/status", {"status": "error"}),
        ("PATCH", "/attempts/current/status-details", {"status_details": {"message": "changed"}}),
    ],
)
async def test_human_member_lifecycle_mutations_are_denied(member_mutation_client, member, method, suffix, body):
    client, _ = member_mutation_client
    response = await client.request(method, f"{BASE}/{member.id}{suffix}", json=body)
    assert response.status_code == 403, response.text


@pytest.mark.parametrize("actor", ["bob", "service:jobs"])
async def test_member_patch_cannot_replace_definition_or_identity(
    member_mutation_client, member, mock_store, sample_platform_job_request, actor
):
    client, app = member_mutation_client
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id=actor), config=AuthConfig(enabled=True)
    )
    for body in [
        {"description": "changed"},
        {"spec": {"changed": True}, "platform_spec": sample_platform_job_request.platform_spec.model_dump(mode="json")},
    ]:
        response = await client.patch(f"{BASE}/{member.id}", json=body)
        assert response.status_code == 409, response.text
    stored = await mock_store.get_by_id(HelixJob, member.id)
    assert stored.spec == member.spec
    assert stored.platform_spec == member.platform_spec
    assert stored.auth_context == member.auth_context
    assert (await client.get(f"{BASE}/{member.id}")).status_code == 200
    assert (await client.post(f"{BASE}/{member.id}/rerun")).status_code == 409


async def test_service_can_cancel_and_delete_member(member_mutation_client, member, mock_store):
    client, app = member_mutation_client
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="service:jobs"), config=AuthConfig(enabled=True)
    )
    response = await client.post(f"{BASE}/{member.id}/cancel")
    assert response.status_code == 200, response.text
    response = await client.delete(f"{BASE}/{member.id}")
    assert response.status_code == 204, response.text
    stored = await mock_store.get_by_id(HelixJob, member.id)
    assert stored.status == HelixJobStatus.DELETION_PENDING
    assert stored.auth_context == member.auth_context


async def test_service_status_and_runtime_reporting_remain_available(member_mutation_client, member, mock_store):
    client, app = member_mutation_client
    step = (await mock_store.list(HelixJobStep)).data[0]
    path = f"{BASE}/{member.id}/attempts/{member.current_attempt_id}/steps/{step.name}"
    # Runtime task/result reports keep their own existing policy; they are not definition edits.
    response = await client.put(f"{path}/tasks/task", json={"status": "pending"})
    assert response.status_code == 200, response.text
    response = await client.post(
        f"{BASE}/{member.id}/results/result",
        json={
            "attempt_id": member.current_attempt_id,
            "artifact_url": "default/artifacts#result",
            "artifact_storage_type": "fileset",
        },
    )
    assert response.status_code == 201, response.text
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="service:jobs"), config=AuthConfig(enabled=True)
    )
    response = await client.patch(f"{path}/status", json={"status": "pending"})
    assert response.status_code == 200, response.text
    assert (await mock_store.get_by_id(HelixJob, member.id)).auth_context == member.auth_context


async def test_standalone_metadata_edit_remains_available(
    member_mutation_client, mock_dispatcher, sample_platform_job_request
):
    client, _ = member_mutation_client
    job = await mock_dispatcher.create_job(sample_platform_job_request, "default")
    response = await client.patch(f"{BASE}/{job.id}", json={"description": "changed"})
    assert response.status_code == 200, response.text
    assert response.json()["description"] == "changed"
