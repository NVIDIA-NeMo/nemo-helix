# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Only the job assigned by Evals can read or update its image build."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_evals.api.v2 import job_runtime
from nemo_evals.entities import TaskEntity
from nemo_evals.image_builds.models import (
    TASK_IMAGE_BUILD_JOB_SOURCE,
    TaskImageBuildEntity,
    build_entity_name,
    build_job_name,
)
from nemo_evals.image_builds.runner import TaskImageBuildSpec
from nemo_evals.image_builds.runtime import RuntimeBuildRecords
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.auth.workload_delegations import SYSTEM_WORKSPACE, WorkloadDelegationEntity
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import ConflictError


class RuntimeFixture(NamedTuple):
    client: TestClient
    path: str
    token: Mock
    grant: WorkloadDelegationEntity
    job: SimpleNamespace
    spec: TaskImageBuildSpec


@pytest.fixture
async def runtime(entity_store, store_task, monkeypatch) -> RuntimeFixture:
    digest = await store_task()
    head = await entity_store.get(TaskEntity, name="sort-task", workspace="default")
    job_name = build_job_name("default/sort-task", digest, 1)
    build = TaskImageBuildEntity(
        name=build_entity_name(digest, 1),
        workspace="default",
        task="default/sort-task",
        revision_digest=digest,
        attempt=1,
        job=job_name,
        allowed_registries=["docker.io"],
    )
    build._parent = head.id
    await entity_store.create(build)
    grant = await entity_store.create(
        WorkloadDelegationEntity(
            workspace=SYSTEM_WORKSPACE,
            name="build-grant",
            workload_audience="nemo-helix",
            workload_kind="job",
            workload_subject="system:serviceaccount:default:nemo-helix-jobs",
            workload_workspace="default",
            job_id=job_name,
            attempt_id="current-attempt",
            auth_context=AuthContext(principal_id="service:evals", principal_on_behalf_of="user:alice"),
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
        )
    )
    spec = TaskImageBuildSpec(workspace="default", task="sort-task", revision_digest=digest, attempt=1)
    job = SimpleNamespace(attempt_id="current-attempt", source=TASK_IMAGE_BUILD_JOB_SOURCE, spec=spec.model_dump())

    @asynccontextmanager
    async def service_client(*, as_service: str, internal: bool):
        assert (as_service, internal) == ("evals", True)
        yield Mock()

    token = Mock(return_value=grant.id)
    monkeypatch.setattr(job_runtime, "verified_workload_delegation_id", token)
    monkeypatch.setattr(job_runtime, "get_async_nemo_client", service_client)
    monkeypatch.setattr(job_runtime, "EntityClient", Mock(return_value=entity_store))
    monkeypatch.setattr(job_runtime, "AsyncEntitiesClient", Mock())
    monkeypatch.setattr(
        job_runtime.AsyncJobsClient,
        "from_client",
        Mock(return_value=Mock(get_job=AsyncMock(return_value=Mock(data=Mock(return_value=job))))),
    )

    app = FastAPI()
    app.include_router(job_runtime.router, prefix="/apis/evals/v2/workspaces/{workspace}")
    path = f"/apis/evals/v2/workspaces/default/job-runtime/tasks/sort-task/revisions/{digest}/image-builds/1"
    return RuntimeFixture(TestClient(app), path, token, grant, job, spec)


async def test_assigned_job_can_read_and_record_progress(runtime: RuntimeFixture) -> None:
    transport = httpx.ASGITransport(app=runtime.client.app)
    async with httpx.AsyncClient(transport=transport) as http:
        records = RuntimeBuildRecords(AsyncNemoClient(base_url="http://testserver", http_client=http), runtime.spec)
        build, revision = await records.load()
        assert revision.content_hash == build.revision_digest
        build.status = "running"
        update = await records.save(build)
        assert update.status == "running"
        assert update.allowed_registries == ["docker.io"]
        assert update.db_version == build.db_version + 1
        with pytest.raises(ConflictError):
            await records.save(build)

    progress = {"version": update.db_version, "status": "running", "images": [], "allowed_registries": []}
    assert runtime.client.put(runtime.path, json=progress).status_code == 422


@pytest.mark.parametrize("credential", ["direct", "sibling", "forged-source", "old-attempt", "expired"])
async def test_other_credentials_cannot_read_or_update(runtime: RuntimeFixture, entity_store, credential: str) -> None:
    match credential:
        case "direct":
            runtime.token.return_value = None
        case "sibling":
            runtime.grant.job_id = "another-job"
        case "forged-source":
            runtime.grant.auth_context.principal_id = "user:alice"
        case "old-attempt":
            runtime.job.attempt_id = "different-attempt"
        case "expired":
            runtime.grant.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await entity_store.update(runtime.grant)

    assert runtime.client.get(runtime.path).status_code == 403
    assert runtime.client.put(runtime.path, json={"version": 0, "status": "failed", "images": []}).status_code == 403
