# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import copy
import json
import logging
import re
import weakref
from typing import Any, Dict, List, Optional, Tuple, TypeVar

from nemo_helix_plugin.client.errors import BadRequestError, UnprocessableEntityError
from nemo_helix_plugin.client.errors import NotFoundError as ClientNotFoundError
from nemo_helix_plugin.client.errors import PermissionDeniedError as ClientPermissionDeniedError
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.files.types import CreateFilesetRequest
from nemo_helix_plugin.jobs.types import JobControl, derive_job_fileset_name
from nemo_helix_plugin.openshell.authorization import authorize_provider_references
from nemo_helix_plugin.refs import parse_entity_ref
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nhx.common.api.filter import ComparisonOperation, FilterOperator
from nhx.common.api.parsed_filter import ParsedFilter
from nhx.common.auth import AuthContext
from nhx.common.entities import SYSTEM_WORKSPACE
from nhx.common.entities.client import EntityClient, EntityConflictError, EntityNotFoundError
from nhx.common.jobs.schemas import (
    HelixJobStatus,
    HelixJobStatusResponse,
    HelixJobStepStatusResponse,
    HelixJobTaskStatusResponse,
)
from nhx.common.observability import create_counter
from nhx.core.jobs.api.v2.jobs.schemas import (
    CreateHelixJobRequest,
    HelixJobAttemptResponse,
    HelixJobAttemptSortField,
    HelixJobListSortField,
    HelixJobResponse,
    HelixJobSortField,
    HelixJobStepsListFilter,
    HelixJobStepWithContext,
    HelixJobTaskUpdate,
    UpdateHelixJobRequest,
    get_model_id,
    job_artifact_base_path,
)
from nhx.core.jobs.app.constants import (
    ERROR_CAUSE,
    IMAGE_DIGEST_AT_SAVE,
    IMAGE_DIGEST_STEP,
    JOB_TASK_CLEANUP_PENDING_KEY,
    PAUSE_REASON,
    PREEMPTION_COUNT,
    STORAGE_RECLAIMED_AT,
    USER_PAUSED,
)
from nhx.core.jobs.app.lifecycle import (
    attempt_can_transition,
    clear_image_comparison,
    rerun_status_details,
    saved_image_digest_for_step,
    with_lifecycle_timestamps,
)
from nhx.core.jobs.app.schemas import (
    HelixJobSpec,
)
from nhx.core.jobs.config import config as jobs_config
from nhx.core.jobs.controllers.backends.base import validate_step_environment
from nhx.core.jobs.entities import (
    STEP_SPEC_NAME_CONFIG_KEY,
    HelixJob,
    HelixJobAttempt,
    HelixJobResult,
    HelixJobStep,
    HelixJobStorageReclaim,
    HelixJobTask,
    get_step_spec_name,
)
from nhx.core.jobs.metrics import record_job_run_metrics
from nhx.core.jobs.telemetry import (
    build_job_run_observation,
    build_job_run_telemetry_from_observation,
    emit_job_run_event,
)
from opentelemetry import metrics, trace
from pydantic import ValidationError

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)
meter = metrics.get_meter(__name__)


class StateTransitionConflictError(Exception):
    """Exception raised when a state transition is invalid."""


class JobOperationConflictError(Exception):
    """Exception raised when a job operation cannot proceed in the job's current state."""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class PauseTTLLimitError(Exception):
    """Exception raised when a pause window is longer than the platform maximum."""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class JobAlreadyExistsError(ValueError):
    """Exception raised when creating a job whose name is already in use."""


class JobStorageReclaimPendingError(ValueError):
    """Exception raised when a deleted job with the same name still has storage to reclaim."""


class JobDeletionConflictError(ValueError):
    """Exception raised when deleting a job that is not safe to hard-delete."""


class JobStatusUpdateSkippedError(Exception):
    """Raised when a status update loses a race with job deletion."""


class JobSecretValidationError(ValueError):
    """Exception raised when a job's secret references cannot be validated."""


class InlineJobSecretError(JobSecretValidationError):
    """Raised when a job spec contains inline secret material."""


def reject_inline_job_secrets(job_spec: HelixJobSpec) -> None:
    if any(secret.value is not None for secret in job_spec.secrets or []):
        raise InlineJobSecretError(
            "Inline secrets in secrets[].value are not accepted. "
            "Create a secret in the Secrets service and reference it by name with from_secret."
        )


class JobEnvironmentValidationError(JobSecretValidationError):
    """Exception raised when a job step's environment names are reserved or malformed."""


async def authorize_job_secrets(
    job_spec: HelixJobSpec, job_workspace: str, *, secrets: AsyncSecretsClient, files: AsyncFilesClient
) -> None:
    """Check, as the caller, every Secret and gateway credential the steps declare, and record each Secret's ID."""
    validate_job_environment(job_spec, job_workspace)
    # Ensure that any referenced secrets in steps exist and the user has access (user-scoped client).
    for step in job_spec.steps:
        if step.gateway_providers:
            try:
                await authorize_provider_references(
                    step.gateway_providers, workspace=job_workspace, secrets_client=secrets
                )
                for ref in step.gateway_read_filesets:
                    parsed = parse_entity_ref(ref, default_workspace=job_workspace)
                    await files.get_fileset(workspace=parsed.workspace, name=parsed.name)
            except (
                BadRequestError,
                ClientNotFoundError,
                ClientPermissionDeniedError,
                UnprocessableEntityError,
            ) as exc:
                raise JobSecretValidationError(
                    "A gateway credential or input fileset is not accessible to the caller."
                ) from exc
        secret_ids: dict[str, str | None] = {}
        for ref in step.declared_secrets(job_workspace):
            workspace, secret_name = ref.split("/", 1)
            try:
                secret_ids[ref] = (await secrets.get_secret(name=secret_name, workspace=workspace)).id
            except ClientNotFoundError as exc:
                raise JobSecretValidationError(f"Secret '{workspace}/{secret_name}' not found.") from exc
            except ClientPermissionDeniedError as exc:
                raise JobSecretValidationError(
                    f"User does not have access to secret '{workspace}/{secret_name}'."
                ) from exc
            except (BadRequestError, UnprocessableEntityError) as exc:
                raise JobSecretValidationError(f"Invalid Secret reference '{workspace}/{secret_name}'.") from exc
        step.secret_ids = secret_ids


def refuse_replaced_secrets(job_spec: HelixJobSpec, recorded: list[dict[str, str | None]]) -> None:
    """Refuse a Secret whose ID differs from the one recorded when the user submitted the job group.

    ``recorded`` holds each step's ``secret_ids`` from before the latest check. A ref with no recorded ID keeps the
    one just found: it was stored before IDs were recorded.
    """
    for step, ids in zip(job_spec.steps, recorded, strict=True):
        replaced = sorted(ref for ref, secret_id in step.secret_ids.items() if ids.get(ref, secret_id) != secret_id)
        if replaced:
            raise JobSecretValidationError(
                f"Secret '{replaced[0]}' was replaced after the job group was submitted: it no longer has the ID the "
                "group was authorized with. Resubmit the job group to use the new Secret."
            )


def validate_job_environment(job_spec: HelixJobSpec, workspace: str) -> None:
    for step in job_spec.steps:
        try:
            validate_step_environment(step.environment or [], source="Job step environment keys")
            for env_var in step.environment or []:
                if env_var.from_secret:
                    parse_entity_ref(env_var.from_secret.name, default_workspace=workspace)
            if step.gateway_providers:
                for ref in step.gateway_read_filesets:
                    parse_entity_ref(ref, default_workspace=workspace)
        except ValueError as exc:
            raise JobEnvironmentValidationError(str(exc)) from exc


class JobOutputLocationError(ValueError):
    """Exception raised when a job's output_location references a fileset that does not exist."""


class JobSetupFailedError(Exception):
    """Raised when creation fails after the Job was stored as ``creation_pending``.

    The stored Job stays for the controller to clean up. Sending the create again would store another
    Job under a new generated name, or fail on the taken name, so callers must not retry it. The
    original failure is the ``__cause__``.
    """

    def __init__(self, job_name: str, workspace: str):
        super().__init__(f"Job '{job_name}' in workspace '{workspace}' was stored, but its setup failed.")
        self.job_name = job_name
        self.workspace = workspace


_AUTO_NAME_SOURCE_MAX_LENGTH = 20
_AUTO_NAME_FALLBACK_PREFIX = "job"


def generate_job_name(source: str, short_id: str) -> str:
    """Return ``{source prefix}-{short_id}``, valid both as a job name and inside ``job-fileset-{name}``."""
    prefix = re.sub(r"[^a-z0-9@.+_]+", "-", source.lower())
    prefix = re.sub(r"^[^a-z]+", "", prefix)[:_AUTO_NAME_SOURCE_MAX_LENGTH].rstrip("-")
    return f"{prefix or _AUTO_NAME_FALLBACK_PREFIX}-{short_id}"


class JobHasNoAttemptError(ValueError):
    """Raised when the reserved current selector is used before a job has run."""


operations_counter = create_counter(
    meter=meter,
    subsystem="jobs",
    name="dispatch.operations.total",
    description="Total number of job dispatcher operations performed",
)

_DELETE_PAGE_SIZE = 1000
# IDs per store query when fetching the attempts and jobs of a page of steps. The IDs travel in the
# query string of a GET, so the batch stays small enough for proxies and ingress URL limits.
_ENRICHMENT_BATCH_SIZE = 100
_JOB_MUTATION_LOCKS: weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock] = weakref.WeakValueDictionary()
_JOB_RUN_OBSERVED_STATUSES = frozenset(
    {
        HelixJobStatus.COMPLETED,
        HelixJobStatus.ERROR,
        HelixJobStatus.CANCELLED,
        HelixJobStatus.PAUSED,
    }
)
EntityT = TypeVar("EntityT")


def _should_emit_job_run_telemetry(
    previous_status: HelixJobStatus,
    new_status: HelixJobStatus,
) -> bool:
    return previous_status not in _JOB_RUN_OBSERVED_STATUSES and new_status in _JOB_RUN_OBSERVED_STATUSES


def _get_job_mutation_lock(job_name: str, workspace: str) -> asyncio.Lock:
    """Return the process-local lock for a job's mutable state.

    This serializes delete, rerun, status updates, and same-process associated
    record writes inside one API worker. It does not coordinate across API
    replicas; multi-replica deployments need a store-level lease or conditional
    delete to close that gap durably.
    """
    key = (workspace, job_name)
    lock = _JOB_MUTATION_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _JOB_MUTATION_LOCKS[key] = lock
    return lock


def _reject_pause_ttl_over_maximum(pause_ttl_seconds: int | None) -> None:
    """Reject a pause window longer than the platform maximum."""
    if pause_ttl_seconds is None:
        return
    maximum = jobs_config.storage.maximum_pause_ttl_seconds
    if pause_ttl_seconds > maximum:
        raise PauseTTLLimitError(f"pause_ttl_seconds cannot exceed the platform maximum of {maximum} seconds.")


def _task_state(task: HelixJobTask) -> tuple[Any, ...]:
    """The fields a task update can change, copied so later in-place merges do not alter them."""
    return (task.status, copy.deepcopy(task.status_details), copy.deepcopy(task.error_details), task.error_stack)


def _keep_reported_cause(reported: dict[str, Any] | None, update: dict[str, Any]) -> dict[str, Any]:
    """Return the error details after ``update`` arrives for an error already ``reported``.

    A task that classified its own failure reports a ``cause`` key, None when no rule matched. A later error
    for the same failure, such as the controller's when the process exits, only sees the exit, so it adds
    keys without replacing what the task reported.
    """
    if reported and ERROR_CAUSE in reported:
        return {**update, **reported}
    return update


def create_platform_job_response(job: HelixJob, attempt: HelixJobAttempt | None) -> HelixJobResponse:
    """Helper to create HelixJobResponse from job and attempt entities."""
    ownership = job.ownership
    if hasattr(ownership, "model_dump"):
        ownership = ownership.model_dump()  # type: ignore
    return HelixJobResponse(
        created_by=job.created_by,
        id=job.id,
        attempt_id=attempt.id if attempt is not None else None,
        name=job.name,
        description=job.description,
        workspace=job.workspace,
        project=job.project,
        created_at=job.created_at,  # type: ignore
        updated_at=job.updated_at,  # type: ignore
        source=job.source,
        spec=job.spec,
        platform_spec=job.platform_spec,
        control=job.control,
        fileset=job.fileset,
        output_location=job.output_location,
        status=(job.status or HelixJobStatus.CREATED)
        if job.status in HelixJobStatus.lifecycle_pending() or attempt is None
        else attempt.status,
        status_details=attempt.status_details if attempt is not None else {},
        error_details=attempt.error_details if attempt is not None else None,
        ownership=ownership,
        custom_fields=job.custom_fields,
    )


def create_attempt_response(attempt: HelixJobAttempt, *, current_attempt_id: str | None) -> HelixJobAttemptResponse:
    """Convert an attempt entity into the public attempt response."""
    if attempt.created_at is None or attempt.updated_at is None:
        raise ValueError(f"Attempt '{attempt.id}' is missing persistence timestamps.")
    return HelixJobAttemptResponse(
        id=attempt.id,
        name=attempt.name,
        job=attempt.job,
        workspace=attempt.workspace,
        seq=attempt.seq,
        spec=attempt.spec,
        platform_spec=attempt.platform_spec,
        status=attempt.status,
        status_details=attempt.status_details,
        error_details=attempt.error_details,
        created_at=attempt.created_at,
        updated_at=attempt.updated_at,
        is_current=attempt.id == current_attempt_id,
    )


def _format_status_for_message(status: HelixJobStatus | str) -> str:
    if isinstance(status, HelixJobStatus):
        return status.value
    return str(status)


class JobDispatcher:
    """Job Dispatcher for managing job lifecycle and interactions with job related repositories."""

    def __init__(
        self,
        store: EntityClient,
        files: AsyncFilesClient,
        secrets: AsyncSecretsClient,
        system_store: EntityClient | None = None,
    ):
        self.store = store
        # Storage reclaim records live in the system workspace, which callers can only read.
        # Write them as the jobs service. Tests pass a single store for both.
        self.system_store = system_store if system_store is not None else store
        self.files = files
        self.secrets = secrets

    # =========================================================================
    # Job Operations
    # =========================================================================

    async def validate_job_secrets(self, job_spec: HelixJobSpec, job_workspace: str) -> None:
        await authorize_job_secrets(job_spec, job_workspace, secrets=self.secrets, files=self.files)

    async def create_job(
        self,
        job_req: CreateHelixJobRequest,
        workspace: str,
        auth_context: Optional[AuthContext] = None,
    ) -> HelixJobResponse:
        """Create a new job and its first step."""
        return await self._create_job(job_req, workspace, auth_context=auth_context)

    async def create_group_member(
        self,
        job_req: CreateHelixJobRequest,
        workspace: str,
        *,
        group_id: str,
        auth_context: AuthContext,
    ) -> HelixJobResponse:
        try:
            return await self._create_job(job_req, workspace, auth_context, group_id=group_id)
        except JobSetupFailedError as exc:
            # The group controller finds the stored Job by its derived name and decides
            # from the original failure whether the member failed or should be retried.
            if exc.__cause__ is None:
                raise
            raise exc.__cause__ from None

    async def _create_job(
        self,
        job_req: CreateHelixJobRequest,
        workspace: str,
        auth_context: Optional[AuthContext] = None,
        *,
        group_id: str | None = None,
    ) -> HelixJobResponse:
        """Reserve the Job name through store uniqueness, then publish setup through its version fence."""
        job_name = job_req.name
        if job_name is not None and group_id is None:
            # Check if a job with the same name already exists
            try:
                existing_job = await self.store.get(HelixJob, job_name, workspace=workspace)
                if existing_job:
                    raise JobAlreadyExistsError(
                        f"Job with name '{job_name}' already exists in workspace '{workspace}'."
                    )
            except EntityNotFoundError:
                pass  # Job does not exist, proceed to create

        platform_spec = job_req.platform_spec
        control = job_req.control or JobControl()
        _reject_pause_ttl_over_maximum(control.pause_ttl_seconds)

        reject_inline_job_secrets(platform_spec)
        # A member keeps the Secret IDs recorded when its group was submitted.
        recorded = [dict(step.secret_ids) for step in platform_spec.steps]
        await self.validate_job_secrets(platform_spec, workspace)
        if group_id is not None:
            refuse_replaced_secrets(platform_spec, recorded)

        if not job_name:
            job_name = generate_job_name(job_req.source, get_model_id("job")[-8:])
        if group_id is None:
            await self._reject_pending_storage_reclaim(job_name, workspace)

        # Validate the destination before persistence; allocate only after the owner exists.
        if job_req.output_location is not None:
            try:
                await self.files.get_fileset(name=job_req.output_location, workspace=workspace)
            except (ClientNotFoundError, ClientPermissionDeniedError) as exc:
                raise JobOutputLocationError(
                    f"fileset '{job_req.output_location}' not found or not accessible in workspace '{workspace}'"
                ) from exc
            fileset_name = job_req.output_location
            fileset_request = None
        else:
            try:
                fileset_owner = get_model_id("group-member") if group_id is not None else job_name
                fileset_request = CreateFilesetRequest(name=derive_job_fileset_name(fileset_owner, workspace))
            except ValidationError as exc:
                raise RuntimeError(f"job name '{job_name}' cannot name its artifact fileset") from exc
            fileset_name = fileset_request.name

        # Persist the Job before allocating its storage.
        job = HelixJob(
            name=job_name,
            workspace=workspace,
            project=job_req.project,
            description=job_req.description,
            source=job_req.source,
            spec=job_req.spec,
            platform_spec=platform_spec,
            control=control,
            fileset=fileset_name,
            output_location=job_req.output_location,
            status=HelixJobStatus.CREATION_PENDING,
            ownership=job_req.ownership,
            custom_fields=job_req.custom_fields,
        )
        if group_id is not None:
            job.with_group_parent(group_id)
        job = await self.store.create(job.with_auth_context(auth_context))

        try:
            return await self._finish_job_setup(job, fileset_request, workspace, auth_context=auth_context)
        except Exception as exc:
            raise JobSetupFailedError(job.name, workspace) from exc

    async def _finish_job_setup(
        self,
        job: HelixJob,
        fileset_request: CreateFilesetRequest | None,
        workspace: str,
        auth_context: Optional[AuthContext] = None,
    ) -> HelixJobResponse:
        """Allocate the stored ``creation_pending`` Job's artifacts and publish it as ``created``."""
        if fileset_request is not None:
            allocated = (
                await self.files.with_retry(RetryPolicy(max_retries=0)).create_fileset(
                    body=fileset_request, workspace=workspace
                )
            ).data()
            job.fileset = allocated.name
            job.fileset_id = allocated.id
            job.with_auth_context(auth_context)
            job = await self.store.update(job)

        if job.parent is not None:
            return create_platform_job_response(job, None)
        return await self._publish_initial_job(job, auth_context)

    async def _publish_initial_job(self, job: HelixJob, auth_context: AuthContext | None) -> HelixJobResponse:
        attempt = None
        if job.platform_spec.steps:
            attempt = await self.store.create(
                HelixJobAttempt(
                    name=get_model_id("att"),
                    workspace=job.workspace,
                    job=job.id,
                    seq=0,
                    status=HelixJobStatus.CREATED,
                    spec=job.spec,
                    platform_spec=job.platform_spec,
                ).with_auth_context(auth_context)
            )
            await self._start_attempt(job, attempt)
            job.current_attempt_id = attempt.id
        # This is the final setup write. Never refetch a version to resume setup.
        job.status = HelixJobStatus.CREATED
        job.with_auth_context(auth_context)
        job = await self.store.update(job)
        result = create_platform_job_response(job, attempt)
        logger.info("Created new job", extra={"job": job.name, "workspace": job.workspace})

        operations_counter.add(1, attributes={"operation": "create_job"})
        return result

    async def get_job(self, identifier: str, workspace: str) -> HelixJobResponse | None:
        """Get a platform job by name or ID, with its current attempt.

        ``nemo jobs list`` leads with the job ``id`` (the ``platform-job-...``
        value), while jobs are stored keyed by ``name``. Resolve the stable ID
        first, then fall back to a workspace-scoped name lookup. The ID lookup
        is workspace-agnostic, so its result is accepted only when it lives in
        the requested workspace.
        """
        job_entity = await self.resolve_job(identifier, workspace)
        if job_entity is None:
            return None
        attempt = await self._current_attempt_for_job(job_entity)
        return create_platform_job_response(job_entity, attempt)

    async def _current_attempt_for_job(
        self, job: HelixJob, *, reader: EntityClient | None = None
    ) -> HelixJobAttempt | None:
        if job.current_attempt_id is None:
            return None
        attempt = await self.get_attempt(job.current_attempt_id, reader=reader)
        if attempt is None:
            reason = "missing"
        elif attempt.workspace != job.workspace:
            reason = "workspace_mismatch"
        elif attempt.job != job.id:
            reason = "job_mismatch"
        else:
            return attempt
        logger.error(
            "Invalid current Attempt reference",
            extra={"job": job.id, "workspace": job.workspace, "attempt": job.current_attempt_id, "reason": reason},
        )
        raise JobHasNoAttemptError(f"Current attempt for job '{job.name}' does not exist.")

    async def _preserve_attempt_identity(self, job: HelixJob, attempt: HelixJobAttempt) -> None:
        """Save a legacy attempt's identity before changing the Job. Both reads must include protected fields."""
        if attempt.auth_context is None and job.auth_context is not None:
            await self.store.update(attempt.with_auth_context(job.auth_context))

    @staticmethod
    def _require_published(job: HelixJob) -> None:
        if job.status in HelixJobStatus.lifecycle_pending():
            raise JobOperationConflictError(f"Job '{job.name}' has creation or deletion pending.")

    async def resolve_job(self, identifier: str, workspace: str) -> Optional[HelixJob]:
        """Resolve a job by ID, falling back to its name within the workspace."""
        job_entity = await self._get_job_by_id_optional(identifier)
        if job_entity is not None and job_entity.workspace == workspace:
            return job_entity
        try:
            return await self.store.get(HelixJob, identifier, workspace=workspace)
        except EntityNotFoundError:
            return None

    async def update_job(
        self,
        identifier: str,
        workspace: str,
        update: UpdateHelixJobRequest,
        auth_context: AuthContext | None = None,
    ) -> HelixJobResponse | None:
        """Apply a validated partial update to a job definition or metadata."""
        resolved = await self.resolve_job(identifier, workspace)
        if resolved is None:
            return None
        fields = update.model_fields_set
        async with _get_job_mutation_lock(resolved.name, workspace):
            # Caller-scoped reads hide both protected identities. Persist changes as the caller.
            reader = self.store.as_service("jobs", internal=True)
            try:
                job = await reader.get_by_id(HelixJob, resolved.id)
            except EntityNotFoundError:
                return None
            if job.id != resolved.id or job.workspace != workspace:
                return None

            if job.parent is not None:
                raise JobOperationConflictError("Group member definitions and metadata are managed by the JobGroup.")
            self._require_published(job)
            if "spec" in fields:
                assert update.platform_spec is not None
                reject_inline_job_secrets(update.platform_spec)
                await self.validate_job_secrets(update.platform_spec, workspace)

            attempt = await self._current_attempt_for_job(job, reader=reader)

            if "description" in fields:
                job.description = update.description
            if "spec" in fields:
                assert update.spec is not None
                assert update.platform_spec is not None
                if attempt is not None:
                    await self._preserve_attempt_identity(job, attempt)
                job.spec = update.spec
                job.platform_spec = update.platform_spec
                # A replacement definition runs as its author, without the original service's grants.
                job.with_auth_context(auth_context)
            job = await self.store.update(job)
            operations_counter.add(1, attributes={"operation": "update_job"})
            return create_platform_job_response(job, attempt)

    async def list_jobs(
        self,
        parsed: ParsedFilter,
        workspace: str,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        sort: Optional[HelixJobListSortField] = None,
    ) -> Tuple[List[HelixJobResponse], int]:
        """List platform jobs with their current attempts."""
        # Calculate page from offset
        page = 1
        page_size = limit or 100
        if offset is not None and limit is not None:
            page = (offset // limit) + 1

        sort_str = sort.value if sort else "-created_at"

        response = await self.store.list(
            HelixJob,
            filter_operation=parsed.operation,
            page=page,
            page_size=page_size,
            workspace=workspace,
            sort=sort_str,
        )

        attempts_by_id = await self._list_current_attempts(response.data, workspace)
        job_outputs: list[HelixJobResponse] = []
        for job in response.data:
            attempt = attempts_by_id.get(job.current_attempt_id) if job.current_attempt_id is not None else None
            if job.current_attempt_id is not None and attempt is None:
                logger.warning(f"Attempt {job.current_attempt_id} not found for job {job.id}")
                if job.status not in HelixJobStatus.lifecycle_pending():
                    continue
            job_outputs.append(create_platform_job_response(job, attempt))

        return job_outputs, response.pagination.total_results

    async def delete_job(self, identifier: str, workspace: str, *, group_id: str | None = None) -> bool:
        """Durably request deletion; the sole controller removes the Job after cleanup."""
        if group_id is None:
            job = await self.resolve_job(identifier, workspace)
        else:
            job = await self._get_job_by_id_optional(identifier)
            if job is not None and job.parent != group_id:
                raise JobDeletionConflictError("The requested Job has different group ownership.")
        if job is None or job.workspace != workspace:
            return False
        if job.status == HelixJobStatus.DELETION_PENDING:
            return True
        if job.status != HelixJobStatus.CREATION_PENDING:
            attempts = await self._list_all_entities(HelixJobAttempt, filter_obj={"job": job.id}, workspace=workspace)
            for attempt in attempts:
                if not attempt.status.is_terminal():
                    raise JobDeletionConflictError(
                        f"Cannot delete job '{job.name}' while it is '{attempt.status.value}'. Cancel the job and wait for it to reach a terminal state before deleting."
                    )
                steps = await self._list_all_entities(
                    HelixJobStep, filter_obj={"attempt_id": attempt.id}, workspace=workspace
                )
                for step in steps:
                    if not step.status.is_terminal():
                        raise JobDeletionConflictError(
                            f"Cannot delete job '{job.name}' while step '{step.name}' is '{step.status.value}'. "
                            "Cancel the job and wait for it to reach a terminal state before deleting."
                        )
        job.status = HelixJobStatus.DELETION_PENDING
        # Preserve protected creator metadata while retaining the caller's mutation authority.
        stored = await self.store.as_service("jobs", internal=True).get_by_id(HelixJob, job.id)
        job.with_auth_context(stored.auth_context)
        await self.store.update(job)
        operations_counter.add(1, attributes={"operation": "delete_job"})
        return True

    async def _reject_pending_storage_reclaim(self, job_name: str, workspace: str) -> None:
        """Refuse a job name whose deleted predecessor's storage is not reclaimed yet.

        Job storage is keyed by name, so the pending reclaim would delete the new
        job's storage. The controller clears the record once the storage is gone. A
        failed check refuses the name too, since a record may still exist.
        """
        try:
            pending = await self.system_store.list(
                HelixJobStorageReclaim,
                filter_obj={"job_workspace": workspace, "job_name": job_name},
                workspace=SYSTEM_WORKSPACE,
            )
        except Exception as exc:
            logger.warning(
                "Could not check for a pending storage reclaim",
                extra={"job": job_name, "workspace": workspace},
                exc_info=True,
            )
            raise JobStorageReclaimPendingError(
                f"Could not confirm that storage of an earlier job named '{job_name}' in workspace '{workspace}' "
                "was reclaimed. Retry in a few seconds."
            ) from exc
        if pending.data:
            raise JobStorageReclaimPendingError(
                f"Storage of a deleted job named '{job_name}' in workspace '{workspace}' is still being reclaimed. "
                "Retry in a few seconds."
            )

    async def _list_all_entities(
        self,
        entity_type: type[EntityT],
        *,
        filter_obj: dict[str, Any],
        workspace: str,
        verify_total: bool = False,
    ) -> list[EntityT]:
        """Return every page for a filtered entity query."""
        page = 1
        expected_total = None
        entities: list[EntityT] = []
        while True:
            response = await self.store.list(
                entity_type,
                filter_obj=filter_obj,
                page=page,
                page_size=_DELETE_PAGE_SIZE,
                workspace=workspace,
            )
            pagination = response.pagination
            if verify_total:
                if page == 1:
                    expected_total = pagination.total_results
                if pagination.page != page or pagination.total_results != expected_total:
                    raise JobOperationConflictError("Job results changed while listing registrations")
            entities.extend(response.data)
            if pagination.page >= pagination.total_pages:
                if verify_total and len(entities) != expected_total:
                    raise JobOperationConflictError("Incomplete job result listing")
                return entities
            page = pagination.page + 1

    # =========================================================================
    # Attempt Operations
    # =========================================================================

    async def _start_attempt(self, job: HelixJob, attempt: HelixJobAttempt, *, resume: bool = False) -> None:
        """Create the first step of the new attempt."""
        first_step = attempt.get_first_step()
        # With parent-scoped uniqueness, step names are unique per attempt (parent)
        # Store original spec name in config for reference
        step_config = dict(first_step.config) if first_step.config else {}
        step_config[STEP_SPEC_NAME_CONFIG_KEY] = first_step.name
        try:
            await self.store.create(
                HelixJobStep(
                    name=first_step.name,  # Simple name, unique per attempt via parent-scoped uniqueness
                    workspace=job.workspace,
                    attempt_id=attempt.id,
                    config=step_config,
                    status=HelixJobStatus.CREATED,
                    status_details=saved_image_digest_for_step(attempt.status_details, first_step.name),
                )
            )
        except EntityConflictError:
            if not resume:
                raise
            step = await self.store.get(HelixJobStep, first_step.name, workspace=job.workspace, parent=attempt.id)
            if step.attempt_id != attempt.id or step.status.is_terminal():
                raise

        operations_counter.add(1, attributes={"operation": "start_attempt"})
        logger.info(
            "Created first step for job", extra={"job": job.name, "workspace": job.workspace, "step": first_step.name}
        )

    async def get_attempt(self, attempt_id: str, *, reader: EntityClient | None = None) -> Optional[HelixJobAttempt]:
        """Get an attempt by ID."""
        try:
            return await (reader or self.store).get_by_id(HelixJobAttempt, attempt_id)
        except EntityNotFoundError:
            return None

    async def resolve_attempt(
        self,
        job_identifier: str,
        attempt_identifier: str,
        workspace: str,
    ) -> tuple[HelixJob, HelixJobAttempt] | None:
        """Resolve an attempt by ID or the reserved current selector."""
        job = await self.resolve_job(job_identifier, workspace)
        if job is None:
            return None

        return await self._attempt_for_job(job, attempt_identifier, workspace)

    async def resolve_attempt_by_id(
        self, job_id: str, attempt_identifier: str, workspace: str
    ) -> tuple[HelixJob, HelixJobAttempt] | None:
        """Resolve an Attempt under an exact Job ID in the requested workspace."""
        job = await self._get_job_by_id_optional(job_id)
        if job is None or job.workspace != workspace:
            return None
        return await self._attempt_for_job(job, attempt_identifier, workspace)

    async def _attempt_for_job(
        self, job: HelixJob, attempt_identifier: str, workspace: str
    ) -> tuple[HelixJob, HelixJobAttempt] | None:
        self._require_published(job)
        if attempt_identifier == "current":
            if job.current_attempt_id is None:
                raise JobHasNoAttemptError(f"Job '{job.name}' has not run yet.")
            attempt = await self.get_attempt(job.current_attempt_id)
        else:
            attempt = await self.get_attempt(attempt_identifier)

        if attempt is None or attempt.workspace != workspace or attempt.job != job.id:
            return None
        return job, attempt

    async def list_attempts(
        self,
        job_identifier: str,
        workspace: str,
        parsed: ParsedFilter,
        *,
        page: int,
        page_size: int,
        sort: HelixJobAttemptSortField,
    ) -> tuple[list[HelixJobAttemptResponse], int] | None:
        """List attempts belonging to a job with store-backed pagination."""
        job = await self.resolve_job(job_identifier, workspace)
        if job is None:
            return None
        parsed.and_with(ComparisonOperation(operator=FilterOperator.EQ, field="data.job", value=job.id))
        response = await self.store.list(
            HelixJobAttempt,
            workspace=workspace,
            filter_operation=parsed.operation,
            sort=sort.value,
            page=page,
            page_size=page_size,
        )
        attempts = [
            create_attempt_response(attempt, current_attempt_id=job.current_attempt_id) for attempt in response.data
        ]
        operations_counter.add(1, attributes={"operation": "list_attempts"})
        return attempts, response.pagination.total_results

    async def _get_job_by_id_optional(self, job_id: str) -> Optional[HelixJob]:
        """Get a job by ID, returning None if not found."""
        try:
            return await self.store.get_by_id(HelixJob, job_id)
        except EntityNotFoundError:
            return None

    async def _list_by_ids(self, entity_type: type[EntityT], ids: set[str], workspace: str) -> dict[str, EntityT]:
        """Fetch entities by ID, a page of IDs per store query, keyed by ID. IDs with no entity are absent.

        One query per page replaces a request per ID. Each of those requests is an authorized call back
        into the platform, so a page of N steps cost about 2N of them.
        """
        found: dict[str, EntityT] = {}
        id_list = sorted(ids)
        for start in range(0, len(id_list), _ENRICHMENT_BATCH_SIZE):
            batch = id_list[start : start + _ENRICHMENT_BATCH_SIZE]
            response = await self.store.list(
                entity_type,
                filter_operation=ComparisonOperation(field="id", operator=FilterOperator.IN, value=batch),
                page_size=len(batch),
                workspace=workspace,
            )
            found.update({entity.id: entity for entity in response.data})
        return found

    async def _list_current_attempts(self, jobs: list[HelixJob], workspace: str) -> dict[str, HelixJobAttempt]:
        """Fetch the current attempt of every job in one store query, keyed by attempt ID."""
        attempt_ids = [job.current_attempt_id for job in jobs if job.current_attempt_id]
        if not attempt_ids:
            return {}
        response = await self.store.list(
            HelixJobAttempt,
            filter_operation=ComparisonOperation(field="id", operator=FilterOperator.IN, value=attempt_ids),
            page_size=len(attempt_ids),
            workspace=workspace,
        )
        return {attempt.id: attempt for attempt in response.data}

    async def get_current_attempt(self, job_name: str, workspace: str) -> Optional[HelixJobAttempt]:
        """Get the current attempt for a job."""
        job_entity = await self.resolve_job(job_name, workspace)
        if job_entity is None:
            return None
        self._require_published(job_entity)
        return await self._current_attempt_for_job(job_entity)

    # =========================================================================
    # Step Operations
    # =========================================================================

    async def get_current_job_step_by_name(
        self, job_name: str, step_name: str, workspace: str
    ) -> Optional[HelixJobStep]:
        """Get the current job step by name.

        With parent-scoped uniqueness, step names are exact matches (no suffix needed).
        The job_name parameter is the job's name (not entity ID), as received from API endpoints.
        If workspace is None, searches across all workspaces.
        """
        try:
            attempt = await self.get_current_attempt(job_name, workspace=workspace)
        except EntityNotFoundError:
            return None
        operations_counter.add(1, attributes={"operation": "get_current_job_step_by_name"})
        if not attempt:
            return None

        # Get all steps for the attempt and find the one matching the step name
        response = await self.store.list(
            HelixJobStep,
            filter_obj={"attempt_id": attempt.id},
            page_size=100,
            workspace=workspace,
        )
        # With parent-scoped uniqueness, step names are exact matches
        for step in response.data:
            if step.name == step_name:
                return step
        return None

    async def get_attempt_step_by_name(
        self,
        job_identifier: str,
        attempt_identifier: str,
        step_name: str,
        workspace: str,
    ) -> Optional[HelixJobStep]:
        """Get a step after validating its complete job/attempt parent chain."""
        resolved = await self.resolve_attempt(job_identifier, attempt_identifier, workspace)
        if resolved is None:
            return None
        job, attempt = resolved
        return await self.get_step_for_attempt(job, attempt, step_name)

    async def get_step_for_attempt(
        self, job: HelixJob, attempt: HelixJobAttempt, step_name: str
    ) -> HelixJobStep | None:
        if attempt.job != job.id or attempt.workspace != job.workspace:
            return None
        try:
            step = await self.store.get(HelixJobStep, step_name, workspace=job.workspace, parent=attempt.id)
        except EntityNotFoundError:
            return None
        return step if step.attempt_id == attempt.id and step.workspace == job.workspace else None

    async def list_attempt_steps(
        self,
        job_identifier: str,
        attempt_identifier: str,
        workspace: str,
        parsed: ParsedFilter,
        *,
        page: int,
        page_size: int,
        sort: HelixJobSortField,
    ) -> tuple[list[HelixJobStepWithContext], int] | None:
        """List steps for one resolved attempt with full parent validation."""
        resolved = await self.resolve_attempt(job_identifier, attempt_identifier, workspace)
        if resolved is None:
            return None
        job, attempt = resolved
        parsed.and_with(ComparisonOperation(operator=FilterOperator.EQ, field="data.attempt_id", value=attempt.id))
        response = await self.store.list(
            HelixJobStep,
            workspace=workspace,
            filter_operation=parsed.operation,
            sort=sort.value,
            page=page,
            page_size=page_size,
        )
        steps: list[HelixJobStepWithContext] = []
        for step in response.data:
            if step.created_at is None or step.updated_at is None:
                raise ValueError(f"Job step '{step.id}' is missing persistence timestamps.")
            steps.append(
                HelixJobStepWithContext(
                    id=step.id,
                    job=job.id if job.parent is not None else job.name,
                    job_id=job.id,
                    attempt_id=attempt.id,
                    workspace=step.workspace,
                    fileset=job.fileset,
                    artifact_base_path=job_artifact_base_path(job.name, job.output_location),
                    name=step.name,
                    step_spec=attempt.get_step_spec(get_step_spec_name(step.config, step.name) or step.name),
                    status=step.status,
                    status_details=step.status_details,
                    error_details=step.error_details,
                    auth_context=attempt.execution_auth_context(job),
                    created_at=step.created_at,
                    updated_at=step.updated_at,
                )
            )
        operations_counter.add(1, attributes={"operation": "list_attempt_steps"})
        return steps, response.pagination.total_results

    async def _get_step_by_status(
        self, job: HelixJob, workspace: str, possible_statuses: list[HelixJobStatus]
    ) -> Optional[HelixJobStep]:
        """Get the step for a job with a given possible status."""

        if not job.current_attempt_id:
            return None

        response = await self.store.list(
            HelixJobStep,
            filter_obj={"attempt_id": job.current_attempt_id},
            page_size=1000,
            workspace=workspace,
        )

        for step in response.data:
            if step.status in possible_statuses:
                return step

        return None

    async def list_steps(
        self,
        filter: HelixJobStepsListFilter,
        sort: HelixJobSortField,
        limit: int,
        offset: int,
        workspace: str,
    ) -> tuple[list[HelixJobStepWithContext], int]:
        """Poll steps based on the provided filter, sort, limit, and offset."""
        filter_str: Optional[str] = None
        if filter.status:
            filter_str = json.dumps({"data.status": {"$in": filter.status}})
        if filter.task_cleanup_pending is not None:
            cleanup_filter = {"data.status_details." + JOB_TASK_CLEANUP_PENDING_KEY: filter.task_cleanup_pending}
            filter_str = json.dumps(
                {"$and": [json.loads(filter_str), cleanup_filter]} if filter_str else cleanup_filter
            )
        sort_str = sort.value

        use_store_pagination = (not filter.job or filter.job == "-") and not filter.source

        if use_store_pagination:
            page = (offset // limit) + 1 if limit > 0 else 1
            response = await self.store.list(
                HelixJobStep,
                workspace=workspace,
                filter_str=filter_str,
                sort=sort_str,
                page=page,
                page_size=limit,
            )
            all_steps = list(response.data)
            total_count = response.pagination.total_results
        else:
            response = await self.store.list(
                HelixJobStep,
                workspace=workspace,
                filter_str=filter_str,
                sort=sort_str,
                page_size=1000,
            )
            all_steps = list(response.data)
            while response.pagination.page < response.pagination.total_pages:
                response = await self.store.list(
                    HelixJobStep,
                    workspace=workspace,
                    filter_str=filter_str,
                    sort=sort_str,
                    page=response.pagination.page + 1,
                    page_size=1000,
                )
                all_steps.extend(response.data)
            total_count = 0  # set after in-memory filter below

        if not all_steps:
            operations_counter.add(1, attributes={"operation": "list_steps"})
            return [], total_count if use_store_pagination else 0

        attempt_by_id = await self._list_by_ids(HelixJobAttempt, {s.attempt_id for s in all_steps}, workspace)
        job_by_id = await self._list_by_ids(HelixJob, {a.job for a in attempt_by_id.values()}, workspace)

        # An edit or rerun can save a legacy attempt's identity between the two reads above.
        # Read those attempts after their Jobs, as list_attempt_steps does. Drop any that disappeared.
        legacy_ids = {
            attempt.id
            for attempt in attempt_by_id.values()
            if attempt.auth_context is None
            and (job := job_by_id.get(attempt.job)) is not None
            and job.parent is None
            and job.auth_context is not None
        }
        if legacy_ids:
            for attempt_id in legacy_ids:
                del attempt_by_id[attempt_id]
            attempt_by_id.update(await self._list_by_ids(HelixJobAttempt, legacy_ids, workspace))

        result = []
        for step in all_steps:
            attempt = attempt_by_id.get(step.attempt_id)
            if not attempt:
                continue
            job = job_by_id.get(attempt.job)
            if not job or job.status in HelixJobStatus.lifecycle_pending():
                continue
            job_identifier = job.id if job.parent is not None else job.name
            if not use_store_pagination:
                if filter.job and filter.job != "-" and filter.job != job_identifier:
                    continue
                if filter.status and step.status not in filter.status:
                    continue
                if filter.source and job.source != filter.source:
                    continue
            enriched_step = HelixJobStepWithContext(
                id=step.id,
                job=job_identifier,
                job_id=job.id,
                attempt_id=step.attempt_id,
                workspace=step.workspace,
                fileset=job.fileset,
                artifact_base_path=job_artifact_base_path(job.name, job.output_location),
                name=step.name,
                step_spec=attempt.get_step_spec(step.name),
                status=step.status,
                status_details=step.status_details,
                error_details=step.error_details,
                auth_context=attempt.execution_auth_context(job),
                created_at=step.created_at,
                updated_at=step.updated_at,
            )
            result.append(enriched_step)

        if use_store_pagination:
            operations_counter.add(1, attributes={"operation": "list_steps"})
            return result, total_count
        total_count = len(result)
        reverse = sort.get_sort_direction() == "desc"
        result.sort(key=lambda s: getattr(s, sort.get_field_name()), reverse=reverse)
        start_idx = offset
        end_idx = start_idx + limit
        paginated = result[start_idx:end_idx]
        operations_counter.add(1, attributes={"operation": "list_steps"})
        return paginated, total_count

    # =========================================================================
    # Status Operations
    # =========================================================================

    async def get_job_status(self, job_name: str, workspace: str) -> Optional[HelixJobStatusResponse]:
        """Get the overall status for a job, indexed by step and task."""
        job = await self.get_job(job_name, workspace)
        if job is None:
            return None

        steps = []
        if job.attempt_id is not None:
            # Get steps for current attempt, sorted by creation order to match platform_spec
            steps_response = await self.store.list(
                HelixJobStep,
                workspace=workspace,
                filter_obj={"attempt_id": job.attempt_id},
                sort="created_at",
                page_size=1000,
            )

            steps = list(steps_response.data)

        step_statuses = []
        for step in steps:
            if step.created_at is None or step.updated_at is None:
                raise ValueError(f"Step '{step.id}' is missing persistence timestamps")
            tasks = await self.list_tasks(step.id, workspace)

            task_statuses = [
                HelixJobTaskStatusResponse(
                    id=task.id,
                    name=task.name,
                    status=task.status,
                    status_details=task.status_details,
                    error_details=task.error_details or {},
                    error_stack=task.error_stack,
                    created_at=task.created_at,
                    updated_at=task.updated_at,
                )
                for task in tasks
            ]

            step_statuses.append(
                HelixJobStepStatusResponse(
                    id=step.id,
                    name=step.name,
                    status=step.status,
                    status_details=step.status_details,
                    error_details=step.error_details or {},
                    tasks=task_statuses,
                    created_at=step.created_at,
                    updated_at=step.updated_at,
                )
            )

        operations_counter.add(1, attributes={"operation": "get_job_status"})
        return HelixJobStatusResponse(
            id=job.id,
            name=job.name,
            status=job.status,
            status_details=job.status_details,
            error_details=job.error_details,
            steps=step_statuses,
            created_at=job.created_at,
            updated_at=job.updated_at,
        )

    def _step_update_would_be_noop(
        self,
        step: HelixJobStep,
        status: HelixJobStatus,
        status_details: Optional[Dict[str, Any]],
        error_details: Optional[Dict[str, Any]],
    ) -> bool:
        """Return True if applying the update would leave the persisted step unchanged."""
        if step.status != status:
            return False
        if status_details:
            merged_sd = self._update_status_details_object(dict(step.status_details), status_details)
        else:
            merged_sd = step.status_details
        if merged_sd != step.status_details:
            return False
        effective_ed = error_details if error_details else step.error_details
        if (effective_ed or {}) != (step.error_details or {}):
            return False
        return True

    async def update_job_status_from_step(
        self,
        step: HelixJobStep,
        status: HelixJobStatus,
        status_details: Optional[Dict[str, Any]] = None,
        error_details: Optional[Dict[str, Any]] = None,
        expected_step_id: str | None = None,
        expected_status: HelixJobStatus | None = None,
    ) -> tuple[HelixJobStep, HelixJobAttempt]:
        """Update a job's status based on the step's status.

        On EntityConflictError (e.g. reconciler updated the step concurrently), refetches
        the step and retries once if the requested transition is still valid.
        With ``expected_status``, the write lands only while the stored step has that status;
        otherwise it raises ``StateTransitionConflictError``. The store's version check makes
        the comparison and the write one atomic step.
        """
        if expected_step_id is not None and expected_step_id != step.id:
            raise StateTransitionConflictError("Job step was replaced by a new attempt")
        attempt = await self.get_attempt(step.attempt_id)
        if attempt is None:
            raise JobStatusUpdateSkippedError(f"Attempt does not exist: {step.attempt_id}")
        try:
            job = await self.store.get_by_id(HelixJob, attempt.job)
        except EntityNotFoundError as exc:
            raise JobStatusUpdateSkippedError(f"Job does not exist: {attempt.job}") from exc

        async with _get_job_mutation_lock(job.name, job.workspace):
            if status == HelixJobStatus.RESUMING:
                # Checked again under the lock the storage sweep holds while it marks storage reclaimed.
                current = await self.get_attempt(step.attempt_id)
                if current is not None and (current.status_details or {}).get(STORAGE_RECLAIMED_AT):
                    raise JobOperationConflictError(
                        f"Cannot resume job '{job.name}': storage has been reclaimed. Create a new job."
                    )
            return await self._update_job_status_from_step_locked(
                step, status, status_details, error_details, expected_status=expected_status
            )

    async def _update_job_status_from_step_locked(
        self,
        step: HelixJobStep,
        status: HelixJobStatus,
        status_details: Optional[Dict[str, Any]] = None,
        error_details: Optional[Dict[str, Any]] = None,
        expected_status: HelixJobStatus | None = None,
    ) -> tuple[HelixJobStep, HelixJobAttempt]:
        """Update a job from a step while holding the per-job mutation lock."""
        parent_attempt = await self.store.get_by_id(HelixJobAttempt, step.attempt_id)
        parent_job = await self.store.get_by_id(HelixJob, parent_attempt.job)
        self._require_published(parent_job)
        step_to_save = await self.store.get_by_id(HelixJobStep, step.id)
        if status == HelixJobStatus.ERROR:
            error_details = await self._with_task_cause(step_to_save, error_details)
        saved_step: HelixJobStep | None = None
        requested_details = status_details
        for attempt in range(2):
            previous_step_status = step_to_save.status
            if expected_status is not None and step_to_save.status != expected_status:
                raise StateTransitionConflictError(
                    f"Step {step_to_save.id} is {step_to_save.status}, expected {expected_status}"
                )
            if not step_to_save.status.can_transition_to(status):
                raise StateTransitionConflictError(
                    f"Invalid status transition from {step_to_save.status} to {status} for step {step_to_save.id}"
                )

            # Stamp against the step as it is now, so a retry after a refetch does not carry
            # a clock stamped for a transition that another writer already made.
            details = requested_details
            if (
                status == HelixJobStatus.PAUSING
                and previous_step_status not in (HelixJobStatus.PENDING, HelixJobStatus.ACTIVE)
                and details
            ):
                # Only a step preempted while pending or active may carry the preemption. A pause the user already
                # requested must not be resumed automatically by a stale report.
                details = {k: v for k, v in details.items() if k not in (PAUSE_REASON, PREEMPTION_COUNT)}
            status_details = with_lifecycle_timestamps(step_to_save, status, details)
            if status in (HelixJobStatus.CANCELLED, HelixJobStatus.ERROR):
                await self._finalize_step_tasks(
                    step_to_save.model_copy(
                        update={"status": status, "error_details": error_details or step_to_save.error_details}
                    )
                )
                if status != step_to_save.status or step_to_save.status_details.get(JOB_TASK_CLEANUP_PENDING_KEY):
                    status_details = {**(status_details or {}), JOB_TASK_CLEANUP_PENDING_KEY: True}

            if self._step_update_would_be_noop(step_to_save, status, status_details, error_details):
                saved_step = step_to_save
                break

            # Apply updates to a copy of fields we persist
            if status != step_to_save.status:
                step_to_save.status = status
            if error_details:
                step_to_save.error_details = error_details
            if status == HelixJobStatus.RESUMING:
                clear_image_comparison(step_to_save.status_details)
                step_to_save.status_details.pop(PAUSE_REASON, None)
                step_to_save.status_details.pop(USER_PAUSED, None)
            if status_details:
                step_to_save.status_details = self._update_status_details_object(
                    step_to_save.status_details, status_details
                )
            try:
                saved_step = await self.store.update(step_to_save)
                break
            except EntityConflictError as e:
                if attempt == 0:
                    # Refetch step and retry once if transition still valid
                    try:
                        refetched = await self.store.get_by_id(HelixJobStep, step_to_save.id)
                    except EntityNotFoundError:
                        raise e from e
                    if refetched.status.can_transition_to(status):
                        step_to_save = refetched
                        continue
                raise e from e

        if saved_step is None:
            raise RuntimeError("update_job_status_from_step did not produce a saved step")

        if saved_step.status in (HelixJobStatus.CANCELLED, HelixJobStatus.ERROR):
            await self._finalize_step_tasks(saved_step)

        # Update job / attempt status from step
        attempt = await self.get_attempt(saved_step.attempt_id)
        if attempt is None:
            raise JobStatusUpdateSkippedError(f"Attempt does not exist: {saved_step.attempt_id}")

        # Determine new attempt status
        previous_attempt_status = attempt.status
        new_attempt_status = attempt.status

        # Get the original step spec name from config (step entity names have suffixes for uniqueness)
        step_spec_name = get_step_spec_name(saved_step.config, saved_step.name) or saved_step.name

        if (
            saved_step.status == HelixJobStatus.QUEUED
            and attempt.status == HelixJobStatus.CREATED
            and step_spec_name == attempt.platform_spec.steps[0].name
        ):
            # Only the first step queues the attempt. A later step waiting for capacity must not
            # move an attempt that is already pending, active, or otherwise past created.
            new_attempt_status = HelixJobStatus.QUEUED
            logger.info(
                "Job is queued",
                extra={
                    "job": attempt.job,
                    "attempt": attempt.id,
                    "step": saved_step.id,
                    "workspace": attempt.workspace,
                },
            )
        elif (
            saved_step.status == HelixJobStatus.PENDING
            and attempt.status != HelixJobStatus.PENDING
            and step_spec_name == attempt.platform_spec.steps[0].name
        ):
            new_attempt_status = HelixJobStatus.PENDING
            logger.info(
                "Job is pending",
                extra={
                    "job": attempt.job,
                    "attempt": attempt.id,
                    "step": saved_step.id,
                    "workspace": attempt.workspace,
                },
            )
        elif saved_step.status == HelixJobStatus.ACTIVE and attempt.status != HelixJobStatus.ACTIVE:
            new_attempt_status = HelixJobStatus.ACTIVE
            logger.info(
                "Job is active",
                extra={
                    "job": attempt.job,
                    "attempt": attempt.id,
                    "step": saved_step.id,
                    "workspace": attempt.workspace,
                },
            )
        elif saved_step.status == HelixJobStatus.COMPLETED:
            # Use the step spec name from config to find the next step
            next_step = attempt.get_next_step_spec(step_spec_name)
            if next_step:
                # With parent-scoped uniqueness, use simple step name (unique per attempt)
                next_step_config = dict(next_step.config) if next_step.config else {}
                next_step_config[STEP_SPEC_NAME_CONFIG_KEY] = next_step.name
                try:
                    await self.store.create(
                        HelixJobStep(
                            name=next_step.name,  # Simple name, unique per attempt via parent-scoped uniqueness
                            workspace=attempt.workspace,
                            attempt_id=attempt.id,
                            config=next_step_config,
                            status_details=saved_image_digest_for_step(attempt.status_details, next_step.name),
                        )
                    )
                    logger.info(
                        "Scheduled job step",
                        extra={
                            "job": attempt.job,
                            "attempt": attempt.id,
                            "step": next_step.name,
                            "workspace": attempt.workspace,
                        },
                    )
                except EntityConflictError:
                    logger.debug(
                        "Step already exists, skipping creation (idempotent)",
                        extra={
                            "job": attempt.job,
                            "attempt": attempt.id,
                            "step": next_step.name,
                            "workspace": attempt.workspace,
                        },
                    )
                # The step being paused finished before it saw the pause. The pause no
                # longer applies and the pipeline moves on, so the job is running again.
                # Only that step's own pausing -> completed move counts: a replayed update
                # for a step that had already completed must not undo a later step's pause.
                if attempt.status == HelixJobStatus.PAUSING and previous_step_status == HelixJobStatus.PAUSING:
                    new_attempt_status = HelixJobStatus.ACTIVE
            else:
                new_attempt_status = HelixJobStatus.COMPLETED
                logger.info(
                    "Job completed all steps",
                    extra={"job": attempt.job, "attempt": attempt.id, "workspace": attempt.workspace},
                )
        elif saved_step.status in (
            HelixJobStatus.CANCELLING,
            HelixJobStatus.CANCELLED,
            HelixJobStatus.ERROR,
            HelixJobStatus.PAUSING,
            HelixJobStatus.PAUSED,
            HelixJobStatus.RESUMING,
        ):
            new_attempt_status = saved_step.status

        # Update attempt if status changed, respecting state machine transitions to prevent
        # backward transitions from concurrent reconciler/scheduler updates
        if new_attempt_status != attempt.status:
            attempt, changed = await self._save_attempt_status(attempt, new_attempt_status, saved_step, step_spec_name)
            if changed:
                if attempt.status in _JOB_RUN_OBSERVED_STATUSES:
                    try:
                        job = await self.store.get_by_id(HelixJob, attempt.job)
                        status_details = dict(attempt.status_details or {})
                        status_details.update(saved_step.status_details or {})
                        observation = build_job_run_observation(
                            source=job.source,
                            status=attempt.status.value,
                            status_details=status_details,
                            custom_fields=job.custom_fields,
                            created_at=attempt.created_at,
                            updated_at=attempt.updated_at,
                        )
                        # Internal operational metrics cover all jobs, before the
                        # anonymous telemetry/session gate and never on delivery retries.
                        # Keep the sinks independent: metric failures cannot block
                        # the lifecycle transition or optional outbound telemetry.
                        try:
                            record_job_run_metrics(observation)
                        except Exception:
                            logger.debug("Failed to record job-run metrics", exc_info=True)
                        if _should_emit_job_run_telemetry(previous_attempt_status, attempt.status):
                            telemetry_event = build_job_run_telemetry_from_observation(observation, job.custom_fields)
                            if telemetry_event is not None:
                                emit_job_run_event(telemetry_event)
                    except Exception:
                        logger.debug("Failed to observe job run or queue telemetry", exc_info=True)
                logger.info(
                    "Updated job attempt status",
                    extra={
                        "job": attempt.job,
                        "attempt": attempt.id,
                        "status": attempt.status,
                        "workspace": attempt.workspace,
                    },
                )

        if saved_step.status_details.get(JOB_TASK_CLEANUP_PENDING_KEY):
            for retry in range(2):
                try:
                    saved_step = await self.store.update(
                        saved_step.model_copy(
                            update={
                                "status_details": {**saved_step.status_details, JOB_TASK_CLEANUP_PENDING_KEY: False}
                            }
                        )
                    )
                    break
                except EntityConflictError:
                    if retry:
                        raise
                    saved_step = await self.store.get_by_id(HelixJobStep, saved_step.id)
                    if not saved_step.status_details.get(JOB_TASK_CLEANUP_PENDING_KEY):
                        break

        operations_counter.add(1, attributes={"operation": "update_job_status_from_step"})
        return saved_step, attempt

    async def _with_task_cause(self, step: HelixJobStep, error_details: dict[str, Any] | None) -> dict[str, Any] | None:
        """Return the step's error details, led by the error a failed task classified for itself, if any."""
        for task in await self.list_tasks(step.id, step.workspace):
            if task.status == HelixJobStatus.ERROR and ERROR_CAUSE in (task.error_details or {}):
                return _keep_reported_cause(task.error_details, error_details or step.error_details or {})
        return error_details

    async def _save_attempt_status(
        self,
        attempt: HelixJobAttempt,
        status: HelixJobStatus,
        step: HelixJobStep,
        step_spec_name: str,
    ) -> tuple[HelixJobAttempt, bool]:
        """Move the attempt to ``status`` after ``step`` changed. Return the attempt and whether it moved.

        Tasks write progress into the attempt without the job lock, so the save can
        lose a version race. Like the step update, refetch and retry once while the
        transition is still valid, so the attempt does not fall behind its step.
        """
        for try_number in range(2):
            if attempt.status == status:
                return attempt, False
            if not attempt_can_transition(attempt.status, status):
                logger.debug(
                    f"Skipping attempt {attempt.id} status update from '{attempt.status}' "
                    f"to '{status}': transition not valid (concurrent update "
                    f"advanced the attempt past the desired state)"
                )
                return attempt, False
            attempt.status = status
            if status == HelixJobStatus.ERROR:
                attempt.error_details = step.error_details
            if status in (HelixJobStatus.PAUSED, HelixJobStatus.ERROR):
                # A rerun compares images against this, on the step that saved it.
                saved_digest = (step.status_details or {}).get(IMAGE_DIGEST_AT_SAVE)
                if isinstance(saved_digest, str) and saved_digest:
                    attempt.status_details = self._update_status_details_object(
                        attempt.status_details,
                        {IMAGE_DIGEST_AT_SAVE: saved_digest, IMAGE_DIGEST_STEP: step_spec_name},
                    )
            # Job first: if either save fails, the retried step update still finds the attempt behind and redoes both.
            await self._save_job_status(attempt)
            try:
                return await self.store.update(attempt), True
            except EntityConflictError as e:
                if try_number > 0:
                    raise
                try:
                    attempt = await self.store.get_by_id(HelixJobAttempt, attempt.id)
                except EntityNotFoundError:
                    raise e from e
        raise RuntimeError("_save_attempt_status did not save or skip the attempt")

    async def _save_job_status(self, attempt: HelixJobAttempt) -> None:
        """Copy the attempt's status onto its job so list filters, sorts and paging run in the store."""
        # A caller-scoped read strips the stored auth context, and an update would write that back.
        store = self.store.as_service("jobs", internal=True)
        for try_number in range(2):
            job = await store.get_by_id(HelixJob, attempt.job)
            if (
                job.status in HelixJobStatus.lifecycle_pending()
                or job.current_attempt_id != attempt.id
                or job.status == attempt.status
            ):
                return
            job.status = attempt.status
            try:
                await store.update(job)
                return
            except EntityConflictError:
                if try_number > 0:
                    raise

    async def update_attempt_status_details(
        self,
        job_identifier: str,
        attempt_identifier: str,
        workspace: str,
        status_details: Dict[str, Any],
        expected_step_id: str | None = None,
        expected_step_status: HelixJobStatus | None = None,
    ) -> HelixJobResponse | None:
        """Update status details for one concrete, job-owned attempt.

        With ``expected_step_id``, the update applies only while that step is in this attempt, the
        attempt is the job's current one, and the step has ``expected_step_status``. Otherwise this
        raises ``JobOperationConflictError``. The check and the write hold the job's lock, as resume
        and rerun do, so the storage sweep cannot mark a job that one of them took over.
        """
        resolved = await self.resolve_attempt(job_identifier, attempt_identifier, workspace)
        if resolved is None:
            return None
        job, attempt = resolved
        async with _get_job_mutation_lock(job.name, workspace):
            if expected_step_id is not None:
                await self._require_current_step(job, attempt, expected_step_id, expected_step_status)
            attempt = await self._update_attempt_status_details_locked(job, attempt, workspace, status_details)
            if attempt is None:
                return None

        operations_counter.add(1, attributes={"operation": "update_attempt_status_details"})
        return create_platform_job_response(job, attempt)

    async def _require_current_step(
        self,
        job: HelixJob,
        attempt: HelixJobAttempt,
        step_id: str,
        step_status: HelixJobStatus | None,
    ) -> None:
        """Raise ``JobOperationConflictError`` unless the step is still in the job's current attempt, with ``step_status``.

        The caller holds the job's lock. The job is read again under it, because a rerun changes its
        current attempt.
        """
        try:
            current_attempt_id = (await self.store.get_by_id(HelixJob, job.id)).current_attempt_id
            step = await self.store.get_by_id(HelixJobStep, step_id)
        except EntityNotFoundError:
            current_attempt_id, step = None, None
        if (
            step is None
            or step.attempt_id != attempt.id
            or current_attempt_id != attempt.id
            or (step_status is not None and step.status != step_status)
        ):
            expected = f" and {step_status.value}" if step_status is not None else ""
            raise JobOperationConflictError(
                f"Job '{job.name}' changed: step '{step_id}' is no longer in its current attempt{expected}."
            )

    async def _update_attempt_status_details_locked(
        self,
        job: HelixJob,
        attempt: HelixJobAttempt,
        workspace: str,
        status_details: Dict[str, Any],
    ) -> HelixJobAttempt | None:
        """Update one attempt while the caller holds the job mutation lock."""
        attempt = await self.store.get_by_id(HelixJobAttempt, attempt.id)
        if attempt.job != job.id or attempt.workspace != workspace:
            return None
        merged = self._update_status_details_object(dict(attempt.status_details), status_details)
        if merged == attempt.status_details:
            # Already reflected, so a repeated report does not rewrite the attempt.
            return attempt
        attempt.status_details = merged
        return await self.store.update(attempt)

    @staticmethod
    def _update_status_details_object(existing: Optional[Dict[str, Any]], updates: Dict[str, Any]) -> Dict[str, Any]:
        """Helper method for updating status details."""
        if existing is None:
            return updates
        for key, value in updates.items():
            existing[key] = value
        return existing

    # =========================================================================
    # Job Control Operations
    # =========================================================================

    async def cancel_job(
        self, identifier: str, workspace: str, *, expected_attempt_id: str | None = None
    ) -> HelixJobResponse | None:
        """Cancel a job (by name or ID)."""
        if expected_attempt_id is None:
            job_entity = await self.resolve_job(identifier, workspace)
        else:
            job_entity = await self._get_job_by_id_optional(identifier)
        if job_entity is None or job_entity.workspace != workspace:
            return None
        self._require_published(job_entity)
        if expected_attempt_id is not None and job_entity.current_attempt_id != expected_attempt_id:
            raise JobOperationConflictError("The group Attempt is no longer current.")

        # Check if the job has any created steps, and if so, check if all of them are in created state.
        # If so, cancel the job immediately without going through the normal cancellation process.
        if job_entity.current_attempt_id:
            steps = await self._list_all_entities(
                HelixJobStep,
                filter_obj={"attempt_id": job_entity.current_attempt_id},
                workspace=workspace,
            )
            if steps and all(s.status == HelixJobStatus.CREATED for s in steps):
                try:
                    for step in steps:
                        _, attempt = await self.update_job_status_from_step(
                            step, HelixJobStatus.CANCELLED, expected_status=HelixJobStatus.CREATED
                        )
                    operations_counter.add(1, attributes={"operation": "cancel_job"})
                    return create_platform_job_response(job_entity, attempt)
                except StateTransitionConflictError:
                    # The scheduler moved a step past created since the read above. A workload
                    # may exist now, so cancel through cancelling, which stops it.
                    pass

        non_terminal_step = await self._get_step_by_status(job_entity, workspace, HelixJobStatus.non_terminals())
        if non_terminal_step:
            _, attempt = await self.update_job_status_from_step(
                non_terminal_step,
                HelixJobStatus.CANCELLING,
            )
        else:
            attempt = await self._current_attempt_for_job(job_entity)
            if attempt is None:
                raise JobOperationConflictError(f"Cannot cancel job '{job_entity.name}': it has no current attempt.")
            steps = await self._list_all_entities(
                HelixJobStep,
                filter_obj={"attempt_id": attempt.id},
                workspace=workspace,
            )
            for step in steps:
                if step.status in (HelixJobStatus.CANCELLED, HelixJobStatus.ERROR):
                    _, attempt = await self.update_job_status_from_step(step, step.status)

        operations_counter.add(1, attributes={"operation": "cancel_job"})
        return create_platform_job_response(job_entity, attempt)

    async def rerun_job(
        self, identifier: str, workspace: str, auth_context: AuthContext | None = None
    ) -> HelixJobResponse | None:
        """Re-run a job (by name or ID)."""
        job_entity = await self.resolve_job(identifier, workspace)
        if job_entity is None:
            return None
        async with _get_job_mutation_lock(job_entity.name, workspace):
            return await self._rerun_job_locked(job_entity.id, workspace, auth_context=auth_context)

    async def _rerun_job_locked(
        self,
        job_id: str,
        workspace: str,
        auth_context: AuthContext | None = None,
    ) -> HelixJobResponse | None:
        """Re-run a terminal job while holding the per-job mutation lock.

        Re-read the selected Job by ID after acquiring the mutation lock. The new
        Attempt, Job pointer, and first Step are separate writes, so failure can
        leave a stepless CREATED Attempt. Compensation below is best effort;
        _recover_unstarted_reruns durably retires one left behind after the
        creation deadline. Do not blindly delete the prepared Attempt: a failed
        Job update response does not prove that its publication did not commit.
        """
        reader = self.store.as_service("jobs", internal=True)
        try:
            job_entity = await reader.get_by_id(HelixJob, job_id)
        except EntityNotFoundError:
            return None
        if job_entity.workspace != workspace:
            return None
        self._require_published(job_entity)
        if job_entity.parent is not None:
            raise JobOperationConflictError(f"Cannot rerun job '{job_entity.name}' directly. Retry its JobGroup.")

        attempt = await self._current_attempt_for_job(job_entity, reader=reader)
        if attempt is None:
            raise JobHasNoAttemptError(f"Job '{job_entity.name}' has not run yet.")

        # Rerun continues a failed attempt from surviving storage. Other statuses
        # are a different operation: paused jobs resume, and successful or cancelled
        # jobs are finished.
        if attempt.status != HelixJobStatus.ERROR:
            if attempt.status == HelixJobStatus.PAUSED:
                detail = f"Cannot rerun job '{job_entity.name}': this job is paused, use resume."
            else:
                detail = (
                    f"Cannot rerun job '{job_entity.name}': rerun applies to a job that ended in error "
                    f"(current status is '{attempt.status.value}')."
                )
            raise JobOperationConflictError(detail)

        # A spec edit can clear the Job's grant. The failed attempt still identifies the evaluation.
        attempt_auth = attempt.execution_auth_context(job_entity)
        if attempt_auth is not None and "result_publish" in attempt_auth.service_attributes.get("evals", {}):
            raise JobOperationConflictError(
                f"Cannot rerun job '{job_entity.name}' because only the original attempt can publish its result. "
                "Submit a new evaluation through Evals."
            )

        previous_details = dict(attempt.status_details or {})
        if previous_details.get(STORAGE_RECLAIMED_AT):
            raise JobOperationConflictError(
                f"Cannot rerun job '{job_entity.name}': storage has been reclaimed. Create a new job."
            )

        await self.validate_job_secrets(job_entity.platform_spec, job_entity.workspace)

        for step in await self._list_all_entities(
            HelixJobStep, filter_obj={"attempt_id": attempt.id}, workspace=workspace
        ):
            if step.status_details.get(JOB_TASK_CLEANUP_PENDING_KEY):
                await self._update_job_status_from_step_locked(step, step.status)

        await self._preserve_attempt_identity(job_entity, attempt)
        seq = attempt.seq + 1
        # Use short ID prefix to stay within 32 char name limit
        attempt_ref_id = get_model_id("att")
        next_details = rerun_status_details(previous_details)
        secrets = job_entity.platform_spec.secrets
        if secrets:
            job_entity.platform_spec = job_entity.platform_spec.model_copy(
                update={"secrets": [secret.model_copy(update={"value": None}) for secret in secrets]}
            )
        if auth_context is None and job_entity.auth_context is not None:
            # Internal reruns without a caller keep the owner's identity, but grants belong to the original attempt.
            auth_context = job_entity.auth_context.model_copy(update={"service_attributes": {}})
        next_attempt = await self.store.create(
            HelixJobAttempt(
                name=attempt_ref_id,
                workspace=job_entity.workspace,
                job=job_entity.id,
                seq=seq,
                status=HelixJobStatus.CREATED,
                spec=job_entity.spec,
                platform_spec=job_entity.platform_spec,
                status_details=next_details,
            ).with_auth_context(auth_context)
        )
        try:
            # Update job with new attempt ID. Re-apply the caller's auth context the
            # same way create does, so the rerun runs as the person who requested it.
            job_entity.current_attempt_id = next_attempt.id
            job_entity.status = next_attempt.status
            job_entity.with_auth_context(auth_context)
            job_entity = await self.store.update(job_entity)
        except Exception:
            # No Step exists yet. Terminalize the prepared Attempt even if the
            # Job write committed but its response was lost; never delete it blindly.
            next_attempt.status = HelixJobStatus.ERROR
            next_attempt.error_details = {"message": "Rerun publication failed before its first Step"}
            try:
                next_attempt = await self.store.update(next_attempt)
                await self._save_job_status(next_attempt)
            except EntityNotFoundError:
                pass
            except Exception:
                logger.exception("Could not terminalize interrupted rerun", extra={"attempt": next_attempt.id})
            raise
        job_entity.with_auth_context(auth_context)
        await self._start_attempt(job_entity, next_attempt)
        operations_counter.add(1, attributes={"operation": "rerun_job"})
        return create_platform_job_response(job_entity, next_attempt)

    async def find_prepared_group_attempt(self, job: HelixJob, attempt_name: str) -> HelixJobAttempt | None:
        if job.parent is None:
            raise JobOperationConflictError("Preparation requires an owned Job.")
        try:
            return await self.store.get(HelixJobAttempt, attempt_name, workspace=job.workspace, parent=job.id)
        except EntityNotFoundError:
            return None

    async def has_first_attempt_step(self, attempt: HelixJobAttempt) -> bool:
        try:
            step = await self.store.get(
                HelixJobStep, attempt.get_first_step().name, workspace=attempt.workspace, parent=attempt.id
            )
        except EntityNotFoundError:
            return False
        return step.attempt_id == attempt.id

    async def prepare_group_attempt(
        self, job: HelixJob, request: CreateHelixJobRequest, attempt_name: str
    ) -> HelixJobAttempt:
        if job.parent is None:
            raise JobOperationConflictError("Preparation requires an owned Job.")
        prior = await self._group_retry_predecessor(job) if job.current_attempt_id else None
        if job.current_attempt_id is not None and prior is None:
            raise JobOperationConflictError("The Job's current Attempt is no longer eligible for group Retry.")
        if prior is not None and prior.status_details.get(STORAGE_RECLAIMED_AT):
            raise JobOperationConflictError("The previous Attempt's storage was reclaimed.")
        # A controller retry keeps the member's Secrets; only an explicit rerun or spec update rebinds them.
        recorded = [dict(step.secret_ids) for step in request.platform_spec.steps]
        await self.validate_job_secrets(request.platform_spec, job.workspace)
        refuse_replaced_secrets(request.platform_spec, recorded)
        if prior is not None:
            for step in await self._list_all_entities(
                HelixJobStep, filter_obj={"attempt_id": prior.id}, workspace=job.workspace
            ):
                if step.status_details.get(JOB_TASK_CLEANUP_PENDING_KEY):
                    await self._update_job_status_from_step_locked(step, step.status)
        return await self.store.create(
            HelixJobAttempt(
                name=attempt_name,
                workspace=job.workspace,
                job=job.id,
                seq=prior.seq + 1 if prior is not None else 0,
                spec=request.spec,
                platform_spec=request.platform_spec,
                status_details=rerun_status_details(prior.status_details) if prior is not None else {},
            )
        )

    async def _group_retry_predecessor(self, job: HelixJob) -> HelixJobAttempt | None:
        prior = await self._current_attempt_for_job(job)
        if prior is not None and prior.status in {HelixJobStatus.ERROR, HelixJobStatus.CANCELLED}:
            return prior
        return None

    async def publish_group_attempt(self, job: HelixJob, attempt: HelixJobAttempt, auth_context: AuthContext) -> None:
        if job.current_attempt_id != attempt.id:
            prior = await self._group_retry_predecessor(job)
            if (job.current_attempt_id is not None and prior is None) or (
                attempt.seq != (prior.seq + 1 if prior is not None else 0)
            ):
                if attempt.status.is_terminal():
                    return
                raise JobOperationConflictError("Another operation replaced the group Attempt.")
            if prior is not None and prior.status_details.get(STORAGE_RECLAIMED_AT):
                if attempt.status.is_terminal():
                    return
                raise JobOperationConflictError("The previous Attempt's storage was reclaimed.")
            job.current_attempt_id = attempt.id
            job.status = attempt.status
            job.with_auth_context(auth_context)
            job = await self.store.update(job)
        if attempt.status == HelixJobStatus.CREATED and not await self.has_first_attempt_step(attempt):
            await self._start_attempt(job, attempt, resume=True)

    async def cancel_prepared_group_attempt(self, job: HelixJob, attempt: HelixJobAttempt) -> None:
        if not attempt.status.is_terminal() and job.current_attempt_id == attempt.id:
            if await self.has_first_attempt_step(attempt):
                await self.cancel_job(job.id, job.workspace, expected_attempt_id=attempt.id)
                return
        if attempt.status == HelixJobStatus.CREATED:
            await self._cancel_prepared_group_attempt(job, attempt)

    async def _cancel_prepared_group_attempt(self, job: HelixJob, attempt: HelixJobAttempt) -> None:
        first_step = attempt.get_first_step()
        try:
            step = await self.store.get(HelixJobStep, first_step.name, workspace=job.workspace, parent=attempt.id)
        except EntityNotFoundError:
            # Fence a delayed first-Step write by occupying the same unique name.
            step = await self.store.create(
                HelixJobStep(
                    name=first_step.name,
                    workspace=job.workspace,
                    attempt_id=attempt.id,
                    config={**(first_step.config or {}), STEP_SPEC_NAME_CONFIG_KEY: first_step.name},
                    status=HelixJobStatus.CANCELLED,
                )
            )
        if step.status == HelixJobStatus.CANCELLED:
            if job.status == HelixJobStatus.CREATION_PENDING and job.current_attempt_id is None:
                # This Step is a tombstone for the prepared Attempt. There is no published Job to update.
                await self._save_attempt_status(attempt, HelixJobStatus.CANCELLED, step, first_step.name)
                return
            await self.update_job_status_from_step(step, HelixJobStatus.CANCELLED)

    async def pause_job(self, identifier: str, workspace: str) -> HelixJobResponse | None:
        """Pause a job (by name or ID)."""
        job_entity = await self.resolve_job(identifier, workspace)
        if job_entity is None:
            return None
        self._require_published(job_entity)

        attempt = await self._current_attempt_for_job(job_entity)
        if attempt is None:
            raise JobOperationConflictError(f"Cannot pause job '{job_entity.name}': it has no current attempt.")

        # A live step is paused even when another step is already pausing or paused.
        # The idempotent return applies only when nothing is still created, pending, or active.
        active_or_pending_step = await self._get_step_by_status(
            job_entity, workspace, [HelixJobStatus.CREATED, HelixJobStatus.PENDING, HelixJobStatus.ACTIVE]
        )
        if active_or_pending_step is None:
            already_pausing = await self._get_step_by_status(
                job_entity, workspace, [HelixJobStatus.PAUSING, HelixJobStatus.PAUSED]
            )
            if already_pausing is not None:
                await self._keep_user_pause(job_entity, already_pausing)
                operations_counter.add(1, attributes={"operation": "pause_job"})
                return create_platform_job_response(job_entity, attempt)
            raise JobOperationConflictError(f"Cannot pause job '{job_entity.name}': the job is {attempt.status.value}.")

        step_spec_name = get_step_spec_name(active_or_pending_step.config, active_or_pending_step.name)
        step_spec = next((spec for spec in attempt.platform_spec.steps if spec.name == step_spec_name), None)
        deadline = step_spec.lifecycle.pause_deadline_seconds if step_spec is not None else 0
        if deadline <= 0:
            raise JobOperationConflictError(
                f"Cannot pause job '{job_entity.name}': the running step '{step_spec_name}' does not support pause."
            )

        # The lifecycle stamp writes pause_requested_at, which starts the pause deadline.
        _, updated_attempt = await self.update_job_status_from_step(active_or_pending_step, HelixJobStatus.PAUSING)
        await self._keep_user_pause(job_entity, active_or_pending_step)  # a preemption report may have landed first
        operations_counter.add(1, attributes={"operation": "pause_job"})
        return create_platform_job_response(job_entity, updated_attempt)

    async def _keep_user_pause(self, job: HelixJob, step: HelixJobStep) -> None:
        """Mark a user's pause of a preempted step. The reason stays, since it explains a SIGKILL exit."""
        async with _get_job_mutation_lock(job.name, job.workspace):
            current = await self.store.get_by_id(HelixJobStep, step.id)
            if PAUSE_REASON in current.status_details and not current.status_details.get(USER_PAUSED):
                current.status_details[USER_PAUSED] = True
                await self.store.update(current)

    async def resume_job(self, identifier: str, workspace: str) -> HelixJobResponse | None:
        """Resume a paused job (by name or ID)."""
        job = await self.resolve_job(identifier, workspace)
        if job is None:
            return None
        self._require_published(job)

        attempt = await self._current_attempt_for_job(job)
        if attempt is None:
            raise JobOperationConflictError(f"Cannot resume job '{job.name}': it has no current attempt.")

        if attempt.status in (HelixJobStatus.ACTIVE, HelixJobStatus.RESUMING):
            operations_counter.add(1, attributes={"operation": "resume_job"})
            return create_platform_job_response(job, attempt)

        if attempt.status == HelixJobStatus.PAUSED:
            if (attempt.status_details or {}).get(STORAGE_RECLAIMED_AT):
                raise JobOperationConflictError(
                    f"Cannot resume job '{job.name}': storage has been reclaimed. Create a new job."
                )
            paused_step = await self._get_step_by_status(job, workspace, [HelixJobStatus.PAUSED])
            if paused_step is None:
                raise JobOperationConflictError(f"Cannot resume job '{job.name}': no paused step was found.")
            await self.update_job_status_from_step(paused_step, HelixJobStatus.RESUMING)
            operations_counter.add(1, attributes={"operation": "resume_job"})
            return create_platform_job_response(job, await self._current_attempt_for_job(job))  # type: ignore

        raise JobOperationConflictError(self._resume_conflict_detail(job.name, attempt.status))

    @staticmethod
    def _resume_conflict_detail(job_name: str, status: HelixJobStatus) -> str:
        if status == HelixJobStatus.ERROR:
            return f"Cannot resume job '{job_name}': this job failed rather than paused, use rerun."
        if status == HelixJobStatus.COMPLETED:
            return f"Cannot resume job '{job_name}': the job succeeded."
        if status == HelixJobStatus.CANCELLED:
            return f"Cannot resume job '{job_name}': cancel is final."
        if status in (HelixJobStatus.PENDING, HelixJobStatus.CREATED):
            return f"Cannot resume job '{job_name}': the job has not been paused."
        if status == HelixJobStatus.PAUSING:
            return f"Cannot resume job '{job_name}': a pause is in flight."
        return f"Cannot resume job '{job_name}' from status '{status.value}'."

    async def update_job_control(
        self,
        identifier: str,
        workspace: str,
        update: JobControl,
    ) -> HelixJobResponse | None:
        """Change mutable job behavior without rewriting the attempt spec.

        Only the values set in ``update`` change. An omitted or null value keeps the
        job's current value. The pause window is measured from the paused step's
        ``stopped_at``, so a new value does not move the start. The job keeps the
        identity it runs as: a settings change by another user does not replace it.
        """
        changes = update.model_dump(exclude_none=True)
        _reject_pause_ttl_over_maximum(changes.get("pause_ttl_seconds"))

        job = await self.resolve_job(identifier, workspace)
        if job is None:
            return None
        self._require_published(job)

        attempt = await self._current_attempt_for_job(job)
        if attempt is None:
            raise JobOperationConflictError(f"Cannot update control for job '{job.name}': it has no current attempt.")
        if (attempt.status_details or {}).get(STORAGE_RECLAIMED_AT):
            raise JobOperationConflictError(
                f"Cannot update control for job '{job.name}': storage has been reclaimed. Create a new job."
            )

        job.control = job.control.model_copy(update=changes)
        # The caller's reads strip the stored auth context, and an update replaces the
        # job's data, so read the context as the jobs service and write it back unchanged.
        stored = await self.store.as_service("jobs", internal=True).get_by_id(HelixJob, job.id)
        job.with_auth_context(stored.auth_context)
        job = await self.store.update(job)
        operations_counter.add(1, attributes={"operation": "update_job_control"})
        return create_platform_job_response(job, attempt)

    # =========================================================================
    # Task Operations
    # =========================================================================

    async def get_task(self, step_id: str, task_name: str, workspace: str) -> Optional[HelixJobTask]:
        """Get a platform job task by task name within a step.

        Note: task_id is actually the task NAME (not entity ID). Tasks are
        parent-scoped entities, meaning task names are unique within their
        parent step. This method looks up tasks by name within the given step.
        """
        try:
            task = await self.store.get(HelixJobTask, task_name, workspace=workspace, parent=step_id)
            if task.step_id == step_id:
                return task
            return None
        except EntityNotFoundError:
            return None

    async def list_tasks(self, step_id: str, workspace: str) -> list[HelixJobTask]:
        """List all platform job tasks for a specific step."""
        return await self._list_all_entities(
            HelixJobTask,
            workspace=workspace,
            filter_obj={"step_id": step_id},
        )

    async def _finalize_step_tasks(self, step: HelixJobStep) -> None:
        """Finalize nonterminal children to match a cancelled or errored step."""
        for task in await self.list_tasks(step.id, step.workspace):
            await self._finalize_task(task, step)

    async def _finalize_task(self, task: HelixJobTask, step: HelixJobStep) -> HelixJobTask:
        """Preserve terminal winners and retry one conflicting task write."""
        for retry in range(2):
            if task.status.is_terminal():
                break
            updates = {
                "status": step.status,
                "status_details": {
                    **task.status_details,
                    "message": f"Task finalized because job step is {step.status.value}",
                },
            }
            if step.status == HelixJobStatus.ERROR:
                updates["error_details"] = task.error_details or step.error_details or {"message": "Job step failed"}
            try:
                task = await self.store.update(task.model_copy(update=updates))
                break
            except EntityConflictError:
                if retry:
                    raise
                task = await self.store.get_by_id(HelixJobTask, task.id)
        return task

    async def create_or_update_task(
        self, job_name: str, task_name: str, workspace: str, task_update: HelixJobTaskUpdate, step: HelixJobStep
    ) -> HelixJobTask:
        """Create or update a task for a job step."""
        attempt = await self.store.get_by_id(HelixJobAttempt, step.attempt_id)
        job = await self.store.get_by_id(HelixJob, attempt.job)
        if job.workspace != workspace or attempt.workspace != workspace or job_name not in (job.id, job.name):
            raise EntityNotFoundError("Task parent chain does not belong to this Job/workspace")
        async with _get_job_mutation_lock(job.name, workspace):
            return await self._create_or_update_task_locked(job.name, task_name, workspace, task_update, step)

    async def _create_or_update_task_locked(
        self, job_name: str, task_name: str, workspace: str, task_update: HelixJobTaskUpdate, step: HelixJobStep
    ) -> HelixJobTask:
        """Create or update a task while holding the per-job mutation lock."""
        step = await self.store.get_by_id(HelixJobStep, step.id)
        attempt = await self.store.get_by_id(HelixJobAttempt, step.attempt_id)
        job = await self.store.get_by_id(HelixJob, attempt.job)
        if job.workspace != workspace or attempt.workspace != workspace or step.workspace != workspace:
            raise EntityNotFoundError("Task parent chain does not belong to this workspace")
        self._require_published(job)

        task = await self.get_task(step.id, task_name, workspace=workspace)

        if step.status in (HelixJobStatus.CANCELLED, HelixJobStatus.ERROR):
            if task is not None and task.status.is_terminal():
                return task
            if not task_update.status.is_terminal() or (
                task is not None and not task.status.can_transition_to(task_update.status)
            ):
                if task is not None:
                    return await self._finalize_task(task, step)
                task_update = HelixJobTaskUpdate(
                    status=step.status,
                    status_details={"message": f"Task finalized because job step is {step.status.value}"},
                    error_details=step.error_details if step.status == HelixJobStatus.ERROR else None,
                )

        if not task:
            task = await self.store.create(
                HelixJobTask(
                    name=task_name,
                    workspace=step.workspace,
                    step_id=step.id,
                    status=task_update.status,
                    status_details=task_update.status_details or {},
                    error_details=task_update.error_details or {},
                    error_stack=task_update.error_stack,
                )
            )
            logger.info(
                "Creating new job task",
                extra={"task": task.id, "job": job_name, "step": step.name, "workspace": step.workspace},
            )
        else:
            before = _task_state(task)
            current_status = HelixJobStatus(task.status)
            new_status = HelixJobStatus(task_update.status)
            if not current_status.can_transition_to(new_status):
                logger.info(
                    "Ignoring invalid job task status transition",
                    extra={
                        "task": task.id,
                        "job": job_name,
                        "step": step.name,
                        "workspace": step.workspace,
                        "current_status": current_status,
                        "new_status": new_status,
                    },
                )
                # Pod-level error detection races the container, so progress arriving after ERROR
                # means the workload is alive: record it, leave the status terminal. Late reports
                # against the deliberate terminals, COMPLETED and CANCELLED, are stale.
                live_workload_report = (
                    current_status == HelixJobStatus.ERROR
                    and new_status != HelixJobStatus.ERROR
                    and bool(task_update.status_details)
                )
                if not live_workload_report:
                    operations_counter.add(1, attributes={"operation": "create_or_update_task"})
                    return task
            else:
                task.status = new_status

            if task_update.error_details:
                task.error_details = _keep_reported_cause(task.error_details, task_update.error_details)
            if task_update.status_details:
                task.status_details = self._update_status_details_object(
                    task.status_details, task_update.status_details
                )
            if task_update.error_stack:
                task.error_stack = task_update.error_stack

            # A write that changes nothing is not progress, so it leaves updated_at alone. The
            # Kubernetes controller re-sends each pod's details on every pass, and counting those
            # writes would keep a stalled task, such as a hung upload, from ever looking stale.
            if _task_state(task) != before:
                task = await self.store.update(task)
                logger.info(
                    "Updating job task",
                    extra={
                        "task": task.id,
                        "job": job_name,
                        "step": step.name,
                        "workspace": step.workspace,
                        "status": task.status,
                    },
                )

        current_step = await self.store.get_by_id(HelixJobStep, step.id)
        if current_step.status in (HelixJobStatus.CANCELLED, HelixJobStatus.ERROR):
            if not task.status.is_terminal():
                task = await self._finalize_task(task, current_step)
            return task

        # Propagate task status_details to parent job for progress tracking.
        # Training callbacks report progress (percentage_done, epoch, step, loss) at the task level,
        # but users query job status via the jobs API. Without this propagation,
        # job.status_details would be empty and users couldn't see training progress.
        # Propagated even when the task did not change: a report that repeats the task's details
        # still repairs an attempt whose earlier propagation failed. The attempt skips the write when
        # it already holds them.
        if task_update.status_details:
            try:
                attempt = await self.get_attempt(step.attempt_id)
                if attempt is not None:
                    await self._update_attempt_status_details_locked(
                        job,
                        attempt,
                        workspace,
                        task_update.status_details,
                    )
                logger.debug("Propagated task status_details to job", extra={"job": job_name, "workspace": workspace})
            except Exception as e:
                # Log but don't fail the task update if job status_details update fails
                logger.warning(
                    "Failed to propagate task status_details to job",
                    extra={"job": job_name, "workspace": workspace, "error": e},
                )

        operations_counter.add(1, attributes={"operation": "create_or_update_task"})
        return task

    def is_step_cancelled(self, step: HelixJobStep) -> bool:
        """Determine if a step is in a cancelled state."""
        return step.status in (HelixJobStatus.CANCELLING, HelixJobStatus.CANCELLED)

    # =========================================================================
    # Result Operations
    # =========================================================================

    async def create_result(
        self,
        job_id: str,
        job_name: str,
        result_name: str,
        artifact_url: str,
        artifact_storage_type: Any,
        workspace: str,
        attempt_id: str,
    ) -> HelixJobResult:
        """Create a job result.

        Args:
            job_id: Job entity ID (used as parent reference for FK)
            result_name: Name of the result
            artifact_url: URL to the artifact
            artifact_storage_type: Type of artifact storage
            workspace: Workspace for the result
        """
        async with _get_job_mutation_lock(job_name, workspace):
            job = await self.store.get_by_id(HelixJob, job_id)
            self._require_published(job)
            if job.workspace != workspace:
                raise EntityNotFoundError(f"Job ID mismatch for {workspace}/{job_name}")
            attempt = await self.get_attempt(attempt_id)
            if attempt is None or attempt.job != job.id or attempt.workspace != workspace:
                raise EntityNotFoundError(f"Attempt '{attempt_id}' does not belong to job '{job_name}'")
            result = HelixJobResult(
                name=result_name,
                workspace=workspace,
                job=job_id,
                attempt_id=attempt.id,
                artifact_url=artifact_url,
                artifact_storage_type=artifact_storage_type,
            )
            return await self.store.create(result)

    async def get_result(self, job_name: str, result_name: str, workspace: str) -> Optional[HelixJobResult]:
        """Get a job result by its job-wide unique name."""
        job_entity = await self.resolve_job(job_name, workspace)
        if job_entity is None:
            logger.warning(f"Job '{job_name}' not found in workspace '{workspace}'")
            return None
        self._require_published(job_entity)
        try:
            return await self.store.get(HelixJobResult, result_name, workspace=workspace, parent=job_entity.id)
        except EntityNotFoundError:
            logger.warning(f"Result '{result_name}' not found for job '{job_name}' in workspace '{workspace}'")
            return None

    async def list_results(
        self,
        job_id: str,
        workspace: str,
        sort: Optional[HelixJobSortField] = None,
        attempt_id: str | None = None,
    ) -> tuple[list[HelixJobResult], int]:
        """List job-owned results, optionally filtered by producing attempt."""
        job = await self.store.get_by_id(HelixJob, job_id)
        if job.workspace != workspace:
            raise EntityNotFoundError(f"Job '{job_id}' does not belong to workspace '{workspace}'")
        self._require_published(job)
        filter_obj = {"job": job_id}
        if attempt_id is not None:
            filter_obj["attempt_id"] = attempt_id
        results = await self._list_all_entities(
            HelixJobResult,
            filter_obj=filter_obj,
            workspace=workspace,
            verify_total=True,
        )
        if sort:
            reverse = sort.get_sort_direction() == "desc"
            results.sort(key=lambda r: getattr(r, sort.get_field_name()), reverse=reverse)

        return results, len(results)
