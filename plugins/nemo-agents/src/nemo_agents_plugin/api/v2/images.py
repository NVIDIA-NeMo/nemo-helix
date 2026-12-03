# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read-only listing of the images the platform built for an agent, and why the image sweep keeps each."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from nemo_agents_plugin.api.v2._perms import AgentPerms, DeploymentPerms
from nemo_agents_plugin.api.v2.dependencies import get_entity_client
from nemo_agents_plugin.authz import scope
from nemo_agents_plugin.config import AgentsConfig
from nemo_agents_plugin.entities import Agent, AgentDeployment
from nemo_agents_plugin.images import (
    IMAGE_SPEC_REVISION_LABEL,
    ClassifiedImage,
    ProtectionReason,
    classify_images,
    image_identity,
)
from nemo_agents_plugin.runner.image_cleanup import image_backends, list_all
from nemo_agents_plugin.runner.registry import get_runner_registry
from nemo_helix_plugin.authz import CallerKind, path_rule
from nemo_helix_plugin.client_provider import get_async_nemo_client
from nemo_helix_plugin.entities import CLIENT_ERRORS
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entity_client import NemoEntitiesClient, NemoEntityNotFoundError
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

router = APIRouter()


class AgentImage(BaseModel):
    """An image the platform built for an agent."""

    id: str = Field(description="Immutable image ID.")
    tags: list[str] = Field(description="Tags on the image.")
    spec_revision: str | None = Field(default=None, description="Revision of the agent spec it was built from.")
    created: datetime = Field(description="When the image was built.")
    size_bytes: int = Field(description="Image size in bytes.")
    deployments: list[str] = Field(description="Deployments in this workspace that reference the image.")
    protected_by: list[ProtectionReason] = Field(
        description=(
            "Why the image sweep keeps the image: a deployment references it, it is the agent's newest "
            "image, or it is within the grace period. Empty means the next sweep removes it."
        )
    )
    eligible_for_cleanup_at: datetime | None = Field(
        default=None,
        description="When the image stops being protected; absent while a deployment or the agent keeps it.",
    )


def _agent_image(classified: ClassifiedImage, workspace: str, deployments: list[AgentDeployment]) -> AgentImage:
    image = classified.image
    refs = {image.id, *image.tags}
    return AgentImage(
        id=image.id,
        tags=image.tags,
        spec_revision=image.labels.get(IMAGE_SPEC_REVISION_LABEL),
        created=image.created,
        size_bytes=image.size_bytes,
        deployments=sorted(d.name for d in deployments if d.workspace == workspace and d.image in refs),
        protected_by=classified.protected_by,
        eligible_for_cleanup_at=classified.eligible_for_cleanup_at,
    )


@router.get("/agents/{name}/images", response_model=list[AgentImage], tags=["Agents"])
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentPerms.READ, DeploymentPerms.LIST])
async def list_agent_images(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> list[AgentImage]:
    """List the images the platform built for an agent, newest first.

    Images are removed only by the image sweep; ``protected_by`` reports what keeps each one.
    Backends without a local image store, such as Kubernetes, return an empty list.
    """
    try:
        agent = await entity_client.get(Agent, name=name, workspace=workspace)
    except NemoEntityNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found in workspace '{workspace}'.") from exc
    except CLIENT_ERRORS:
        raise

    try:
        backends = await image_backends(get_runner_registry())
        images = [i for b in backends for i in await b.list_managed_images() if image_identity(i) == (workspace, name)]
        if not images:
            return []
        # A deployment in any workspace protects an image, so list them all as the sweep does.
        async with get_async_nemo_client(as_service="agents", internal=True) as client:
            deployments = await list_all(NemoEntitiesClient(AsyncEntitiesClient.from_client(client)), AgentDeployment)
    except Exception as exc:
        logger.exception("Failed to list images for agent '%s'", name)
        raise HTTPException(status_code=500, detail="Failed to list agent images.") from exc

    grace_seconds = AgentsConfig.get().controller.image_cleanup_grace_seconds
    result = classify_images(images, [agent], deployments, now=datetime.now(UTC), grace_seconds=grace_seconds)
    result.sort(key=lambda c: c.image.created, reverse=True)
    return [_agent_image(c, workspace, deployments) for c in result]
