# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""User deletion requests and service-only group cleanup are distinct operations."""

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nhx.common.auth import AuthClient, Principal, get_auth_client
from nhx.common.config import AuthConfig
from nhx.common.entities import EntityConflictError, EntityNotFoundError
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.api.v2.job_groups import endpoints
from nhx.core.jobs.entities import HelixJob
from nhx.core.jobs.job_groups import (
    HelixJobGroup,
    JobGroupControllerState,
    JobGroupMember,
    JobGroupStatus,
    JobGroupSubmission,
)

BASE = "/v2/workspaces/default/job-groups"
MISSING_ID = "platform-job-group-1111111111111111"


@pytest.fixture
async def deleting_group(mock_store, sample_platform_job_request):
    return await mock_store.create(
        HelixJobGroup(
            name="deletion",
            workspace="default",
            controller_state=JobGroupControllerState(status=JobGroupStatus.DELETION_PENDING),
            submission=JobGroupSubmission(
                source="test", template=sample_platform_job_request.platform_spec, members=[JobGroupMember()]
            ),
        )
    )


@pytest.fixture
async def deletion_client(mock_store) -> AsyncIterator[tuple[AsyncClient, FastAPI]]:
    app = FastAPI()
    app.include_router(endpoints.router)
    app.dependency_overrides[endpoints.get_job_group_store] = lambda: mock_store
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="service:jobs"), config=AuthConfig(enabled=True)
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, app


async def test_finalization_deletes_empty_group_and_repeats(deletion_client, deleting_group, mock_store, monkeypatch):
    client, _ = deletion_client
    delete = AsyncMock(wraps=mock_store.delete_by_id)
    monkeypatch.setattr(mock_store, "delete_by_id", delete)
    for _ in range(2):
        response = await client.delete(f"{BASE}/{deleting_group.id}?finalize=true")
        assert response.status_code == 204, response.text
        assert response.content == b""
    delete.assert_awaited_once_with(HelixJobGroup, deleting_group.id, expected_db_version=deleting_group.db_version)
    with pytest.raises(EntityNotFoundError):
        await mock_store.get_by_id(HelixJobGroup, deleting_group.id)


@pytest.mark.parametrize("identity", ["human", "admin@example.com"])
async def test_finalization_guard_runs_before_lookup(
    deletion_client, deleting_group, mock_store, monkeypatch, identity
):
    client, app = deletion_client
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id=identity), config=AuthConfig(enabled=True)
    )
    lookup = AsyncMock(wraps=mock_store.get_by_id)
    monkeypatch.setattr(mock_store, "get_by_id", lookup)
    for identifier in (deleting_group.id, MISSING_ID):
        assert (await client.delete(f"{BASE}/{identifier}?finalize=true")).status_code == 403
    lookup.assert_not_awaited()


async def test_user_delete_only_requests_deletion(deletion_client, deleting_group, mock_store):
    client, app = deletion_client
    deleting_group.controller_state.status = JobGroupStatus.COMPLETED
    await mock_store.update(deleting_group)
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="human"), config=AuthConfig(enabled=True)
    )
    for _ in range(2):
        response = await client.delete(f"{BASE}/{deleting_group.id}")
        assert response.status_code == 202, response.text
        assert response.json()["status"] == "deletion_pending"
    assert (
        await mock_store.get_by_id(HelixJobGroup, deleting_group.id)
    ).controller_state.status == JobGroupStatus.DELETION_PENDING


@pytest.mark.parametrize(
    "status", [HelixJobStatus.CREATION_PENDING, HelixJobStatus.DELETION_PENDING, HelixJobStatus.COMPLETED]
)
async def test_any_remaining_member_blocks_finalization(deletion_client, deleting_group, mock_store, status):
    client, _ = deletion_client
    await mock_store.create(
        HelixJob(
            name="remaining",
            workspace="default",
            fileset="artifacts",
            source="test",
            platform_spec=deleting_group.submission.template,
            status=status,
        ).with_group_parent(deleting_group.id)
    )
    response = await client.delete(f"{BASE}/{deleting_group.id}?finalize=true")
    assert response.status_code == 409, response.text
    assert await mock_store.get_by_id(HelixJobGroup, deleting_group.id)


async def test_not_pending_or_noncanonical_selector_refused(deletion_client, deleting_group, mock_store):
    client, _ = deletion_client
    assert (await client.delete(f"{BASE}/{deleting_group.name}?finalize=true")).status_code == 409
    assert (await client.delete(f"{BASE}/missing-name?finalize=true")).status_code == 409
    deleting_group.controller_state.status = JobGroupStatus.COMPLETED
    await mock_store.update(deleting_group)
    assert (await client.delete(f"{BASE}/{deleting_group.id}?finalize=true")).status_code == 409
    assert (
        await client.delete(f"/v2/workspaces/other/job-groups/{deleting_group.id}?finalize=true")
    ).status_code == 404


async def test_finalization_version_conflict_retries_next_call(
    deletion_client, deleting_group, mock_store, monkeypatch
):
    client, _ = deletion_client
    original = mock_store.delete_by_id
    delete = AsyncMock(side_effect=EntityConflictError("concurrent change"))
    monkeypatch.setattr(mock_store, "delete_by_id", delete)
    path = f"{BASE}/{deleting_group.id}?finalize=true"
    assert (await client.delete(path)).status_code == 409
    delete.assert_awaited_once()
    monkeypatch.setattr(mock_store, "delete_by_id", original)
    assert (await client.delete(path)).status_code == 204
