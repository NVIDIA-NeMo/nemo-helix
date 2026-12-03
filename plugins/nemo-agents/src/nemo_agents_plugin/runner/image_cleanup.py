# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Delete platform-built agent images that nothing protects."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TypeVar

from nemo_agents_plugin.entities import Agent, AgentDeployment
from nemo_agents_plugin.images import classify_images, owned_image
from nemo_agents_plugin.runner.deployments_backend import DeploymentsRunnerBackend
from nemo_agents_plugin.runner.registry import RunnerBackendRegistry
from nemo_deployments_plugin.backends.base import DeploymentBackend, ImageInUseError
from nemo_helix_plugin.entity import NemoEntity
from nemo_helix_plugin.entity_client import NemoEntitiesClient

logger = logging.getLogger(__name__)

EntityT = TypeVar("EntityT", bound=NemoEntity)


async def image_backends(registry: RunnerBackendRegistry) -> list[DeploymentBackend]:
    backend = registry.backend_for("docker")
    if not isinstance(backend, DeploymentsRunnerBackend):
        return []
    return await backend.deployment_backends()


async def list_all(entities: NemoEntitiesClient, entity_type: type[EntityT]) -> list[EntityT]:
    """Every entity of *entity_type* in every workspace; raises when any page fails."""
    items: list[EntityT] = []
    page = 1
    while True:
        result = await entities.list(entity_type, workspace="-", page=page)
        items.extend(result.data)
        if result.pagination is None or page >= result.pagination.total_pages:
            return items
        page += 1


async def reconcile_orphan_images(
    backends: list[DeploymentBackend],
    entities: NemoEntitiesClient,
    *,
    grace_seconds: int,
) -> None:
    """Delete every agent image with no protection reason, on each backend with a local image store."""
    try:
        agents = await list_all(entities, Agent)
        deployments = await list_all(entities, AgentDeployment)
    except Exception:
        logger.warning("Skipping image cleanup: failed to list agents or deployments", exc_info=True)
        return

    now = datetime.now(UTC)
    for backend in backends:
        try:
            images = await backend.list_managed_images()
        except Exception:
            logger.warning("Failed to list managed images for cleanup", exc_info=True)
            continue
        for classified in classify_images(images, agents, deployments, now=now, grace_seconds=grace_seconds):
            if classified.protected_by or (image := owned_image(classified)) is None:
                continue
            try:
                await backend.delete_image(image)
                logger.info("Deleted orphan agent image %s (%s)", image.id, ", ".join(image.tags) or "untagged")
            except ImageInUseError:
                logger.info("Keeping agent image %s: a container still uses it", image.id)
            except Exception:
                logger.warning("Failed to delete agent image %s", image.id, exc_info=True)
