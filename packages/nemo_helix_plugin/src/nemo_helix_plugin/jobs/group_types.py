# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wire types for guarded JobGroup controller reports."""

from typing import Literal, Self, TypedDict

from nemo_helix_plugin.jobs.types import AuthContext, CreateHelixJobRequest
from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator


class CreateJobGroupMemberRequest(BaseModel):
    """Member definition and original identity supplied by the trusted controller.

    Submitter IDs preserve accounting provenance. The API replaces all other
    identity metadata with the authenticated effective principal's metadata;
    saved actor metadata is discarded. Saved groups and service grants are refused.
    """

    model_config = ConfigDict(extra="forbid")

    job: CreateHelixJobRequest
    submitter: AuthContext

    @model_validator(mode="after")
    def reject_saved_grants(self) -> Self:
        if self.submitter.principal_groups or self.submitter.principal_on_behalf_of_groups:
            raise ValueError("Saved group membership must not be replayed")
        if self.submitter.service_attributes or self.job.service_attributes is not None:
            raise ValueError("Member creation cannot mint service attribute grants")
        return self


class FinalizeJobGroupQueryParams(TypedDict):
    finalize: Literal[True]


class JobGroupMemberChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retry_revision: int = Field(ge=0, description="Group retry revision observed by the controller.")
    index: int | None = Field(default=None, ge=0)
    job_id: str | None = None
    job_name: str | None = None
    phase: Literal["preparing"] | None = None
    attempt_name: str | None = None
    attempt_id: str | None = None
    outcome: Literal["completed", "error", "cancelled"] | None = None
    reason: str | None = None
    missing_job: bool = Field(default=False, description="Finish a missing pre-Attempt Job and clear its identity.")
    abandoned_creation: bool = Field(default=False, description="Record failed setup without finishing the member.")
    cancel_on_failure: bool = Field(default=False, description="Controller requests fail-fast after this error report.")

    @model_validator(mode="after")
    def validate_change(self) -> Self:
        if self.index is None and self.job_id is None:
            raise ValueError("index or job_id is required")
        if (self.phase is None) != (self.attempt_name is None):
            raise ValueError("preparing requires a reserved attempt_name")
        if self.phase is not None and any(
            (
                self.job_id,
                self.attempt_id,
                self.outcome,
                self.reason,
                self.missing_job,
                self.abandoned_creation,
                self.cancel_on_failure,
            )
        ):
            raise ValueError("a claim cannot also report progress")
        if self.abandoned_creation and (
            not self.job_id
            or not self.job_name
            or self.attempt_id
            or self.outcome
            or self.phase
            or self.missing_job
            or self.cancel_on_failure
            or self.reason
        ):
            raise ValueError("abandoned creation requires job_id/job_name and no Attempt or outcome")
        if self.job_name is not None and not self.abandoned_creation:
            raise ValueError("job_name is only used to identify abandoned creation")
        if self.missing_job and (self.outcome not in ("error", "cancelled") or self.attempt_id is not None):
            raise ValueError("missing_job requires a pre-Attempt unsuccessful outcome")
        if self.cancel_on_failure and self.outcome != "error":
            raise ValueError("cancel_on_failure requires an error outcome")
        if self.reason is not None and self.outcome is None and self.attempt_id is not None:
            raise ValueError("a creation failure cannot also record an Attempt")
        if self.outcome == "completed" and self.reason is not None:
            raise ValueError("completed members do not carry a failure reason")
        if self.reason is not None and self.outcome is None and self.job_id is None:
            raise ValueError("a creation failure reason requires job_id")
        if not any((self.phase, self.job_id, self.attempt_id, self.outcome, self.abandoned_creation)):
            raise ValueError("a member change is required")
        return self


class JobGroupMembersUpdateRequest(RootModel[list[JobGroupMemberChange]]):
    """Ordered reports, serialized as a JSON array."""


class JobGroupMemberChangeResult(BaseModel):
    index: int | None = None
    job_id: str | None = None
    accepted: bool
    reason: str | None = None


class JobGroupMembersUpdateResponse(BaseModel):
    status: str
    retry_revision: int
    results: list[JobGroupMemberChangeResult]
