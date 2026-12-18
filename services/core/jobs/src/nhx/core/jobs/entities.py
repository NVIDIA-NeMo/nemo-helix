# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Entity definitions for the Jobs service.

These entities use EntityBase and are stored via EntityClient.
Jobs are identified by ID rather than by a unique name within a namespace.
"""

import hashlib
from collections.abc import Mapping
from typing import Any, ClassVar, Dict, Optional, Self

from nemo_helix_plugin.entity import NemoEntity
from nemo_helix_plugin.jobs.lifecycle import JobAttribution
from nemo_helix_plugin.jobs.types import JobControl
from nhx.common.auth import AuthContext
from nhx.common.entities.client import EntityBase
from nhx.common.jobs.schemas import FileStorageType, HelixJobResultResponse, HelixJobStatus
from nhx.core.jobs.app.schemas import HelixJobSpec, HelixJobStepSpec
from pydantic import BaseModel, Field, PrivateAttr, computed_field, model_validator

STEP_SPEC_NAME_CONFIG_KEY = "_step_spec_name"


def get_step_spec_name(config: Mapping[str, Any] | None, fallback_name: str | None = None) -> str | None:
    """Return the original platform step spec name stored on a step entity."""
    if isinstance(config, Mapping):
        step_spec_name = config.get(STEP_SPEC_NAME_CONFIG_KEY)
        if isinstance(step_spec_name, str):
            return step_spec_name
    return fallback_name


def is_final_platform_step(platform_spec: HelixJobSpec, step_spec_name: str | None) -> bool:
    """Return whether ``step_spec_name`` names the final configured step."""
    if step_spec_name is None or not platform_spec.steps:
        return False
    return platform_spec.steps[-1].name == step_spec_name


class JobStorageTarget(BaseModel):
    """A backend that holds a job's persistent storage."""

    provider: str = Field(..., description="Execution provider of a step that mounts job storage")
    profile: str = Field(..., description="Execution profile of a step that mounts job storage")


class _StorageDeletionProgress(BaseModel):
    completed: list[JobStorageTarget] = Field(default_factory=list)


class HelixJob(EntityBase):
    """Platform job storage entity.

    Jobs are identified by ID, not by a unique name within a namespace.
    The name field is a convenience (often derived from the ID).
    """

    __entity_type__: ClassVar[str] = "platform_job"

    # Core job fields
    source: str = Field(..., description="Source service that created this job")
    submission_attribution: JobAttribution | None = None
    spec: Dict[str, Any] = Field(default_factory=dict, description="Job Spec")
    platform_spec: HelixJobSpec = Field(..., description="Platform job specification")
    control: JobControl = Field(
        default_factory=JobControl,
        description="Mutable job behavior. This is not part of the execution spec.",
    )
    current_attempt_id: Optional[str] = Field(default=None, description="Current Attempt ID")
    status: Optional[HelixJobStatus] = Field(default=None, description="Current attempt status")
    fileset: str = Field(..., description="Fileset name for storing job artifacts (logs, results)")
    fileset_id: str | None = Field(default=None, description="Immutable ID of the owned artifact fileset")
    output_location: Optional[str] = Field(
        default=None,
        description="Caller-supplied artifact fileset; None when the dispatcher auto-created the fileset",
    )
    project: Optional[str] = Field(default=None, description="Project URN")

    # Optional metadata (explicitly added since EntityBase doesn't include these)
    description: Optional[str] = Field(default=None, description="Job description")
    custom_fields: Optional[Dict[str, Any]] = Field(default=None, description="Custom fields")
    ownership: Optional[Dict[str, Any]] = Field(default=None, description="Ownership info")

    # Identity for the current Job definition. An edit never changes an existing attempt's identity.
    _auth_context: Optional[AuthContext] = PrivateAttr(default=None)

    _storage_deletion: _StorageDeletionProgress = PrivateAttr(default_factory=_StorageDeletionProgress)

    def storage_deletion_completed(self, target: JobStorageTarget) -> bool:
        return target in self._storage_deletion.completed

    def with_completed_storage_deletion(self, target: JobStorageTarget) -> Self:
        self._storage_deletion.completed.append(target)
        return self

    def with_group_parent(self, group_id: str) -> Self:
        self._parent = group_id
        return self

    @computed_field
    @property
    def auth_context(self) -> Optional[AuthContext]:
        return self._auth_context

    def with_auth_context(self, auth_context: AuthContext | None) -> Self:
        """
        Updates the job (in-place) with auth context for task execution.
        """
        self._auth_context = auth_context
        return self


class HelixJobAttempt(EntityBase):
    """A single execution attempt of a job.

    Captures the job specification and execution identity at the time of the attempt.
    Parent-scoped: unique within (workspace, entity_type, parent=job).
    """

    __entity_type__: ClassVar[str] = "platform_job_attempt"

    job: str = Field(..., description="Parent job ID")
    seq: int = Field(default=0, description="Attempt sequence number")
    spec: Dict[str, Any] = Field(default_factory=dict, description="Job Spec (immutable copy)")
    submission_attribution: JobAttribution | None = None
    platform_spec: HelixJobSpec = Field(..., description="Platform job specification (immutable copy)")
    status: HelixJobStatus = Field(default=HelixJobStatus.CREATED, description="Attempt status")
    status_details: Dict[str, Any] = Field(default_factory=dict, description="Details about the job status")
    error_details: Optional[Dict[str, Any]] = Field(default=None, description="Error details if applicable")

    _auth_context: AuthContext | None = PrivateAttr(default=None)

    @property
    def auth_context(self) -> AuthContext | None:
        return self._auth_context

    def with_auth_context(self, auth_context: AuthContext | None) -> Self:
        self._auth_context = auth_context
        return self

    def execution_auth_context(self, job: HelixJob) -> AuthContext | None:
        # The Job cannot supply the identity of a previous standalone attempt.
        if self._auth_context is None and (job.parent is not None or job.current_attempt_id == self.id):
            return job.auth_context
        return self._auth_context

    @model_validator(mode="after")
    def set_parent_from_job(self):
        """Set _parent to the job ID for parent-scoped uniqueness."""
        self._parent = self.job
        return self

    def get_first_step(self) -> HelixJobStepSpec:
        """Get the first step in the job specification."""
        return self.platform_spec.steps[0]

    def get_step_spec(self, step_name: str) -> HelixJobStepSpec:
        """Get a specific step's specification by name."""
        for step in self.platform_spec.steps:
            if step.name == step_name:
                return step
        raise ValueError(f"Step '{step_name}' not found in job attempt '{self.id}'")

    def get_next_step_spec(self, current_step_name: str) -> Optional[HelixJobStepSpec]:
        """Get the next step's specification in the job after the current step."""
        found_current = False
        for step in self.platform_spec.steps:
            if found_current:
                return step
            if step.name == current_step_name:
                found_current = True
        return None

    def is_final_step_spec(self, step_name: str | None) -> bool:
        """Return whether ``step_name`` is the final configured step in this attempt."""
        return is_final_platform_step(self.platform_spec, step_name)


class HelixJobStep(EntityBase):
    """A single step within an attempt.

    Parent-scoped: unique within (workspace, entity_type, parent=attempt_id).
    """

    __entity_type__: ClassVar[str] = "platform_job_step"

    attempt_id: str = Field(..., description="Parent attempt ID")
    config: Dict[str, Any] = Field(default_factory=dict, description="Configuration for the step")
    status: HelixJobStatus = Field(default=HelixJobStatus.CREATED, description="Step status")
    status_details: Dict[str, Any] = Field(default_factory=dict, description="Status details")
    error_details: Optional[Dict[str, Any]] = Field(default=None, description="Error details if applicable")

    @model_validator(mode="after")
    def set_parent_from_attempt(self):
        """Set _parent to the attempt_id for parent-scoped uniqueness."""
        self._parent = self.attempt_id
        return self


class HelixJobTask(EntityBase):
    """A task within a step (for parallel execution).

    Parent-scoped: unique within (workspace, entity_type, parent=step_id).
    """

    __entity_type__: ClassVar[str] = "platform_job_task"

    step_id: str = Field(..., description="Parent step ID")
    status: HelixJobStatus = Field(default=HelixJobStatus.PENDING, description="Task status")
    status_details: Dict[str, Any] = Field(default_factory=dict, description="Details about the task status")
    error_details: Optional[Dict[str, Any]] = Field(default=None, description="Details about task errors")
    error_stack: Optional[str] = Field(default=None, description="Error stack trace if applicable")

    @model_validator(mode="after")
    def set_parent_from_step(self):
        """Set _parent to the step_id for parent-scoped uniqueness."""
        self._parent = self.step_id
        return self


class HelixJobResult(EntityBase):
    """Result/artifact from a completed job.

    Results remain parented to the job so names are unique across all attempts.
    ``attempt_id`` records the attempt that produced newer results; existing
    records without it remain valid.
    """

    __entity_type__: ClassVar[str] = "platform_job_result"

    job: str = Field(..., description="Parent job ID")
    attempt_id: Optional[str] = Field(default=None, description="ID of the attempt that produced the result")
    artifact_url: str = Field(..., description="URL to the artifact")
    artifact_storage_type: FileStorageType = Field(..., description="Type of artifact storage")

    @model_validator(mode="after")
    def set_result_parent(self):
        """Set the job parent for job-wide result-name uniqueness."""
        self._parent = self.job
        return self

    def to_response(self) -> HelixJobResultResponse:
        """Convert to API response format."""
        return HelixJobResultResponse(
            name=self.name,
            job=self.job,
            workspace=self.workspace,
            attempt_id=self.attempt_id,
            created_at=self.created_at,  # type: ignore
            updated_at=self.updated_at,  # type: ignore
            artifact_url=self.artifact_url,
            artifact_storage_type=self.artifact_storage_type,
        )


class HelixJobStorageReclaim(EntityBase):
    """Job storage waiting for the jobs controller to reclaim it, from a deleted job or one stopped too long.

    Job storage is keyed by the job name, and deleting the job removes the entities the
    storage sweep reads. This record outlives the job, so the controller can still reach
    the backends that hold the storage, and it holds the name until the storage is gone.
    It lives in the system workspace, so deleting the job's workspace does not drop it.
    """

    __entity_type__: ClassVar[str] = "platform_job_storage_reclaim"

    job_id: str = Field(..., description="ID of the job")
    job_workspace: str = Field(..., description="Workspace the job belongs to")
    job_name: str = Field(..., description="Name of the job. Job storage is keyed by it.")
    targets: list[JobStorageTarget] = Field(default_factory=list, description="Backends that hold the storage")

    @staticmethod
    def name_for_job(job_id: str) -> str:
        """Return a stable record name for a job. Job IDs have upper case, which entity names do not allow."""
        return f"reclaim-{hashlib.sha256(job_id.encode()).hexdigest()[:40]}"


class JobsUserConcurrencyLimit(NemoEntity, entity_type="platform_job_user_concurrency_limit"):
    """Maps a user to a non-default per-user concurrency limit.

    When present, ``max_concurrent_jobs`` is honored over the ``max_active_jobs_per_user`` config
    default. It lives in the system workspace because user ids are global, and the jobs controller
    reads all of them in bulk once per scheduling pass rather than fetching one per job.
    """

    user_id: str = Field(..., min_length=1, description="Identity of the user this limit applies to")
    max_concurrent_jobs: int = Field(..., ge=1, description="Maximum active jobs this user may have at once")

    @staticmethod
    def name_for_user(user_id: str) -> str:
        """Return a stable record name for a user. User ids may have characters entity names do not allow."""
        return f"user-limit-{hashlib.sha256(user_id.encode()).hexdigest()[:40]}"
