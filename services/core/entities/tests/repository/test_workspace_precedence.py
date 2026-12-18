# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nhx.common.api.filter import ComparisonOperation, FilterOperator
from nhx.common.entities import ALL_WORKSPACES
from nhx.core.entities.app.repository import SQLAlchemyEntityRepository


async def _create(repo: SQLAlchemyEntityRepository, workspace: str, name: str, **data: object) -> None:
    await repo.create_entity(workspace=workspace, entity_type="model", name=name, data=dict(data))


@pytest.fixture
async def shadowed_models(entity_repo: SQLAlchemyEntityRepository, setup_workspaces) -> None:
    await _create(entity_repo, "workspace-1", "shared", family="llama", tunable=False)
    await _create(entity_repo, "workspace-1", "own", family="llama", tunable=True)
    await _create(entity_repo, "workspace-2", "shared", family="llama", tunable=True)
    await _create(entity_repo, "workspace-2", "base-a", family="nemotron", tunable=True)
    await _create(entity_repo, "workspace-2", "base-b", family="nemotron", tunable=False)
    await _create(entity_repo, "workspace-3", "elsewhere", family="llama", tunable=True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("shadowed_models")
class TestWorkspacePrecedence:
    async def test_workspaces_narrows_the_cross_workspace_list(self, entity_repo: SQLAlchemyEntityRepository):
        entities, total = await entity_repo.list_entities(
            workspace=ALL_WORKSPACES, entity_type="model", workspaces=["workspace-1", "workspace-2"]
        )

        assert total == 5
        assert {e.workspace for e in entities} == {"workspace-1", "workspace-2"}

    async def test_distinct_on_name_keeps_the_earliest_listed_workspace(self, entity_repo: SQLAlchemyEntityRepository):
        entities, total = await entity_repo.list_entities(
            workspace=ALL_WORKSPACES,
            entity_type="model",
            workspaces=["workspace-1", "workspace-2"],
            distinct_on="name",
            sort="name",
        )

        assert total == 4
        assert [(e.name, e.workspace) for e in entities] == [
            ("base-a", "workspace-2"),
            ("base-b", "workspace-2"),
            ("own", "workspace-1"),
            ("shared", "workspace-1"),
        ]

    async def test_listed_order_sets_precedence(self, entity_repo: SQLAlchemyEntityRepository):
        entities, _ = await entity_repo.list_entities(
            workspace=ALL_WORKSPACES,
            entity_type="model",
            workspaces=["workspace-2", "workspace-1"],
            distinct_on="name",
            filter_op=ComparisonOperation(operator=FilterOperator.EQ, field="name", value="shared"),
        )

        assert [e.workspace for e in entities] == ["workspace-2"]

    async def test_filter_applies_before_deduplication(self, entity_repo: SQLAlchemyEntityRepository):
        entities, total = await entity_repo.list_entities(
            workspace=ALL_WORKSPACES,
            entity_type="model",
            workspaces=["workspace-1", "workspace-2"],
            distinct_on="name",
            filter_op=ComparisonOperation(operator=FilterOperator.EQ, field="data.tunable", value=True),
            sort="name",
        )

        assert total == 3
        assert [(e.name, e.workspace) for e in entities] == [
            ("base-a", "workspace-2"),
            ("own", "workspace-1"),
            ("shared", "workspace-2"),
        ]

    async def test_total_and_pages_cover_the_deduplicated_list(self, entity_repo: SQLAlchemyEntityRepository):
        pages = [
            await entity_repo.list_entities(
                workspace=ALL_WORKSPACES,
                entity_type="model",
                workspaces=["workspace-1", "workspace-2"],
                distinct_on="name",
                sort="name",
                page=page,
                page_size=3,
            )
            for page in (1, 2)
        ]

        assert [total for _, total in pages] == [4, 4]
        assert [e.name for entities, _ in pages for e in entities] == ["base-a", "base-b", "own", "shared"]

    async def test_count_by_counts_the_deduplicated_list(self, entity_repo: SQLAlchemyEntityRepository):
        counts = await entity_repo.count_entities_by(
            workspace=ALL_WORKSPACES,
            entity_type="model",
            group_by="data.family",
            workspaces=["workspace-1", "workspace-2"],
            distinct_on="name",
        )

        assert counts == {"llama": 2, "nemotron": 2}

    @pytest.mark.parametrize(
        ("workspace", "workspaces", "distinct_on"),
        [
            ("workspace-1", ["workspace-1"], None),
            (ALL_WORKSPACES, [], None),
            (ALL_WORKSPACES, None, "name"),
        ],
    )
    async def test_rejects_an_unusable_workspace_scope(
        self, entity_repo: SQLAlchemyEntityRepository, workspace, workspaces, distinct_on
    ):
        with pytest.raises(ValueError):
            await entity_repo.list_entities(
                workspace=workspace, entity_type="model", workspaces=workspaces, distinct_on=distinct_on
            )
