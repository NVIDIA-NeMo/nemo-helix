# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read a stored ``task.toml`` with Harbor's own model, refusing what can't be built."""

from collections.abc import Mapping
from typing import Any

from harbor.models.task.config import TaskConfig, TaskOS
from harbor.models.task.verifier_mode import task_has_any_separate_verifier
from nemo_evals.image_builds.planning import ImagePlanError
from pydantic import ValidationError


def parse_task_config(config: Mapping[str, Any]) -> TaskConfig:
    """Validate a stored ``task.toml`` and refuse what can't be built at all, before any build starts."""
    try:
        task_config = TaskConfig.model_validate(config)
    except ValidationError as exc:
        raise ImagePlanError("invalid_task_config", str(exc)) from exc
    environments = [task_config.environment]
    if task_config.verifier.environment is not None:
        environments.append(task_config.verifier.environment)
    if any(environment.os == TaskOS.WINDOWS for environment in environments):
        raise ImagePlanError("windows_unsupported", "Windows task environments can't be built")
    if task_config.steps and task_has_any_separate_verifier(task_config):
        raise ImagePlanError(
            "multi_step_separate_verifier_unsupported", "multi-step tasks with a separate verifier can't be built"
        )
    return task_config
