# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ``agents.execute`` job a schedule submits for each run."""

from __future__ import annotations

from secrets import token_hex
from typing import Any, Literal

from nemo_agents_plugin.entities import AgentSchedule
from nemo_helix_plugin.agents.types import CreateExecuteJobRequest


def execute_job_spec(schedule: AgentSchedule) -> dict[str, Any]:
    return schedule.model_dump(
        mode="json",
        include={"agent", "input", "environment", "image", "post_run_action"},
        exclude_none=True,
    )


def execute_job_request(
    schedule: AgentSchedule, name: str, *, trigger: Literal["scheduled", "manual"]
) -> CreateExecuteJobRequest:
    return CreateExecuteJobRequest(
        name=name,
        description=f"Run of schedule {schedule.name}",
        spec={**execute_job_spec(schedule), "schedule": {"name": schedule.name, "trigger": trigger}},
    )


def manual_job_name(schedule: AgentSchedule) -> str:
    """Name an unscheduled run's job so that it never conflicts with a scheduled one."""
    return f"{schedule.name}-run-{token_hex(4)}"


def execute_job_name(schedule: AgentSchedule) -> str:
    """Name the due run's job after its scheduled minute, so submitting it twice conflicts."""
    return f"{schedule.name}-{schedule.next_run_at:%Y%m%d%H%M}"
