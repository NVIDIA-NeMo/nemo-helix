# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Job API endpoints."""

import logging
import math
import re
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from typing import Annotated, Any, Optional

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Path, Query, Request, status
from fastapi.openapi.models import Example
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.api.response_policy import PolicyRoutes
from nemo_helix_plugin.auth.access import AuthContextResponsePolicy
from nemo_helix_plugin.client.errors import HTTPClientError, NemoHTTPError
from nemo_helix_plugin.entities.base import ID_PATTERN
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.jobs.lifecycle import JOB_SUBMISSION_METADATA_KEY, JobAttribution, JobSubmissionMetadata
from nemo_helix_plugin.jobs.result_manager import download_from_result_info
from nemo_helix_plugin.jobs.types import JobControl
from nemo_helix_plugin.log_utils import sanitize_for_log
from nhx.common.api.common import Page, PaginationData
from nhx.common.api.parsed_filter import ParsedFilter, make_filter_dep
from nhx.common.api.utils import generate_openapi_extra_params, parse_deep_object
from nhx.common.auth import AuthClient, AuthContext, get_auth_client
from nhx.common.auth.target import workspace_scoped_access
from nhx.common.auth.token_claims import RESERVED_SERVICE_ATTRIBUTE_NAMESPACES
from nhx.common.config import get_platform_config
from nhx.common.entities.client import EntityConflictError, EntityNotFoundError, EntityValidationError
from nhx.common.jobs.docker import validate_gpu_available_for_docker
from nhx.common.jobs.exceptions import HelixJobCompilationError
from nhx.common.jobs.log_client import JobLogsClient, dep_job_logs_client
from nhx.common.jobs.schemas import (
    HelixJobListResultResponse,
    HelixJobLogPage,
    HelixJobResultCreateRequest,
    HelixJobResultResponse,
    HelixJobStatus,
    HelixJobStatusResponse,
    InvalidPageCursorError,
)
from nhx.common.observability import scoped_app_ctx
from nhx.core.jobs.api.dependencies import (
    dep_dispatcher,
    dep_files_client,
    require_jobs_service,
    require_member_lifecycle_service,
)
from nhx.core.jobs.api.v2.jobs.schemas import (
    AttemptOperationConflictDetail,
    AttemptOperationConflictResponse,
    CreateHelixJobRequest,
    HelixAttemptStepsListFilter,
    HelixJobAttemptResponse,
    HelixJobAttemptsListFilter,
    HelixJobAttemptSortField,
    HelixJobListSortField,
    HelixJobListTaskResponse,
    HelixJobResponse,
    HelixJobsListFilter,
    HelixJobSortField,
    HelixJobStatusDetailsUpdateRequest,
    HelixJobStatusUpdateRequest,
    HelixJobStepsListFilter,
    HelixJobStepWithContext,
    HelixJobTaskUpdate,
    UpdateHelixJobRequest,
    job_artifact_base_path,
)
from nhx.core.jobs.app.ctx import JobContext
from nhx.core.jobs.app.dispatcher import (
    InlineJobSecretError,
    JobAlreadyExistsError,
    JobDeletionConflictError,
    JobDispatcher,
    JobEnvironmentValidationError,
    JobHasNoAttemptError,
    JobOperationConflictError,
    JobOutputLocationError,
    JobSecretValidationError,
    JobSetupFailedError,
    JobStatusUpdateSkippedError,
    JobStorageReclaimPendingError,
    PauseTTLLimitError,
    StateTransitionConflictError,
    create_attempt_response,
    reject_inline_job_secrets,
)
from nhx.core.jobs.app.profiles import ExecutionProfileT
from nhx.core.jobs.app.providers import CPUExecutionProvider, SubprocessExecutionProvider
from nhx.core.jobs.app.schemas import (
    HelixJobSpec,
)
from nhx.core.jobs.config import config, profiles
from nhx.core.jobs.entities import HelixJob, HelixJobAttempt, HelixJobStep, HelixJobTask
from pydantic import ValidationError
from starlette.responses import FileResponse

logger = logging.getLogger(__name__)

_CREATE_JOB_OPENAPI_EXAMPLES: dict[str, Example] = {
    "job": {
        "summary": "Create a CPU container job",
        "value": {
            "name": "hello-world",
            "spec": {"message": "Hello from NeMo Helix"},
            "source": "api-reference",
            "platform_spec": {
                "steps": [
                    {
                        "name": "run",
                        "executor": {
                            "provider": "cpu",
                            "container": {
                                "image": "python:3.11",
                                "command": ["python", "-c", "print('Hello from NeMo Helix')"],
                            },
                        },
                        "config": {"message": "Hello from NeMo Helix"},
                    }
                ]
            },
        },
    }
}

router = APIRouter()
step_routes = PolicyRoutes(
    router,
    AuthContextResponsePolicy(dto_type=HelixJobStepWithContext, field="auth_context"),
    auth_dependency=get_auth_client,
)

platform_config = get_platform_config()
_JOB_STATUS_VALUES = ", ".join(job_status.value for job_status in HelixJobStatus)
MAX_LOG_QUERY_LINES = 10_000
DEFAULT_LOG_QUERY_LIMIT = 100


@contextmanager
def job_operation_errors(operation: str, name: str, workspace: str) -> Iterator[None]:
    """Turn dispatcher conflicts from a job operation into 409 responses.

    A concurrent writer, such as the reconciler or a second request, can move the
    step or attempt between the read and the write. The caller gets 409 and can
    refresh, never 500. A job deleted mid-request is reported as not found.
    """
    try:
        yield
    except (JobOperationConflictError, JobHasNoAttemptError, JobSecretValidationError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (StateTransitionConflictError, EntityConflictError) as exc:
        logger.info(
            "Cannot %s job '%s' in workspace '%s': its status changed during the request",
            operation,
            sanitize_for_log(name),
            sanitize_for_log(workspace),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot {operation} job '{name}': its status changed during the request. "
            "Refresh the job status and try again.",
        ) from exc
    except JobStatusUpdateSkippedError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job '{name}' not found in workspace '{workspace}'.",
        ) from exc


def _format_validation_location(loc: Any, *, prefix: str | None = None) -> str:
    if isinstance(loc, (list, tuple)):
        parts = [str(part) for part in loc if part not in ("body", "query")]
    elif loc:
        parts = [str(loc)]
    else:
        parts = []
    if prefix:
        parts.insert(0, prefix)
    return ".".join(parts) if parts else (prefix or "request")


def _safe_validation_message(message: object) -> str:
    if not isinstance(message, str):
        return "has an invalid value"

    normalized = message.lower()
    if "required" in normalized or "missing" in normalized:
        return "is required"
    if "integer" in normalized:
        return "must be an integer"
    if "number" in normalized or "float" in normalized:
        return "must be a number"
    if "boolean" in normalized:
        return "must be a boolean"
    if "string" in normalized:
        return "must be a string"
    if "list" in normalized or "array" in normalized:
        return "must be a list"
    if "dictionary" in normalized or "object" in normalized:
        return "must be an object"
    return "has an invalid value"


def _format_pydantic_validation_error(exc: ValidationError, *, prefix: str | None = None) -> str:
    messages: list[str] = []
    for error in exc.errors():
        location = _format_validation_location(error.get("loc"), prefix=prefix)
        message = error.get("msg") or "Invalid value."
        if location.endswith("status") or ".status." in location:
            message = f"{message} Expected one or more of: {_JOB_STATUS_VALUES}."
        messages.append(f"{location}: {message}")
    if not messages:
        return "The request contains invalid values. Update the request and try again."
    return f"The request contains invalid values. {'; '.join(messages)}."


def _format_entity_validation_error(exc: EntityValidationError, *, resource: str) -> str:
    detail = str(exc.args[0]) if exc.args else ""
    field_match = re.search(r"field ['\"](?P<field>[A-Za-z_][A-Za-z0-9_.\[\]-]*)['\"](?P<message>.*)", detail)
    if field_match:
        field = field_match.group("field")
        message = _safe_validation_message(field_match.group("message"))
        return f"Invalid {resource} request. Field '{field}' {message}. Update the request and try again."

    return (
        f"Invalid {resource} request. Check that the name, project, platform_spec, and referenced resources are "
        "valid for this workspace, then try again."
    )


def _format_job_compilation_error(exc: HelixJobCompilationError) -> str:
    detail = str(exc).lower()
    if "gpu" in detail and "docker" in detail:
        return (
            "Invalid job specification: this job requires GPU resources, but the platform is running on Docker with "
            "no GPUs configured. Configure GPUs in the platform config or choose a non-GPU execution profile."
        )
    return (
        "Invalid job specification. Check platform_spec.steps, executor profiles, and resource requirements, "
        "then try again."
    )


def _format_create_job_conflict(exc: ValueError, *, job_name: str | None, workspace: str) -> str:
    if isinstance(exc, JobAlreadyExistsError) and job_name:
        return (
            f"Job '{job_name}' already exists in workspace '{workspace}'. Choose a different job name or delete the "
            "existing job before creating a new one."
        )
    if isinstance(exc, JobStorageReclaimPendingError):
        return str(exc)
    if isinstance(exc, JobSecretValidationError):
        return (
            "Unable to create job because one or more referenced secrets were not found or are not accessible. "
            "Verify each platform_spec secret reference uses the expected workspace/name and that you have access."
        )
    return (
        "Unable to create job because the request conflicts with existing platform state. Review the job name and "
        "referenced resources, then try again."
    )


def get_platform_jobs_steps_list_filter(request: Request) -> HelixJobStepsListFilter:
    """Extract HelixJobStepsListFilter from request query parameters."""
    try:
        filters = parse_deep_object(name="filter", params=request.query_params) or {}
        return HelixJobStepsListFilter(**filters)
    except ValidationError as exc:
        logger.info("Invalid job steps filter parameters", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_format_pydantic_validation_error(exc, prefix="filter"),
        ) from exc


def _job_setup_failed(exc: JobSetupFailedError) -> HTTPException:
    """A 500 that names the stored Job and tells every client not to send the create again.

    The Job is already stored as ``creation_pending``, so a resend would store a second Job (or fail on the
    taken name). ``x-should-retry: false`` stops the retry policies of the caller and of any service that
    relays this reply.
    """
    cause = exc.__cause__
    if isinstance(cause, NemoHTTPError):
        reason = f"a platform service it depends on answered HTTP {cause.status_code}: {cause.detail}"
    else:
        reason = "an unexpected error occurred"
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=f"{exc} Allocating its artifacts or starting it failed: {reason}. "
        "Check this Job's status before submitting again: the platform cleans it up if it is still "
        "creation_pending.",
        headers={"x-should-retry": "false"},
    )


def validate_job_spec(
    job_spec: HelixJobSpec,
    execution_profiles: list[ExecutionProfileT],
) -> None:
    """Validate the job spec before submission."""
    try:
        reject_inline_job_secrets(job_spec)
    except InlineJobSecretError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    for step in job_spec.steps:
        profile_name = step.executor.profile
        execution_profile = next(
            (ep for ep in execution_profiles if ep.provider == step.executor.provider and ep.profile == profile_name),
            None,
        )
        if not execution_profile:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"The execution profile '{step.executor.provider}/{profile_name}' specified in step '{step.name}' does not exist.",
            )

        if step.gateway_providers and (
            execution_profile.backend != "openshell"
            or execution_profile.config.gateway_credentials is None
            or not execution_profile.config.gateway_credentials.credential_refresh_verified
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "Gateway providers require an OpenShell execution profile with gateway_credentials configured "
                    "and credential_refresh_verified set to true."
                ),
            )

        if step.requires_persistent_storage and not execution_profile.supports_persistent_storage:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"The selected execution profile '{execution_profile}' does not support persistent storage required by step '{step.name}'.",
            )
    try:
        validate_gpu_available_for_docker(job_spec.model_dump())
    except HelixJobCompilationError as exc:
        logger.info("Invalid platform job specification", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_format_job_compilation_error(exc),
        ) from exc


def translate_cpu_container_steps_to_subprocess(
    job_spec: HelixJobSpec,
    subprocess_profiles: set[str],
) -> HelixJobSpec:
    """Translate CPU container steps when explicitly configured for subprocess compatibility."""
    if not subprocess_profiles:
        return job_spec

    translated_spec = job_spec.model_copy(deep=True)
    for step in translated_spec.steps:
        executor = step.executor
        if not isinstance(executor, CPUExecutionProvider) or executor.profile not in subprocess_profiles:
            continue
        command = [*executor.container.entrypoint, *executor.container.command]
        if not command:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Subprocess execution for step '{step.name}' requires container.entrypoint and/or container.command.",
            )
        step.executor = SubprocessExecutionProvider(provider="subprocess", profile=executor.profile, command=command)
    return translated_spec


def configured_subprocess_translation_profiles() -> set[str]:
    """Return explicitly configured subprocess profiles that should accept CPU container jobs."""
    return {profile.profile for profile in config.executors if profile.provider == "subprocess"}


async def require_delegated_create_permission(auth_client: AuthClient, workspace: str) -> None:
    """Refuse with 403 a create that a service makes for a user who may not create jobs in ``workspace``.

    The route gate passes a delegated service principal on the service's own role. Without this
    check, the user's missing access first shows up as the entity store's 422 for the workspace.
    """
    principal = auth_client.principal
    if not (principal.is_privileged() and principal.is_delegated):
        return
    if not await auth_client.on_behalf_of_has_permissions(workspace, ["jobs.create"]):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Principal '{principal.on_behalf_of}' is not allowed to create jobs in workspace '{workspace}'.",
        )


def creation_auth_context(auth_client: AuthClient, request: CreateHelixJobRequest) -> AuthContext:
    """The new Job's auth context: the caller's identity plus any ``service_attributes`` it may set.

    With auth on, only a platform service acting for a principal may set them, and they are stored
    under the authenticated service's own name, never one from the request. ``service:auth`` and
    ``service:jobs`` are refused: the exchange owns the ``auth`` namespace, and ``jobs`` is the controller's
    own identity. With auth off they are ignored.
    """
    auth_context = AuthContext.from_principal(auth_client.principal)
    if request.service_attributes is None or not auth_client.auth_enabled:
        return auth_context
    service_name = auth_client.caller_service_name
    if (
        service_name is None
        or service_name in RESERVED_SERVICE_ATTRIBUTE_NAMESPACES
        or not auth_client.principal.is_delegated
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a platform service acting for a principal may set service_attributes.",
        )
    auth_context.service_attributes = {service_name: dict(request.service_attributes)}
    return auth_context


def _consume_job_submission_metadata(
    auth_client: AuthClient, request: CreateHelixJobRequest, auth_context: AuthContext
) -> tuple[CreateHelixJobRequest, JobAttribution | None]:
    """Consume scheduling and attribution metadata from a verified delegated service."""
    fields = request.custom_fields
    if fields is None or JOB_SUBMISSION_METADATA_KEY not in fields:
        return request, None
    fields = dict(fields)
    raw = fields.pop(JOB_SUBMISSION_METADATA_KEY)
    request = request.model_copy(update={"custom_fields": fields or None})

    service = auth_client.caller_service_name
    if service is None or service in RESERVED_SERVICE_ATTRIBUTE_NAMESPACES or not auth_client.principal.is_delegated:
        return request, None
    try:
        submitted = JobSubmissionMetadata.model_validate(raw)
        attribution = JobAttribution(plugin=service, job_type=submitted.job_type, runner=submitted.runner)
    except ValidationError:
        # Ignore invalid attribution so optional telemetry cannot block a Job create.
        return request, None
    auth_context.use_submitter_quota = submitted.use_submitter_quota
    return request, attribution


# Execution Profiles Endpoint
@router.get("/v2/execution-profiles")
async def get_execution_profiles() -> list[ExecutionProfileT]:
    """Get all currently configured execution profiles.

    Returns the capability-filtered merge from jobs config. In local standalone
    the controller may prune the shared list further after registry boot; in
    split topologies the API advertises its own merge result (not controller
    process memory).
    """
    return profiles


@router.post(
    "/v2/workspaces/{workspace}/jobs",
    status_code=status.HTTP_201_CREATED,
)
async def create_job(
    workspace: Annotated[str, Path(pattern=ID_PATTERN)],
    request: Annotated[CreateHelixJobRequest, Body(openapi_examples=_CREATE_JOB_OPENAPI_EXAMPLES)],
    auth_client: AuthClient = Depends(get_auth_client),
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobResponse:
    """Create a new platform job."""
    auth_context = creation_auth_context(auth_client, request)
    await require_delegated_create_permission(auth_client, workspace)
    request, submission_attribution = _consume_job_submission_metadata(auth_client, request, auth_context)
    platform_spec = translate_cpu_container_steps_to_subprocess(
        request.platform_spec, configured_subprocess_translation_profiles()
    )
    request = request.model_copy(update={"platform_spec": platform_spec})
    validate_job_spec(request.platform_spec, profiles)

    try:
        return await dispatcher.create_job(
            request, workspace, auth_context=auth_context, submission_attribution=submission_attribution
        )
    except PauseTTLLimitError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.detail) from exc
    except (InlineJobSecretError, JobEnvironmentValidationError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except JobOutputLocationError as exc:
        logger.info("Invalid output_location for workspace '%s'", sanitize_for_log(workspace), exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        logger.info(
            "Failed to create job '%s' in workspace '%s'",
            sanitize_for_log(request.name),
            sanitize_for_log(workspace),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_format_create_job_conflict(exc, job_name=request.name, workspace=workspace),
        ) from exc
    except EntityValidationError as exc:
        logger.info("Invalid job entity for workspace '%s'", sanitize_for_log(workspace), exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_format_entity_validation_error(exc, resource="job"),
        ) from exc
    except JobSetupFailedError as exc:
        logger.error(
            "Setup of stored job '%s' in workspace '%s' failed",
            sanitize_for_log(exc.job_name),
            sanitize_for_log(workspace),
            exc_info=True,
        )
        raise _job_setup_failed(exc) from exc


@router.get(
    "/v2/workspaces/{workspace}/jobs",
    response_model=Page[HelixJobResponse],
    response_model_exclude_none=True,
    dependencies=[workspace_scoped_access()],
    openapi_extra=generate_openapi_extra_params(
        filter_schema=HelixJobsListFilter,
        filter_description="Filter jobs by workspace, project, name, status, source, created_at, and updated_at.",
    ),
    status_code=status.HTTP_200_OK,
)
async def list_jobs(
    workspace: str,
    page_params: PageParams = Depends(make_page_dep(default_size=10)),
    sort: HelixJobListSortField = Query(
        default=HelixJobListSortField.CREATED_AT_DESC,
        description="The field to sort by. To sort in decreasing order, use `-` in front of the field name.",
    ),
    parsed: ParsedFilter = Depends(make_filter_dep(HelixJobsListFilter)),
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> Page[HelixJobResponse]:
    """List platform jobs with filtering and pagination."""

    jobs, total_count = await dispatcher.list_jobs(
        parsed, workspace, limit=page_params.page_size, offset=page_params.offset, sort=sort
    )

    return Page(
        data=jobs,
        pagination=PaginationData(
            page=page_params.page,
            page_size=page_params.page_size,
            current_page_size=len(jobs),
            total_pages=int(math.ceil(total_count / page_params.page_size)) if total_count > 0 else 1,
            total_results=total_count,
        ),
        sort=sort,
        filter=parsed.to_response(),
    )


@router.get(
    "/v2/workspaces/{workspace}/jobs/{name}",
    dependencies=[workspace_scoped_access()],
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Job not Found"},
    },
)
async def get_job(
    name: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobResponse:
    """Get a platform job by name."""
    # The {name} path parameter also accepts the job id (the value jobs list
    # leads with); get_job resolves either identifier.
    with scoped_app_ctx(JobContext(id=name)):
        job = await dispatcher.get_job(name, workspace)
        if not job:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{name}' not found in workspace '{workspace}'.",
            )
        return job


@router.patch(
    "/v2/workspaces/{workspace}/jobs/{name}",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Job not Found"},
        status.HTTP_409_CONFLICT: {"description": "Version conflict"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"description": "Invalid job update"},
    },
)
async def update_job(
    name: str,
    request: Annotated[
        UpdateHelixJobRequest,
        Body(openapi_examples={"description": {"value": {"description": "Updated job description"}}}),
    ],
    workspace: str,
    auth_client: AuthClient = Depends(get_auth_client),
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobResponse:
    """Update mutable job metadata or the definition used by future attempts."""
    if request.platform_spec is not None:
        platform_spec = translate_cpu_container_steps_to_subprocess(
            request.platform_spec, configured_subprocess_translation_profiles()
        )
        validate_job_spec(platform_spec, profiles)
        request = request.model_copy(update={"platform_spec": platform_spec})

    with scoped_app_ctx(JobContext(id=name)):
        try:
            job = await dispatcher.update_job(
                name,
                workspace,
                request,
                auth_context=AuthContext.from_principal(auth_client.principal),
            )
        except (EntityConflictError, JobHasNoAttemptError, JobOperationConflictError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except (JobSecretValidationError, EntityValidationError) as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
        if job is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{name}' not found in workspace '{workspace}'.",
            )
        return job


@router.post(
    "/v2/workspaces/{workspace}/jobs/{name}/cancel",
    dependencies=[Depends(require_member_lifecycle_service)],
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Job not Found"},
        status.HTTP_409_CONFLICT: {"description": "The job status changed during the request"},
    },
)
async def cancel_job(
    name: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobResponse:
    """Cancel a platform job."""
    with scoped_app_ctx(JobContext(id=name)):
        with job_operation_errors("cancel", name, workspace):
            job = await dispatcher.cancel_job(name, workspace)
        if not job:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{name}' not found in workspace '{workspace}'.",
            )
        return job


@router.post(
    "/v2/workspaces/{workspace}/jobs/{name}/pause",
    dependencies=[Depends(require_member_lifecycle_service)],
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Job not Found"},
        status.HTTP_409_CONFLICT: {
            "description": "The running step cannot be paused, or the job status changed during the request"
        },
    },
)
async def pause_job(
    name: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobResponse:
    """Pause a platform job."""
    with scoped_app_ctx(JobContext(id=name)):
        with job_operation_errors("pause", name, workspace):
            job = await dispatcher.pause_job(name, workspace)
        if not job:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{name}' not found in workspace '{workspace}'.",
            )
        return job


@router.post(
    "/v2/workspaces/{workspace}/jobs/{name}/resume",
    dependencies=[Depends(require_member_lifecycle_service)],
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Job not Found"},
        status.HTTP_409_CONFLICT: {
            "description": "The job cannot be resumed, or its status changed during the request"
        },
    },
)
async def resume_job(
    name: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobResponse:
    """Resume a paused platform job."""
    with scoped_app_ctx(JobContext(id=name)):
        with job_operation_errors("resume", name, workspace):
            job = await dispatcher.resume_job(name, workspace)
        if not job:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{name}' not found in workspace '{workspace}'.",
            )
        return job


@router.patch(
    "/v2/workspaces/{workspace}/jobs/{name}/control",
    dependencies=[Depends(require_member_lifecycle_service)],
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Job not Found"},
        status.HTTP_409_CONFLICT: {"description": "Storage has been reclaimed, or the job changed during the request"},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "The pause window exceeds the platform maximum"},
    },
)
async def update_job_control(
    name: str,
    workspace: str,
    request: JobControl,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobResponse:
    """Change mutable job behavior, such as how long a pause keeps storage."""
    with scoped_app_ctx(JobContext(id=name)):
        try:
            with job_operation_errors("update control for", name, workspace):
                job = await dispatcher.update_job_control(name, workspace, request)
        except PauseTTLLimitError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.detail) from exc
        if not job:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{name}' not found in workspace '{workspace}'.",
            )
        return job


@router.delete(
    "/v2/workspaces/{workspace}/jobs/{name}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_204_NO_CONTENT: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Job not Found"},
        status.HTTP_409_CONFLICT: {
            "description": "Job, attempt, or step is not terminal; paused or cancelling jobs must reach a terminal state before deletion."
        },
    },
)
async def delete_job(
    name: str,
    workspace: str,
    member: HelixJob | None = Depends(require_member_lifecycle_service),
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> None:
    """Delete a platform job."""
    with scoped_app_ctx(JobContext(id=name)):
        try:
            if member is not None and member.parent is not None:
                deleted = await dispatcher.delete_job(member.id, workspace, group_id=member.parent)
            else:
                deleted = await dispatcher.delete_job(name, workspace)
        except (JobDeletionConflictError, EntityConflictError) as exc:
            logger.info(
                "Cannot delete job '%s' in workspace '%s'",
                sanitize_for_log(name),
                sanitize_for_log(workspace),
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc
        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{name}' not found in workspace '{workspace}'.",
            )


@router.get(
    "/v2/workspaces/{workspace}/jobs/{name}/status",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Job not Found"},
    },
)
async def get_job_status(
    name: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobStatusResponse:
    """Get the status of a platform job."""
    with scoped_app_ctx(JobContext(id=name)):
        job_status = await dispatcher.get_job_status(name, workspace)
        if not job_status:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{name}' not found in workspace '{workspace}'.",
            )
        return job_status


@router.get(
    "/v2/workspaces/{workspace}/jobs/{job}/attempts",
    response_model=Page[HelixJobAttemptResponse],
    response_model_exclude_none=True,
    openapi_extra=generate_openapi_extra_params(
        filter_schema=HelixJobAttemptsListFilter,
        filter_description="Filter attempts by status.",
    ),
)
async def list_job_attempts(
    job: str,
    workspace: str,
    page_params: PageParams = Depends(make_page_dep(default_size=25)),
    sort: HelixJobAttemptSortField = Query(
        default=HelixJobAttemptSortField.SEQ_DESC,
        description="Sort attempts by sequence. Prefix with `-` for descending order.",
    ),
    parsed: ParsedFilter = Depends(make_filter_dep(HelixJobAttemptsListFilter)),
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> Page[HelixJobAttemptResponse]:
    """List the execution attempts for a job."""
    with scoped_app_ctx(JobContext(id=job)):
        result = await dispatcher.list_attempts(
            job,
            workspace,
            parsed,
            page=page_params.page,
            page_size=page_params.page_size,
            sort=sort,
        )
        if result is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{job}' not found in workspace '{workspace}'.",
            )
        attempts, total_count = result
        return Page(
            data=attempts,
            pagination=PaginationData(
                page=page_params.page,
                page_size=page_params.page_size,
                current_page_size=len(attempts),
                total_pages=int(math.ceil(total_count / page_params.page_size)) if total_count > 0 else 1,
                total_results=total_count,
            ),
            sort=sort,
            filter=parsed.to_response(),
        )


@router.get(
    "/v2/workspaces/{workspace}/jobs/{job}/attempts/{attempt}",
    status_code=status.HTTP_200_OK,
)
async def get_job_attempt(
    job: str,
    attempt: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobAttemptResponse:
    """Get an attempt by ID or the reserved current selector."""
    with scoped_app_ctx(JobContext(id=job)):
        try:
            resolved = await dispatcher.resolve_attempt(job, attempt, workspace)
        except (JobHasNoAttemptError, JobOperationConflictError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        if resolved is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Attempt '{attempt}' for job '{job}' not found in workspace '{workspace}'.",
            )
        job_entity, attempt_entity = resolved
        return create_attempt_response(attempt_entity, current_attempt_id=job_entity.current_attempt_id)


@contextmanager
def attempt_operation_errors() -> Generator[None]:
    """Controller callers must distinguish a final refusal from a stale write."""
    try:
        yield
    except (EntityConflictError, StateTransitionConflictError) as exc:
        detail = AttemptOperationConflictDetail(code="concurrent_update", message=str(exc))
        raise HTTPException(status.HTTP_409_CONFLICT, detail=detail.model_dump()) from exc
    except (JobOperationConflictError, JobHasNoAttemptError, JobSecretValidationError) as exc:
        detail = AttemptOperationConflictDetail(code="operation_conflict", message=str(exc))
        raise HTTPException(status.HTTP_409_CONFLICT, detail=detail.model_dump()) from exc
    except EntityNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Job or Attempt no longer exists") from exc


async def owned_job(dispatcher: JobDispatcher, job: str, workspace: str) -> HelixJob:
    entity = await dispatcher.resolve_job(job, workspace)
    if entity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Job not found")
    if entity.parent is None or entity.status == HelixJobStatus.DELETION_PENDING:
        raise JobOperationConflictError("Operation requires a group-owned Job not pending deletion.")
    return entity


async def owned_attempt(dispatcher: JobDispatcher, job: HelixJob, attempt: str) -> HelixJobAttempt:
    # Unlike the public resolver, this also accepts an unpublished Job. Never accept the
    # moving `current` selector: the controller must name the Attempt it recorded.
    entity = await dispatcher.get_attempt(attempt)
    if entity is None or entity.job != job.id or entity.workspace != job.workspace:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Attempt not found for this Job")
    return entity


@router.put(
    "/v2/workspaces/{workspace}/jobs/{job}/attempts/{attempt}",
    dependencies=[Depends(require_jobs_service)],
    responses={409: {"model": AttemptOperationConflictResponse}},
)
async def prepare_job_attempt(
    workspace: str,
    job: str,
    attempt: Annotated[str, Path(pattern=ID_PATTERN)],
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobAttemptResponse:
    """Ensure an unstarted, named Attempt exists on a group-owned Job."""
    if attempt == "current":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="An explicit Attempt name is required.")
    with attempt_operation_errors():
        entity = await owned_job(dispatcher, job, workspace)
        prepared = await dispatcher.find_prepared_group_attempt(entity, attempt)
        if prepared is None:
            request = CreateHelixJobRequest(source=entity.source, spec=entity.spec, platform_spec=entity.platform_spec)
            try:
                prepared = await dispatcher.prepare_group_attempt(entity, request, attempt)
            except EntityConflictError:
                prepared = await dispatcher.find_prepared_group_attempt(entity, attempt)
                if prepared is None:
                    raise
        return create_attempt_response(prepared, current_attempt_id=entity.current_attempt_id)


@router.post(
    "/v2/workspaces/{workspace}/jobs/{job}/attempts/{attempt}/publish",
    dependencies=[Depends(require_jobs_service)],
    responses={409: {"model": AttemptOperationConflictResponse}},
)
async def publish_job_attempt(
    workspace: str, job: str, attempt: str, dispatcher: JobDispatcher = Depends(dep_dispatcher)
) -> None:
    """Publish the recorded Attempt and start its first Step, safely on repetition."""
    with attempt_operation_errors():
        entity = await owned_job(dispatcher, job, workspace)
        prepared = await owned_attempt(dispatcher, entity, attempt)
        # Delegated reads redact protected identity. Read it as Jobs only after the
        # caller-authorized Job/Attempt lookup, retaining the original version fence.
        stored = await dispatcher.store.as_service("jobs", internal=True).get_by_id(HelixJob, entity.id)
        if stored.workspace != entity.workspace or stored.parent != entity.parent:
            raise JobOperationConflictError("The member Job changed ownership.")
        if stored.auth_context is None:
            raise JobOperationConflictError("The saved submitter identity is unavailable.")
        await dispatcher.publish_group_attempt(entity, prepared, stored.auth_context)


@router.post(
    "/v2/workspaces/{workspace}/jobs/{job}/attempts/{attempt}/cancel",
    dependencies=[Depends(require_jobs_service)],
    responses={409: {"model": AttemptOperationConflictResponse}},
)
async def cancel_job_attempt(
    workspace: str, job: str, attempt: str, dispatcher: JobDispatcher = Depends(dep_dispatcher)
) -> None:
    """Cancel exactly this Attempt, including one that was never published."""
    with attempt_operation_errors():
        entity = await owned_job(dispatcher, job, workspace)
        prepared = await owned_attempt(dispatcher, entity, attempt)
        await dispatcher.cancel_prepared_group_attempt(entity, prepared)


@router.patch(
    "/v2/workspaces/{workspace}/jobs/{job}/attempts/{attempt}/status-details",
    dependencies=[Depends(require_member_lifecycle_service)],
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Attempt not Found"},
        status.HTTP_409_CONFLICT: {"description": "The expected step is no longer current or in the expected status"},
    },
)
async def update_job_attempt_status_details(
    job: str,
    attempt: str,
    request: HelixJobStatusDetailsUpdateRequest,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
    expected_step_id: str | None = Query(
        default=None,
        description="Update only while this step is in this attempt and the attempt is the job's current one.",
    ),
    expected_step_status: HelixJobStatus | None = Query(
        default=None,
        description="With expected_step_id, update only while the step has this status.",
    ),
) -> None:
    """Update status details for one resolved attempt."""
    with scoped_app_ctx(JobContext(id=job)), job_operation_errors("update the status details of", job, workspace):
        try:
            result = await dispatcher.update_attempt_status_details(
                job,
                attempt,
                workspace,
                request,
                expected_step_id=expected_step_id,
                expected_step_status=expected_step_status,
            )
        except (JobHasNoAttemptError, JobOperationConflictError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Attempt '{attempt}' for job '{job}' not found in workspace '{workspace}'.",
            )


@router.get(
    "/v2/workspaces/{workspace}/jobs/{name}/logs",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Job not Found"},
    },
)
async def page_job_logs(
    name: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
    logs_client: JobLogsClient = Depends(dep_job_logs_client),
    limit: int | None = Query(
        default=None,
        description="Maximum number of logs to return",
        gt=0,
        le=MAX_LOG_QUERY_LINES,
        json_schema_extra={"x-schema-default": DEFAULT_LOG_QUERY_LIMIT},
    ),
    page_cursor: str | None = Query(default=None, description="Page cursor"),
    tail: int | None = Query(
        default=None, description="Number of newest log lines to return", gt=0, le=MAX_LOG_QUERY_LINES
    ),
    attempt_id: str | int | None = Query(default=None, description="Filter logs by job attempt ID or `current`"),
    step_id: Optional[str] = Query(default=None, description="Filter logs by step name"),
    task_id: Optional[str] = Query(default=None, description="Filter logs by task ID"),
) -> HelixJobLogPage:
    """Get paginated logs for a platform job."""
    with scoped_app_ctx(JobContext(id=name)):
        if tail is not None and limit is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="tail cannot be combined with limit; tail controls the returned log window size.",
            )
        if tail is not None and page_cursor is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="tail cannot be combined with page_cursor; pass the returned prev_page as page_cursor without tail.",
            )

        job = await dispatcher.resolve_job(name, workspace)
        if not job:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{name}' not found in workspace '{workspace}'.",
            )

        try:
            if job.status in HelixJobStatus.lifecycle_pending():
                raise JobOperationConflictError(f"Job '{job.name}' has creation or deletion pending.")
            selected_attempt = job.current_attempt_id if attempt_id in (None, "current") else str(attempt_id)
            if selected_attempt is None:
                raise JobHasNoAttemptError(f"Job '{job.name}' has not run yet.")
            attempt = await dispatcher.get_attempt(selected_attempt)
            if attempt is None or attempt.job != job.id or attempt.workspace != workspace:
                if attempt_id is None:
                    raise JobHasNoAttemptError(f"Current attempt for job '{job.name}' does not exist.")
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Attempt '{attempt_id}' for job '{name}' not found in workspace '{workspace}'.",
                )
            filters = {"job": job.id if job.parent is not None else job.name, "job_attempt": attempt.id}
            if step_id:
                filters["job_step"] = step_id
            if task_id:
                filters["job_task"] = task_id
            return await logs_client.query_logs(
                job.fileset,
                workspace=workspace,
                filters=filters,
                page_size=limit or DEFAULT_LOG_QUERY_LIMIT,
                page_cursor=page_cursor,
                tail=tail,
                artifact_base_path=job_artifact_base_path(job.name, job.output_location),
            )
        except HTTPException:
            raise
        except (JobHasNoAttemptError, JobOperationConflictError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except InvalidPageCursorError as e:
            logger.error(f"Invalid page cursor: {str(e)}")
            raise HTTPException(status_code=422, detail=str(e))
        except HTTPClientError:
            raise
        except Exception as e:
            logger.error(f"Unexpected error when querying logs: {str(e)}")
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to query job logs")


# Job Results Endpoints
@router.post(
    "/v2/workspaces/{workspace}/jobs/{job}/results/{name}",
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
    responses={
        status.HTTP_201_CREATED: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Job not Found"},
    },
)
async def create_job_result(
    job: str,
    name: str,
    workspace: str,
    request: HelixJobResultCreateRequest,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobResultResponse:
    """Create a new result for a job."""
    with scoped_app_ctx(JobContext(id=job, result_name=name)), job_operation_errors("create result", job, workspace):
        job_entity = await dispatcher.get_job(job, workspace)
        if not job_entity:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{job}' not found in workspace '{workspace}'.",
            )
        try:
            result = await dispatcher.create_result(
                job_id=job_entity.id,
                job_name=job_entity.name,
                result_name=name,
                workspace=workspace,
                attempt_id=request.attempt_id,
                artifact_url=request.artifact_url,
                artifact_storage_type=request.artifact_storage_type,
            )
        except EntityNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Attempt '{request.attempt_id}' for job '{job}' not found in workspace '{workspace}'.",
            ) from exc
        return result.to_response()


@router.get(
    "/v2/workspaces/{workspace}/jobs/{name}/results",
    status_code=status.HTTP_200_OK,
    response_model_exclude_none=True,
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Job not Found"},
    },
)
async def list_job_results(
    workspace: str,
    name: str,
    sort: HelixJobSortField = Query(
        default=HelixJobSortField.CREATED_AT_DESC,
        description="The field to sort by. To sort in decreasing order, use `-` in front of the field name.",
    ),
    attempt_id: str | None = Query(default=None, description="Producing attempt ID or 'current'"),
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobListResultResponse:
    """List results for a job."""
    with scoped_app_ctx(JobContext(id=name)), job_operation_errors("list results", name, workspace):
        job_entity = await dispatcher.get_job(name, workspace)
        if not job_entity:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{name}' not found in workspace '{workspace}'.",
            )

        resolved_attempt_id = None
        if attempt_id is not None:
            try:
                resolved = await dispatcher.resolve_attempt_by_id(job_entity.id, attempt_id, workspace)
            except (JobHasNoAttemptError, JobOperationConflictError) as exc:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
            if resolved is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Attempt '{attempt_id}' for job '{name}' not found in workspace '{workspace}'.",
                )
            resolved_attempt_id = resolved[1].id

        results, _ = await dispatcher.list_results(
            job_id=job_entity.id,
            workspace=workspace,
            sort=sort,
            attempt_id=resolved_attempt_id,
        )
        return HelixJobListResultResponse(data=[r.to_response() for r in results])


@router.get(
    "/v2/workspaces/{workspace}/jobs/{job}/results/{name}",
    status_code=status.HTTP_200_OK,
    response_model_exclude_none=True,
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Not Found"},
    },
)
async def get_job_result(
    job: str,
    name: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobResultResponse:
    """Get a specific job result by its job-wide unique name."""
    with scoped_app_ctx(JobContext(id=job, result_name=name)), job_operation_errors("read result", job, workspace):
        result = await dispatcher.get_result(job, name, workspace)
        if not result:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Result '{name}' for job '{job}' not found in workspace '{workspace}'.",
            )
        return result.to_response()


@router.get(
    "/v2/workspaces/{workspace}/jobs/{job}/results/{name}/download",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_200_OK: {
            "description": "Successful Response",
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
            },
        },
        status.HTTP_404_NOT_FOUND: {"description": "Not Found"},
    },
    response_class=FileResponse,
)
async def download_job_result(
    job: str,
    name: str,
    workspace: str,
    background_tasks: BackgroundTasks,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
    files_client: AsyncFilesClient = Depends(dep_files_client),
) -> FileResponse:
    """Download a job result file."""
    with scoped_app_ctx(JobContext(id=job, result_name=name)), job_operation_errors("download result", job, workspace):
        result = await dispatcher.get_result(job, name, workspace)
        if not result:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Result '{name}' for job '{job}' not found in workspace '{workspace}'.",
            )

        filename, tmp_dir_path = await download_from_result_info(
            result_name=name,
            job_name=job,
            workspace=workspace,
            artifact_url=result.artifact_url,
            files_client=files_client,
        )
        background_tasks.add_task(lambda: tmp_dir_path.cleanup_tmp_dir())
        return FileResponse(path=tmp_dir_path.path, filename=filename, background=background_tasks)


# Job Steps Endpoints
@step_routes.get(
    "/v2/workspaces/{workspace}/jobs/{name}/steps",
    response_model_exclude_none=True,
    openapi_extra=generate_openapi_extra_params(
        filter_schema=HelixJobStepsListFilter,
        filter_description="Filter steps by job, status, and source.",
    ),
)
async def list_steps(
    name: str,
    workspace: str,
    page_params: PageParams = Depends(make_page_dep(default_size=25)),
    sort: HelixJobSortField = Query(
        default=HelixJobSortField.CREATED_AT_ASC,
        description="The field to sort by. To sort in decreasing order, use `-` in front of the field name.",
    ),
    filter: HelixJobStepsListFilter = Depends(get_platform_jobs_steps_list_filter),
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> Page[HelixJobStepWithContext]:
    """List job steps with pagination and filtering."""
    with scoped_app_ctx(JobContext(id=name)):
        if name != "-":
            filter.job = name

        steps, total_count = await dispatcher.list_steps(
            filter=filter, sort=sort, limit=page_params.page_size, offset=page_params.offset, workspace=workspace
        )

        dumped = filter.model_dump(mode="json", exclude_none=True)
        return Page(
            data=steps,
            pagination=PaginationData(
                page=page_params.page,
                page_size=page_params.page_size,
                current_page_size=len(steps),
                total_pages=int(math.ceil(total_count / page_params.page_size)) if total_count > 0 else 1,
                total_results=total_count,
            ),
            sort=sort,
            filter=dumped or None,
        )


@router.get(
    "/v2/workspaces/{workspace}/jobs/{job}/steps/{name}",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Not Found"},
    },
)
async def get_job_step(
    job: str,
    name: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobStep:
    """Get a specific job step."""
    with scoped_app_ctx(JobContext(id=job, step_name=name)), job_operation_errors("read step", job, workspace):
        step = await dispatcher.get_current_job_step_by_name(job, name, workspace)
        if not step:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Step '{name}' for job '{job}' not found in workspace '{workspace}'.",
            )
        return step


@router.patch(
    "/v2/workspaces/{workspace}/jobs/{job}/steps/{name}/status",
    dependencies=[Depends(require_member_lifecycle_service)],
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Not Found"},
        status.HTTP_409_CONFLICT: {"description": "Conflict"},
    },
)
async def update_job_step_status(
    job: str,
    name: str,
    request: HelixJobStatusUpdateRequest,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobStep:
    """Update a job step status."""
    with scoped_app_ctx(JobContext(id=job, step_name=name)), job_operation_errors("update step", job, workspace):
        step_entity = await dispatcher.get_current_job_step_by_name(job, name, workspace)
        if not step_entity:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Step '{name}' for job '{job}' not found in workspace '{workspace}'.",
            )

        try:
            step_entity, _ = await dispatcher.update_job_status_from_step(
                step_entity,
                request.status,
                status_details=request.status_details,
                error_details=request.error_details,
                expected_step_id=request.expected_step_id,
            )
        except StateTransitionConflictError as exc:
            logger.info(
                "Cannot update job step '%s' for job '%s' to status '%s'",
                sanitize_for_log(name),
                sanitize_for_log(job),
                sanitize_for_log(request.status),
                exc_info=True,
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cannot update job step '{name}' to status '{request.status}' from its current state. "
                    "Refresh the step status and try again."
                ),
            ) from exc
        except EntityConflictError as exc:
            logger.info(
                "Conflict updating job step '%s' for job '%s'",
                sanitize_for_log(name),
                sanitize_for_log(job),
                exc_info=True,
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Conflict updating job step: it was modified by another request. Refresh the step and retry.",
            ) from exc
        except JobStatusUpdateSkippedError:
            logger.info(
                "Skipping job step status update because the job was deleted",
                extra={
                    "job": sanitize_for_log(job),
                    "step": sanitize_for_log(name),
                    "workspace": sanitize_for_log(workspace),
                },
            )

        return step_entity


@step_routes.get(
    "/v2/workspaces/{workspace}/jobs/{job}/attempts/{attempt}/steps",
    response_model_exclude_none=True,
    openapi_extra=generate_openapi_extra_params(
        filter_schema=HelixAttemptStepsListFilter,
        filter_description="Filter steps within the selected attempt.",
    ),
)
async def list_attempt_steps(
    job: str,
    attempt: str,
    workspace: str,
    page_params: PageParams = Depends(make_page_dep(default_size=25)),
    sort: HelixJobSortField = Query(default=HelixJobSortField.CREATED_AT_ASC),
    parsed: ParsedFilter = Depends(make_filter_dep(HelixAttemptStepsListFilter)),
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> Page[HelixJobStepWithContext]:
    """List steps for one attempt."""
    with scoped_app_ctx(JobContext(id=job)):
        try:
            result = await dispatcher.list_attempt_steps(
                job,
                attempt,
                workspace,
                parsed,
                page=page_params.page,
                page_size=page_params.page_size,
                sort=sort,
            )
        except (JobHasNoAttemptError, JobOperationConflictError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Attempt '{attempt}' for job '{job}' not found in workspace '{workspace}'.",
            )
        steps, total_count = result
        return Page(
            data=steps,
            pagination=PaginationData(
                page=page_params.page,
                page_size=page_params.page_size,
                current_page_size=len(steps),
                total_pages=int(math.ceil(total_count / page_params.page_size)) if total_count > 0 else 1,
                total_results=total_count,
            ),
            sort=sort,
            filter=parsed.to_response(),
        )


@router.get(
    "/v2/workspaces/{workspace}/jobs/{job}/attempts/{attempt}/steps/{name}",
    responses={status.HTTP_404_NOT_FOUND: {"description": "Attempt step not found"}},
    status_code=status.HTTP_200_OK,
)
async def get_attempt_step(
    job: str,
    attempt: str,
    name: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobStep:
    """Get a step from one attempt."""
    with scoped_app_ctx(JobContext(id=job, step_name=name)):
        try:
            step = await dispatcher.get_attempt_step_by_name(job, attempt, name, workspace)
        except (JobHasNoAttemptError, JobOperationConflictError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        if step is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Step '{name}' for attempt '{attempt}' of job '{job}' not found.",
            )
        return step


@router.patch(
    "/v2/workspaces/{workspace}/jobs/{job}/attempts/{attempt}/steps/{name}/status",
    dependencies=[Depends(require_member_lifecycle_service)],
    status_code=status.HTTP_200_OK,
)
async def update_attempt_step_status(
    job: str,
    attempt: str,
    name: str,
    request: HelixJobStatusUpdateRequest,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobStep:
    """Update a step selected through a concrete attempt."""
    with scoped_app_ctx(JobContext(id=job, step_name=name)):
        try:
            step = await dispatcher.get_attempt_step_by_name(job, attempt, name, workspace)
        except (JobHasNoAttemptError, JobOperationConflictError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        if step is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Step '{name}' for attempt '{attempt}' of job '{job}' not found.",
            )
        try:
            step, _ = await dispatcher.update_job_status_from_step(
                step,
                request.status,
                status_details=request.status_details,
                error_details=request.error_details,
                expected_step_id=request.expected_step_id,
            )
        except (StateTransitionConflictError, EntityConflictError, JobOperationConflictError) as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Conflict updating job step. Refresh the step and retry.",
            ) from exc
        except JobStatusUpdateSkippedError:
            logger.info(
                "Skipping job step status update because the job was deleted",
                extra={
                    "job": sanitize_for_log(job),
                    "step": sanitize_for_log(name),
                    "workspace": sanitize_for_log(workspace),
                    "attempt": sanitize_for_log(attempt),
                },
            )
        return step


# Job Tasks Endpoints
@router.get(
    "/v2/workspaces/{workspace}/jobs/{job}/steps/{name}/tasks",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Not Found"},
    },
)
async def list_job_step_tasks(
    job: str,
    name: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobListTaskResponse:
    """List tasks for a job step."""
    with scoped_app_ctx(JobContext(id=job, step_name=name)), job_operation_errors("list tasks", job, workspace):
        job_entity = await dispatcher.get_job(job, workspace)
        if not job_entity:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{job}' not found in workspace '{workspace}'.",
            )

        resolved = await dispatcher.resolve_attempt_by_id(job_entity.id, "current", workspace)
        step_entity = None if resolved is None else await dispatcher.get_step_for_attempt(*resolved, name)
        if not step_entity:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Step '{name}' for job '{job}' not found in workspace '{workspace}'.",
            )

        return HelixJobListTaskResponse(data=await dispatcher.list_tasks(step_entity.id, workspace=workspace))


@router.get(
    "/v2/workspaces/{workspace}/jobs/{job}/steps/{step}/tasks/{name}",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_200_OK: {"description": "Successful Response"},
        status.HTTP_404_NOT_FOUND: {"description": "Not Found"},
    },
)
async def get_job_step_task(
    job: str,
    step: str,
    name: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobTask:
    """Get a specific job step task."""
    with (
        scoped_app_ctx(JobContext(id=job, step_name=step, task_id=name)),
        job_operation_errors("read task", job, workspace),
    ):
        step_entity = await dispatcher.get_current_job_step_by_name(job, step, workspace)
        if not step_entity:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Step '{step}' for job '{job}' not found in workspace '{workspace}'.",
            )

        task = await dispatcher.get_task(step_entity.id, name, workspace)
        if not task:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(f"Task '{name}' for step '{step}' of job '{job}' not found in workspace '{workspace}'."),
            )
        return task


@router.get(
    "/v2/workspaces/{workspace}/jobs/{job}/attempts/{attempt}/steps/{step}/tasks",
    status_code=status.HTTP_200_OK,
)
async def list_attempt_step_tasks(
    job: str,
    attempt: str,
    step: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobListTaskResponse:
    """List tasks after validating the job, attempt, and step chain."""
    try:
        step_entity = await dispatcher.get_attempt_step_by_name(job, attempt, step, workspace)
    except (JobHasNoAttemptError, JobOperationConflictError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if step_entity is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Step '{step}' for attempt '{attempt}' of job '{job}' not found.",
        )
    return HelixJobListTaskResponse(data=await dispatcher.list_tasks(step_entity.id, workspace))


@router.put(
    "/v2/workspaces/{workspace}/jobs/{job}/attempts/{attempt}/steps/{step}/tasks/{name}",
    responses={status.HTTP_404_NOT_FOUND: {"description": "Attempt or step not found"}},
    status_code=status.HTTP_200_OK,
)
async def update_attempt_step_task(
    job: str,
    attempt: str,
    step: str,
    name: str,
    update: HelixJobTaskUpdate,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobTask:
    """Create or update a task under one concrete attempt step."""
    try:
        resolved = await dispatcher.resolve_attempt(job, attempt, workspace)
        step_entity = None
        if resolved is not None:
            selected_job, selected_attempt = resolved
            step_entity = await dispatcher.get_step_for_attempt(selected_job, selected_attempt, step)
    except (JobHasNoAttemptError, JobOperationConflictError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if resolved is None or step_entity is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Step '{step}' for attempt '{attempt}' of job '{job}' not found.",
        )
    job_entity, _ = resolved
    with job_operation_errors("update task", job_entity.id, workspace):
        return await dispatcher.create_or_update_task(job_entity.id, name, workspace, update, step_entity)


@router.get(
    "/v2/workspaces/{workspace}/jobs/{job}/attempts/{attempt}/steps/{step}/tasks/{name}",
    responses={status.HTTP_404_NOT_FOUND: {"description": "Attempt step or task not found"}},
    status_code=status.HTTP_200_OK,
)
async def get_attempt_step_task(
    job: str,
    attempt: str,
    step: str,
    name: str,
    workspace: str,
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJobTask:
    """Get a task under one concrete attempt step."""
    try:
        step_entity = await dispatcher.get_attempt_step_by_name(job, attempt, step, workspace)
    except (JobHasNoAttemptError, JobOperationConflictError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if step_entity is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Step '{step}' for attempt '{attempt}' of job '{job}' not found.",
        )
    task = await dispatcher.get_task(step_entity.id, name, workspace)
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Task '{name}' for step '{step}' of attempt '{attempt}' not found.",
        )
    return task
