# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_agents_plugin.api.v2 import images as images_module
from nemo_agents_plugin.api.v2.dependencies import get_entity_client
from nemo_agents_plugin.entities import Agent, AgentDeployment
from nemo_agents_plugin.images import IMAGE_AGENT_LABEL, IMAGE_SPEC_REVISION_LABEL, IMAGE_WORKSPACE_LABEL
from nemo_deployments_plugin.backends.base import ManagedImage
from nemo_helix_plugin.entity_client import NemoEntityNotFoundError

URL = "/apis/agents/v2/workspaces/ws/agents/calc/images"


def _image(image_id: str, age: timedelta, *, agent: str = "calc") -> ManagedImage:
    return ManagedImage(
        id=image_id,
        tags=[f"nemo-agents/ws/{image_id}:1"],
        labels={IMAGE_WORKSPACE_LABEL: "ws", IMAGE_AGENT_LABEL: agent, IMAGE_SPEC_REVISION_LABEL: f"rev-{image_id}"},
        created=datetime.now(UTC) - age,
        size_bytes=2048,
    )


@pytest.fixture
def backend() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def entity_client() -> AsyncMock:
    client = AsyncMock()
    client.get.return_value = Agent(name="calc", workspace="ws")
    return client


@pytest.fixture
def deployments(monkeypatch: pytest.MonkeyPatch) -> list[AgentDeployment]:
    found: list[AgentDeployment] = []

    @asynccontextmanager
    async def _client(**_: object):
        yield MagicMock()

    monkeypatch.setattr(images_module, "get_async_nemo_client", _client)
    monkeypatch.setattr(images_module, "list_all", AsyncMock(side_effect=lambda *_: found))
    return found


@pytest.fixture
def client(
    backend: AsyncMock, entity_client: AsyncMock, deployments: list[AgentDeployment], monkeypatch: pytest.MonkeyPatch
) -> TestClient:
    monkeypatch.setattr(images_module, "image_backends", AsyncMock(return_value=[backend]))
    monkeypatch.setattr(images_module, "get_runner_registry", MagicMock())
    app = FastAPI()
    app.include_router(images_module.router, prefix="/apis/agents/v2/workspaces/{workspace}")
    app.dependency_overrides[get_entity_client] = lambda: entity_client
    return TestClient(app, raise_server_exceptions=False)


def test_lists_the_agents_images_newest_first_with_protection(
    client: TestClient, backend: AsyncMock, deployments: list[AgentDeployment]
) -> None:
    backend.list_managed_images.return_value = [
        _image("old", timedelta(days=3)),
        _image("deployed", timedelta(days=2)),
        _image("newest", timedelta(days=1)),
        _image("other", timedelta(days=1), agent="other-agent"),
    ]
    deployments.append(AgentDeployment(name="prod", workspace="ws", agent="calc", image="nemo-agents/ws/deployed:1"))

    response = client.get(URL)

    assert response.status_code == 200
    body = response.json()
    assert [i["id"] for i in body] == ["newest", "deployed", "old"]
    assert [i["protected_by"] for i in body] == [["current"], ["referenced"], []]
    assert body[1]["deployments"] == ["prod"]
    assert body[0]["spec_revision"] == "rev-newest"
    assert body[0]["size_bytes"] == 2048
    assert body[0]["eligible_for_cleanup_at"] is None
    assert body[2]["eligible_for_cleanup_at"] is not None


def test_returns_empty_without_a_local_image_store(client: TestClient, backend: AsyncMock) -> None:
    backend.list_managed_images.return_value = []

    response = client.get(URL)

    assert response.status_code == 200
    assert response.json() == []


def test_unknown_agent_is_404(client: TestClient, entity_client: AsyncMock) -> None:
    entity_client.get.side_effect = NemoEntityNotFoundError("missing")

    assert client.get(URL).status_code == 404


def test_listing_failure_is_500(client: TestClient, backend: AsyncMock) -> None:
    backend.list_managed_images.side_effect = RuntimeError("daemon down")

    assert client.get(URL).status_code == 500
