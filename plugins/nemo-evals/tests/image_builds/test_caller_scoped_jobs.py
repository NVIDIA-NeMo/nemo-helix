# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Who creates a standalone image build's Job: ``service:evals`` for the caller with auth on, after the caller's own
Jobs scopes are checked; the caller with auth off."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from nemo_evals.image_builds import service as image_build_service
from nemo_evals.image_builds.runner import TaskImageBuildSpec
from nemo_evals.image_builds.service import CallerScopedBuildJobs, ImageBuildForbiddenError
from nemo_evals.jobs.task_image_build import task_image_build_job_request
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest

_REQUEST = task_image_build_job_request(
    TaskImageBuildSpec(workspace="team a", task="sort-task", revision_digest="a" * 64, attempt=1),
    name="task-image-build-x-1",
    record_id="build-1",
)
_CALLER = AuthContext(principal_id="user:alice", principal_groups=["team-a"])


class _Jobs:
    """A Jobs client: records what it was asked to create and read."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.created: list[tuple[str, CreateHelixJobRequest]] = []
        self.read: list[str] = []

    async def create_job(self, *, workspace: str, body: CreateHelixJobRequest):
        self.created.append((workspace, body))
        job = SimpleNamespace(id=f"{self.name}-job-id")
        return SimpleNamespace(data=lambda: job)

    async def get_job(self, *, workspace: str, name: str):
        self.read.append(name)
        job = SimpleNamespace(id=f"{self.name}-job-id", status=SimpleNamespace(value="active"), custom_fields={})
        return SimpleNamespace(data=lambda: job)


class _Platform:
    """The service clients ``CallerScopedBuildJobs`` opens, and the Jobs client over each."""

    def __init__(self) -> None:
        self.opened: list[dict] = []
        self.jobs = _Jobs("service:evals")

    @asynccontextmanager
    async def client(self, **kwargs):
        self.opened.append(kwargs)
        yield self

    def jobs_client_type(self) -> type:
        platform = self

        class _JobsClient:
            @staticmethod
            def from_client(client) -> _Jobs:
                assert client is platform
                return platform.jobs

        return _JobsClient


class _Authorizer:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.checked: list[tuple[str, str]] = []

    async def __call__(self, method: str, path: str) -> None:
        self.checked.append((method, path))
        if self.error is not None:
            raise self.error


@pytest.fixture
def platform(monkeypatch) -> _Platform:
    platform = _Platform()
    monkeypatch.setattr(image_build_service, "get_async_nemo_client", platform.client)
    monkeypatch.setattr(image_build_service, "AsyncJobsClient", platform.jobs_client_type())
    return platform


def _auth(monkeypatch, *, enabled: bool, caller: AuthContext | None = _CALLER) -> None:
    monkeypatch.setattr(image_build_service, "platform_auth_enabled", lambda: enabled)
    monkeypatch.setattr(image_build_service, "current_auth_context", lambda: caller)


def _jobs(caller: _Jobs, authorize: _Authorizer, workspace: str = "team a") -> CallerScopedBuildJobs:
    return CallerScopedBuildJobs(caller, workspace=workspace, authorize=authorize)  # ty: ignore[invalid-argument-type]


async def test_with_auth_on_the_job_is_created_as_evals_for_the_callers_full_principal(monkeypatch, platform) -> None:
    _auth(monkeypatch, enabled=True)
    caller, authorize = _Jobs("caller"), _Authorizer()

    # The new Job's ID, which the build is bound to.
    assert await _jobs(caller, authorize).create(_REQUEST) == "service:evals-job-id"

    # The caller's own Jobs scopes first, with the request's authorizer: Jobs' delegated check won't see them.
    assert authorize.checked == [("POST", "/apis/jobs/v2/workspaces/team%20a/jobs")]
    assert platform.opened == [{"as_service": "evals", "internal": True, "on_behalf_of": _CALLER.to_principal()}]
    assert platform.jobs.created == [("team a", _REQUEST)]
    assert caller.created == []


async def test_a_caller_without_jobs_write_scope_is_refused_and_no_job_is_created(monkeypatch, platform) -> None:
    _auth(monkeypatch, enabled=True)
    caller, authorize = _Jobs("caller"), _Authorizer(HTTPException(status_code=403, detail="scope"))

    with pytest.raises(ImageBuildForbiddenError, match="You may not create Jobs in workspace team a"):
        await _jobs(caller, authorize).create(_REQUEST)

    assert platform.opened == []
    assert (caller.created, platform.jobs.created) == ([], [])


@pytest.mark.parametrize(
    "error",
    [
        HTTPException(status_code=503, detail="policy unavailable"),
        httpx.ConnectError("policy decision point unreachable"),
    ],
)
async def test_a_failed_scope_check_is_not_reported_as_a_denial(monkeypatch, platform, error: Exception) -> None:
    _auth(monkeypatch, enabled=True)

    with pytest.raises(type(error)):
        await _jobs(_Jobs("caller"), _Authorizer(error)).create(_REQUEST)

    assert platform.opened == []


@pytest.mark.parametrize(("enabled", "caller"), [(False, _CALLER), (True, None)])
async def test_with_auth_off_or_no_principal_the_caller_creates_the_job(
    monkeypatch, platform, enabled: bool, caller: AuthContext | None
) -> None:
    _auth(monkeypatch, enabled=enabled, caller=caller)
    jobs, authorize = _Jobs("caller"), _Authorizer()

    assert await _jobs(jobs, authorize).create(_REQUEST) == "caller-job-id"

    assert jobs.created == [("team a", _REQUEST)]
    assert (platform.opened, authorize.checked) == ([], [])


@pytest.mark.parametrize("enabled", [True, False])
async def test_reading_a_job_stays_the_callers(monkeypatch, platform, enabled: bool) -> None:
    """List and get routes, the pending-build lookup and the name-collision read need the caller's Jobs read access."""
    _auth(monkeypatch, enabled=enabled)
    caller, authorize = _Jobs("caller"), _Authorizer()

    job = await _jobs(caller, authorize).get("task-image-build-x-1")

    assert job is not None and job.status == "active"
    assert caller.read == ["task-image-build-x-1"]
    assert (platform.opened, authorize.checked) == ([], [])
