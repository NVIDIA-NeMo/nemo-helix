# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Identity labels on the agent images the platform builds; the image sweep acts only on these."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

from nemo_agents_plugin.entities import Agent, AgentDeployment
from nemo_deployments_plugin.backends.base import ManagedImage
from nemo_deployments_plugin.backends.labels import MANAGED_BY_KEY, RESOURCE_SCOPE_LABEL
from nemo_deployments_plugin.constants import MANAGED_BY_LABEL

#: Docker tags are daemon-global but the auth boundary is the workspace, so every
#: image is nested under ``{TAG_NAMESPACE}/{workspace}/``.
TAG_NAMESPACE = "nemo-agents"
IMAGE_WORKSPACE_LABEL = "nemo.nvidia.com/agent-workspace"
IMAGE_AGENT_LABEL = "nemo.nvidia.com/agent-name"
IMAGE_SPEC_REVISION_LABEL = "nemo.nvidia.com/agent-spec-revision"

ProtectionReason = Literal["referenced", "current", "young"]


@dataclass(frozen=True)
class ClassifiedImage:
    image: ManagedImage
    workspace: str
    agent: str
    protected_by: list[ProtectionReason]
    eligible_for_cleanup_at: datetime | None


def build_labels(*, workspace: str, agent: str, resource_scope: str, spec_revision: str = "") -> dict[str, str]:
    labels = {
        MANAGED_BY_KEY: MANAGED_BY_LABEL,
        IMAGE_WORKSPACE_LABEL: workspace,
        IMAGE_AGENT_LABEL: agent,
        RESOURCE_SCOPE_LABEL: resource_scope,
    }
    if spec_revision:
        labels[IMAGE_SPEC_REVISION_LABEL] = spec_revision
    return labels


def image_identity(image: ManagedImage) -> tuple[str, str] | None:
    workspace, agent = image.labels.get(IMAGE_WORKSPACE_LABEL), image.labels.get(IMAGE_AGENT_LABEL)
    return (workspace, agent) if workspace and agent else None


def classify_images(
    images: Iterable[ManagedImage],
    agents: Iterable[Agent],
    deployments: Iterable[AgentDeployment],
    *,
    now: datetime,
    grace_seconds: int,
) -> list[ClassifiedImage]:
    """Each agent-labeled image with the reasons the sweep keeps it; no reasons means it is removed.

    An image is kept while a deployment in any workspace and status references it, while it is
    the newest build of an agent that still exists, or while it is younger than the grace period.
    """
    labeled = [(image, identity) for image in images if (identity := image_identity(image))]
    referenced = {d.image for d in deployments if d.image}
    existing = {(a.workspace, a.name) for a in agents}
    newest: dict[tuple[str, str], ManagedImage] = {}
    for image, identity in labeled:
        if identity in existing and (identity not in newest or image.created > newest[identity].created):
            newest[identity] = image
    grace = timedelta(seconds=grace_seconds)
    classified = []
    for image, (workspace, agent) in labeled:
        reasons: list[ProtectionReason] = []
        if referenced.intersection([image.id, *image.tags]):
            reasons.append("referenced")
        if newest.get((workspace, agent)) is image:
            reasons.append("current")
        if now - image.created < grace:
            reasons.append("young")
        eligible = None if {"referenced", "current"} & set(reasons) else image.created + grace
        classified.append(ClassifiedImage(image, workspace, agent, reasons, eligible))
    return classified


def _is_platform_tag(tag: str, workspace: str) -> bool:
    """The local build tag, or the ``{registry}/nemo-agents/{workspace}/...`` tag a push adds."""
    prefix = f"{TAG_NAMESPACE}/{workspace}/"
    return tag.startswith(prefix) or f"/{prefix}" in tag


def owned_image(classified: ClassifiedImage) -> ManagedImage | None:
    """The image narrowed to the platform's tags, or None when only tags added elsewhere remain."""
    image = classified.image
    owned = [t for t in image.tags if _is_platform_tag(t, classified.workspace)]
    if image.tags and not owned:
        return None
    return replace(image, tags=owned)
