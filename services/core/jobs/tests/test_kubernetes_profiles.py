# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nhx.core.jobs.controllers.backends.kubernetes import (
    KubernetesJobStorageConfig,
    VolcanoJobExecutionProfile,
    VolcanoJobExecutionProfileConfig,
)


@pytest.mark.parametrize(("pvc_name", "expected"), [("", False), ("job-storage", True)])
def test_volcano_profile_supports_persistent_storage_only_with_pvc(pvc_name: str, expected: bool) -> None:
    profile = VolcanoJobExecutionProfile(
        provider="gpu_distributed",
        profile="default",
        config=VolcanoJobExecutionProfileConfig(storage=KubernetesJobStorageConfig(pvc_name=pvc_name)),
    )

    assert profile.supports_persistent_storage is expected
