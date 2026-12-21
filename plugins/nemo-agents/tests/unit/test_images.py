# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from nemo_agents_plugin.entities import Agent, AgentDeployment, DeploymentStatus
from nemo_agents_plugin.images import (
    IMAGE_AGENT_LABEL,
    IMAGE_WORKSPACE_LABEL,
    ClassifiedImage,
    classify_images,
    owned_image,
)
from nemo_deployments_plugin.backends.base import ManagedImage

NOW = datetime(2026, 12, 1, tzinfo=UTC)
GRACE = 3600


def image(
    image_id: str,
    *,
    agent: str = "calc",
    workspace: str = "ws",
    age: timedelta = timedelta(days=1),
    tags: list[str] | None = None,
) -> ManagedImage:
    return ManagedImage(
        id=image_id,
        tags=[f"nemo-agents/{workspace}/{image_id}:1"] if tags is None else tags,
        labels={IMAGE_WORKSPACE_LABEL: workspace, IMAGE_AGENT_LABEL: agent},
        created=NOW - age,
    )


def agent(name: str = "calc", workspace: str = "ws") -> Agent:
    return Agent(name=name, workspace=workspace)


def deployment(image_ref: str, *, status: DeploymentStatus = "running", workspace: str = "other") -> AgentDeployment:
    return AgentDeployment(name="d", workspace=workspace, agent="calc", status=status, image=image_ref)


def classify(
    images: list[ManagedImage], agents: list[Agent] = [], deployments: list[AgentDeployment] = []
) -> dict[str, ClassifiedImage]:
    return {c.image.id: c for c in classify_images(images, agents, deployments, now=NOW, grace_seconds=GRACE)}


def test_unprotected_images_are_orphans() -> None:
    result = classify([image("old")])

    assert result["old"].protected_by == []
    assert result["old"].eligible_for_cleanup_at == NOW - timedelta(days=1) + timedelta(seconds=GRACE)


def test_a_deployment_in_any_workspace_and_status_protects_its_image() -> None:
    result = classify(
        [image("a"), image("b"), image("c")],
        deployments=[
            deployment("nemo-agents/ws/a:1", status="deleting"),
            deployment("nemo-agents/ws/b:1", status="failed"),
        ],
    )

    assert result["a"].protected_by == ["referenced"]
    assert result["b"].protected_by == ["referenced"]
    assert result["a"].eligible_for_cleanup_at is None
    assert result["c"].protected_by == []


def test_a_deployment_can_reference_an_image_by_id() -> None:
    assert classify([image("sha256:a")], deployments=[deployment("sha256:a")])["sha256:a"].protected_by == [
        "referenced"
    ]


def test_the_newest_image_of_an_existing_agent_is_current() -> None:
    result = classify(
        [image("older", age=timedelta(days=2)), image("newer"), image("gone", agent="deleted")],
        agents=[agent()],
    )

    assert result["newer"].protected_by == ["current"]
    assert result["older"].protected_by == []
    assert result["gone"].protected_by == []


def test_current_is_per_workspace() -> None:
    result = classify([image("ws-a", workspace="a"), image("ws-b", workspace="b")], agents=[agent(workspace="a")])

    assert result["ws-a"].protected_by == ["current"]
    assert result["ws-b"].protected_by == []


def test_images_within_the_grace_period_are_young() -> None:
    result = classify([image("fresh", age=timedelta(minutes=5))])

    assert result["fresh"].protected_by == ["young"]
    assert result["fresh"].eligible_for_cleanup_at == NOW + timedelta(minutes=55)


def test_reasons_accumulate() -> None:
    result = classify(
        [image("a", age=timedelta(minutes=5))], agents=[agent()], deployments=[deployment("nemo-agents/ws/a:1")]
    )

    assert result["a"].protected_by == ["referenced", "current", "young"]


def test_images_without_agent_labels_are_ignored() -> None:
    unlabeled = ManagedImage(id="x", tags=["x:1"], labels={}, created=NOW - timedelta(days=1))

    assert classify([unlabeled]) == {}


def test_owned_image_keeps_only_platform_tags() -> None:
    tags = ["nemo-agents/ws/a:1", "reg.io/nemo-agents/ws/a:1", "mine/a:latest", "nemo-agents/other/a:1"]
    (classified,) = classify_images([image("a", tags=tags)], [], [], now=NOW, grace_seconds=GRACE)

    owned = owned_image(classified)

    assert owned is not None
    assert owned.tags == ["nemo-agents/ws/a:1", "reg.io/nemo-agents/ws/a:1"]


def test_owned_image_skips_an_image_only_tagged_elsewhere() -> None:
    (classified,) = classify_images([image("a", tags=["mine/a:latest"])], [], [], now=NOW, grace_seconds=GRACE)

    assert owned_image(classified) is None


def test_owned_image_keeps_an_untagged_image() -> None:
    (classified,) = classify_images([image("a", tags=[])], [], [], now=NOW, grace_seconds=GRACE)

    assert owned_image(classified) == classified.image
