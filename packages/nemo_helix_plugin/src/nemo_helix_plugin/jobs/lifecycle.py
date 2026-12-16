# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operational Job attribution sent by a plugin's authenticated submission path."""

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

JOB_SUBMISSION_METADATA_KEY = "_nhx_job_submission"
JobTelemetryLabel = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")]


class JobSubmissionMetadata(BaseModel):
    """Job type and runner supplied by the submitting platform service."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_type: JobTelemetryLabel
    runner: JobTelemetryLabel | None = None

    def add_to_custom_fields(self, custom_fields: dict[str, Any] | None = None) -> dict[str, Any]:
        """Use the existing create payload to carry submission metadata to Jobs."""
        return {
            **(custom_fields or {}),
            JOB_SUBMISSION_METADATA_KEY: self.model_dump(exclude_none=True),
        }


class JobAttribution(JobSubmissionMetadata):
    """Submission metadata plus the service identity verified by Jobs."""

    plugin: JobTelemetryLabel
