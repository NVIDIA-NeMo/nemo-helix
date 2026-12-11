# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wire types for guarded JobGroup controller reports."""

from typing import Self

from nemo_helix_plugin.jobs.types import AuthContext, CreateHelixJobRequest
from pydantic import BaseModel, ConfigDict, model_validator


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
