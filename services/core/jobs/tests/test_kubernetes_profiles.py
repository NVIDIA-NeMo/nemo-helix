# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nhx.core.jobs.controllers.backends.kubernetes import (
    KubernetesJobExecutionProfileConfig,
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


@pytest.mark.parametrize("config_class", [KubernetesJobExecutionProfileConfig, VolcanoJobExecutionProfileConfig])
@pytest.mark.parametrize("endpoint", [None, "http://collector.example:4318/v1/logs"])
def test_task_io_endpoint_is_platform_managed(config_class: type, endpoint: str | None) -> None:
    config = config_class(task_io_otlp_logs_endpoint=endpoint)

    assert (str(config.task_io_otlp_logs_endpoint) if config.task_io_otlp_logs_endpoint else None) == endpoint
    assert "task_io_otlp_logs_endpoint" not in config.model_dump()
