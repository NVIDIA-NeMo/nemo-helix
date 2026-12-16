# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient, Response
from nemo_helix_plugin.client.errors import (
    ConflictError,
    InternalServerError,
    NemoHTTPError,
    PermissionDeniedError,
)
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.entities.types import EntityCreateInput, EntityUpdate
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.spec import HelixJobEnvironmentVariable, HelixJobSecretEnvironmentVariableRef
from nemo_helix_plugin.jobs.types import HelixJobStatusUpdateRequest, UpdateHelixJobRequest
from nhx.common.api.parsed_filter import ParsedFilter
from nhx.common.auth import AuthClient, AuthContext, Principal, get_auth_client
from nhx.common.config import AuthConfig
from nhx.common.entities.client import EntityClient, EntityConflictError, EntityNotFoundError
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.api.dependencies import dep_dispatcher
from nhx.core.jobs.api.v2.job_groups import endpoints as group_endpoints
from nhx.core.jobs.api.v2.jobs.endpoints import router as jobs_router
from nhx.core.jobs.api.v2.jobs.schemas import HelixJobSortField
from nhx.core.jobs.app.constants import STORAGE_RECLAIMED_AT
from nhx.core.jobs.app.dispatcher import (
    JobDispatcher,
    JobOperationConflictError,
    JobSecretValidationError,
)
from nhx.core.jobs.app.job_groups import admit_attempt
from nhx.core.jobs.app.test_helpers import TestConstants
from nhx.core.jobs.config import JobsStorageConfig
from nhx.core.jobs.controllers import job_groups
from nhx.core.jobs.controllers.concurrency_admission import ConcurrencyAdmission, quota_key
from nhx.core.jobs.controllers.job_groups import JobGroupReconciler, member_request
from nhx.core.jobs.controllers.reconciler import JobReconciler
from nhx.core.jobs.entities import (
    HelixJob,
    HelixJobAttempt,
    HelixJobStep,
    JobsUserConcurrencyLimit,
)
from nhx.core.jobs.job_groups import (
    HelixJobGroup,
    JobGroupControllerState,
    JobGroupMember,
    JobGroupMemberOutcome,
    JobGroupStatus,
    JobGroupSubmission,
    JobGroupTransitionError,
)


class GroupControllerHarness(JobGroupReconciler):
    def __init__(self, jobs_client: AsyncJobsClient):
        super().__init__()
        self.jobs_client = jobs_client


@pytest.fixture
async def group_jobs_client(mock_dispatcher, mock_store, monkeypatch):
    """Real HTTP serialization/routes/dispatcher; only external files/secrets are faked."""
    app = FastAPI()
    app.include_router(jobs_router, prefix="/apis/jobs")
    app.include_router(group_endpoints.router, prefix="/apis/jobs")
    app.dependency_overrides[dep_dispatcher] = lambda: mock_dispatcher
    app.dependency_overrides[group_endpoints.get_job_group_store] = lambda: mock_store

    def auth(request: Request):
        return AuthClient(
            principal=Principal(id="service:jobs", on_behalf_of=request.headers.get("x-test-submitter")),
            config=AuthConfig(enabled=False),
        )

    app.dependency_overrides[get_auth_client] = auth

    @app.exception_handler(NemoHTTPError)
    async def downstream_error(request, exc):
        return JSONResponse(status_code=exc.status_code, content=exc.body or {"detail": exc.detail})

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as http:
        client = AsyncJobsClient(base_url="http://test", http_client=http, retry=RetryPolicy(max_retries=0))

        @asynccontextmanager
        async def delegated(group):
            assert group.auth_context is not None
            yield AsyncJobsClient(
                base_url="http://test",
                http_client=http,
                retry=RetryPolicy(max_retries=0),
            ).with_headers({"x-test-submitter": group.auth_context.to_principal().effective_id})

        controller = GroupControllerHarness(client)
        monkeypatch.setattr(controller, "delegated_jobs_client", delegated)
        yield controller, client


@pytest.fixture
def reconciler(group_jobs_client):
    return group_jobs_client[0]


@pytest.fixture
async def group(mock_store, sample_platform_job_request) -> HelixJobGroup:
    return await mock_store.create(
        HelixJobGroup(
            name="reconcile-group",
            workspace="default",
            submission=JobGroupSubmission(
                source="jobs-tests",
                template=sample_platform_job_request.platform_spec,
                spec={"value": "submitted"},
                members=[JobGroupMember(config_patch={"seed": 42}), JobGroupMember()],
                max_concurrent_jobs=1,
                default_timeout_seconds=42,
            ),
            controller_state=JobGroupControllerState(),
        ).with_auth_context(AuthContext(principal_id="submitter"))
    )


async def reconcile(controller: JobGroupReconciler, dispatcher: JobDispatcher, group: HelixJobGroup) -> HelixJobGroup:
    assert isinstance(controller, GroupControllerHarness)
    await controller.reconcile_group(group, dispatcher.store, controller.jobs_client)
    return await dispatcher.store.get_by_id(HelixJobGroup, group.id)


@pytest.mark.parametrize("current_grant", [False, True])
async def test_deferred_authorization_uses_current_grants_without_saved_groups(
    group: HelixJobGroup, mock_store: EntityClient, monkeypatch: pytest.MonkeyPatch, current_grant: bool
) -> None:
    saved = AuthContext(
        principal_id="service:submitter",
        principal_groups=["old-actor-group"],
        principal_on_behalf_of="submitter",
        principal_on_behalf_of_groups=["old-subject-group"],
    )
    group.with_auth_context(saved)
    permission = AsyncMock(return_value=current_grant)
    auth = Mock(return_value=Mock(auth_enabled=True, principal=saved.to_principal(), check_permissions=permission))
    monkeypatch.setattr(job_groups, "AuthClient", auth)
    monkeypatch.setattr(job_groups, "get_auth_config", Mock())
    client = Mock(side_effect=RuntimeError("delegated client reached"))
    monkeypatch.setattr(job_groups, "get_async_nemo_client", client)
    error = RuntimeError if current_grant else JobGroupTransitionError

    with pytest.raises(error):
        async with JobGroupReconciler().delegated_jobs_client(group):
            pytest.fail("dispatch must not reach member creation in this test")

    permission.assert_awaited_once_with(group.workspace, subject=["jobs.create"])
    principal = auth.call_args.kwargs["principal"]
    assert principal.id == saved.principal_id
    assert principal.on_behalf_of == saved.principal_on_behalf_of
    assert not principal.groups
    assert not principal.on_behalf_of_groups
    assert group.auth_context == saved
    if current_grant:
        assert client.call_args.kwargs["on_behalf_of"] is principal
    else:
        client.assert_not_called()


@pytest.mark.parametrize("schema_version", [7, 99])
async def test_controller_skips_unsupported_group_and_advances_page(
    reconciler: JobGroupReconciler,
    mock_store: EntityClient,
    group: HelixJobGroup,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    schema_version: int,
) -> None:
    assert isinstance(reconciler, GroupControllerHarness)
    entities_client = mock_store._client
    unsupported = (
        await entities_client.update_entity_by_id(
            workspace=group.workspace,
            entity_type=HelixJobGroup.__entity_type__,
            entity_id=group.id,
            body=EntityUpdate(
                data={"controller_state": {"schema_version": schema_version, "status": "active"}},
                expected_db_version=group.db_version,
            ),
        )
    ).data()
    groups = [
        await mock_store.create(
            HelixJobGroup(
                workspace=group.workspace,
                name=name,
                submission=group.submission,
                controller_state=JobGroupControllerState(status=status),
            )
        )
        for name, status in (("same-page", JobGroupStatus.PENDING), ("next-page", JobGroupStatus.CANCELLING))
    ]

    @asynccontextmanager
    async def test_client(**kwargs):
        yield reconciler.jobs_client

    monkeypatch.setattr(job_groups, "EntityClient", lambda client: mock_store)
    monkeypatch.setattr(job_groups, "get_async_nemo_client", test_client)
    monkeypatch.setattr(job_groups, "PAGE_SIZE", 2)
    with caplog.at_level("ERROR"):
        await reconciler.step(stopped=lambda: False)
        assert reconciler.page == 2
        same_page = await mock_store.get_by_id(HelixJobGroup, groups[0].id)
        assert same_page.controller_state.status == JobGroupStatus.ACTIVE
        assert same_page.member_state(0).phase == "preparing"
        await reconciler.step(stopped=lambda: False)

    assert any(
        record.levelname == "ERROR"
        and group.id in record.message
        and f"schema version {schema_version}" in record.message
        for record in caplog.records
    )
    assert reconciler.page == 1
    assert (await mock_store.get_by_id(HelixJobGroup, groups[1].id)).controller_state.status == JobGroupStatus.ERROR
    saved = (await entities_client.get_entity_by_id(entity_id=group.id)).data()
    assert saved.db_version == unsupported.db_version


async def test_group_recovers_store_assigned_job_id_after_lost_write(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = mock_dispatcher.store
    group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    assert member.phase == "preparing"
    assert member.job_id is None
    assert (await store.list(HelixJob)).data == []

    save = store.update

    async def lose_group_write(entity):
        if isinstance(entity, HelixJobGroup):
            raise EntityConflictError("lost JobGroup progress write")
        return await save(entity)

    with monkeypatch.context() as patch:
        patch.setattr(store, "update", lose_group_write)
        with pytest.raises(ConflictError):
            await reconcile(reconciler, mock_dispatcher, group)

    group = await store.get_by_id(HelixJobGroup, group.id)
    assert group.member_state(0).job_id is None
    [job] = (await store.list(HelixJob, workspace=group.workspace)).data
    assert job.parent == group.id
    with pytest.raises(EntityNotFoundError):
        await store.get(HelixJob, job.name, workspace=group.workspace)
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert [item.id for item in (await store.list(HelixJob)).data] == [job.id]
    assert group.member_state(0).job_id == job.id
    assert job.platform_spec.steps[0].config["seed"] == 42
    assert job.platform_spec.steps[0].lifecycle.staleness_timeout_seconds == 42
    assert group.member_state(1).phase == "pending"


async def test_name_recovery_only_adopts_a_job_under_its_group_parent(
    reconciler: JobGroupReconciler, mock_dispatcher: JobDispatcher, group: HelixJobGroup
) -> None:
    store = mock_dispatcher.store
    group = await reconcile(reconciler, mock_dispatcher, group)
    other = await store.create(
        HelixJob(
            name=group.member_job_name(0),
            workspace=group.workspace,
            source=group.submission.source,
            fileset="unused",
            platform_spec=group.submission.template,
        )
    )

    group = await reconcile(reconciler, mock_dispatcher, group)

    member = group.member_state(0)
    assert member.job_id and member.job_id != other.id
    owned = await store.get(HelixJob, other.name, workspace=group.workspace, parent=group.id)
    assert owned.id == member.job_id
    assert (await store.get(HelixJob, other.name, workspace=group.workspace)).id == other.id
    assert (await store.list(HelixJobAttempt)).data == []


async def test_first_pass_recovers_an_insert_before_making_the_attempt_runnable(
    reconciler: JobGroupReconciler, mock_dispatcher: JobDispatcher, group: HelixJobGroup
) -> None:
    store = mock_dispatcher.store
    group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    assert member.attempt_name is not None
    assert (await store.list(HelixJobAttempt)).data == []
    group = await reconcile(reconciler, mock_dispatcher, group)
    job_id = group.member_state(0).job_id
    assert job_id is not None
    job = await store.get_by_id(HelixJob, job_id)
    request = member_request(group, group.submission.members[0], job.name)
    prepared = await mock_dispatcher.prepare_group_attempt(job, request, member.attempt_name)

    assert job.current_attempt_id is None
    assert not await mock_dispatcher.has_first_attempt_step(prepared)
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.member_state(0).attempt_id == prepared.id
    assert not await mock_dispatcher.has_first_attempt_step(prepared)
    group = await reconcile(reconciler, mock_dispatcher, group)

    assert await mock_dispatcher.has_first_attempt_step(prepared)
    assert (await store.get_by_id(HelixJob, job.id)).current_attempt_id == prepared.id
    response = await mock_dispatcher.get_job(job.id, job.workspace)
    assert response is not None and response.id == job.id
    steps = await mock_dispatcher.list_attempt_steps(
        job.id,
        prepared.id,
        job.workspace,
        ParsedFilter(None),
        page=1,
        page_size=10,
        sort=HelixJobSortField.CREATED_AT_ASC,
    )
    assert steps is not None
    [step] = steps[0]
    assert step.job == step.job_id == job.id
    assert [item.id for item in (await store.list(HelixJobAttempt)).data] == [prepared.id]


async def test_large_group_only_claims_preparation_needed_to_fill_capacity(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
) -> None:
    store = mock_dispatcher.store
    group.submission.members = [JobGroupMember() for _ in range(1000)]
    group.submission.max_concurrent_jobs = 2
    group = await store.update(group)

    group = await reconcile(reconciler, mock_dispatcher, group)

    assert len(group.controller_state.members_in_flight(len(group.submission.members))) == 2
    assert group.controller_state.occupied_slots() == 0
    assert (await store.list(HelixJob)).data == []


async def test_scheduler_reserves_slots_only_for_admitted_attempts(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
) -> None:
    store = mock_dispatcher.store
    group = await reconcile(reconciler, mock_dispatcher, group)
    first = group.member_state(0)
    assert first.phase == "preparing"
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    first = group.member_state(0)
    assert first.phase == "tracking"
    assert first.job_id and first.attempt_id
    job = await store.get_by_id(HelixJob, first.job_id)
    attempt = await store.get_by_id(HelixJobAttempt, first.attempt_id)
    job = await store.update(job.model_copy(update={"name": "renamed-job"}))
    await admit_attempt(store, group.workspace, group.id, attempt.id)
    group = await store.get_by_id(HelixJobGroup, group.id)
    assert group.member_state(0).phase == "admitted"
    version = group.db_version
    await admit_attempt(store, group.workspace, group.id, attempt.id)
    assert (await store.get_by_id(HelixJobGroup, group.id)).db_version == version

    untracked = await store.create(
        HelixJobAttempt(
            name="att-untracked",
            job=job.id,
            workspace=job.workspace,
            seq=1,
            platform_spec=job.platform_spec,
        )
    )
    untracked_job = job.model_copy(update={"current_attempt_id": untracked.id})
    untracked_job = await store.update(untracked_job)
    with pytest.raises(JobGroupTransitionError, match="Attempt is not recorded"):
        await admit_attempt(store, group.workspace, group.id, untracked.id)
    untracked_job.current_attempt_id = attempt.id
    await store.update(untracked_job)

    attempt.status = HelixJobStatus.COMPLETED
    await store.update(attempt)
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.member_state(0).phase == "completed"
    assert group.member_state(1).phase == "preparing"


async def test_missing_member_job_releases_its_slot(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
) -> None:
    store = mock_dispatcher.store
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    first = group.member_state(0)
    assert first.job_id and first.attempt_id
    assert first.job_id
    group.controller_state.admit_attempt(first.job_id, first.attempt_id, limit=1)
    group = await store.update(group)
    await store.delete_by_id(HelixJob, first.job_id)

    group = await reconcile(reconciler, mock_dispatcher, group)

    first = group.member_state(0)
    assert first.outcome == JobGroupMemberOutcome.ERROR
    assert group.controller_state.occupied_slots() == 0
    assert group.member_state(1).phase == "preparing"


@pytest.mark.parametrize("had_attempt", [False, True])
async def test_retry_of_missing_job_only_recreates_members_without_an_attempt(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
    had_attempt: bool,
) -> None:
    store = mock_dispatcher.store
    group.submission.members = group.submission.members[:1]
    group = await store.update(group)
    for _ in range(3 if had_attempt else 2):
        group = await reconcile(reconciler, mock_dispatcher, group)
    original = group.member_state(0)
    assert original.job_id is not None
    assert (original.attempt_id is not None) == had_attempt

    if had_attempt:
        # Retry is accepted while the old Job still exists.
        group.controller_state.finish_member(0, JobGroupMemberOutcome.ERROR)
        assert group.controller_state.settle(1)
        assert group.controller_state.retry_unsuccessful_members()
        group = await store.update(group)

    await store.delete_by_id(HelixJob, original.job_id)
    for _ in range(2 if had_attempt else 1):
        group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.controller_state.status == JobGroupStatus.ERROR
    assert group.member_state(0).outcome == JobGroupMemberOutcome.ERROR
    assert group.member_state(0).job_id == (original.job_id if had_attempt else None)

    assert group.controller_state.retry_unsuccessful_members()
    group = await store.update(group)
    for _ in range(2):
        group = await reconcile(reconciler, mock_dispatcher, group)

    if had_attempt:
        assert group.controller_state.status == JobGroupStatus.ERROR
        assert group.member_state(0).job_id == original.job_id
        assert (await store.list(HelixJob)).data == []
    else:
        replacement = group.member_state(0).job_id
        assert replacement is not None and replacement != original.job_id
        assert (await store.get_by_id(HelixJob, replacement)).parent == group.id


async def test_direct_rerun_of_failed_group_member_returns_conflict(
    test_client: AsyncClient,
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
) -> None:
    store = mock_dispatcher.store
    for _ in range(4):
        group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    assert member.job_id is not None and member.attempt_id is not None
    job = await store.get_by_id(HelixJob, member.job_id)
    assert job.current_attempt_id == member.attempt_id
    attempt = await store.get_by_id(HelixJobAttempt, member.attempt_id)
    attempt.status = HelixJobStatus.ERROR
    await store.update(attempt)
    job.status = HelixJobStatus.ERROR
    await store.update(job)

    response = await test_client.post(f"/apis/jobs/v2/workspaces/{job.workspace}/jobs/{job.id}/rerun")

    assert response.status_code == 409
    assert "Retry its JobGroup" in response.json()["detail"]
    assert (await store.get_by_id(HelixJob, job.id)).current_attempt_id == attempt.id
    assert [record.id for record in (await store.list(HelixJobAttempt, filter_obj={"job": job.id})).data] == [
        attempt.id
    ]


async def test_scheduler_checks_capacity_and_group_version_before_dispatch(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
) -> None:
    store = mock_dispatcher.store
    group.submission.max_concurrent_jobs = 2
    group = await store.update(group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    first = group.member_state(0)
    second = group.member_state(1)
    assert first.attempt_id and second.attempt_id and second.job_id
    spare_capacity = group.model_copy(deep=True)
    group.submission.max_concurrent_jobs = 1
    spare_capacity.submission.max_concurrent_jobs = 1
    assert first.job_id
    group.controller_state.admit_attempt(first.job_id, first.attempt_id, limit=1)
    job = await store.get_by_id(HelixJob, second.job_id)
    attempt = await store.get_by_id(HelixJobAttempt, second.attempt_id)
    group = await store.update(group)
    with pytest.raises(JobGroupTransitionError, match="capacity"):
        await admit_attempt(store, group.workspace, group.id, attempt.id)
    group.controller_state = spare_capacity.controller_state
    group = await store.update(group)
    found = await store.find_one(
        HelixJobAttempt,
        workspace=job.workspace,
        filter_str=json.dumps({"id": attempt.id, "parent": job.id}),
    )
    assert found.id == attempt.id
    with pytest.raises(EntityNotFoundError):
        await store.find_one(
            HelixJobAttempt,
            workspace=job.workspace,
            filter_str=json.dumps({"id": attempt.id, "parent": first.job_id}),
        )

    earlier_attempt = await store.create(
        HelixJobAttempt(
            name="att-older",
            job=job.id,
            workspace=job.workspace,
            platform_spec=job.platform_spec,
            status=HelixJobStatus.CANCELLED,
        )
    )
    job.current_attempt_id = earlier_attempt.id
    job = await store.update(job)
    with pytest.raises(JobGroupTransitionError, match="has settled"):
        await admit_attempt(store, group.workspace, group.id, earlier_attempt.id)
    job.current_attempt_id = attempt.id
    await store.update(job)

    saved_member = group.controller_state.members.pop(1)
    group = await store.update(group)
    with pytest.raises(JobGroupTransitionError, match="not recorded as a JobGroup member"):
        await admit_attempt(store, group.workspace, group.id, attempt.id)
    group.controller_state.members[1] = saved_member
    group.controller_state.cancel()
    await store.update(group)
    with pytest.raises(JobGroupTransitionError, match="no longer accepting"):
        await admit_attempt(store, group.workspace, group.id, attempt.id)


@pytest.mark.parametrize("attempt_inserted", [False, True])
async def test_cancel_drains_a_late_job_insert(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
    attempt_inserted: bool,
) -> None:
    store = mock_dispatcher.store
    group = await reconcile(reconciler, mock_dispatcher, group)
    group.controller_state.cancel()
    group = await store.update(group)

    late = await store.create(
        HelixJob(
            name=group.member_job_name(0),
            workspace=group.workspace,
            source=group.submission.source,
            fileset="unused",
            platform_spec=group.submission.template,
            status=HelixJobStatus.CREATION_PENDING,
        ).with_group_parent(group.id)
    )
    if attempt_inserted:
        reserved = group.member_state(0).attempt_name
        assert reserved is not None
        await store.create(
            HelixJobAttempt(name=reserved, job=late.id, workspace=late.workspace, platform_spec=late.platform_spec)
        )
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.controller_state.status == JobGroupStatus.CANCELLING
    assert (await store.get_by_id(HelixJob, late.id)).status == HelixJobStatus.DELETION_PENDING
    assert (await store.list(HelixJobStep)).data == []

    await store.delete_by_id(HelixJob, late.id)
    assert (await store.list(HelixJobAttempt)).data == []
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.controller_state.status == JobGroupStatus.CANCELLED
    assert {group.member_state(index).outcome for index in range(len(group.submission.members))} == {
        JobGroupMemberOutcome.CANCELLED
    }


def claim_first_for_retry(group: HelixJobGroup) -> None:
    state = group.controller_state
    state.finish_member(0, JobGroupMemberOutcome.ERROR)
    state.finish_member(1, JobGroupMemberOutcome.CANCELLED)
    assert state.settle(len(group.submission.members))
    assert state.retry_unsuccessful_members()
    assert group.member_state(0).attempt_id is None
    state.claim_member(0, "att-reserved-retry")


async def test_interrupted_initial_publication_resumes_from_recorded_attempt(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = mock_dispatcher.store
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    pending = (await store.list(HelixJob)).data[0]
    initial = (await store.list(HelixJobAttempt)).data[0]
    assert pending.status == HelixJobStatus.CREATION_PENDING
    assert group.member_state(0).attempt_id == initial.id
    assert not await mock_dispatcher.has_first_attempt_step(initial)
    save = store.update

    async def lose_publication(entity):
        if isinstance(entity, HelixJob) and entity.status == HelixJobStatus.CREATED:
            raise EntityConflictError("lost Job publication")
        return await save(entity)

    with monkeypatch.context() as patch:
        patch.setattr(store, "update", lose_publication)
        group = await reconcile(reconciler, mock_dispatcher, group)
        assert not await mock_dispatcher.has_first_attempt_step(initial)

    group = await store.get_by_id(HelixJobGroup, group.id)
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.member_state(0).attempt_id == initial.id
    assert [job.id for job in (await store.list(HelixJob)).data] == [pending.id]
    assert [attempt.id for attempt in (await store.list(HelixJobAttempt)).data] == [initial.id]

    saved_job = await store.get_by_id(HelixJob, pending.id)
    assert saved_job.current_attempt_id == initial.id
    await admit_attempt(store, group.workspace, group.id, initial.id)
    group = await store.get_by_id(HelixJobGroup, group.id)
    assert group.controller_state.occupied_slots() == 1


async def test_transient_secret_lookup_does_not_trigger_fail_fast(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group.submission.fail_fast = True
    group.submission.template.steps[0].environment = [
        HelixJobEnvironmentVariable(name="TOKEN", from_secret=HelixJobSecretEnvironmentVariableRef(name="secret"))
    ]
    store = mock_dispatcher.store
    group = await store.update(group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    lookup = AsyncMock(side_effect=InternalServerError(Response(503)))
    monkeypatch.setattr(mock_dispatcher.secrets, "get_secret", lookup)

    group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    assert group.controller_state.status == JobGroupStatus.ACTIVE
    assert member.outcome is None and member.phase == "preparing"
    assert (await store.list(HelixJob)).data == []

    lookup.side_effect = None
    lookup.return_value = SimpleNamespace(id="secret-id")
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.member_state(0).attempt_id is not None


async def test_fileset_denial_waits_for_job_cleanup_before_retry(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    mock_files_client,
    group: HelixJobGroup,
) -> None:
    store = mock_dispatcher.store
    group.submission.members = group.submission.members[:1]
    group = await store.update(group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    mock_files_client.create_fileset.side_effect = PermissionDeniedError(Response(403))

    group = await reconcile(reconciler, mock_dispatcher, group)
    failed = group.member_state(0)
    assert failed.job_id and failed.reason
    assert failed.outcome is None
    assert not group.controller_state.status.terminal
    old_fileset = mock_files_client.create_fileset.call_args.kwargs["body"].name

    group = await reconcile(reconciler, mock_dispatcher, group)
    job = await store.get_by_id(HelixJob, failed.job_id)
    assert job.status == HelixJobStatus.DELETION_PENDING
    assert not group.controller_state.status.terminal
    await store.delete_by_id(HelixJob, job.id)

    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.controller_state.status == JobGroupStatus.ERROR
    assert group.member_state(0).reason == failed.reason
    assert group.controller_state.retry_unsuccessful_members()
    group = await store.update(group)
    mock_files_client.create_fileset.side_effect = None

    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.member_state(0).job_id
    assert group.member_state(0).job_id != job.id
    assert mock_files_client.create_fileset.call_args.kwargs["body"].name != old_fileset


async def test_retryable_member_error_leaves_peers_progressing(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group.submission.max_concurrent_jobs = 2
    group = await mock_dispatcher.store.update(group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    create_member = mock_dispatcher.create_group_member
    first_name = group.member_job_name(0)

    async def create(request, *args, **kwargs):
        if request.name == first_name:
            raise EntityConflictError("temporary failure")
        return await create_member(request, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(mock_dispatcher, "create_group_member", create)
        progress = Mock()
        async with reconciler.delegated_jobs_client(group) as jobs_client:
            await reconciler.reconcile_group(
                group, store=mock_dispatcher.store, jobs_client=jobs_client, on_progress=progress
            )
        assert progress.call_count == 2

    group = await mock_dispatcher.store.get_by_id(HelixJobGroup, group.id)
    assert group.member_state(0).phase == "preparing"
    assert group.member_state(1).job_id
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.member_state(0).job_id


async def test_retry_recovers_exact_attempt_and_preserves_submission(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = mock_dispatcher.store
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    assert member.job_id and member.attempt_id and group.auth_context
    job = await store.get_by_id(HelixJob, member.job_id)
    original_attempt = await store.get_by_id(HelixJobAttempt, member.attempt_id)
    original_attempt.status = HelixJobStatus.ERROR
    await store.update(original_attempt)
    # The former raw-store edit is not a supported API mutation: group members
    # now reject standalone edits, preserving the immutable submission on Job.
    with pytest.raises(JobOperationConflictError, match="JobGroup"):
        await mock_dispatcher.update_job(
            job.id,
            job.workspace,
            UpdateHelixJobRequest(spec={"value": "independent edit"}, platform_spec=job.platform_spec),
            auth_context=AuthContext(principal_id="editor"),
        )
    job = await store.get_by_id(HelixJob, job.id)
    assert job.spec == {"value": "submitted"}
    assert job.auth_context.principal_id == "submitter"

    claim_first_for_retry(group)
    group = await store.update(group)

    request = member_request(group, group.submission.members[0], group.member_job_name(0))
    assert group.auth_context is not None
    name = group.member_state(0).attempt_name
    assert name is not None
    attempt = await mock_dispatcher.prepare_group_attempt(job, request, name)
    monkeypatch.setattr(
        reconciler,
        "delegated_jobs_client",
        Mock(side_effect=JobGroupTransitionError("Submitter can no longer create Jobs.")),
    )
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.member_state(0).attempt_id == attempt.id
    assert group.member_state(0).outcome is None
    attempts = (await store.list(HelixJobAttempt, filter_obj={"job": job.id})).data
    assert {item.id for item in attempts} == {original_attempt.id, attempt.id}
    assert attempt.spec == {"value": "submitted"}
    steps = (await store.list(HelixJobStep, filter_obj={"attempt_id": attempt.id})).data
    assert steps == []
    await reconcile(reconciler, mock_dispatcher, group)
    assert await mock_dispatcher.has_first_attempt_step(attempt)


@pytest.mark.parametrize("service_origin", [False, True])
async def test_member_identity_survives_http_creation_publication_and_retry(
    reconciler, mock_dispatcher, group, service_origin
):
    store = mock_dispatcher.store
    saved = AuthContext(
        principal_id="service:evals" if service_origin else "alice",
        principal_on_behalf_of="alice" if service_origin else None,
        principal_account_id="actor-account",
        principal_on_behalf_of_account_id="alice-account" if service_origin else None,
        principal_authz_aliases=["actor-alias"],
    )
    group.with_auth_context(saved)
    group = await store.update(group)
    for _ in range(4):
        group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    job = await store.get_by_id(HelixJob, member.job_id)
    # This harness disables auth: retain the quota identity, but never turn the
    # saved account/aliases into runtime authority without authenticated evidence.
    expected = AuthContext(principal_id=saved.principal_id, principal_on_behalf_of=saved.principal_on_behalf_of)
    assert job.auth_context == expected
    original = await store.get_by_id(HelixJobAttempt, member.attempt_id)
    original.status = HelixJobStatus.ERROR
    await store.update(original)
    claim_first_for_retry(group)
    group = await store.update(group)
    for _ in range(3):
        group = await reconcile(reconciler, mock_dispatcher, group)
    job = await store.get_by_id(HelixJob, member.job_id)
    assert job.current_attempt_id != original.id
    assert job.auth_context == expected


async def test_group_members_share_submitter_quota_with_standalone_jobs(
    reconciler, mock_dispatcher, group, sample_platform_job_request
):
    store = mock_dispatcher.store
    groups = []
    for user in ("alice", "bob"):
        submitted = await store.create(
            HelixJobGroup(
                name=f"quota-{user}",
                workspace="default",
                submission=group.submission,
                controller_state=JobGroupControllerState(),
            ).with_auth_context(AuthContext(principal_id=user))
        )
        for _ in range(4):
            submitted = await reconcile(reconciler, mock_dispatcher, submitted)
        groups.append(submitted)
    standalone = await mock_dispatcher.create_job(
        sample_platform_job_request, "default", auth_context=AuthContext(principal_id="alice")
    )
    steps = [step async for step in await reconciler.jobs_client.list_steps(name="-", workspace="default")]
    by_job = {step.job: step for step in steps}
    members = [by_job[g.member_state(0).job_id] for g in groups]
    standalone_step = next(step for step in steps if step.job in (standalone.id, standalone.name))
    assert [quota_key(step) for step in members] == ["alice", "bob"]
    assert quota_key(standalone_step) == "alice"
    jobs_client = MagicMock()
    jobs_client.list_steps.return_value.items.return_value = iter([standalone_step])
    workspaces = MagicMock()
    workspaces.get_workspace.return_value.data.return_value.limits = None
    entities = MagicMock()
    entities.list.return_value = Mock(
        data=[JobsUserConcurrencyLimit(name="alice-limit", workspace="system", user_id="alice", max_concurrent_jobs=1)],
        pagination=Mock(total_pages=1),
    )
    admission = ConcurrencyAdmission(
        jobs_client,
        workspaces,
        executor_limits={},
        max_active_jobs_per_workspace=100,
        max_active_jobs_per_user=100,
        system_entities=entities,
    )
    admission.begin_pass()
    decision = admission.check(members[0])
    assert not decision.admitted and decision.reason is not None and "custom limit" in decision.reason
    assert admission.check(members[1]).admitted


async def test_retry_recovers_a_published_attempt_before_its_first_step(
    reconciler: JobGroupReconciler, mock_dispatcher: JobDispatcher, group: HelixJobGroup
) -> None:
    store = mock_dispatcher.store
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    assert member.job_id and member.attempt_id
    job = await store.get_by_id(HelixJob, member.job_id)
    claim_first_for_retry(group)
    original = await store.get_by_id(HelixJobAttempt, member.attempt_id)
    original.status = HelixJobStatus.ERROR
    await store.update(original)
    group = await store.update(group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    retry_id = group.member_state(0).attempt_id
    assert retry_id is not None and retry_id != original.id
    retry = await store.get_by_id(HelixJobAttempt, retry_id)
    job.current_attempt_id = retry.id
    await store.update(job)

    group = await reconcile(reconciler, mock_dispatcher, group)

    assert group.member_state(0).attempt_id == retry.id
    assert await mock_dispatcher.has_first_attempt_step(retry)
    attempts = (await store.list(HelixJobAttempt, filter_obj={"job": job.id})).data
    assert {attempt.id for attempt in attempts} == {member.attempt_id, retry.id}


async def test_fail_fast_stops_unclaimed_members_after_definitive_failure(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def invalid_reference(*args, **kwargs):
        raise JobSecretValidationError("Reference is no longer accessible")

    monkeypatch.setattr(mock_dispatcher, "create_group_member", invalid_reference)
    group.submission.fail_fast = True
    group = await mock_dispatcher.store.update(group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.controller_state.status == JobGroupStatus.CANCELLING
    assert group.member_state(0).outcome == JobGroupMemberOutcome.ERROR

    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.controller_state.status == JobGroupStatus.ERROR
    assert group.controller_state.status_details == {"message": "Stopped after member 0 failed."}
    assert group.member_state(1).outcome == JobGroupMemberOutcome.CANCELLED
    assert (await mock_dispatcher.store.list(HelixJob)).data == []


async def test_cancel_settles_an_unpublished_initial_attempt(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
) -> None:
    store = mock_dispatcher.store
    for _ in range(3):
        group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    assert member.job_id is not None and member.attempt_id is not None
    pending = await store.get_by_id(HelixJob, member.job_id)
    assert pending.status == HelixJobStatus.CREATION_PENDING and pending.current_attempt_id is None

    group.controller_state.cancel()
    group = await store.update(group)
    for _ in range(3):
        group = await reconcile(reconciler, mock_dispatcher, group)

    assert group.controller_state.status == JobGroupStatus.CANCELLED
    assert group.member_state(0).outcome == JobGroupMemberOutcome.CANCELLED
    attempt = await store.get_by_id(HelixJobAttempt, member.attempt_id)
    assert attempt.status == HelixJobStatus.CANCELLED
    assert await mock_dispatcher.has_first_attempt_step(attempt)
    job = await store.get_by_id(HelixJob, pending.id)
    assert job.status == HelixJobStatus.CANCELLED and job.current_attempt_id == attempt.id


async def test_cancel_fences_first_step_of_a_prepared_retry(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
) -> None:
    store = mock_dispatcher.store
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    assert member.job_id and member.attempt_id
    original = await store.get_by_id(HelixJobAttempt, member.attempt_id)
    original.status = HelixJobStatus.ERROR
    await store.update(original)
    claim_first_for_retry(group)
    group = await store.update(group)
    attempt = await store.create(
        HelixJobAttempt(
            name="att-reserved-retry",
            workspace=group.workspace,
            job=member.job_id,
            seq=1,
            platform_spec=original.platform_spec,
        )
    )
    group.controller_state.cancel()
    group = await store.update(group)

    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.controller_state.status == JobGroupStatus.CANCELLED
    assert group.member_state(0).attempt_id == attempt.id
    assert group.member_state(0).outcome == JobGroupMemberOutcome.CANCELLED
    job = await store.get_by_id(HelixJob, member.job_id)
    assert job.current_attempt_id == attempt.id
    steps = (await store.list(HelixJobStep, filter_obj={"attempt_id": attempt.id})).data
    assert len(steps) == 1 and steps[0].status == HelixJobStatus.CANCELLED


async def test_delete_waits_for_owned_jobs_and_preserves_unrelated_jobs(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
    sample_platform_job_request,
) -> None:
    store = mock_dispatcher.store
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    assert member.job_id and member.attempt_id
    unrelated = await mock_dispatcher.create_job(sample_platform_job_request, group.workspace)
    attempt = await store.get_by_id(HelixJobAttempt, member.attempt_id)
    attempt.status = HelixJobStatus.COMPLETED
    await store.update(attempt)
    for step in (await store.list(HelixJobStep, filter_obj={"attempt_id": attempt.id})).data:
        step.status = HelixJobStatus.COMPLETED
        await store.update(step)

    group.controller_state.status = JobGroupStatus.DELETION_PENDING
    group = await store.update(group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    owned = await store.get_by_id(HelixJob, member.job_id)
    assert owned.status == HelixJobStatus.DELETION_PENDING
    assert (await store.get_by_id(HelixJob, unrelated.id)).status == HelixJobStatus.CREATED

    await store.delete_by_id(HelixJob, owned.id, expected_db_version=owned.db_version)
    async with reconciler.delegated_jobs_client(group) as jobs_client:
        await reconciler.reconcile_group(group, mock_dispatcher.store, jobs_client)
    with pytest.raises(EntityNotFoundError):
        await store.get_by_id(HelixJobGroup, group.id)
    assert (await store.get_by_id(HelixJob, unrelated.id)).id == unrelated.id


async def test_retry_reports_reclaimed_member_storage(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
) -> None:
    store = mock_dispatcher.store
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    assert member.job_id and member.attempt_id
    attempt = await store.get_by_id(HelixJobAttempt, member.attempt_id)
    attempt.status = HelixJobStatus.CANCELLED
    attempt.status_details[STORAGE_RECLAIMED_AT] = "2026-11-24T00:00:00+00:00"
    await store.update(attempt)

    claim_first_for_retry(group)
    group = await store.update(group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    failed = group.member_state(0)
    assert failed.outcome == JobGroupMemberOutcome.ERROR
    assert failed.reason == "The previous Attempt's storage was reclaimed."
    assert [item.id for item in (await store.list(HelixJobAttempt, filter_obj={"job": member.job_id})).data] == [
        attempt.id
    ]


async def test_report_refusal_does_not_publish_an_unrecorded_attempt(reconciler, mock_dispatcher, group, monkeypatch):
    store = mock_dispatcher.store
    for _ in range(2):
        group = await reconcile(reconciler, mock_dispatcher, group)
    update = store.update
    raced = False

    async def concurrent_cleanup(entity):
        nonlocal raced
        if isinstance(entity, HelixJobGroup) and not raced:
            raced = True
            fresh = await store.get_by_id(HelixJobGroup, entity.id)
            fresh.controller_state.finish_member(0, JobGroupMemberOutcome.ERROR, "creation abandoned")
            await update(fresh)
            raise EntityConflictError("cleanup won")
        return await update(entity)

    monkeypatch.setattr(store, "update", concurrent_cleanup)
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.member_state(0).attempt_id is None
    [attempt] = (await store.list(HelixJobAttempt)).data
    assert not await mock_dispatcher.has_first_attempt_step(attempt)
    await reconcile(reconciler, mock_dispatcher, group)
    assert not await mock_dispatcher.has_first_attempt_step(attempt)


async def test_one_ordered_report_batch_per_pass(reconciler, mock_dispatcher, group, monkeypatch):
    report = AsyncMock(wraps=reconciler.jobs_client.update_job_group_members)
    monkeypatch.setattr(reconciler.jobs_client, "update_job_group_members", report)
    for expected_phase in ("preparing", "preparing", "tracking", "tracking"):
        report.reset_mock()
        group = await reconcile(reconciler, mock_dispatcher, group)
        assert group.member_state(0).phase == expected_phase
        assert report.await_count <= 1
    assert report.await_count == 0  # publish has no group-state write


async def test_lost_create_response_is_recovered_without_duplicate_job(reconciler, mock_dispatcher, group, monkeypatch):
    group = await reconcile(reconciler, mock_dispatcher, group)
    http = reconciler.jobs_client.http_client
    send = http.send
    lost = False

    async def lose_response(request, **kwargs):
        nonlocal lost
        response = await send(request, **kwargs)
        if request.method == "PUT" and request.url.path.endswith("/members/0/job") and not lost:
            lost = True
            raise httpx.ReadTimeout("response lost after server commit", request=request)
        return response

    monkeypatch.setattr(http, "send", lose_response)
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.member_state(0).job_id is None
    [job] = (await mock_dispatcher.store.list(HelixJob)).data
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.member_state(0).job_id == job.id
    assert [j.id for j in (await mock_dispatcher.store.list(HelixJob)).data] == [job.id]


async def test_prepare_response_loss_then_cancel_recovers_reserved_attempt(
    reconciler, mock_dispatcher, group, monkeypatch
):
    for _ in range(2):
        group = await reconcile(reconciler, mock_dispatcher, group)
    http = reconciler.jobs_client.http_client
    send = http.send

    async def lose_response(request, **kwargs):
        response = await send(request, **kwargs)
        if request.method == "PUT" and "/attempts/" in request.url.path:
            raise httpx.ReadTimeout("response lost after prepare", request=request)
        return response

    with monkeypatch.context() as patch:
        patch.setattr(http, "send", lose_response)
        group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.member_state(0).attempt_id is None
    [attempt] = (await mock_dispatcher.store.list(HelixJobAttempt)).data
    group.controller_state.cancel()
    group = await mock_dispatcher.store.update(group)
    # Prepared, unrecorded initial Jobs are deleted instead of published.
    group = await reconcile(reconciler, mock_dispatcher, group)
    job = await mock_dispatcher.store.get_by_id(HelixJob, attempt.job)
    assert job.status == HelixJobStatus.DELETION_PENDING
    assert not await mock_dispatcher.has_first_attempt_step(attempt)


async def test_cancel_waits_for_creation_still_running_after_client_timeout(
    reconciler, mock_dispatcher, group, monkeypatch
):
    group = await reconcile(reconciler, mock_dispatcher, group)
    allocating = asyncio.Event()
    finish_allocation = asyncio.Event()
    allocate = mock_dispatcher.files.create_fileset

    async def slow_allocation(*args, **kwargs):
        allocating.set()
        await finish_allocation.wait()
        return await allocate(*args, **kwargs)

    http = reconciler.jobs_client.http_client
    send = http.send
    requests = []

    async def timeout_while_server_continues(request, **kwargs):
        if request.method != "PUT" or not request.url.path.endswith("/members/0/job"):
            return await send(request, **kwargs)
        task = asyncio.create_task(send(request, **kwargs))
        requests.append(task)
        signal = asyncio.create_task(allocating.wait())
        try:
            done, _ = await asyncio.wait({task, signal}, timeout=3, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                response = await task
                response.raise_for_status()
                pytest.fail("creation returned before reaching the allocation barrier")
            assert signal in done, "creation never reached allocation"
        finally:
            signal.cancel()
            await asyncio.gather(signal, return_exceptions=True)
        raise httpx.ReadTimeout("client stopped waiting; server still allocating", request=request)

    with monkeypatch.context() as patch:
        patch.setattr(mock_dispatcher.files, "create_fileset", slow_allocation)
        patch.setattr(http, "send", timeout_while_server_continues)
        try:
            group = await reconcile(reconciler, mock_dispatcher, group)
            assert group.member_state(0).job_id is None
            [job] = (await mock_dispatcher.store.list(HelixJob)).data
            group.controller_state.cancel()
            group = await mock_dispatcher.store.update(group)
            group = await reconcile(reconciler, mock_dispatcher, group)
            assert not group.controller_state.status.terminal
            assert (await mock_dispatcher.store.get_by_id(HelixJob, job.id)).status == HelixJobStatus.DELETION_PENDING
        finally:
            finish_allocation.set()
            try:
                await asyncio.wait_for(asyncio.gather(*requests), timeout=3)
            finally:
                for task in requests:
                    task.cancel()
                await asyncio.wait_for(asyncio.gather(*requests, return_exceptions=True), timeout=3)
    # The delayed creator cannot republish over the cleanup's Job version fence.
    assert (await mock_dispatcher.store.get_by_id(HelixJob, job.id)).status == HelixJobStatus.DELETION_PENDING
    assert (await mock_dispatcher.store.list(HelixJobAttempt)).data == []
    await mock_dispatcher.store.delete_by_id(HelixJob, job.id)
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.controller_state.status.terminal


async def test_late_insert_after_cancellation_is_reclaimed_by_pending_job_cleanup(
    reconciler, mock_dispatcher, group, monkeypatch, backend_registry, mock_nemo_client
):
    """Real pending cleanup and Entity Store; external Files deletion is observed via a mock."""
    group = await reconcile(reconciler, mock_dispatcher, group)
    validating, finish_validation = asyncio.Event(), asyncio.Event()
    validate = mock_dispatcher.validate_job_secrets

    async def slow_validation(*args, **kwargs):
        validating.set()
        await asyncio.wait_for(finish_validation.wait(), timeout=5)
        return await validate(*args, **kwargs)

    send = reconciler.jobs_client.http_client.send
    requests = []

    async def timeout_before_insertion(request, **kwargs):
        if request.method != "PUT" or not request.url.path.endswith("/members/0/job"):
            return await send(request, **kwargs)
        task = asyncio.create_task(send(request, **kwargs))
        requests.append(task)
        signal = asyncio.create_task(validating.wait())
        try:
            done, _ = await asyncio.wait({task, signal}, timeout=3, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                response = await task
                response.raise_for_status()
                pytest.fail("creation returned before validation barrier")
            assert signal in done
        finally:
            signal.cancel()
            await asyncio.gather(signal, return_exceptions=True)
        raise httpx.ReadTimeout("server still validating", request=request)

    with monkeypatch.context() as patch:
        patch.setattr(mock_dispatcher, "validate_job_secrets", slow_validation)
        patch.setattr(reconciler.jobs_client.http_client, "send", timeout_before_insertion)
        try:
            group = await reconcile(reconciler, mock_dispatcher, group)
            assert not (await mock_dispatcher.store.list(HelixJob)).data
            group.controller_state.cancel()
            group = await mock_dispatcher.store.update(group)
            group = await reconcile(reconciler, mock_dispatcher, group)
            assert group.controller_state.status.terminal
        finally:
            finish_validation.set()
            try:
                await asyncio.wait_for(asyncio.gather(*requests), timeout=3)
            finally:
                for task in requests:
                    task.cancel()
                await asyncio.wait_for(asyncio.gather(*requests, return_exceptions=True), timeout=3)
    [late_job] = (await mock_dispatcher.store.list(HelixJob)).data
    assert late_job.status == HelixJobStatus.CREATION_PENDING and late_job.fileset_id
    loop = asyncio.get_running_loop()
    sync_store = MagicMock()

    def bridge(method):
        def call(*args, **kwargs):
            return asyncio.run_coroutine_threadsafe(method(*args, **kwargs), loop).result(timeout=3)

        return call

    for method in ("list", "get", "get_by_id", "update", "delete_by_id"):
        getattr(sync_store, method).side_effect = bridge(getattr(mock_dispatcher.store, method))
    cleanup = JobReconciler(
        backend_registry,
        mock_nemo_client,
        system_entity_client=sync_store,
        storage_config=JobsStorageConfig(creation_timeout_seconds=1),
    )
    cleanup._files = MagicMock()
    await asyncio.sleep(1.1)
    await asyncio.wait_for(asyncio.to_thread(cleanup._cleanup_pending_jobs), timeout=5)
    assert not (await mock_dispatcher.store.list(HelixJob)).data
    cleanup._files.delete_fileset_by_id.assert_called_once_with(fileset_id=late_job.fileset_id, workspace="default")
    assert (await mock_dispatcher.store.get_by_id(HelixJobGroup, group.id)).controller_state.status.terminal


async def test_cancelling_current_attempt_is_polled_without_reissuing_cancel(
    reconciler: JobGroupReconciler, mock_dispatcher: JobDispatcher, group: HelixJobGroup, monkeypatch
) -> None:
    assert isinstance(reconciler, GroupControllerHarness)
    store = mock_dispatcher.store
    for _ in range(4):
        group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    assert member.job_id and member.attempt_id
    [step] = (await store.list(HelixJobStep, filter_obj={"attempt_id": member.attempt_id})).data
    await mock_dispatcher.update_job_status_from_step(step, HelixJobStatus.PENDING)
    group.controller_state.cancel()
    group = await store.update(group)
    cancel = AsyncMock(wraps=reconciler.jobs_client.cancel_job_attempt)
    monkeypatch.setattr(reconciler.jobs_client, "cancel_job_attempt", cancel)
    group = await reconcile(reconciler, mock_dispatcher, group)
    step = await store.get_by_id(HelixJobStep, step.id)
    attempt = await store.get_by_id(HelixJobAttempt, member.attempt_id)
    assert step.status == attempt.status == HelixJobStatus.CANCELLING
    for _ in range(3):
        group = await reconcile(reconciler, mock_dispatcher, group)
    assert cancel.await_count == 1
    assert group.controller_state.status == JobGroupStatus.CANCELLING
    # The ordinary reconciler's status operation finishes cancellation; group polling
    # still reports the outcome rather than waiting for another cancel response.
    await reconciler.jobs_client.update_attempt_step_status(
        job=member.job_id,
        attempt=member.attempt_id,
        name=step.name,
        workspace=group.workspace,
        body=HelixJobStatusUpdateRequest(status=HelixJobStatus.CANCELLED, expected_step_id=step.id),
    )
    group = await reconcile(reconciler, mock_dispatcher, group)
    assert group.member_state(0).outcome == JobGroupMemberOutcome.CANCELLED
    assert group.controller_state.status.terminal
    assert cancel.await_count == 1


@pytest.mark.parametrize("current", [None, "other-attempt"])
async def test_unpublished_cancelling_attempt_still_uses_guarded_cancel(
    reconciler: JobGroupReconciler, mock_dispatcher: JobDispatcher, group: HelixJobGroup, monkeypatch, current
) -> None:
    assert isinstance(reconciler, GroupControllerHarness)
    store = mock_dispatcher.store
    for _ in range(3):
        group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    assert member.job_id and member.attempt_id
    attempt = await store.get_by_id(HelixJobAttempt, member.attempt_id)
    attempt.status = HelixJobStatus.CANCELLING
    await store.update(attempt)
    job = await store.get_by_id(HelixJob, member.job_id)
    job.current_attempt_id = current
    await store.update(job)
    group.controller_state.cancel()
    group = await store.update(group)
    cancel = AsyncMock(return_value=None)
    monkeypatch.setattr(reconciler.jobs_client, "cancel_job_attempt", cancel)
    await reconcile(reconciler, mock_dispatcher, group)
    cancel.assert_awaited_once_with(job=job.id, attempt=attempt.id, workspace=group.workspace)


async def test_interrupted_pass_reports_created_job_before_next_pass(
    reconciler: JobGroupReconciler, mock_dispatcher: JobDispatcher, group: HelixJobGroup, monkeypatch
) -> None:
    assert isinstance(reconciler, GroupControllerHarness)
    group.submission.max_concurrent_jobs = 2
    group = await mock_dispatcher.store.update(group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    original = reconciler.reconcile_member
    second = asyncio.Event()

    async def interrupted(group, index, *args, **kwargs):
        if index == 1:
            second.set()
            await asyncio.Future()
        await original(group, index, *args, **kwargs)

    monkeypatch.setattr(reconciler, "reconcile_member", interrupted)
    task = asyncio.create_task(reconcile(reconciler, mock_dispatcher, group))
    async with asyncio.timeout(3):
        await second.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    saved = await mock_dispatcher.store.get_by_id(HelixJobGroup, group.id)
    first_job_id = saved.member_state(0).job_id
    assert first_job_id is not None
    assert saved.member_state(0).attempt_id is None
    assert saved.member_state(1).job_id is None
    monkeypatch.setattr(reconciler, "reconcile_member", original)
    saved = await reconcile(reconciler, mock_dispatcher, saved)
    assert saved.member_state(0).job_id == first_job_id
    assert saved.member_state(0).attempt_id is not None
    assert len((await mock_dispatcher.store.list(HelixJob)).data) == 2


async def test_retry_can_follow_an_attempt_retired_by_the_recovery_sweep(
    reconciler: JobGroupReconciler,
    mock_dispatcher: JobDispatcher,
    group: HelixJobGroup,
) -> None:
    store = mock_dispatcher.store
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    member = group.member_state(0)
    assert member.job_id and member.attempt_id and group.auth_context
    original = await store.get_by_id(HelixJobAttempt, member.attempt_id)
    original.status = HelixJobStatus.ERROR
    await store.update(original)
    claim_first_for_retry(group)
    group = await store.update(group)
    retired = await store.create(
        HelixJobAttempt(
            name="att-reserved-retry",
            workspace=group.workspace,
            job=member.job_id,
            seq=1,
            platform_spec=original.platform_spec,
            status=HelixJobStatus.ERROR,
        )
    )

    group = await reconcile(reconciler, mock_dispatcher, group)
    group = await reconcile(reconciler, mock_dispatcher, group)
    job = await store.get_by_id(HelixJob, member.job_id)
    assert job.current_attempt_id == retired.id
    assert job.status == HelixJobStatus.ERROR
    assert group.member_state(0).attempt_id == retired.id


@pytest.mark.parametrize(("recorded", "expected"), [(True, {"default/credential": "secret-a"}), (False, {})])
def test_member_request_carries_only_secret_ids_recorded_by_jobs(recorded, expected):
    """A group stored before Jobs recorded IDs at submission may hold IDs its caller sent; those are not a binding."""
    template = TestConstants.PLATFORM_SPEC.model_copy(deep=True)
    template.steps[0].secret_ids = {"default/credential": "secret-a"}
    group = HelixJobGroup(
        name="group",
        workspace="default",
        submission=JobGroupSubmission(source="test", template=template, members=[JobGroupMember()]),
        controller_state=JobGroupControllerState(),
    )
    if recorded:
        group = group.with_recorded_secret_ids()

    request = member_request(group, group.submission.members[0])

    assert request.platform_spec.steps[0].secret_ids == expected
    assert group.submission.template.steps[0].secret_ids == {"default/credential": "secret-a"}


async def test_recorded_secret_ids_survive_storage(mock_store):
    group = HelixJobGroup(
        name="stored",
        workspace="default",
        submission=JobGroupSubmission(
            source="test", template=TestConstants.PLATFORM_SPEC.model_copy(deep=True), members=[JobGroupMember()]
        ),
        controller_state=JobGroupControllerState(),
    )
    # Written as a group stored before this change was: no flag at all.
    legacy = (
        await mock_store._client.create_entity(
            workspace="default",
            entity_type=HelixJobGroup.__entity_type__,
            body=EntityCreateInput(
                name="legacy",
                data={
                    "submission": group.submission.model_dump(mode="json"),
                    "controller_state": group.controller_state.model_dump(mode="json"),
                },
            ),
        )
    ).data()
    recorded = await mock_store.create(group.with_recorded_secret_ids())

    assert "_secret_ids_recorded" not in legacy.data
    assert not (await mock_store.get_by_id(HelixJobGroup, legacy.id)).secret_ids_recorded
    assert (await mock_store.get_by_id(HelixJobGroup, recorded.id)).secret_ids_recorded
