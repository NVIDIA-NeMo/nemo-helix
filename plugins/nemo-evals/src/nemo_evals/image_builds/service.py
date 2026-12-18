# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Requesting and reading image builds of a task revision."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol
from urllib.parse import quote

from fastapi import HTTPException, status
from nemo_evals.api.task_definitions.harbor import HarborTaskDefinition
from nemo_evals.entities import TaskEntity, TaskRevisionEntity
from nemo_evals.gateway.tokens import EVALS_SERVICE
from nemo_evals.image_builds.models import (
    ImageBuild,
    ImageBuildRequest,
    ImageBuildSummary,
    TaskImageBuildEntity,
    TasksetMemberImageBuild,
    build_entity_name,
    build_job_name,
)
from nemo_evals.image_builds.planning import parse_task_config
from nemo_evals.image_builds.runner import JOB_BINDING_TIMEOUT_SECONDS, TaskImageBuildSpec
from nemo_evals.jobs.task_image_build import task_image_build_job_request
from nemo_evals.revisions import RevisionNotFoundError, get_revision
from nemo_evals.task_identity import UnsupportedTaskKindError
from nemo_helix_plugin.auth import current_auth_context, platform_auth_enabled
from nemo_helix_plugin.client.errors import (
    ConflictError,
    InternalServerError,
    NemoClientError,
    NemoTransportError,
    NotFoundError,
    PermissionDeniedError,
)
from nemo_helix_plugin.client_provider import get_async_nemo_client
from nemo_helix_plugin.dependencies import RequestAuthorizer
from nemo_helix_plugin.entities import EntityClient, ListResponse, PaginationInfo
from nemo_helix_plugin.entity_client import NemoEntityConflictError, NemoEntityNotFoundError
from nemo_helix_plugin.filter_ops import ComparisonOperation, FilterOperator, LogicalOperation
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest
from nemo_helix_plugin.schema import Page, PaginationData

logger = logging.getLogger(__name__)

_ENDED_JOB_STATUSES = frozenset({"completed", "error", "cancelled"})
#: Builds read per page when looking one up.
_LOOKUP_PAGE_SIZE = 100


class ImageBuildJobConflictError(Exception):
    """The build's Job name is held by a Job that runs something else."""


class ImageBuildForbiddenError(Exception):
    """The caller may not submit container image builds in the workspace."""


#: Raises :class:`ImageBuildForbiddenError` unless the caller may submit Builder builds in the workspace.
AuthorizeBuilds = Callable[[str], Awaitable[None]]


async def _require(authorize: RequestAuthorizer, path: str, denied: str) -> None:
    """``POST path`` with the caller's own credentials, or :class:`ImageBuildForbiddenError` with ``denied`` on 403.

    Any other error, a PDP failure included, propagates as it is.
    """
    try:
        await authorize("POST", path)
    except HTTPException as e:
        if e.status_code != status.HTTP_403_FORBIDDEN:
            raise
        raise ImageBuildForbiddenError(denied) from e


def builder_authorizer(authorize: RequestAuthorizer) -> AuthorizeBuilds:
    """Check the caller may submit Builder builds in a workspace.

    Builder admits the task-builder Job on evals' own permissions, so the caller's permission to build is checked here.
    """

    async def authorize_builds(build_workspace: str) -> None:
        await _require(
            authorize,
            f"/apis/builder/v2/workspaces/{quote(build_workspace, safe='')}/builds",
            f"You may not submit container image builds in workspace {build_workspace}",
        )

    return authorize_builds


#: Raises :class:`ImageBuildForbiddenError` unless the caller may read a task revision's image builds.
AuthorizeBuildReads = Callable[[str, str, str], Awaitable[None]]


def build_read_authorizer(authorize: RequestAuthorizer) -> AuthorizeBuildReads:
    """Check the caller may list a task revision's image builds, as the per-task route would."""

    async def authorize_build_reads(workspace: str, name: str, revision: str) -> None:
        ws, task, rev = (quote(part, safe="") for part in (workspace, name, revision))
        try:
            await authorize("GET", f"/apis/evals/v2/workspaces/{ws}/tasks/{task}/revisions/{rev}/image-builds")
        except HTTPException as e:
            if e.status_code != status.HTTP_403_FORBIDDEN:
                raise
            raise ImageBuildForbiddenError(f"You may not read image builds of {workspace}/{name}") from e

    return authorize_build_reads


@dataclass(frozen=True)
class BuildJob:
    id: str
    status: str
    custom_fields: dict | None


class BuildJobs(Protocol):
    """The Jobs operations an image build request needs."""

    async def create(self, request: CreateHelixJobRequest) -> str: ...

    async def get(self, name: str) -> BuildJob | None: ...


class ImageBuildJobs(BuildJobs, Protocol):
    async def cancel(self, job_id: str) -> None: ...


class JobsServiceBuildJobs:
    """:class:`BuildJobs` over the Jobs service, acting as the request's caller."""

    def __init__(self, jobs: AsyncJobsClient, *, workspace: str) -> None:
        self._jobs = jobs
        self._workspace = workspace

    async def create(self, request: CreateHelixJobRequest) -> str:
        return (await self._jobs.create_job(workspace=self._workspace, body=request)).data().id

    async def get(self, name: str) -> BuildJob | None:
        try:
            job = (await self._jobs.get_job(workspace=self._workspace, name=name)).data()
        except NotFoundError:
            return None
        return BuildJob(id=job.id, status=job.status.value, custom_fields=job.custom_fields)

    async def cancel(self, job_id: str) -> None:
        try:
            await self._jobs.cancel_job(workspace=self._workspace, name=job_id)
        except NotFoundError:
            pass


class CallerScopedBuildJobs(JobsServiceBuildJobs):
    """Standalone image builds: check the caller's Jobs scopes, then create as ``service:evals`` for the caller.

    Only a service acting for a user may attach a grant to a Job, so with auth on the build Job is created by
    ``service:evals`` for the caller's full principal (a member only through a group can still create). Jobs then checks
    the caller's ``jobs.create`` permission but not the scopes of the caller's token, so this checks them first, with the
    request's authorizer. With auth off, or with no request principal, the caller creates the Job, as before: Jobs
    ignores a grant then. ``get`` stays the caller's.
    """

    def __init__(self, jobs: AsyncJobsClient, *, workspace: str, authorize: RequestAuthorizer) -> None:
        super().__init__(jobs, workspace=workspace)
        self._authorize = authorize

    async def create(self, request: CreateHelixJobRequest) -> str:
        caller = current_auth_context()
        if not platform_auth_enabled() or caller is None:
            return await super().create(request)
        await _require(
            self._authorize,
            f"/apis/jobs/v2/workspaces/{quote(self._workspace, safe='')}/jobs",
            f"You may not create Jobs in workspace {self._workspace}",
        )
        async with get_async_nemo_client(
            as_service=EVALS_SERVICE, internal=True, on_behalf_of=caller.to_principal()
        ) as client:
            response = await AsyncJobsClient.from_client(client).create_job(workspace=self._workspace, body=request)
            return response.data().id


class ImageBuildService:
    """Image builds of task revisions, stored under the task and keyed by revision digest.

    Revisions with the same contents share builds: their images are the same.
    """

    def __init__(
        self,
        entity_client: EntityClient,
        jobs: ImageBuildJobs,
        authorize_builds: AuthorizeBuilds,
        *,
        job_profile: str = "default",
    ) -> None:
        self.entity_client = entity_client
        self.jobs = jobs
        self.authorize_builds = authorize_builds
        self.job_profile = job_profile

    async def request_build(
        self, workspace: str, name: str, revision: str, request: ImageBuildRequest
    ) -> ImageBuild | None:
        """Start a build of a revision, or return the one already running or done.

        A new attempt starts only when none for the requested platform is pending, running or ready. Returns
        ``None`` when the task doesn't exist.

        Raises:
            RevisionNotFoundError: ``revision`` names no revision of the task.
            UnsupportedTaskKindError: The task isn't a Harbor task.
            ImagePlanError: The task's configuration can't be built at all.
            ImageBuildJobConflictError: The build's Job name is held by another Job.
            ImageBuildForbiddenError: The caller may not submit Builder builds in the workspace.
        """
        found = await self._revision(workspace, name, revision)
        if found is None:
            return None
        await self.authorize_builds(workspace)
        head, task_revision = found
        if not isinstance(task_revision.spec, HarborTaskDefinition):
            raise UnsupportedTaskKindError(
                f"Task {workspace}/{name} is not a Harbor task; only Harbor tasks have images"
            )
        parse_task_config(task_revision.spec.config)

        first_page = await self._page(head, task_revision.content_hash, 1)
        latest = first_page.data[0] if first_page.data else None
        # Another platform's build is no answer to this request, so only builds for this one are reused.
        newest = await self._newest_for(head, task_revision.content_hash, request.platform)
        if newest is not None and newest.status == "ready" and not request.rebuild:
            return ImageBuild.from_entity(newest)
        if newest is not None and newest.status not in ("ready", "failed"):
            job = await self.jobs.get(newest.job)
            if newest.job_id and job is not None and job.id != newest.job_id:
                raise ImageBuildJobConflictError(f"Job {newest.job} no longer belongs to this build")
            if (
                newest.job_id is None
                and job is not None
                and job.status not in _ENDED_JOB_STATUSES
                and newest.created_at is not None
                and datetime.now(timezone.utc) >= newest.created_at + timedelta(seconds=JOB_BINDING_TIMEOUT_SECONDS)
            ):
                # Cancellation is best effort. Retire an unbound attempt after its
                # binding window, without adopting or modifying the Job under its name.
                newest = await self._fail_abandoned(newest, "binding timed out")
            elif job is None and newest.job_id:
                newest = await self._fail_abandoned(newest, "deleted")
            elif job is None or job.status not in _ENDED_JOB_STATUSES:
                newest = await self._ensure_job(newest)
                return ImageBuild.from_entity(newest)
            else:
                newest = await self._fail_abandoned(newest, job.status)
            if newest.status != "failed":
                return ImageBuild.from_entity(newest)

        attempt = 1 if latest is None else latest.attempt + 1
        task = f"{workspace}/{name}"
        build = TaskImageBuildEntity(
            name=build_entity_name(task_revision.content_hash, attempt),
            workspace=workspace,
            project=head.project,
            task=task,
            revision_digest=task_revision.content_hash,
            attempt=attempt,
            job=build_job_name(task, task_revision.content_hash, attempt),
            allowed_registries=request.allowed_registries,
            platform=request.platform,
            rebuild=request.rebuild,
        )
        build._parent = head.id
        try:
            build = await self.entity_client.create(build)
        except NemoEntityConflictError:
            build = await self.entity_client.get(
                TaskImageBuildEntity, name=build.name, workspace=workspace, parent=head.id
            )
            if build.platform != request.platform:
                raise ImageBuildJobConflictError(
                    f"attempt {attempt} of this revision was just started for another platform; request again"
                )
        build = await self._ensure_job(build)
        return ImageBuild.from_entity(build)

    async def list_builds(
        self, workspace: str, name: str, revision: str, *, page: int = 1, page_size: int = 100
    ) -> Page[ImageBuild] | None:
        """A revision's builds, newest first; ``None`` when the task doesn't exist."""
        found = await self._revision(workspace, name, revision)
        if found is None:
            return None
        head, task_revision = found
        result = await self.entity_client.list(
            TaskImageBuildEntity,
            workspace=workspace,
            filter_operation=_builds_of(head, task_revision.content_hash),
            sort="-created_at",
            page=page,
            page_size=page_size,
        )
        data = [ImageBuild.from_entity(build) for build in result.data]
        return Page(data=data, pagination=_pagination(result.pagination, len(data)), sort=None, filter=None)

    async def get_build(self, workspace: str, name: str, revision: str, build_id: str) -> ImageBuild | None:
        """One build of a revision; ``None`` when the task or build doesn't exist."""
        found = await self._revision(workspace, name, revision)
        if found is None or not build_id.isdigit():
            return None
        head, task_revision = found
        try:
            build = await self.entity_client.get(
                TaskImageBuildEntity,
                name=build_entity_name(task_revision.content_hash, int(build_id)),
                workspace=workspace,
                parent=head.id,
            )
        except NemoEntityNotFoundError:
            return None
        return ImageBuild.from_entity(build)

    async def _revision(self, workspace: str, name: str, revision: str) -> tuple[TaskEntity, TaskRevisionEntity] | None:
        try:
            head = await self.entity_client.get(TaskEntity, name=name, workspace=workspace)
        except NemoEntityNotFoundError:
            return None
        return head, await get_revision(self.entity_client, TaskRevisionEntity, head, revision)

    async def newest_build(
        self, workspace: str, name: str, revision: str, *, platform: str | None = None
    ) -> ImageBuild | None:
        """The revision's newest build for ``platform``, or for the deployment's default when None.

        Raises:
            NemoEntityNotFoundError: The task doesn't exist.
            RevisionNotFoundError: ``revision`` names no revision of the task.
        """
        head = await self.entity_client.get(TaskEntity, name=name, workspace=workspace)
        task_revision = await get_revision(self.entity_client, TaskRevisionEntity, head, revision)
        newest = await self._newest_for(head, task_revision.content_hash, platform)
        return None if newest is None else ImageBuild.from_entity(newest)

    async def member_build(
        self, workspace: str, name: str, revision: str, authorize_reads: AuthorizeBuildReads
    ) -> TasksetMemberImageBuild:
        """A taskset member's newest build for the deployment's default platform, the one a run submit takes."""
        member = TasksetMemberImageBuild(task=f"{workspace}/{name}", revision=revision)
        try:
            await authorize_reads(workspace, name, revision)
        except ImageBuildForbiddenError:
            return member.model_copy(update={"unavailable": "forbidden"})
        try:
            build = await self.newest_build(workspace, name, revision)
        except (NemoEntityNotFoundError, RevisionNotFoundError):
            return member.model_copy(update={"unavailable": "missing"})
        except PermissionDeniedError:
            return member.model_copy(update={"unavailable": "forbidden"})
        if build is None:
            return member
        return member.model_copy(
            update={"build": ImageBuildSummary(id=build.id, status=build.status, error=build.error)}
        )

    async def _newest_for(
        self, head: TaskEntity, revision_digest: str, platform: str | None
    ) -> TaskImageBuildEntity | None:
        """The task's newest build of these contents for ``platform``, reading pages until one turns up."""
        page = 1
        while True:
            result = await self._page(head, revision_digest, page)
            found = next((build for build in result.data if build.platform == platform), None)
            if found is not None or page >= result.pagination.total_pages:
                return found
            page += 1

    async def _page(self, head: TaskEntity, revision_digest: str, page: int) -> ListResponse[TaskImageBuildEntity]:
        """One page of the task's builds of these contents, newest first."""
        return await self.entity_client.list(
            TaskImageBuildEntity,
            workspace=head.workspace,
            filter_operation=_builds_of(head, revision_digest),
            sort="-created_at",
            page=page,
            page_size=_LOOKUP_PAGE_SIZE,
        )

    async def _fail_abandoned(self, build: TaskImageBuildEntity, job_status: str) -> TaskImageBuildEntity:
        """Fail a build whose Job ended without recording a result, unless it just recorded one."""
        build.status = "failed"
        build.error = f"task-builder job {build.job} ended ({job_status}) without a result"
        try:
            return await self.entity_client.update(build)
        except NemoEntityConflictError:
            return await self.entity_client.get(
                TaskImageBuildEntity, name=build.name, workspace=build.workspace, parent=build.parent
            )

    async def _ensure_job(self, build: TaskImageBuildEntity) -> TaskImageBuildEntity:
        """Bind only a successfully created Job; names and custom fields do not establish ownership."""
        if build.job_id:
            existing = await self.jobs.get(build.job)
            if existing is None or existing.id != build.job_id:
                raise ImageBuildJobConflictError(f"Job {build.job} no longer belongs to this build")
            return build
        workspace, _, task = build.task.partition("/")
        spec = TaskImageBuildSpec(
            workspace=workspace, task=task, revision_digest=build.revision_digest, attempt=build.attempt
        )
        try:
            job_id = await self.jobs.create(
                task_image_build_job_request(spec, name=build.job, record_id=build.id, profile=self.job_profile)
            )
        except ConflictError:
            # A concurrent request may have completed the trusted binding.
            current = await self.entity_client.get(
                TaskImageBuildEntity, name=build.name, workspace=build.workspace, parent=build.parent
            )
            if current.job_id:
                return await self._ensure_job(current)
            raise ImageBuildJobConflictError(f"Job {build.job} exists without a trusted build binding") from None
        try:
            for attempt in range(3):
                build.job_id = job_id
                try:
                    build = await self.entity_client.update(build)
                    break
                except (NemoEntityConflictError, NemoTransportError, InternalServerError):
                    # Only this request knows the ID returned by successful creation.
                    # Reload by entity ID so a recreated build cannot inherit its Job.
                    current = await self.entity_client.get_by_id(TaskImageBuildEntity, build.id)
                    existing = await self.jobs.get(build.job)
                    if (
                        existing is None
                        or existing.id != job_id
                        or current.job != build.job
                        or current.job_id not in (None, job_id)
                    ):
                        raise ImageBuildJobConflictError(f"Job {build.job} no longer belongs to this build") from None
                    if current.job_id == job_id:
                        # The write committed but its response may have been lost.
                        return current
                    if attempt == 2:
                        raise
                    build = current
        except Exception:
            # Compensate only for the Job successfully created by this request,
            # even if readback failed or its name is now held by a replacement.
            try:
                await self.jobs.cancel(job_id)
            except NemoClientError:
                logger.exception("Could not cancel Job %s after its build binding failed", job_id)
            raise
        logger.info("Started image build %s of %s as job %s", build.name, build.task, build.job)
        return build


def _builds_of(head: TaskEntity, revision_digest: str) -> LogicalOperation:
    """The task's builds of the contents with ``revision_digest``."""
    return LogicalOperation(
        operator=FilterOperator.AND,
        operations=[
            ComparisonOperation(field="parent", operator=FilterOperator.EQ, value=head.id),
            ComparisonOperation(field="data.revision_digest", operator=FilterOperator.EQ, value=revision_digest),
        ],
    )


def _pagination(src: PaginationInfo, current_page_size: int) -> PaginationData:
    return PaginationData(
        page=src.page,
        page_size=src.page_size,
        current_page_size=current_page_size,
        total_pages=src.total_pages,
        total_results=src.total_results,
    )
