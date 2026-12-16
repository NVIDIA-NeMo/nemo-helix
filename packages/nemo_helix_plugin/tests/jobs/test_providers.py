# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nemo_helix_plugin.jobs.providers import (
    ComputeResources,
    CPUExecutionProvider,
    DistributedGPUExecutionProvider,
    GPUExecutionProvider,
)
from pydantic import ValidationError

STEP_PROVIDERS = [CPUExecutionProvider, GPUExecutionProvider, DistributedGPUExecutionProvider]


@pytest.mark.parametrize("provider", STEP_PROVIDERS)
@pytest.mark.parametrize("bound", ["requests", "limits"])
def test_a_step_cannot_set_ephemeral_storage(
    provider: type[CPUExecutionProvider | GPUExecutionProvider | DistributedGPUExecutionProvider], bound: str
) -> None:
    with pytest.raises(ValidationError, match="ephemeral-storage"):
        provider.model_validate(
            {"container": {"image": "busybox"}, "resources": {bound: {"ephemeral-storage": "10Gi"}}}
        )


def test_a_step_keeps_cpu_and_memory() -> None:
    step = CPUExecutionProvider.model_validate(
        {"container": {"image": "busybox"}, "resources": {"limits": {"cpu": "2", "memory": "4Gi"}}}
    )

    assert step.resources.limits.cpu == "2"


def test_a_profile_can_set_ephemeral_storage() -> None:
    resources = ComputeResources.model_validate({"limits": {"ephemeral-storage": "10Gi"}})

    assert resources.limits.ephemeral_storage == "10Gi"
