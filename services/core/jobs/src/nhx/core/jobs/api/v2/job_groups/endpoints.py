# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Accept JobGroup submissions and record controller actions."""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, status
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.entities.base import ID_PATTERN
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.jobs.group_types import (
    CreateJobGroupMemberRequest,
    JobGroupMemberChange,
    JobGroupMembersUpdateResponse,
)
from nemo_helix_plugin.jobs.types import HelixJobListSortField
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nemo_helix_plugin.workspaces.client import AsyncWorkspacesClient
from nhx.common.api.common import Page, PaginationData
from nhx.common.api.filter import ComparisonOperation, FilterOperator
from nhx.common.auth import AuthClient, AuthContext, get_auth_client
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.entities import ALL_WORKSPACES
from nhx.common.entities.client import EntityClient, EntityConflictError, EntityNotFoundError, EntityValidationError
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.common.service.dependencies import get_nemo_client
from nhx.core.jobs.api.dependencies import dep_dispatcher, require_jobs_service
from nhx.core.jobs.api.v2.jobs.endpoints import (
    _format_create_job_conflict,
    configured_subprocess_translation_profiles,
    require_delegated_create_permission,
    translate_cpu_container_steps_to_subprocess,
    validate_job_spec,
)
from nhx.core.jobs.api.v2.jobs.schemas import HelixJobResponse, get_model_id
from nhx.core.jobs.app import job_groups as group_operations
from nhx.core.jobs.app.dispatcher import (
    JobDispatcher,
    JobOutputLocationError,
    JobSecretValidationError,
    PauseTTLLimitError,
    authorize_job_secrets,
    create_platform_job_response,
    generate_job_name,
)
from nhx.core.jobs.config import profiles
from nhx.core.jobs.entities import HelixJob
from nhx.core.jobs.job_groups import (
    MAX_JOB_GROUP_MEMBERS,
    MAX_JOB_GROUP_SUBMISSION_BYTES,
    CreateJobGroupRequest,
    HelixJobGroup,
    JobGroupControllerState,
    JobGroupMemberResponse,
    JobGroupMemberState,
    JobGroupResponse,
    JobGroupStatus,
    JobGroupSubmission,
    JobGroupTransitionError,
    UpdateJobGroupRequest,
    group_member_job_name,
    log_unreadable_job_group,
)

router = APIRouter(prefix="/v2/workspaces/{workspace}/job-groups")
PageNumber = Annotated[int, Query(ge=1)]
PageSize = Annotated[int, Query(ge=1, le=100)]


def get_job_group_store(
    client: Annotated[AsyncNemoClient, Depends(get_nemo_client)],
    auth: Annotated[AuthClient, Depends(get_auth_client)],
) -> EntityClient:
    principal = auth.principal.effective_principal
    caller = principal if principal.id and principal.caller_kind != "service_principal" else None
    jobs_client = get_async_nemo_client(
        as_service="jobs",
        internal=True,
        on_behalf_of=caller,
        http_client=client.http_client,
    )
    return EntityClient(AsyncEntitiesClient.from_client(jobs_client))


Store = Annotated[EntityClient, Depends(get_job_group_store)]


def require_wildcard_permission(permission: str) -> Callable[[str, AuthClient], Awaitable[None]]:
    async def check(workspace: str, auth: Annotated[AuthClient, Depends(get_auth_client)]) -> None:
        # The middleware authorizes named workspaces and leaves wildcard reads to the handler.
        if workspace != ALL_WORKSPACES or not auth.auth_enabled:
            return
        if auth.principal.on_behalf_of:
            allowed = await auth.check_permissions(workspace, subject=[permission])
        else:
            allowed = await auth.check_permissions(workspace, actor=[permission])
        if not allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail=f"Permission {permission} required")

    return check


def conflict(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, detail=detail)


def require_open(group: HelixJobGroup) -> None:
    if group.controller_state.status == JobGroupStatus.DELETION_PENDING:
        raise conflict("JobGroup deletion is pending")


@contextmanager
def group_operation_errors() -> Iterator[None]:
    try:
        yield
    except EntityNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="JobGroup not found") from exc
    except (EntityConflictError, JobGroupTransitionError) as exc:
        raise conflict(str(exc)) from exc


async def find_group(store: EntityClient, workspace: str, identifier: str) -> HelixJobGroup:
    with group_operation_errors():
        return await group_operations.find_group(store, workspace, identifier)


async def group_mutation_response(
    store: EntityClient, workspace: str, identifier: str, change: Callable[[HelixJobGroup], bool]
) -> JobGroupResponse:
    with group_operation_errors():
        return JobGroupResponse.from_entity(await group_operations.mutate_group(store, workspace, identifier, change))


@router.put("/{identifier}/admissions/{attempt}", dependencies=[Depends(require_jobs_service)])
async def admit_job_group_attempt(workspace: str, identifier: str, attempt: str, store: Store) -> None:
    """Hold a group slot, or return 409 so the scheduler waits."""
    try:
        await group_operations.admit_attempt(store, workspace, identifier, attempt)
    except (EntityNotFoundError, EntityConflictError, JobGroupTransitionError) as exc:
        raise conflict(str(exc)) from exc


@router.patch("/{identifier}/members", dependencies=[Depends(require_jobs_service)])
async def update_job_group_members(
    workspace: str, identifier: str, changes: list[JobGroupMemberChange], store: Store
) -> JobGroupMembersUpdateResponse:
    """Apply a controller's ordered reports to the latest group, with per-report refusals."""
    with group_operation_errors():
        return await group_operations.report_members(store, workspace, identifier, changes)


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_job_group(
    workspace: Annotated[str, Path(pattern=ID_PATTERN)],
    request: CreateJobGroupRequest,
    store: Store,
    auth: Annotated[AuthClient, Depends(get_auth_client)],
    client: Annotated[AsyncNemoClient, Depends(get_nemo_client)],
) -> JobGroupResponse:
    """Save a JobGroup submission for the controller."""
    template = translate_cpu_container_steps_to_subprocess(
        request.template, configured_subprocess_translation_profiles()
    )
    validate_job_spec(template, profiles)
    # Check the template's Secrets as the submitter and record their IDs. The controller creates the members later,
    # on the submitter's behalf, and they keep these Secrets.
    try:
        await authorize_job_secrets(
            template,
            workspace,
            secrets=AsyncSecretsClient.from_client(client),
            files=AsyncFilesClient.from_client(client),
        )
    except JobSecretValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    submission = JobGroupSubmission(
        source=request.source,
        template=template,
        spec=request.spec,
        members=request.members,
        max_concurrent_jobs=request.max_concurrent_jobs,
        fail_fast=request.fail_fast,
        default_timeout_seconds=request.default_timeout_seconds,
    )
    if len(submission.model_dump_json().encode("utf-8")) > MAX_JOB_GROUP_SUBMISSION_BYTES:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="The serialized JobGroup submission must be at most 2 MiB.",
        )

    group = (
        HelixJobGroup(
            workspace=workspace,
            name=request.name or generate_job_name(request.source, get_model_id("jobgroup")[-8:]),
            project=request.project,
            description=request.description,
            custom_fields=request.custom_fields,
            ownership=request.ownership,
            submission=submission,
            controller_state=JobGroupControllerState(),
        )
        .with_auth_context(AuthContext.from_principal(auth.principal))
        .with_recorded_secret_ids()
    )
    try:
        return JobGroupResponse.from_entity(await store.create(group))
    except EntityConflictError as exc:
        raise conflict("A JobGroup with this name already exists") from exc
    except EntityValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.get("", response_model_exclude_unset=True)
async def list_job_groups(
    workspace: str,
    store: Store,
    auth: Annotated[AuthClient, Depends(get_auth_client)],
    client: Annotated[AsyncNemoClient, Depends(get_nemo_client)],
    page: PageNumber = 1,
    page_size: PageSize = 10,
    sort: HelixJobListSortField = HelixJobListSortField.CREATED_AT_DESC,
) -> Page[JobGroupResponse]:
    """List JobGroups and their current progress."""
    match sort:
        case HelixJobListSortField.SOURCE_ASC:
            sort_field = "submission.source"
        case HelixJobListSortField.SOURCE_DESC:
            sort_field = "-submission.source"
        case _:
            sort_field = sort.value
    workspace_filter = None
    if workspace == ALL_WORKSPACES and auth.auth_enabled:
        # Discover candidates as the Jobs service, then check grants for the caller.
        service_client = get_async_nemo_client(as_service="jobs", internal=True, http_client=client.http_client)
        workspaces = AsyncWorkspacesClient.from_client(service_client)
        candidates = {item.name async for item in (await workspaces.list_workspaces(query_params={"page_size": 100}))}
        if auth.principal.on_behalf_of:
            allowed = await auth.filter_workspaces(candidates, subject=["jobs.list"])
        else:
            allowed = await auth.filter_workspaces(candidates, actor=["jobs.list"])
        if not allowed:
            return Page(
                data=[],
                pagination=PaginationData(
                    page=page, page_size=page_size, current_page_size=0, total_pages=0, total_results=0
                ),
                sort=sort,
            )
        workspace_filter = ComparisonOperation(field="workspace", operator=FilterOperator.IN, value=sorted(allowed))

    groups = await store.list(
        HelixJobGroup,
        workspace=workspace,
        filter_operation=workspace_filter,
        page=page,
        page_size=page_size,
        sort=sort_field,
        on_decode_error=log_unreadable_job_group,
    )
    return Page(
        data=[JobGroupResponse.from_entity(group) for group in groups.data],
        pagination=PaginationData(**groups.pagination.model_dump()),
        sort=sort,
    )


@router.get("/{identifier}", dependencies=[Depends(require_wildcard_permission("jobs.read"))])
async def get_job_group(workspace: str, identifier: str, store: Store) -> JobGroupResponse:
    """Get a JobGroup by name or ID."""
    group = await find_group(store, workspace, identifier)
    require_open(group)
    return JobGroupResponse.from_entity(group)


def member_response(index: int, member: JobGroupMemberState) -> JobGroupMemberResponse:
    return JobGroupMemberResponse(
        index=index,
        job_id=member.job_id,
        attempt_id=member.attempt_id,
        status=HelixJobStatus(member.outcome.value) if member.outcome is not None else HelixJobStatus.PENDING,
        reason=member.reason,
    )


@router.get(
    "/{identifier}/members",
    dependencies=[Depends(require_wildcard_permission("jobs.read"))],
    response_model_exclude_unset=True,
)
async def list_job_group_members(
    workspace: str,
    identifier: str,
    store: Store,
    page: PageNumber = 1,
    page_size: PageSize = 10,
) -> Page[JobGroupMemberResponse]:
    """List submitted members and their recorded group outcomes.

    Status stays pending until the group records an outcome. Fetch the member's
    Attempt for live execution status when an Attempt ID is available.
    """
    group = await find_group(store, workspace, identifier)
    require_open(group)
    offset = (page - 1) * page_size
    total = len(group.submission.members)
    data = [
        member_response(index, group.member_state(index)) for index in range(offset, min(total, offset + page_size))
    ]
    return Page(
        data=data,
        pagination=PaginationData(
            page=page,
            page_size=page_size,
            current_page_size=len(data),
            total_pages=(total + page_size - 1) // page_size,
            total_results=total,
        ),
    )


def member_auth_context(body: CreateJobGroupMemberRequest, auth: AuthClient) -> AuthContext:
    """Retain the original quota actor, but bind runtime authority to the request.

    Account IDs, aliases and email become signed workload claims (and legacy
    runtime headers). None may come from saved provenance, including metadata
    for the non-effective actor. Only its ID is retained for quota accounting.
    """
    saved = body.submitter
    effective_id = saved.principal_on_behalf_of or saved.principal_id
    if auth.auth_enabled and effective_id != auth.principal.effective_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Submitter must match the authenticated delegation.")
    if not auth.auth_enabled:
        # Local mode has no authenticated metadata; retain identity without grants.
        return AuthContext(principal_id=saved.principal_id, principal_on_behalf_of=saved.principal_on_behalf_of)
    principal = auth.principal.effective_principal
    if saved.principal_on_behalf_of:
        return AuthContext(
            principal_id=saved.principal_id,
            principal_on_behalf_of=principal.id,
            principal_on_behalf_of_account_id=principal.account_id,
            principal_on_behalf_of_email=principal.email,
            principal_on_behalf_of_authz_aliases=principal.authz_aliases,
            principal_on_behalf_of_groups=principal.groups,
        )
    return AuthContext.from_principal(principal)


@router.put(
    "/{identifier}/members/{index}/job",
    dependencies=[Depends(require_jobs_service)],
)
async def create_job_group_member(
    workspace: Annotated[str, Path(pattern=ID_PATTERN)],
    identifier: Annotated[str, Path(pattern=ID_PATTERN)],
    index: Annotated[int, Path(ge=0, lt=MAX_JOB_GROUP_MEMBERS)],
    body: CreateJobGroupMemberRequest,
    auth: Annotated[AuthClient, Depends(get_auth_client)],
    dispatcher: Annotated[JobDispatcher, Depends(dep_dispatcher)],
) -> HelixJobResponse:
    """Ensure the member's unpublished Job exists, acting for the saved submitter.

    The trusted controller supplies the canonical group ID, workspace and merged
    submission. Only the Job is read here; this route does not resolve or validate
    the group's type or workspace. Its ID and member index determine the Job name,
    never the request body. Saved submitter IDs preserve quota accounting; runtime
    account, email, aliases and groups come only from the authenticated request.
    Saved metadata is discarded, including metadata for the original service actor.
    """
    auth_context = member_auth_context(body, auth)
    await require_delegated_create_permission(auth, workspace)
    request = body.job
    name = group_member_job_name(identifier, index)

    async def existing_member() -> HelixJobResponse | None:
        try:
            job = await dispatcher.store.get(HelixJob, name, workspace=workspace, parent=identifier)
        except EntityNotFoundError:
            return None
        if job.workspace != workspace or job.parent != identifier:
            raise conflict("The existing Job belongs to a different group or workspace.")
        if job.status == HelixJobStatus.DELETION_PENDING:
            raise conflict("The member Job is pending deletion.")
        attempt = await dispatcher.get_attempt(job.current_attempt_id) if job.current_attempt_id else None
        if attempt is not None and (attempt.job != job.id or attempt.workspace != workspace):
            raise conflict("The member Job's current Attempt belongs to another Job or workspace.")
        return create_platform_job_response(job, attempt)

    existing = await existing_member()
    if existing is not None:
        return existing
    platform_spec = translate_cpu_container_steps_to_subprocess(
        request.platform_spec, configured_subprocess_translation_profiles()
    )
    request = request.model_copy(update={"name": name, "platform_spec": platform_spec})
    validate_job_spec(platform_spec, profiles)
    try:
        return await dispatcher.create_group_member(request, workspace, group_id=identifier, auth_context=auth_context)
    except EntityConflictError:
        existing = await existing_member()
        if existing is not None:
            return existing
        raise conflict("The member Job changed concurrently.") from None
    except PauseTTLLimitError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.detail) from exc
    except (JobSecretValidationError, JobOutputLocationError, EntityValidationError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ValueError as exc:
        raise conflict(_format_create_job_conflict(exc, job_name=name, workspace=workspace)) from exc


@router.patch("/{identifier}")
async def update_job_group(
    workspace: str, identifier: str, request: UpdateJobGroupRequest, store: Store
) -> JobGroupResponse:
    """Update JobGroup metadata."""

    def update(group: HelixJobGroup) -> bool:
        require_open(group)
        if "description" in request.model_fields_set:
            group.description = request.description
        if "custom_fields" in request.model_fields_set:
            group.custom_fields = request.custom_fields
        return True

    return await group_mutation_response(store, workspace, identifier, update)


@router.post(
    "/{identifier}/cancel",
    status_code=status.HTTP_202_ACCEPTED,
)
async def cancel_job_group(workspace: str, identifier: str, store: Store) -> JobGroupResponse:
    """Request cancellation of outstanding JobGroup work."""

    def cancel(group: HelixJobGroup) -> bool:
        require_open(group)
        try:
            return group.controller_state.cancel()
        except JobGroupTransitionError as exc:
            raise conflict(str(exc)) from exc

    return await group_mutation_response(store, workspace, identifier, cancel)


@router.post(
    "/{identifier}/retry",
    status_code=status.HTTP_202_ACCEPTED,
)
async def retry_job_group(workspace: str, identifier: str, store: Store) -> JobGroupResponse:
    """Request new work for unsuccessful members of a settled JobGroup."""

    def retry(group: HelixJobGroup) -> bool:
        try:
            return group.controller_state.retry_unsuccessful_members()
        except JobGroupTransitionError as exc:
            raise conflict(str(exc)) from exc

    return await group_mutation_response(store, workspace, identifier, retry)


@router.delete(
    "/{identifier}",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobGroupResponse,
    responses={
        status.HTTP_204_NO_CONTENT: {"description": "Controller finalized deletion; no member Jobs remain"},
        status.HTTP_403_FORBIDDEN: {"description": "Finalization requires a service principal"},
        status.HTTP_409_CONFLICT: {"description": "Group changed or is not ready for deletion"},
    },
)
async def delete_job_group(
    workspace: str,
    identifier: str,
    store: Store,
    auth: Annotated[AuthClient, Depends(get_auth_client)],
    finalize: Annotated[bool, Query(description="Service-only final cleanup, using the canonical group ID")] = False,
) -> JobGroupResponse | Response:
    """Request deletion, or finalize a deletion-pending group after member cleanup."""
    if finalize:
        require_jobs_service(auth)
        with group_operation_errors():
            await group_operations.finalize_group_deletion(store, workspace, identifier)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    def delete(group: HelixJobGroup) -> bool:
        try:
            return group.controller_state.request_deletion()
        except JobGroupTransitionError as exc:
            raise conflict(str(exc)) from exc

    return await group_mutation_response(store, workspace, identifier, delete)
