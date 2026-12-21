# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from nemo_agents_plugin.entities import Agent, AgentDeployment
from nemo_agents_plugin.images import IMAGE_AGENT_LABEL, IMAGE_WORKSPACE_LABEL
from nemo_agents_plugin.runner.image_cleanup import list_all, reconcile_orphan_images
from nemo_deployments_plugin.backends.base import ImageInUseError, ManagedImage


def _image(image_id: str, *, age: timedelta = timedelta(days=1), tags: list[str] | None = None) -> ManagedImage:
    return ManagedImage(
        id=image_id,
        tags=[f"nemo-agents/ws/{image_id}:1"] if tags is None else tags,
        labels={IMAGE_WORKSPACE_LABEL: "ws", IMAGE_AGENT_LABEL: "calc"},
        created=datetime.now(UTC) - age,
    )


def _page(data: list[Any], total_pages: int = 1) -> SimpleNamespace:
    return SimpleNamespace(data=data, pagination=SimpleNamespace(total_pages=total_pages))


def _entities(agents: list[Agent], deployments: list[AgentDeployment]) -> AsyncMock:
    entities = AsyncMock()
    entities.list.side_effect = lambda cls, **_: _page(agents if cls is Agent else deployments)
    return entities


def _backend(*images: ManagedImage) -> AsyncMock:
    backend = AsyncMock()
    backend.list_managed_images.return_value = list(images)
    return backend


async def test_deletes_only_unprotected_images() -> None:
    backend = _backend(
        _image("orphan"),
        _image("deployed"),
        _image("fresh", age=timedelta(minutes=1)),
        _image("foreign", tags=["mine/foreign:1"]),
    )
    deployments = [AgentDeployment(name="d", workspace="ws", agent="calc", image="nemo-agents/ws/deployed:1")]

    await reconcile_orphan_images([backend], _entities([], deployments), grace_seconds=3600)

    (call,) = backend.delete_image.await_args_list
    assert call.args[0].id == "orphan"


async def test_skips_the_sweep_when_listing_fails() -> None:
    backend = _backend(_image("orphan"))
    entities = AsyncMock()
    entities.list.side_effect = RuntimeError("entity store down")

    await reconcile_orphan_images([backend], entities, grace_seconds=0)

    backend.list_managed_images.assert_not_awaited()
    backend.delete_image.assert_not_awaited()


@pytest.mark.parametrize("error", [ImageInUseError("busy"), RuntimeError("daemon error")])
async def test_one_failed_delete_does_not_stop_the_sweep(error: Exception) -> None:
    backend = _backend(_image("a"), _image("b"))
    backend.delete_image.side_effect = [error, None]

    await reconcile_orphan_images([backend], _entities([], []), grace_seconds=0)

    assert backend.delete_image.await_count == 2


async def test_a_failed_backend_list_does_not_stop_the_others() -> None:
    broken = _backend()
    broken.list_managed_images.side_effect = RuntimeError("daemon down")
    healthy = _backend(_image("orphan"))

    await reconcile_orphan_images([broken, healthy], _entities([], []), grace_seconds=0)

    healthy.delete_image.assert_awaited_once()


async def test_list_all_follows_every_page() -> None:
    entities = AsyncMock()
    entities.list.side_effect = [_page(["a"], total_pages=2), _page(["b"], total_pages=2)]

    assert await list_all(entities, Agent) == ["a", "b"]
    assert [c.kwargs["page"] for c in entities.list.await_args_list] == [1, 2]
