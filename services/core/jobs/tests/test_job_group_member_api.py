# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Member Job creation uses the controller's supplied template without reading the group."""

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
from nhx.core.jobs.api.v2.job_groups import endpoints
from nhx.core.jobs.app.schemas import HelixJobEnvironmentVariable, HelixJobSecretEnvironmentVariableRef
from nhx.core.jobs.entities import HelixJob, HelixJobAttempt, HelixJobStep
from nhx.core.jobs.job_groups import (
    HelixJobGroup,
    JobGroupControllerState,
    JobGroupMember,
    JobGroupSubmission,
    group_member_job_name,
)

BASE = "/v2/workspaces/default/job-groups"


def member_body(request, principal_id="submitter"):
    return {"job": request.model_dump(mode="json"), "submitter": {"principal_id": principal_id}}


@pytest.fixture
async def member_group(mock_store, sample_platform_job_request):
    return await mock_store.create(
        HelixJobGroup(
            name="group-test",
            workspace="default",
            submission=JobGroupSubmission(
                source="test", template=sample_platform_job_request.platform_spec, members=[JobGroupMember()]
            ),
            controller_state=JobGroupControllerState(),
        )
    )


@pytest.fixture
async def member_client(mock_dispatcher, monkeypatch) -> AsyncIterator[tuple[AsyncClient, FastAPI, AsyncMock]]:
    app = FastAPI()
    app.include_router(endpoints.router)
    app.dependency_overrides[dep_dispatcher] = lambda: mock_dispatcher
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="service:jobs", on_behalf_of="submitter"), config=AuthConfig(enabled=True)
    )
    permission = AsyncMock(return_value=True)
    monkeypatch.setattr(AuthClient, "on_behalf_of_has_permissions", permission)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, app, permission


async def test_member_creation_is_unpublished_idempotent_and_delegated(
    member_client, member_group, sample_platform_job_request, mock_store, monkeypatch
):
    client, _, permission = member_client
    get = mock_store.get
    get_by_id = mock_store.get_by_id

    async def checked_get(entity_type, *args, **kwargs):
        assert entity_type is not HelixJobGroup
        return await get(entity_type, *args, **kwargs)

    async def checked_get_by_id(entity_type, *args, **kwargs):
        assert entity_type is not HelixJobGroup
        return await get_by_id(entity_type, *args, **kwargs)

    monkeypatch.setattr(mock_store, "get", checked_get)
    monkeypatch.setattr(mock_store, "get_by_id", checked_get_by_id)
    body = member_body(sample_platform_job_request)
    body["job"]["name"] = "ignored-user-name"
    path = f"{BASE}/{member_group.id}/members/0/job"
    first = await client.put(path, json=body)
    repeated = await client.put(path, json=body)
    assert first.status_code == repeated.status_code == 200
    assert first.json() == repeated.json()
    assert first.json()["name"] == group_member_job_name(member_group.id, 0)
    job = await mock_store.get_by_id(HelixJob, first.json()["id"])
    assert job.parent == member_group.id
    assert job.status == HelixJobStatus.CREATION_PENDING
    assert job.current_attempt_id is None
    assert job.auth_context == AuthContext(principal_id="submitter")
    assert not (await mock_store.list(HelixJobAttempt)).data
    assert not (await mock_store.list(HelixJobStep)).data
    assert permission.await_count == 2
    permission.assert_awaited_with("default", ["jobs.create"])


@pytest.mark.parametrize("service_origin", [False, True])
@pytest.mark.parametrize("trusted_metadata", [False, True])
@pytest.mark.parametrize("auth_enabled", [False, True])
async def test_member_creation_binds_all_identity_metadata_to_request(
    member_client, member_group, sample_platform_job_request, mock_store, service_origin, trusted_metadata, auth_enabled
):
    client, app, _ = member_client
    subject = Principal(
        id="submitter",
        account_id="trusted-account" if trusted_metadata else None,
        email="trusted@example.com" if trusted_metadata else None,
        groups=["trusted-group"] if trusted_metadata else [],
        authz_aliases=["trusted-alias"] if trusted_metadata else [],
    )
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(
            id="service:jobs",
            account_id="controller-account",
            email="controller@example.com",
            authz_aliases=["controller-alias"],
            groups=["controller-group"],
            on_behalf_of=subject.id,
            on_behalf_of_account_id=subject.account_id,
            on_behalf_of_email=subject.email,
            on_behalf_of_authz_aliases=subject.authz_aliases,
            on_behalf_of_groups=subject.groups,
        ),
        config=AuthConfig(enabled=auth_enabled),
    )
    body = member_body(sample_platform_job_request)
    body["submitter"].update(
        principal_account_id="victim-account",
        principal_email="victim@example.com",
        principal_authz_aliases=["victim-alias"],
        # Even unused subject fields on a direct principal must be discarded.
        principal_on_behalf_of_account_id="victim-account",
        principal_on_behalf_of_email="victim@example.com",
        principal_on_behalf_of_authz_aliases=["victim-alias"],
    )
    if service_origin:
        body["submitter"].update(principal_id="service:evals", principal_on_behalf_of=subject.id)
    response = await client.put(f"{BASE}/{member_group.id}/members/0/job", json=body)
    assert response.status_code == 200, response.text
    stored = await mock_store.get_by_id(HelixJob, response.json()["id"])
    context = stored.auth_context
    assert context is not None
    expected_subject = subject if auth_enabled else Principal(id=subject.id)
    assert context.to_principal().effective_principal == expected_subject
    assert context.principal_id == ("service:evals" if service_origin else subject.id)
    if service_origin:
        assert context.principal_email is None
        assert context.principal_account_id is None
        assert context.principal_authz_aliases == []
        assert context.principal_groups == []
    else:
        assert context.principal_on_behalf_of_account_id is None
        assert context.principal_on_behalf_of_email is None
        assert context.principal_on_behalf_of_authz_aliases == []
    assert context.service_attributes == {}


async def test_delegated_member_create_rechecks_submitter_permission(
    member_client, member_group, sample_platform_job_request, mock_store
):
    client, _, permission = member_client
    path = f"{BASE}/{member_group.id}/members/0/job"
    body = member_body(sample_platform_job_request)
    assert (await client.put(path, json=body)).status_code == 200
    permission.return_value = False
    assert (await client.put(path, json=body)).status_code == 403
    assert len((await mock_store.list(HelixJob)).data) == 1


@pytest.mark.parametrize("identity", ["editor@example.com", "admin@example.com"])
async def test_member_create_rejects_human_actor(member_client, sample_platform_job_request, identity):
    client, app, permission = member_client
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id=identity), config=AuthConfig(enabled=True)
    )
    response = await client.put(f"{BASE}/missing/members/0/job", json=member_body(sample_platform_job_request))
    assert response.status_code == 403
    permission.assert_not_awaited()


@pytest.mark.parametrize("enabled", [False, True])
async def test_member_create_accepts_service_and_local_auth_disabled_mode(
    member_client, member_group, sample_platform_job_request, enabled
):
    client, app, _ = member_client
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="service:jobs" if enabled else "local"), config=AuthConfig(enabled=enabled)
    )
    response = await client.put(
        f"{BASE}/{member_group.id}/members/0/job",
        json=member_body(sample_platform_job_request, "service:jobs" if enabled else "local"),
    )
    assert response.status_code == 200


@pytest.mark.parametrize("existing", [False, True])
async def test_member_create_rejects_mismatched_submitter_before_reuse(
    member_client, member_group, sample_platform_job_request, existing
):
    client, _, _ = member_client
    path = f"{BASE}/{member_group.id}/members/0/job"
    if existing:
        assert (await client.put(path, json=member_body(sample_platform_job_request))).status_code == 200
    assert (await client.put(path, json=member_body(sample_platform_job_request, "someone-else"))).status_code == 403


@pytest.mark.parametrize(
    "unsafe",
    [
        {"principal_groups": ["admin"]},
        {"principal_on_behalf_of_groups": ["admin"]},
        {"service_attributes": {"evals": {"build": "untrusted"}}},
    ],
)
async def test_member_creation_rejects_saved_grants(member_client, member_group, sample_platform_job_request, unsafe):
    client, _, permission = member_client
    body = member_body(sample_platform_job_request)
    body["submitter"].update(unsafe)
    assert (await client.put(f"{BASE}/{member_group.id}/members/0/job", json=body)).status_code == 422
    permission.assert_not_awaited()


async def test_member_creation_recovers_concurrent_create(
    member_client, member_group, sample_platform_job_request, mock_dispatcher, monkeypatch
):
    client, _, _ = member_client
    create = mock_dispatcher.create_group_member

    async def concurrent_create(*args, **kwargs):
        await create(*args, **kwargs)
        raise EntityConflictError("concurrent creation")

    monkeypatch.setattr(mock_dispatcher, "create_group_member", concurrent_create)
    response = await client.put(
        f"{BASE}/{member_group.id}/members/0/job", json=member_body(sample_platform_job_request)
    )
    assert response.status_code == 200


async def test_member_create_does_not_revive_deleting_job(
    member_client, member_group, sample_platform_job_request, mock_store
):
    client, _, _ = member_client
    body = member_body(sample_platform_job_request)
    path = f"{BASE}/{member_group.id}/members/0/job"
    response = await client.put(path, json=body)
    job = await mock_store.get_by_id(HelixJob, response.json()["id"])
    job.status = HelixJobStatus.DELETION_PENDING
    await mock_store.update(job)
    assert (await client.put(path, json=body)).status_code == 409


@pytest.mark.parametrize("index", [-1, 5000])
async def test_member_create_validates_index(member_client, member_group, sample_platform_job_request, index):
    client, _, _ = member_client
    response = await client.put(
        f"{BASE}/{member_group.id}/members/{index}/job", json=member_body(sample_platform_job_request)
    )
    assert response.status_code == 422


@pytest.mark.parametrize("mismatch", [{"workspace": "other"}, {"parent": "other-group"}])
async def test_member_create_refuses_wrong_owner_on_reuse(
    member_client, member_group, sample_platform_job_request, mock_store, monkeypatch, mismatch
):
    client, _, _ = member_client
    body = member_body(sample_platform_job_request)
    path = f"{BASE}/{member_group.id}/members/0/job"
    response = await client.put(path, json=body)
    job = await mock_store.get_by_id(HelixJob, response.json()["id"])
    mismatched = job.model_copy(update={key: value for key, value in mismatch.items() if key != "parent"})
    if "parent" in mismatch:
        mismatched.with_group_parent(mismatch["parent"])
    monkeypatch.setattr(mock_store, "get", AsyncMock(return_value=mismatched))
    assert (await client.put(path, json=body)).status_code == 409


def _reading_a_secret(request, recorded: dict[str, str | None]):
    request = request.model_copy(deep=True)
    request.platform_spec.steps[0].environment = [
        HelixJobEnvironmentVariable(name="TOKEN", from_secret=HelixJobSecretEnvironmentVariableRef(name="credential"))
    ]
    request.platform_spec.steps[0].secret_ids = recorded
    return request


@pytest.mark.parametrize(
    ("recorded", "current", "status_code", "bound"),
    [
        ({"default/credential": "secret-original"}, "secret-original", 200, "secret-original"),
        ({"default/credential": "secret-original"}, "secret-replacement", 422, None),
        ({}, "secret-current", 200, "secret-current"),
    ],
    ids=["unchanged", "replaced", "submitted_before_ids_were_recorded"],
)
async def test_member_creation_keeps_the_secrets_recorded_at_group_submission(
    member_client,
    member_group,
    sample_platform_job_request,
    mock_secrets_client,
    mock_store,
    recorded,
    current,
    status_code,
    bound,
):
    """The controller creates members, and re-creates one after setup cleanup, without the user acting."""
    client, _, _ = member_client
    mock_secrets_client.get_secret.return_value = SimpleNamespace(id=current)
    body = member_body(_reading_a_secret(sample_platform_job_request, recorded))

    response = await client.put(f"{BASE}/{member_group.id}/members/0/job", json=body)

    assert response.status_code == status_code, response.text
    jobs = (await mock_store.list(HelixJob)).data
    if bound is None:
        assert "replaced" in response.json()["detail"]
        assert jobs == []
    else:
        assert jobs[0].platform_spec.steps[0].secret_ids == {"default/credential": bound}
