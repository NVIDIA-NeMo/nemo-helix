# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""HTTP routes for image builds of a task revision, over the real service and an in-memory store."""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import time_machine
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from nemo_evals.api.dependencies import get_image_build_service
from nemo_evals.api.v2 import image_builds as image_builds_routes
from nemo_evals.config import get_config
from nemo_evals.entities import TaskEntity
from nemo_evals.image_builds.models import ImageBuildRequest, TaskImageBuildEntity, build_entity_name, build_job_name
from nemo_evals.image_builds.runner import JOB_BINDING_TIMEOUT_SECONDS, TaskImageBuildSpec
from nemo_evals.image_builds.service import (
    BuildJob,
    ImageBuildForbiddenError,
    ImageBuildJobConflictError,
    ImageBuildService,
    JobsServiceBuildJobs,
)
from nemo_evals.jobs.task_image_build import task_image_build_job_request
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import (
    ConflictError,
    InternalServerError,
    NemoTransportError,
    NotFoundError,
    PermissionDeniedError,
)
from nemo_helix_plugin.entity_client import NemoEntityConflictError
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest

_BASE = "/v2/workspaces/default/tasks/sort-task/revisions"


class _Jobs:
    """Jobs that, like the real service, refuse a second Job under a taken name."""

    def __init__(self) -> None:
        self.created: dict[str, CreateHelixJobRequest] = {}
        self.statuses: dict[str, str] = {}
        self.ids: dict[str, str] = {}
        self.cancelled: list[str] = []
        self.refuse: Exception | None = None

    async def create(self, request: CreateHelixJobRequest) -> str:
        if self.refuse is not None:
            raise self.refuse
        assert request.name is not None
        if request.name in self.created:
            raise ConflictError(httpx.Response(409, json={"detail": "job exists"}))
        self.created[request.name] = request
        return f"id-{request.name}"

    async def get(self, name: str) -> BuildJob | None:
        if name not in self.created:
            return None
        return BuildJob(
            id=self.ids.get(name, f"id-{name}"),
            status=self.statuses.get(name, "active"),
            custom_fields=self.created[name].custom_fields,
        )

    async def cancel(self, job_id: str) -> None:
        self.cancelled.append(job_id)
        for name in self.created:
            if self.ids.get(name, f"id-{name}") == job_id:
                self.statuses[name] = "cancelled"


@pytest.fixture
def jobs() -> _Jobs:
    return _Jobs()


class _Authorizer:
    def __init__(self) -> None:
        self.allowed = True
        self.checked: list[str] = []

    async def __call__(self, workspace: str) -> None:
        self.checked.append(workspace)
        if not self.allowed:
            raise ImageBuildForbiddenError(f"You may not submit container image builds in workspace {workspace}")


@pytest.fixture
def authorizer() -> _Authorizer:
    return _Authorizer()


@pytest.fixture
def client(entity_store, jobs, authorizer) -> TestClient:
    app = FastAPI()
    app.include_router(image_builds_routes.router, prefix="/v2/workspaces/{workspace}")
    app.dependency_overrides[get_image_build_service] = lambda: ImageBuildService(entity_store, jobs, authorizer)
    return TestClient(app)


def _store(store_task, **kwargs) -> str:
    return asyncio.run(store_task(**kwargs))


def _stored(entity_store, digest: str, attempt: int) -> TaskImageBuildEntity:
    async def get() -> TaskImageBuildEntity:
        head = await entity_store.get(TaskEntity, name="sort-task", workspace="default")
        name = build_entity_name(digest, attempt)
        return await entity_store.get(TaskImageBuildEntity, name=name, workspace="default", parent=head.id)

    return asyncio.run(get())


def _set_status(entity_store, digest: str, attempt: int, status: str) -> None:
    async def update() -> None:
        head = await entity_store.get(TaskEntity, name="sort-task", workspace="default")
        build = await entity_store.get(
            TaskImageBuildEntity, name=build_entity_name(digest, attempt), workspace="default", parent=head.id
        )
        build.status = status
        await entity_store.update(build)

    asyncio.run(update())


def test_request_starts_a_build_and_its_job(client, store_task, jobs) -> None:
    digest = _store(store_task)

    response = client.post(f"{_BASE}/{digest}/image-builds", json={"allowed_registries": ["docker.io"]})

    assert response.status_code == 202
    body = response.json()
    assert body["id"] == "1"
    assert body["task"] == "default/sort-task"
    assert body["revision"] == digest
    assert body["status"] == "pending"
    assert body["allowed_registries"] == ["docker.io"]
    assert body["job"] == build_job_name("default/sort-task", digest, 1)
    request = jobs.created[body["job"]]
    step = request.platform_spec.steps[0]
    assert step.executor.container.command == ["nemo_evals.tasks.task_image_build"]
    assert step.executor.resources.requests.memory == "128Mi"
    assert request.spec == {"workspace": "default", "task": "sort-task", "revision_digest": digest, "attempt": 1}


async def test_the_builds_job_runs_on_the_configured_profile(
    entity_store, store_task, jobs, authorizer, monkeypatch
) -> None:
    """The deployment's profile, whose `max_active_jobs` queues a large taskset's builds."""
    monkeypatch.setattr(get_config(), "task_image_build_executor_profile", "task-image-build")
    digest = await store_task()

    service = ImageBuildService(entity_store, jobs, authorizer)
    build = await service.request_build("default", "sort-task", digest, ImageBuildRequest())

    assert build is not None
    assert jobs.created[build.job].platform_spec.steps[0].executor.profile == "task-image-build"


def test_the_builds_job_is_granted_its_record(client, store_task, jobs, entity_store) -> None:
    """The grant names the record's immutable ID: a task deleted and stored again restarts at attempt 1."""
    digest = _store(store_task)

    body = client.post(f"{_BASE}/{digest}/image-builds").json()

    stored = _stored(entity_store, digest, 1)
    assert jobs.created[body["job"]].service_attributes == {
        "task_image_build": {
            "workspace": "default",
            "task": "sort-task",
            "revision_digest": digest,
            "attempt": 1,
            "record_id": stored.id,
        }
    }


def test_a_caller_who_may_not_build_is_forbidden_before_anything_starts(
    client, store_task, jobs, authorizer, entity_store
) -> None:
    """Builder trusts evals' own permissions, so evals must check its caller's before a Job builds as them."""
    digest = _store(store_task)
    authorizer.allowed = False

    response = client.post(f"{_BASE}/{digest}/image-builds")

    assert response.status_code == 403
    assert authorizer.checked == ["default"]
    assert jobs.created == {}
    assert client.get(f"{_BASE}/{digest}/image-builds").json()["data"] == []


async def test_the_build_check_authorizes_builders_submit_route_as_the_caller(entity_store) -> None:
    checked: list[tuple[str, str]] = []

    async def authorize(method: str, path: str) -> None:
        checked.append((method, path))
        raise HTTPException(status_code=403, detail="Access to taskset member denied")

    service = get_image_build_service(
        "team a", entity_store, AsyncNemoClient(base_url="http://platform.test"), authorize
    )

    with pytest.raises(ImageBuildForbiddenError, match="workspace team a"):
        await service.authorize_builds("team a")
    assert checked == [("POST", "/apis/builder/v2/workspaces/team%20a/builds")]


def test_request_by_tag_builds_the_revision_the_tag_names(client, store_task) -> None:
    digest = _store(store_task)

    response = client.post(f"{_BASE}/latest/image-builds")

    assert response.status_code == 202
    assert response.json()["revision"] == digest


def test_repeating_a_request_returns_the_running_build(client, store_task, jobs) -> None:
    digest = _store(store_task)
    first = client.post(f"{_BASE}/{digest}/image-builds").json()

    again = client.post(f"{_BASE}/{digest}/image-builds")

    assert again.status_code == 202
    assert again.json()["id"] == first["id"]
    assert list(jobs.created) == [first["job"]]


def test_a_ready_build_is_returned_rather_than_rebuilt(client, store_task, entity_store) -> None:
    digest = _store(store_task)
    client.post(f"{_BASE}/{digest}/image-builds")
    _set_status(entity_store, digest, 1, "ready")

    again = client.post(f"{_BASE}/{digest}/image-builds")

    assert (again.json()["id"], again.json()["status"]) == ("1", "ready")


def test_after_a_failed_build_the_next_attempt_starts(client, store_task, entity_store, jobs) -> None:
    digest = _store(store_task)
    client.post(f"{_BASE}/{digest}/image-builds")
    _set_status(entity_store, digest, 1, "failed")

    retry = client.post(f"{_BASE}/{digest}/image-builds").json()

    assert retry["id"] == "2"
    assert retry["job"] == build_job_name("default/sort-task", digest, 2)
    assert len(jobs.created) == 2


def test_a_build_whose_job_ended_without_a_result_is_failed_and_retried(client, store_task, entity_store, jobs) -> None:
    """A task-builder pod that dies can't record its failure; the next request must not return it forever."""
    digest = _store(store_task)
    first = client.post(f"{_BASE}/{digest}/image-builds").json()
    jobs.statuses[first["job"]] = "error"

    retry = client.post(f"{_BASE}/{digest}/image-builds").json()

    assert retry["id"] == "2"
    abandoned = client.get(f"{_BASE}/{digest}/image-builds/1").json()
    assert abandoned["status"] == "failed"
    assert abandoned["error"] == f"task-builder job {first['job']} ended (error) without a result"


def test_a_lost_job_is_created_again_on_the_next_request(client, store_task, jobs) -> None:
    digest = _store(store_task)
    jobs.refuse = InternalServerError(httpx.Response(500, json={"detail": "jobs is down"}))
    assert client.post(f"{_BASE}/{digest}/image-builds").status_code == 502

    jobs.refuse = None
    response = client.post(f"{_BASE}/{digest}/image-builds")

    assert response.status_code == 202
    assert response.json()["id"] == "1"
    assert list(jobs.created) == [response.json()["job"]]


def test_deleted_bound_job_fails_old_attempt_and_starts_a_new_one(client, store_task, jobs) -> None:
    digest = _store(store_task)
    first = client.post(f"{_BASE}/{digest}/image-builds")
    assert first.status_code == 202
    old_job = first.json()["job"]
    del jobs.created[old_job]

    retry = client.post(f"{_BASE}/{digest}/image-builds")

    assert retry.status_code == 202
    assert retry.json()["id"] == "2"
    assert retry.json()["job"] == build_job_name("default/sort-task", digest, 2)
    assert list(jobs.created) == [retry.json()["job"]]
    abandoned = client.get(f"{_BASE}/{digest}/image-builds/1").json()
    assert abandoned["status"] == "failed"
    assert abandoned["job"] == old_job
    assert abandoned["error"] == f"task-builder job {old_job} ended (deleted) without a result"


def test_a_caller_jobs_refuses_is_forbidden(client, store_task, jobs) -> None:
    digest = _store(store_task)
    jobs.refuse = PermissionDeniedError(httpx.Response(403, json={"detail": "may not create jobs"}))

    response = client.post(f"{_BASE}/{digest}/image-builds")

    assert response.status_code == 403
    assert "may not create jobs" in response.json()["detail"]


def test_a_job_name_held_by_another_job_is_a_conflict(client, store_task, jobs) -> None:
    digest = _store(store_task)
    name = build_job_name("default/sort-task", digest, 1)
    other = TaskImageBuildSpec(workspace="default", task="other-task", revision_digest=digest, attempt=1)
    jobs.created[name] = task_image_build_job_request(other, name=name, record_id="other-build")

    response = client.post(f"{_BASE}/{digest}/image-builds")

    assert response.status_code == 409


def test_precreated_job_with_matching_metadata_is_not_adopted(client, store_task, jobs) -> None:
    digest = _store(store_task)
    name = build_job_name("default/sort-task", digest, 1)
    spec = TaskImageBuildSpec(workspace="default", task="sort-task", revision_digest=digest, attempt=1)
    jobs.created[name] = task_image_build_job_request(spec, name=name, record_id="pre-created")

    assert client.post(f"{_BASE}/{digest}/image-builds").status_code == 409
    assert jobs.cancelled == []


@pytest.mark.parametrize("missing", [False, True])
async def test_binding_cleanup_cancels_by_immutable_id(missing):
    client = AsyncMock(spec=AsyncJobsClient)
    if missing:
        client.cancel_job.side_effect = NotFoundError(httpx.Response(404))
    await JobsServiceBuildJobs(client, workspace="default").cancel("immutable-created-job-id")
    client.cancel_job.assert_awaited_once_with(workspace="default", name="immutable-created-job-id")


@pytest.mark.parametrize("failure", ["conflict", "transport", "server", "lost-response"])
async def test_binding_recovers_after_job_creation(entity_store, store_task, jobs, authorizer, monkeypatch, failure):
    digest = await store_task()
    update = entity_store.update
    calls = 0

    async def interrupted_update(build):
        nonlocal calls
        calls += 1
        if calls == 1:
            if failure == "conflict":
                concurrent = await entity_store.get_by_id(TaskImageBuildEntity, build.id)
                concurrent.allowed_registries = ["registry.test"]
                await update(concurrent)
                raise NemoEntityConflictError("concurrent update")
            if failure == "server":
                raise InternalServerError(httpx.Response(503))
            if failure == "lost-response":
                saved = await update(build)
                # The worker may already have reported progress before readback.
                saved.status = "running"
                await update(saved)
            raise NemoTransportError(httpx.ReadTimeout("binding response unavailable"))
        return await update(build)

    monkeypatch.setattr(entity_store, "update", interrupted_update)
    service = ImageBuildService(entity_store, jobs, authorizer)
    result = await service.request_build("default", "sort-task", digest, ImageBuildRequest())

    assert result is not None
    head = await entity_store.get(TaskEntity, "sort-task", workspace="default")
    stored = await entity_store.get(
        TaskImageBuildEntity, build_entity_name(digest, 1), workspace="default", parent=head.id
    )
    assert stored.job_id == f"id-{result.job}"
    assert stored.status == ("running" if failure == "lost-response" else "pending")
    assert calls == (1 if failure == "lost-response" else 2)
    if failure == "conflict":
        assert stored.allowed_registries == ["registry.test"]
    again = await service.request_build("default", "sort-task", digest, ImageBuildRequest())
    assert again is not None and again.id == result.id
    assert list(jobs.created) == [result.job]
    assert jobs.cancelled == []


@pytest.mark.parametrize("committed", [False, True])
async def test_exhausted_binding_writes_cancel_only_unbound_job(
    entity_store, store_task, jobs, authorizer, monkeypatch, committed
):
    digest = await store_task()
    update = entity_store.update
    calls = 0

    async def unavailable(build):
        nonlocal calls
        calls += 1
        if committed and calls == 3:
            await update(build)
        raise NemoTransportError(httpx.ReadTimeout("binding response unavailable"))

    monkeypatch.setattr(entity_store, "update", unavailable)
    service = ImageBuildService(entity_store, jobs, authorizer)
    if committed:
        result = await service.request_build("default", "sort-task", digest, ImageBuildRequest())
        assert result is not None and result.id == "1"
        assert jobs.cancelled == []
    else:
        with pytest.raises(NemoTransportError):
            await service.request_build("default", "sort-task", digest, ImageBuildRequest())
        assert calls == 3
        old_job = build_job_name("default/sort-task", digest, 1)
        assert jobs.cancelled == [f"id-{old_job}"]
        assert jobs.statuses[old_job] == "cancelled"

        monkeypatch.setattr(entity_store, "update", update)
        retry = await service.request_build("default", "sort-task", digest, ImageBuildRequest())
        assert retry is not None and retry.id == "2"
        assert retry.job != old_job
    assert calls == 3


@pytest.mark.parametrize("cancellation", ["denied", "unavailable", "cancelling"])
async def test_unbound_build_recovers_without_completed_cancellation(
    entity_store, store_task, jobs, authorizer, monkeypatch, cancellation
):
    digest = await store_task()
    update = entity_store.update

    async def unavailable(build):
        raise NemoTransportError(httpx.ReadTimeout("binding response unavailable"))

    async def cancel(job_id):
        jobs.cancelled.append(job_id)
        if cancellation == "denied":
            raise PermissionDeniedError(httpx.Response(403))
        if cancellation == "unavailable":
            raise NemoTransportError(httpx.ReadTimeout("cancellation unavailable"))
        for name in jobs.created:
            assert job_id == f"id-{name}"
            jobs.statuses[name] = "cancelling"

    monkeypatch.setattr(entity_store, "update", unavailable)
    monkeypatch.setattr(jobs, "cancel", cancel)
    service = ImageBuildService(entity_store, jobs, authorizer)
    with pytest.raises(NemoTransportError, match="binding response unavailable"):
        await service.request_build("default", "sort-task", digest, ImageBuildRequest())

    head = await entity_store.get(TaskEntity, "sort-task", workspace="default")
    old = await entity_store.get(
        TaskImageBuildEntity, build_entity_name(digest, 1), workspace="default", parent=head.id
    )
    assert old.job_id is None and old.created_at is not None
    assert jobs.cancelled == [f"id-{old.job}"]
    old_job = await jobs.get(old.job)
    assert old_job is not None
    old_job_status = old_job.status
    assert old_job_status in {"active", "cancelling"}
    monkeypatch.setattr(entity_store, "update", update)

    with time_machine.travel(old.created_at + timedelta(seconds=JOB_BINDING_TIMEOUT_SECONDS - 1), tick=False) as clock:
        # Leave a live creator its full binding window; no new attempt yet.
        with pytest.raises(ImageBuildJobConflictError):
            await service.request_build("default", "sort-task", digest, ImageBuildRequest())
        assert list(jobs.created) == [old.job]

        clock.shift(1)
        retry = await service.request_build("default", "sort-task", digest, ImageBuildRequest())

    assert retry is not None and retry.id == "2" and retry.job != old.job
    failed = await entity_store.get_by_id(TaskImageBuildEntity, old.id)
    assert failed.status == "failed" and failed.job_id is None
    assert failed.error is not None and "binding timed out" in failed.error
    replacement = await entity_store.get(
        TaskImageBuildEntity, build_entity_name(digest, 2), workspace="default", parent=head.id
    )
    assert replacement.job_id == f"id-{retry.job}"
    remaining_job = await jobs.get(old.job)
    assert remaining_job is not None and remaining_job.status == old_job_status
    assert jobs.cancelled == [f"id-{old.job}"]


@pytest.mark.parametrize("changed", ["job", "binding"])
async def test_binding_recovery_rejects_different_owner(
    entity_store, store_task, jobs, authorizer, monkeypatch, changed
):
    digest = await store_task()
    update = entity_store.update
    get_job = jobs.get
    calls = 0

    async def interrupted_update(build):
        nonlocal calls
        calls += 1
        if changed == "binding":
            current = await entity_store.get_by_id(TaskImageBuildEntity, build.id)
            current.job_id = "another-job-id"
            await update(current)
        else:
            jobs.ids[build.job] = "replacement-id"

            async def replacement(name):
                existing = await get_job(name)
                assert existing is not None
                return BuildJob(id="replacement-id", status="active", custom_fields=existing.custom_fields)

            monkeypatch.setattr(jobs, "get", replacement)
        raise NemoTransportError(httpx.ReadTimeout("binding response unavailable"))

    monkeypatch.setattr(entity_store, "update", interrupted_update)
    with pytest.raises(ImageBuildJobConflictError):
        await ImageBuildService(entity_store, jobs, authorizer).request_build(
            "default", "sort-task", digest, ImageBuildRequest()
        )
    assert calls == 1
    assert len(jobs.created) == 1
    assert jobs.cancelled == [f"id-{build_job_name('default/sort-task', digest, 1)}"]
    if changed == "job":
        assert jobs.statuses == {}


def test_replacement_job_with_same_name_and_metadata_is_rejected(client, store_task, jobs, monkeypatch) -> None:
    digest = _store(store_task)
    first = client.post(f"{_BASE}/{digest}/image-builds")
    assert first.status_code == 202
    name = first.json()["job"]

    async def replacement(job_name: str) -> BuildJob:
        assert job_name == name
        return BuildJob(id="replacement-id", status="active", custom_fields=jobs.created[name].custom_fields)

    monkeypatch.setattr(jobs, "get", replacement)
    assert client.post(f"{_BASE}/{digest}/image-builds").status_code == 409


@pytest.mark.parametrize(
    ("task", "detail"),
    [
        ({"harbor": False}, "not a Harbor task"),
        ({"config": {"environment": {"os": "windows"}}}, "windows_unsupported"),
    ],
)
def test_tasks_that_cannot_be_built_are_rejected(client, store_task, task: dict, detail: str) -> None:
    digest = _store(store_task, **task)

    response = client.post(f"{_BASE}/{digest}/image-builds")

    assert response.status_code == 422
    assert detail in response.json()["detail"]


@pytest.mark.parametrize("method", ["post", "get"])
def test_unknown_task_or_revision_is_not_found(client, store_task, method: str) -> None:
    _store(store_task)

    assert getattr(client, method)(f"{_BASE}/{'c' * 64}/image-builds").status_code == 404
    unknown_task = "/v2/workspaces/default/tasks/nope/revisions/latest/image-builds"
    assert getattr(client, method)(unknown_task).status_code == 404


def test_list_and_get_builds(client, store_task, entity_store) -> None:
    digest = _store(store_task)
    client.post(f"{_BASE}/{digest}/image-builds")
    _set_status(entity_store, digest, 1, "failed")
    client.post(f"{_BASE}/{digest}/image-builds")

    listed = client.get(f"{_BASE}/{digest}/image-builds")
    one = client.get(f"{_BASE}/{digest}/image-builds/1")

    assert listed.status_code == 200
    assert [(b["id"], b["status"]) for b in listed.json()["data"]] == [("2", "pending"), ("1", "failed")]
    assert listed.json()["pagination"]["total_results"] == 2
    assert (one.status_code, one.json()["status"]) == (200, "failed")
    assert client.get(f"{_BASE}/{digest}/image-builds/3").status_code == 404
    assert client.get(f"{_BASE}/{digest}/image-builds/latest").status_code == 404


def test_a_build_for_another_platform_is_not_reused(client, store_task, entity_store) -> None:
    digest = _store(store_task)
    client.post(f"{_BASE}/{digest}/image-builds", json={"platform": "linux/amd64"})
    _set_status(entity_store, digest, 1, "ready")

    arm = client.post(f"{_BASE}/{digest}/image-builds", json={"platform": "linux/arm64"}).json()
    amd = client.post(f"{_BASE}/{digest}/image-builds", json={"platform": "linux/amd64"}).json()
    again = client.post(f"{_BASE}/{digest}/image-builds", json={"platform": "linux/arm64"}).json()

    assert (arm["id"], arm["platform"], arm["status"]) == ("2", "linux/arm64", "pending")
    assert (amd["id"], amd["platform"], amd["status"]) == ("1", "linux/amd64", "ready")
    assert again["id"] == "2"


@pytest.mark.parametrize("platform", ["arm64", "linux/arm64/v8/x", "linux/x_y", ""])
def test_a_platform_that_is_not_os_and_architecture_is_rejected(client, store_task, platform: str) -> None:
    digest = _store(store_task)

    response = client.post(f"{_BASE}/{digest}/image-builds", json={"platform": platform})

    assert response.status_code == 422


def test_rebuild_starts_a_new_attempt_over_a_ready_build(client, store_task, entity_store) -> None:
    """A ready build may be for a previous default platform; ``rebuild`` takes the request to Builder again."""
    digest = _store(store_task)
    client.post(f"{_BASE}/{digest}/image-builds")
    _set_status(entity_store, digest, 1, "ready")

    rebuilt = client.post(f"{_BASE}/{digest}/image-builds", json={"rebuild": True}).json()
    again = client.post(f"{_BASE}/{digest}/image-builds", json={"rebuild": True}).json()
    plain = client.post(f"{_BASE}/{digest}/image-builds").json()

    assert (rebuilt["id"], rebuilt["status"]) == ("2", "pending")
    # A rebuild that's still running is the answer: it isn't started twice.
    assert again["id"] == "2" and plain["id"] == "2"


def test_a_platforms_build_older_than_a_page_of_other_builds_is_reused(
    client, store_task, entity_store, monkeypatch
) -> None:
    """A page holds 2 builds here: the arm64 build is on the second page, behind newer builds for other platforms."""
    monkeypatch.setattr("nemo_evals.image_builds.service._LOOKUP_PAGE_SIZE", 2)
    digest = _store(store_task)
    client.post(f"{_BASE}/{digest}/image-builds", json={"platform": "linux/arm64"})
    _set_status(entity_store, digest, 1, "ready")
    for attempt, platform in enumerate(("linux/amd64", "linux/riscv64", "linux/s390x"), start=2):
        client.post(f"{_BASE}/{digest}/image-builds", json={"platform": platform})
        _set_status(entity_store, digest, attempt, "failed")

    again = client.post(f"{_BASE}/{digest}/image-builds", json={"platform": "linux/arm64"}).json()

    assert (again["id"], again["status"]) == ("1", "ready")


def test_a_platform_is_named_as_buildkit_names_it_before_builds_are_looked_up(client, store_task, entity_store) -> None:
    digest = _store(store_task)
    first = client.post(f"{_BASE}/{digest}/image-builds", json={"platform": "linux/arm64"}).json()
    _set_status(entity_store, digest, 1, "ready")

    again = client.post(f"{_BASE}/{digest}/image-builds", json={"platform": "linux/arm64/v8"}).json()

    assert (first["platform"], again["id"], again["status"]) == ("linux/arm64", "1", "ready")


@pytest.mark.parametrize("platform", ["linux/x86_64", "linux/x86-64", "Linux/AARCH64", "linux/arm64/v8"])
def test_the_request_schema_takes_every_spelling_the_route_does(platform: str) -> None:
    """A client validating against the published schema must not refuse what the API accepts."""
    pattern = _string_pattern(ImageBuildRequest.model_json_schema()["properties"]["platform"])

    assert re.fullmatch(pattern, platform)
    assert ImageBuildRequest(platform=platform).platform in ("linux/amd64", "linux/arm64")


def _string_pattern(schema: dict) -> str:
    return next(option["pattern"] for option in schema.get("anyOf", [schema]) if "pattern" in option)
