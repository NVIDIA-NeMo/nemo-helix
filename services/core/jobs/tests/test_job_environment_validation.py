# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nemo_helix_plugin.openshell.types import GatewayProviderBinding
from nhx.core.jobs.api.v2.jobs.schemas import CreateHelixJobRequest
from nhx.core.jobs.app.dispatcher import JobEnvironmentValidationError, validate_job_environment


@pytest.mark.parametrize("has_gateway", [False, True], ids=["ordinary-job", "gateway-job"])
@pytest.mark.parametrize("fileset_ref", ["inputs", "other/inputs", "invalid/ref/extra"])
def test_validate_job_environment_only_parses_filesets_used_by_gateway(
    sample_platform_job_request: CreateHelixJobRequest, has_gateway: bool, fileset_ref: str
) -> None:
    spec = sample_platform_job_request.platform_spec.model_copy(deep=True)
    step = spec.steps[0]
    step.gateway_read_filesets = [fileset_ref]
    step.gateway_providers = (
        {"service": GatewayProviderBinding(profile="service-read", credentials={"API_TOKEN": "token"})}
        if has_gateway
        else {}
    )

    if has_gateway and fileset_ref == "invalid/ref/extra":
        with pytest.raises(JobEnvironmentValidationError):
            validate_job_environment(spec, "default")
    else:
        validate_job_environment(spec, "default")
