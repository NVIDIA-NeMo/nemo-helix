# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from httpx import AsyncClient

LIST_ACROSS = "/apis/entities/v2/workspaces/-/entities/model"


async def _seed(repos, workspaces: dict[str, list[str]]) -> None:
    for workspace, names in workspaces.items():
        await repos["workspace"].create_workspace(name=workspace)
        for name in names:
            await repos["entity"].create_entity(workspace=workspace, entity_type="model", name=name, data={})


@pytest.mark.integration
@pytest.mark.asyncio
class TestListWorkspacePrecedence:
    async def test_distinct_on_name_returns_one_entity_per_name_with_deduplicated_totals(
        self, client: AsyncClient, repos
    ):
        await _seed(repos, {"mine": ["shared", "own"], "default": ["shared", "base"], "other": ["unlisted"]})

        response = await client.get(
            LIST_ACROSS,
            params={"workspaces": "mine,default", "distinct_on": "name", "sort": "name", "page_size": 2},
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert [(e["name"], e["workspace"]) for e in body["data"]] == [("base", "default"), ("own", "mine")]
        assert body["pagination"]["total_results"] == 3
        assert body["pagination"]["total_pages"] == 2

    async def test_workspaces_without_distinct_on_returns_every_listed_entity(self, client: AsyncClient, repos):
        await _seed(repos, {"mine": ["shared"], "default": ["shared"], "other": ["unlisted"]})

        response = await client.get(LIST_ACROSS, params={"workspaces": "mine,default"})

        assert response.status_code == 200, response.text
        assert sorted(e["workspace"] for e in response.json()["data"]) == ["default", "mine"]

    @pytest.mark.parametrize(
        ("path", "params"),
        [
            ("/apis/entities/v2/workspaces/mine/entities/model", {"workspaces": "mine"}),
            (LIST_ACROSS, {"distinct_on": "name"}),
            (LIST_ACROSS, {"workspaces": ",".join(f"ws-{i}" for i in range(21))}),
        ],
        ids=["named-path-workspace", "unique-by-without-workspaces", "too-many-workspaces"],
    )
    async def test_rejects_an_unusable_workspace_scope(self, client: AsyncClient, repos, path: str, params: dict):
        await _seed(repos, {"mine": []})

        response = await client.get(path, params=params)

        assert response.status_code == 400, response.text

    async def test_missing_listed_workspace_is_left_out(self, client: AsyncClient, repos):
        await _seed(repos, {"mine": ["model-a"]})

        response = await client.get(LIST_ACROSS, params={"workspaces": "mine,missing"})

        assert response.status_code == 200, response.text
        assert [e["name"] for e in response.json()["data"]] == ["model-a"]

    async def test_inaccessible_listed_workspace_is_left_out(self, client_with_auth: AsyncClient, repos):
        await _seed(repos, {"allowed-workspace": ["model-a"], "denied-workspace": ["model-b"]})
        await repos["entity"].create_entity(
            workspace="allowed-workspace",
            entity_type="role_binding",
            name="workspace-admin",
            data={"principal": "test-user@example.com", "workspace": "allowed-workspace", "role": "Admin"},
        )

        response = await client_with_auth.get(
            LIST_ACROSS, params={"workspaces": "allowed-workspace,denied-workspace", "distinct_on": "name"}
        )

        assert response.status_code == 200, response.text
        assert [(e["workspace"], e["name"]) for e in response.json()["data"]] == [("allowed-workspace", "model-a")]

    async def test_accessible_listed_workspaces_are_listed_with_auth(self, client_with_auth: AsyncClient, repos):
        await _seed(repos, {"allowed-workspace": ["model-a"], "denied-workspace": ["model-b"]})
        await repos["entity"].create_entity(
            workspace="allowed-workspace",
            entity_type="role_binding",
            name="workspace-admin",
            data={"principal": "test-user@example.com", "workspace": "allowed-workspace", "role": "Admin"},
        )

        response = await client_with_auth.get(LIST_ACROSS, params={"workspaces": "allowed-workspace"})

        assert response.status_code == 200, response.text
        assert [e["name"] for e in response.json()["data"]] == ["model-a"]
