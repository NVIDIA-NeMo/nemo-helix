# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The network policies a task's agent runs under, as Harbor resolves them from its ``task.toml``."""

from collections.abc import Mapping
from typing import Any

from harbor.models.task.config import NetworkPolicy, TaskConfig
from harbor.models.trial.config import AgentConfig as TrialAgentConfig
from harbor.trial.network_policy import resolve_agent_phase_policy


def agent_network_policies(config: Mapping[str, Any]) -> list[NetworkPolicy]:
    """The network policies the agent runs under across a task's steps."""
    task = TaskConfig.model_validate(config)
    baseline = task.environment.resolve_baseline()
    return [resolve_agent_phase_policy(task, TrialAgentConfig(), baseline, step) for step in task.steps or [None]]
