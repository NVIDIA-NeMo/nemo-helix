# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Container image builds of a task revision, under
/apis/evals/v2/workspaces/{workspace}/tasks/{name}/revisions/{revision}/image-builds, and of every member of a
taskset revision, under /apis/evals/v2/workspaces/{workspace}/tasksets/{name}/revisions/{revision}/image-builds."""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Path, status
from nemo_evals.api.dependencies import get_image_build_service, get_taskset_service
from nemo_evals.api.fields import parse_subentity_ref
from nemo_evals.api.service.taskset_service import TasksetService
from nemo_evals.api.v2.tasks import TaskPerms
from nemo_evals.api.v2.tasksets import TasksetPerms
from nemo_evals.authz import scope
from nemo_evals.entities import MAX_NAME_LENGTH, NAME_PATTERN
from nemo_evals.harbor.resolution import map_with_limited_concurrency
from nemo_evals.image_builds.models import ImageBuild, ImageBuildRequest, TasksetMemberImageBuild
from nemo_evals.image_builds.planning import ImagePlanError
from nemo_evals.image_builds.service import (
    ImageBuildForbiddenError,
    ImageBuildJobConflictError,
    ImageBuildService,
    build_read_authorizer,
)
from nemo_evals.revisions import RevisionNotFoundError
from nemo_evals.task_identity import UnsupportedTaskKindError
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.authz import CallerKind, PermissionSet, path_rule, perm
from nemo_helix_plugin.client.errors import NemoHTTPError, PermissionDeniedError
from nemo_helix_plugin.dependencies import RequestAuthorizer, get_request_authorizer
from nemo_helix_plugin.schema import Page, PaginationData

logger = logging.getLogger(__name__)

_BUILDS = "/tasks/{name}/revisions/{revision}/image-builds"
_TASKSET_BUILDS = "/tasksets/{name}/revisions/{revision}/image-builds"

TaskName = Annotated[str, Path(max_length=MAX_NAME_LENGTH, pattern=NAME_PATTERN)]
RevisionSelector = Annotated[
    str, Path(max_length=MAX_NAME_LENGTH, pattern=NAME_PATTERN, description="Revision digest or tag.")
]


class TaskImageBuildPerms(PermissionSet, namespace="evaluator.tasks.image-builds"):
    """Permissions for container image builds of stored tasks."""

    CREATE = perm("Request a container image build of a task revision")
    LIST = perm("List the container image builds of a task revision")
    READ = perm("Read a container image build of a task revision")


router = APIRouter()


@router.post(
    _BUILDS,
    summary="Request Task Image Build",
    response_description="The build started, or the one already running or done",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        status.HTTP_403_FORBIDDEN: {"description": "The caller may not submit container image builds"},
        status.HTTP_404_NOT_FOUND: {"description": "Task or revision not found"},
        status.HTTP_409_CONFLICT: {"description": "The build's Job name is held by another Job"},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "The task's images can't be built"},
    },
)
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[TaskPerms.READ, TaskImageBuildPerms.CREATE])
async def request_task_image_build(
    workspace: str,
    name: TaskName,
    revision: RevisionSelector,
    request: Annotated[ImageBuildRequest | None, Body()] = None,
    service: ImageBuildService = Depends(get_image_build_service),
) -> ImageBuild:
    """Build every container image a Harbor task revision needs.

    Repeating the request while a build is running, or after it succeeded, returns that build.
    After a failed build, it starts the next attempt.
    """
    try:
        build = await service.request_build(workspace, name, revision, request or ImageBuildRequest())
    except RevisionNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except (UnsupportedTaskKindError, ImagePlanError) as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)) from e
    except ImageBuildForbiddenError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e)) from e
    except ImageBuildJobConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except PermissionDeniedError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Could not start the build: {e}") from e
    except NemoHTTPError as e:
        logger.warning("Jobs refused the image build job: %s", e)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Could not start the build: {e}") from e
    if build is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Task not found: {workspace}/{name}")
    return build


@router.get(
    _BUILDS,
    summary="List Task Image Builds",
    response_description="The revision's builds, newest first",
    responses={status.HTTP_404_NOT_FOUND: {"description": "Task or revision not found"}},
)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[TaskPerms.READ, TaskImageBuildPerms.LIST])
async def list_task_image_builds(
    workspace: str,
    name: TaskName,
    revision: RevisionSelector,
    page_params: PageParams = Depends(make_page_dep()),
    service: ImageBuildService = Depends(get_image_build_service),
) -> Page[ImageBuild]:
    """List the container image builds of a task revision."""
    try:
        builds = await service.list_builds(
            workspace, name, revision, page=page_params.page, page_size=page_params.page_size
        )
    except RevisionNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    if builds is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Task not found: {workspace}/{name}")
    return builds


@router.get(
    _BUILDS + "/{build_id}",
    summary="Get Task Image Build",
    response_description="One build and the status of each image",
    responses={status.HTTP_404_NOT_FOUND: {"description": "Task, revision or build not found"}},
)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[TaskPerms.READ, TaskImageBuildPerms.READ])
async def get_task_image_build(
    workspace: str,
    name: TaskName,
    revision: RevisionSelector,
    build_id: str,
    service: ImageBuildService = Depends(get_image_build_service),
) -> ImageBuild:
    """Get one container image build of a task revision."""
    try:
        build = await service.get_build(workspace, name, revision, build_id)
    except RevisionNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    if build is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Image build {build_id} of {workspace}/{name} not found"
        )
    return build


@router.get(
    _TASKSET_BUILDS,
    summary="List Taskset Image Builds",
    response_description="The newest image build of each member, in taskset order",
    responses={status.HTTP_404_NOT_FOUND: {"description": "Taskset or revision not found"}},
)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[TasksetPerms.READ])
async def list_taskset_image_builds(
    workspace: str,
    name: TaskName,
    revision: RevisionSelector,
    page_params: PageParams = Depends(make_page_dep()),
    tasksets: TasksetService = Depends(get_taskset_service),
    service: ImageBuildService = Depends(get_image_build_service),
    authorize: RequestAuthorizer = Depends(get_request_authorizer),
) -> Page[TasksetMemberImageBuild]:
    """List the newest container image build of every member of a taskset revision, one row per member.

    Each row holds the member's newest build for the deployment's default platform, the build a run submit
    takes, re-read at submit time. When every row is `ready`, a submit that follows finds every task's images
    built unless a build has since been deleted or replaced by a newer attempt, such as a rebuild someone else
    requested, which sends that member back to `pending`. Submit still applies its other checks, such as the
    sandbox profile's resource limits. A row whose `unavailable` is null and that showed a build but now shows none, or an older attempt,
    means that build was deleted.

    A member whose builds the caller may not read is marked `forbidden`, and one whose task or task revision
    no longer exists is marked `missing`; neither fails the request.
    """
    try:
        taskset = await tasksets.get_taskset(workspace, name, revision)
    except RevisionNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    if taskset is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Taskset not found: {workspace}/{name}")

    total = len(taskset.tasks)
    start = page_params.offset
    members = [parse_subentity_ref(ref.root, workspace) for ref in taskset.tasks[start : start + page_params.page_size]]
    authorize_reads = build_read_authorizer(authorize)
    rows = await map_with_limited_concurrency(lambda member: service.member_build(*member, authorize_reads), members)
    return Page(
        data=rows,
        pagination=PaginationData(
            page=page_params.page,
            page_size=page_params.page_size,
            current_page_size=len(rows),
            total_pages=-(-total // page_params.page_size),
            total_results=total,
        ),
        sort=None,
        filter=None,
    )
