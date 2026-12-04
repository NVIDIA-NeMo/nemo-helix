# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Give an exchanged task-builder job access to the specific build it was assigned."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from nemo_evals.api.dependencies import _EVALS_SERVICE
from nemo_evals.authz import scope
from nemo_evals.content_hash import DIGEST_PATTERN
from nemo_evals.entities import MAX_NAME_LENGTH, NAME_PATTERN
from nemo_evals.image_builds.models import (
    TASK_IMAGE_BUILD_JOB_SOURCE,
    TERMINAL_BUILD_STATUSES,
    TaskImageBuildEntity,
    build_job_name,
)
from nemo_evals.image_builds.runner import EntityBuildRecords, TaskImageBuildSpec
from nemo_evals.image_builds.runtime import JOB_BUILD_PATH, TaskImageBuildProgress, TaskImageBuildState
from nemo_evals.revisions import RevisionNotFoundError
from nemo_helix_plugin.auth import verified_workload_delegation_id
from nemo_helix_plugin.auth.workload_delegations import WorkloadDelegationStore
from nemo_helix_plugin.authz import CallerKind, path_rule
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.client_provider import get_async_nemo_client
from nemo_helix_plugin.entities import EntityClient, EntityConflictError, EntityNotFoundError
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.jobs.client import AsyncJobsClient

router = APIRouter()


def _denied() -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This job is not assigned to the image build.")


async def _authorized_records(
    request: Request,
    workspace: str,
    task: Annotated[str, Path(max_length=MAX_NAME_LENGTH, pattern=NAME_PATTERN)],
    revision_digest: Annotated[str, Path(pattern=DIGEST_PATTERN)],
    attempt: Annotated[int, Path(ge=1)],
) -> AsyncIterator[EntityBuildRecords]:
    delegation_id = verified_workload_delegation_id(request)
    if delegation_id is None:
        raise _denied()
    spec = TaskImageBuildSpec(workspace=workspace, task=task, revision_digest=revision_digest, attempt=attempt)
    expected_job = build_job_name(f"{workspace}/{task}", revision_digest, attempt)
    async with get_async_nemo_client(as_service=_EVALS_SERVICE, internal=True) as client:
        entities = EntityClient(AsyncEntitiesClient.from_client(client))
        delegation = await WorkloadDelegationStore(entities).get_by_id(delegation_id)
        if (
            delegation is None
            or not delegation.is_active()
            or delegation.workload_kind != "job"
            or delegation.workload_workspace != workspace
            or delegation.job_id != expected_job
            or delegation.attempt_id is None
            or delegation.auth_context.principal_id != f"service:{_EVALS_SERVICE}"
            or delegation.auth_context.principal_on_behalf_of is None
        ):
            raise _denied()

        jobs = AsyncJobsClient.from_client(client)
        try:
            job = (await jobs.get_job(workspace=workspace, name=expected_job)).data()
        except NotFoundError as exc:
            raise _denied() from exc
        if (
            job.attempt_id != delegation.attempt_id
            or job.source != TASK_IMAGE_BUILD_JOB_SOURCE
            or job.spec != spec.model_dump(mode="json")
        ):
            raise _denied()

        try:
            yield EntityBuildRecords(entities, spec)
        except (EntityNotFoundError, RevisionNotFoundError) as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Image build or revision not found."
            ) from exc
        except EntityConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Image build changed.") from exc


@router.get(JOB_BUILD_PATH, include_in_schema=False)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[])
async def load_build(records: Annotated[EntityBuildRecords, Depends(_authorized_records)]) -> TaskImageBuildState:
    build, revision = await records.load()
    return TaskImageBuildState(build=build, revision=revision)


@router.put(JOB_BUILD_PATH, include_in_schema=False)
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[])
async def save_build(
    progress: TaskImageBuildProgress,
    records: Annotated[EntityBuildRecords, Depends(_authorized_records)],
) -> TaskImageBuildEntity:
    build, _ = await records.load()
    if build.db_version != progress.version or build.status in TERMINAL_BUILD_STATUSES:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Image build changed.")
    build.status = progress.status
    build.images = progress.images
    build.error = progress.error
    return await records.save(build)
