# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compile a consented image API into requests for the Deployments service."""

from dataclasses import dataclass

from nemo_helix_plugin.auth.workload_delegations import SYSTEM_WORKSPACE
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting, ImageSource
from nemo_helix_plugin.deployments.types import (
    ContainerPort,
    CreateDeploymentConfigRequest,
    CreateDeploymentRequest,
    HTTPGetAction,
    Probe,
    RequestContainer,
    RequestEnvVar,
    SecretRef,
)


@dataclass(frozen=True)
class ApiDeploymentPlan:
    workspace: str
    config: CreateDeploymentConfigRequest
    deployment: CreateDeploymentRequest


def plan_image_api(manifest: DeploymentManifest[EnvSetting]) -> ApiDeploymentPlan:
    """Do not silently drop unsupported declarations, start tasks, or resolve secrets here."""
    plugin = manifest.plugin
    api = plugin.components.api
    if not api or not isinstance(api.source, ImageSource):
        raise ValueError("Local plugin deployment requires an API component with a digest-pinned image")
    if api.replicas != 1:
        raise ValueError("Local plugin deployment supports exactly one API replica")
    if plugin.components.controller or plugin.components.tasks:
        raise ValueError("Controller and task installation is not supported yet")
    if plugin.permissions:
        raise ValueError("Installation with plugin callback permissions is not supported yet")
    name = f"plugin-{plugin.name}-api"
    env = [RequestEnvVar(name=item.name, value=item.value) for item in api.env]
    env.extend(
        RequestEnvVar(name=item.name, secretRef=SecretRef(workspace=SYSTEM_WORKSPACE, name=item.secret_name))
        for item in api.secrets
    )
    container = RequestContainer(
        name="api",
        image=api.source.image,
        env=env,
        ports=[ContainerPort(name="http", containerPort=api.port)],
        readinessProbe=Probe(httpGet=HTTPGetAction(path=api.health, port=api.port)),
    )
    return ApiDeploymentPlan(
        workspace=SYSTEM_WORKSPACE,
        config=CreateDeploymentConfigRequest(
            name=name,
            containers=[container],
            restartPolicy="Always",
            labels={"nhx.nvidia.com/plugin": plugin.name, "nhx.nvidia.com/plugin-component": "api"},
        ),
        deployment=CreateDeploymentRequest(name=name, deployment_config=name, desired_state="READY"),
    )
