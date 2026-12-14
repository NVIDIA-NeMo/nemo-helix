# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reconcile a Docker API component through the Deployments service, never Docker directly."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from nemo_helix_plugin.client.errors import ConflictError, NotFoundError
from nemo_helix_plugin.deployments.client import AsyncDeploymentsClient
from nemo_helix_plugin.deployments.types import Deployment, DeploymentConfig
from nhx.platform_runner.community_plugins.image_deployment import ApiDeploymentPlan
from pydantic import BaseModel, ConfigDict

_INSTALL_LABEL = "nhx.nvidia.com/plugin-installation"


class ResourceCollision(ValueError):
    """Do not adopt, route to, or delete someone else's same-named resource."""


class ComponentResources(BaseModel):
    """Persist these IDs in the registry. Names alone do not establish ownership."""

    model_config = ConfigDict(frozen=True)
    installation_id: UUID
    config_id: str | None = None
    deployment_id: str | None = None


class ComponentObservation(BaseModel):
    resources: ComponentResources
    phase: Literal["deploying", "ready", "failed", "stopping", "disabled", "removed"]
    endpoint: str | None = None


async def reconcile_image_api(
    deployments_client: AsyncDeploymentsClient,
    plan: ApiDeploymentPlan,
    desired: Literal["enabled", "disabled", "removed"],
    resources: ComponentResources,
) -> ComponentObservation:
    """Advance one step. Persist the observation before scheduling another pass.

    Disable/uninstall callers must withdraw routes *before* calling this. A delete
    is asynchronous: keep the old ID until GET returns 404. Even a rapid re-enable
    must wait out an in-progress delete before publishing a new endpoint.
    """
    workspace = plan.workspace
    name = plan.config.name
    labels = {**plan.config.labels, _INSTALL_LABEL: str(resources.installation_id)}

    def observe(
        phase: Literal["deploying", "ready", "failed", "stopping", "disabled", "removed"], endpoint: str | None = None
    ) -> ComponentObservation:
        return ComponentObservation(resources=resources, phase=phase, endpoint=endpoint)

    config: DeploymentConfig | None
    try:
        config = (await deployments_client.get_deployment_config(workspace=workspace, name=name)).data()
    except NotFoundError:
        config = None
    if config is not None and (
        not config.id
        or (resources.config_id and config.id != resources.config_id)
        or any(config.labels.get(k) != v for k, v in labels.items())
    ):
        raise ResourceCollision(f"DeploymentConfig {workspace}/{name} is not owned by this plugin installation")

    deployment: Deployment | None
    try:
        deployment = (await deployments_client.get_deployment(workspace=workspace, name=name)).data()
    except NotFoundError:
        deployment = None
    if deployment is not None and (
        config is None
        or not deployment.id
        or deployment.deployment_config != name
        or (resources.deployment_id and deployment.id != resources.deployment_id)
    ):
        raise ResourceCollision(f"Deployment {workspace}/{name} is not owned by this plugin installation")

    resources = ComponentResources(
        installation_id=resources.installation_id,
        config_id=config.id if config else None,
        deployment_id=deployment.id if deployment else None,
    )
    if deployment is not None and deployment.status == "DELETING":
        return observe("stopping")
    if desired != "enabled":
        if deployment is not None:
            try:
                await deployments_client.delete_deployment(workspace=workspace, name=name)
            except NotFoundError:
                pass
            return observe("stopping")
        if desired == "removed" and config is not None:
            try:
                await deployments_client.delete_deployment_config(workspace=workspace, name=name)
            except NotFoundError:
                pass
            return observe("stopping")
        return observe("disabled" if desired == "disabled" else "removed")

    if config is None:
        body = plan.config.model_copy(update={"labels": labels})
        try:
            config = (await deployments_client.create_deployment_config(workspace=workspace, body=body)).data()
        except ConflictError:
            # Another pass may have won. Inspect the actual owner on the next pass.
            return observe("deploying")
        resources = resources.model_copy(update={"config_id": config.id})
        return observe("deploying")
    if deployment is None:
        try:
            deployment = (await deployments_client.create_deployment(workspace=workspace, body=plan.deployment)).data()
        except ConflictError:
            return observe("deploying")
        resources = resources.model_copy(update={"deployment_id": deployment.id})
        return observe("deploying")
    if deployment.status in {"FAILED", "SUCCEEDED"}:
        return observe("failed")
    if deployment.status == "READY" and deployment.desired_state == "READY":
        if plan.config.labels.get("nhx.nvidia.com/plugin-component") == "controller":
            # Background workloads publish no endpoint, even when READY.
            return observe("failed" if deployment.endpoints else "ready")
        endpoints = [endpoint for endpoint in deployment.endpoints if endpoint.protocol in {"http", "https"}]
        # This component publishes precisely one port. Never choose an arbitrary
        # endpoint if a backend returns an ambiguous or incomplete observation.
        if len(endpoints) == 1:
            return observe("ready", endpoints[0].url)
    return observe("deploying")
