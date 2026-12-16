# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Controller-only Attempt operations against the real dispatcher and in-memory store."""

from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nhx.common.auth import AuthClient, AuthContext, Principal, get_auth_client
from nhx.common.config import AuthConfig
from nhx.common.entities import EntityConflictError
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.api.dependencies import dep_dispatcher
from nhx.core.jobs.api.v2.jobs.endpoints import router
from nhx.core.jobs.app.dispatcher import (
    JobOperationConflictError,
    JobSecretValidationError,
    StateTransitionConflictError,
)
from nhx.core.jobs.app.schemas import HelixJobEnvironmentVariable, HelixJobSecretEnvironmentVariableRef
from nhx.core.jobs.entities import HelixJob, HelixJobAttempt, HelixJobStep
from nhx.core.jobs.job_groups import HelixJobGroup, JobGroupControllerState, JobGroupMember, JobGroupSubmission

BASE = "/v2/workspaces/default/jobs"
OPERATIONS = [("PUT", ""), ("POST", "/publish"), ("POST", "/cancel")]


@pytest.fixture
async def member_job(mock_dispatcher, sample_platform_job_request) -> HelixJob:
    group = await mock_dispatcher.store.create(
        HelixJobGroup(
            name="group-test",
            workspace="default",
            controller_state=JobGroupControllerState(),
            submission=JobGroupSubmission(
                source="test", template=sample_platform_job_request.platform_spec, members=[JobGroupMember()]
            ),
        )
    )
    response = await mock_dispatcher.create_group_member(
        sample_platform_job_request,
        "default",
        group_id=group.id,
        auth_context=AuthContext(principal_id="submitter"),
    )
    return await mock_dispatcher.store.get_by_id(HelixJob, response.id)


@pytest.fixture
async def operations_client(mock_dispatcher) -> AsyncIterator[tuple[AsyncClient, FastAPI]]:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[dep_dispatcher] = lambda: mock_dispatcher
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="service:jobs"), config=AuthConfig(enabled=True)
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, app


async def test_prepare_reuses_name_and_stored_spec_without_publishing(operations_client, member_job, mock_store):
    client, _ = operations_client
    path = f"{BASE}/{member_job.id}/attempts/reserved"
    first = await client.put(path)
    repeated = await client.put(path)
    assert first.status_code == repeated.status_code == 200
    assert first.json() == repeated.json()
    attempt = await mock_store.get_by_id(HelixJobAttempt, first.json()["id"])
    assert attempt.spec == member_job.spec
    assert attempt.platform_spec == member_job.platform_spec
    assert not first.json()["is_current"]
    assert (await mock_store.get_by_id(HelixJob, member_job.id)).current_attempt_id is None
    assert not (await mock_store.list(HelixJobStep)).data


async def _create_member_reading_a_secret(mock_dispatcher, sample_platform_job_request) -> HelixJob:
    request = sample_platform_job_request.model_copy(deep=True)
    request.platform_spec.steps[0].environment = [
        HelixJobEnvironmentVariable(name="TOKEN", from_secret=HelixJobSecretEnvironmentVariableRef(name="credential"))
    ]
    group = await mock_dispatcher.store.create(
        HelixJobGroup(
            name="group-with-secret",
            workspace="default",
            controller_state=JobGroupControllerState(),
            submission=JobGroupSubmission(source="test", template=request.platform_spec, members=[JobGroupMember()]),
        )
    )
    response = await mock_dispatcher.create_group_member(
        request, "default", group_id=group.id, auth_context=AuthContext(principal_id="submitter")
    )
    return await mock_dispatcher.store.get_by_id(HelixJob, response.id)


async def test_prepare_refuses_a_secret_replaced_after_the_member_was_created(
    operations_client, mock_dispatcher, mock_secrets_client, sample_platform_job_request, mock_store
):
    """The controller prepares Attempts without the user acting, so it must not move the member to a new Secret."""
    client, _ = operations_client
    mock_secrets_client.get_secret.return_value = SimpleNamespace(id="secret-original")
    member = await _create_member_reading_a_secret(mock_dispatcher, sample_platform_job_request)
    mock_secrets_client.get_secret.return_value = SimpleNamespace(id="secret-replacement")

    response = await client.put(f"{BASE}/{member.id}/attempts/reserved")

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "operation_conflict"
    assert "default/credential" in response.json()["detail"]["message"]
    assert "replaced" in response.json()["detail"]["message"]
    assert not (await mock_store.list(HelixJobAttempt)).data


async def test_prepare_keeps_the_binding_of_a_rotated_secret(
    operations_client, mock_dispatcher, mock_secrets_client, sample_platform_job_request, mock_store
):
    """Rotating a Secret's value keeps its ID, so the member's Attempts still read it."""
    client, _ = operations_client
    mock_secrets_client.get_secret.return_value = SimpleNamespace(id="secret-original")
    member = await _create_member_reading_a_secret(mock_dispatcher, sample_platform_job_request)

    response = await client.put(f"{BASE}/{member.id}/attempts/reserved")

    assert response.status_code == 200
    attempt = await mock_store.get_by_id(HelixJobAttempt, response.json()["id"])
    assert attempt.platform_spec.steps[0].secret_ids == {"default/credential": "secret-original"}


async def test_prepare_binds_a_member_created_before_ids_were_recorded(
    operations_client, mock_dispatcher, mock_secrets_client, sample_platform_job_request, mock_store
):
    """A member stored before the upgrade has no recorded ID to keep; it binds to the Secret its creator can read now."""
    client, _ = operations_client
    member = await _create_member_reading_a_secret(mock_dispatcher, sample_platform_job_request)
    member.platform_spec.steps[0].secret_ids = {}
    member = await mock_store.update(member)
    mock_secrets_client.get_secret.return_value = SimpleNamespace(id="secret-current")

    response = await client.put(f"{BASE}/{member.id}/attempts/reserved")

    assert response.status_code == 200
    attempt = await mock_store.get_by_id(HelixJobAttempt, response.json()["id"])
    assert attempt.platform_spec.steps[0].secret_ids == {"default/credential": "secret-current"}


async def test_prepare_retries_of_a_legacy_member_keep_the_first_binding(
    operations_client, mock_dispatcher, mock_secrets_client, sample_platform_job_request, mock_store
):
    """The first Attempt records the IDs a legacy member had none of; a controller retry keeps them."""
    client, _ = operations_client
    member = await _create_member_reading_a_secret(mock_dispatcher, sample_platform_job_request)
    member.platform_spec.steps[0].secret_ids = {}
    member = await mock_store.update(member)
    mock_secrets_client.get_secret.return_value = SimpleNamespace(id="secret-first")
    first = (await client.put(f"{BASE}/{member.id}/attempts/first")).json()["id"]
    assert (await client.post(f"{BASE}/{member.id}/attempts/{first}/publish")).status_code == 200
    assert (await client.post(f"{BASE}/{member.id}/attempts/{first}/cancel")).status_code == 200
    mock_secrets_client.get_secret.return_value = SimpleNamespace(id="secret-replacement")

    response = await client.put(f"{BASE}/{member.id}/attempts/retry")

    assert response.status_code == 409
    assert "replaced" in response.json()["detail"]["message"]


async def test_prepare_retries_of_a_legacy_member_keep_a_binding_never_published(
    operations_client, mock_dispatcher, mock_secrets_client, sample_platform_job_request, mock_store
):
    """An Attempt cancelled before it was published still recorded the IDs a legacy member had none of."""
    client, _ = operations_client
    member = await _create_member_reading_a_secret(mock_dispatcher, sample_platform_job_request)
    member.platform_spec.steps[0].secret_ids = {}
    member = await mock_store.update(member)
    mock_secrets_client.get_secret.return_value = SimpleNamespace(id="secret-first")
    first = (await client.put(f"{BASE}/{member.id}/attempts/first")).json()["id"]
    assert (await client.post(f"{BASE}/{member.id}/attempts/{first}/cancel")).status_code == 200
    mock_secrets_client.get_secret.return_value = SimpleNamespace(id="secret-replacement")

    response = await client.put(f"{BASE}/{member.id}/attempts/retry")

    assert response.status_code == 409
    assert "replaced" in response.json()["detail"]["message"]


@pytest.mark.parametrize("method", ["prepare_group_attempt", "publish_group_attempt", "cancel_prepared_group_attempt"])
@pytest.mark.parametrize(
    "error,code",
    [
        (EntityConflictError, "concurrent_update"),
        (StateTransitionConflictError, "concurrent_update"),
        (JobOperationConflictError, "operation_conflict"),
        (JobSecretValidationError, "operation_conflict"),
    ],
)
async def test_attempt_conflicts_distinguish_retryable_from_definitive(
    operations_client, member_job, mock_dispatcher, monkeypatch, method, error, code
):
    client, _ = operations_client
    if method != "prepare_group_attempt":
        prepared = await client.put(f"{BASE}/{member_job.id}/attempts/reserved")
        path = f"{BASE}/{member_job.id}/attempts/{prepared.json()['id']}/" + (
            "publish" if method == "publish_group_attempt" else "cancel"
        )
    monkeypatch.setattr(mock_dispatcher, method, AsyncMock(side_effect=error("test refusal")))
    response = (
        await client.put(f"{BASE}/{member_job.id}/attempts/reserved")
        if method == "prepare_group_attempt"
        else await client.post(path)
    )
    assert response.status_code == 409
    assert response.json() == {"detail": {"code": code, "message": "test refusal"}}


async def test_prepare_recovers_concurrent_creation(operations_client, member_job, mock_dispatcher, monkeypatch):
    client, _ = operations_client
    prepare = mock_dispatcher.prepare_group_attempt

    async def concurrent_create(*args):
        await prepare(*args)
        raise EntityConflictError("another request created the reserved Attempt")

    monkeypatch.setattr(mock_dispatcher, "prepare_group_attempt", concurrent_create)
    response = await client.put(f"{BASE}/{member_job.id}/attempts/reserved")
    assert response.status_code == 200
    assert response.json()["name"] == "reserved"


async def test_publish_is_repeatable_and_preserves_submitter(operations_client, member_job, mock_store):
    client, _ = operations_client
    prepared = await client.put(f"{BASE}/{member_job.id}/attempts/reserved")
    attempt_id = prepared.json()["id"]
    for _ in range(2):
        response = await client.post(f"{BASE}/{member_job.id}/attempts/{attempt_id}/publish")
        assert response.status_code == 200
    job = await mock_store.get_by_id(HelixJob, member_job.id)
    assert job.current_attempt_id == attempt_id
    assert job.auth_context == member_job.auth_context
    steps = (await mock_store.list(HelixJobStep)).data
    assert len(steps) == 1
    assert steps[0].attempt_id == attempt_id


@pytest.mark.parametrize("published", [False, True])
async def test_cancel_is_repeatable_for_published_and_unpublished_attempts(
    operations_client, member_job, mock_store, published
):
    client, _ = operations_client
    prepared = await client.put(f"{BASE}/{member_job.id}/attempts/reserved")
    attempt_id = prepared.json()["id"]
    if published:
        response = await client.post(f"{BASE}/{member_job.id}/attempts/{attempt_id}/publish")
        assert response.status_code == 200
    for _ in range(2):
        response = await client.post(f"{BASE}/{member_job.id}/attempts/{attempt_id}/cancel")
        assert response.status_code == 200
    attempt = await mock_store.get_by_id(HelixJobAttempt, attempt_id)
    assert attempt.status == HelixJobStatus.CANCELLED
    if not published:
        assert (await mock_store.get_by_id(HelixJob, member_job.id)).current_attempt_id is None


@pytest.mark.parametrize("method,suffix", OPERATIONS)
@pytest.mark.parametrize("principal_id", ["editor@example.com", "admin@example.com", "user:alice"])
async def test_human_callers_are_denied_even_with_admin_identity(
    operations_client, method, suffix, principal_id, mock_dispatcher, monkeypatch
):
    client, app = operations_client
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id=principal_id), config=AuthConfig(enabled=True)
    )
    resolve = AsyncMock()
    monkeypatch.setattr(mock_dispatcher, "resolve_job", resolve)
    response = await client.request(method, f"{BASE}/missing/attempts/reserved{suffix}")
    assert response.status_code == 403
    resolve.assert_not_awaited()


@pytest.mark.parametrize("delegated,enabled", [(True, True), (False, False)])
async def test_delegated_service_and_auth_disabled_mode(operations_client, member_job, delegated, enabled):
    client, app = operations_client
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(
            id="service:jobs" if delegated else "local", on_behalf_of="submitter" if delegated else None
        ),
        config=AuthConfig(enabled=enabled),
    )
    assert (await client.put(f"{BASE}/{member_job.id}/attempts/reserved")).status_code == 200


@pytest.mark.parametrize("method,suffix", OPERATIONS)
async def test_operations_refuse_ordinary_jobs(
    operations_client, sample_platform_job_request, mock_dispatcher, method, suffix
):
    client, _ = operations_client
    job = await mock_dispatcher.create_job(sample_platform_job_request, "default")
    response = await client.request(method, f"{BASE}/{job.id}/attempts/reserved{suffix}")
    assert response.status_code == 409


@pytest.mark.parametrize("suffix", ["publish", "cancel"])
async def test_operations_reject_attempt_from_another_job(
    operations_client, member_job, mock_store, sample_platform_job_request, suffix
):
    client, _ = operations_client
    other_job = await mock_store.create(member_job.model_copy(update={"name": "other-job"}))
    foreign = await mock_store.create(
        HelixJobAttempt(
            name="foreign",
            workspace="default",
            job=other_job.id,
            seq=0,
            spec={},
            platform_spec=sample_platform_job_request.platform_spec,
        )
    )
    response = await client.post(f"{BASE}/{member_job.id}/attempts/{foreign.id}/{suffix}")
    assert response.status_code == 404
    assert (await mock_store.get_by_id(HelixJobAttempt, foreign.id)).status == HelixJobStatus.CREATED


@pytest.mark.parametrize("method,suffix", OPERATIONS)
async def test_operations_reject_missing_jobs_and_wrong_workspace(operations_client, member_job, method, suffix):
    client, _ = operations_client
    response = await client.request(method, f"{BASE}/missing/attempts/reserved{suffix}")
    assert response.status_code == 404
    response = await client.request(method, f"/v2/workspaces/other/jobs/{member_job.id}/attempts/reserved{suffix}")
    assert response.status_code == 404


async def test_prepare_refuses_current_selector(operations_client, member_job):
    client, _ = operations_client
    assert (await client.put(f"{BASE}/{member_job.id}/attempts/current")).status_code == 422


@pytest.mark.parametrize("method,suffix", OPERATIONS)
async def test_operations_refuse_deletion_pending_jobs(operations_client, member_job, mock_store, method, suffix):
    client, _ = operations_client
    member_job.status = HelixJobStatus.DELETION_PENDING
    await mock_store.update(member_job)
    response = await client.request(method, f"{BASE}/{member_job.id}/attempts/reserved{suffix}")
    assert response.status_code == 409


async def test_attempt_routes_never_load_group(operations_client, member_job, mock_store, monkeypatch):
    client, _ = operations_client
    get_by_id = mock_store.get_by_id
    get = mock_store.get

    async def checked_get_by_id(entity_type, *args, **kwargs):
        assert entity_type is not HelixJobGroup
        return await get_by_id(entity_type, *args, **kwargs)

    async def checked_get(entity_type, *args, **kwargs):
        assert entity_type is not HelixJobGroup
        return await get(entity_type, *args, **kwargs)

    monkeypatch.setattr(mock_store, "get_by_id", checked_get_by_id)
    monkeypatch.setattr(mock_store, "get", checked_get)
    response = await client.put(f"{BASE}/{member_job.id}/attempts/reserved")
    assert response.status_code == 200
    attempt_id = response.json()["id"]
    assert (await client.post(f"{BASE}/{member_job.id}/attempts/{attempt_id}/publish")).status_code == 200
    assert (await client.post(f"{BASE}/{member_job.id}/attempts/{attempt_id}/cancel")).status_code == 200
