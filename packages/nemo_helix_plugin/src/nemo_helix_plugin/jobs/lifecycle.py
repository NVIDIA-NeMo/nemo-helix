# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operational Job attribution sent by a plugin's authenticated submission path."""

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool

JOB_SUBMISSION_METADATA_KEY = "_nhx_job_submission"
JobTelemetryLabel = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")]


class _JobClassification(BaseModel):
    """Job type and runner shared by submission metadata and lifecycle events."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_type: JobTelemetryLabel
    runner: JobTelemetryLabel | None = None


class JobSubmissionMetadata(_JobClassification):
    """Trusted Job metadata sent by the submitting platform service."""

    use_submitter_quota: StrictBool = Field(default=False, exclude_if=lambda enabled: not enabled)

    def add_to_custom_fields(self, custom_fields: dict[str, Any] | None = None) -> dict[str, Any]:
        """Use the existing create payload to carry submission metadata to Jobs."""
        return {
            **(custom_fields or {}),
            JOB_SUBMISSION_METADATA_KEY: self.model_dump(exclude_none=True),
        }


class JobAttribution(_JobClassification):
    """Submission metadata plus the service identity verified by Jobs."""

    plugin: JobTelemetryLabel
