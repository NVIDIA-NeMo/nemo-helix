# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Registry-owned one-shot Docker runs. Only persisted operator intent starts a task."""

from uuid import UUID, uuid5

from nemo_helix_plugin.auth.workload_delegations import SYSTEM_WORKSPACE
from nemo_helix_plugin.community_plugins.callback_identity import TASK_KIND
from nemo_helix_plugin.community_plugins.deployable import PluginTask
from nemo_helix_plugin.deployments.types import (
    CreateDeploymentConfigRequest,
    CreateDeploymentRequest,
    RequestContainer,
    WorkloadIdentitySpec,
)
from nhx.platform_runner.community_plugins.image_deployment import ApiDeploymentPlan
from nhx.platform_runner.community_plugins.image_lifecycle import ComponentResources
from pydantic import BaseModel

MAX_RETAINED_RUNS = 32


class TaskRun(BaseModel):
    task: str
    requested_by: str
    resources: ComponentResources
    retiring: bool = False


def deployment_name(installation: UUID, run_id: UUID) -> str:
    return f"plugin-run-{uuid5(installation, str(run_id)).hex}-task"


def task_plan(
    plugin: str, task: PluginTask, installation: UUID, run_id: UUID, authenticated: bool
) -> ApiDeploymentPlan:
    name = deployment_name(installation, run_id)
    container = RequestContainer(
        name="task", image=task.source.image, command=list(task.command[:1]), args=list(task.command[1:])
    )
    return ApiDeploymentPlan(
        workspace=SYSTEM_WORKSPACE,
        config=CreateDeploymentConfigRequest(
            name=name,
            containers=[container],
            restartPolicy="Never",
            labels={
                "nhx.nvidia.com/plugin": plugin,
                "nhx.nvidia.com/plugin-component": "task",
                "nhx.nvidia.com/plugin-run": str(run_id),
            },
            workloadIdentity=WorkloadIdentitySpec(enabled=False, workloadKind=TASK_KIND, workloadId=str(installation))
            if authenticated
            else None,
        ),
        deployment=CreateDeploymentRequest(name=name, deployment_config=name, desired_state="READY"),
    )
