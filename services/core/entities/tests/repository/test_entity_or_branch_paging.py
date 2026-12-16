# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A filter that ANDs in one ``$or`` pages each branch separately; the result must not change."""

import pytest
from nhx.common.api.filter import ComparisonOperation, FilterOperation, FilterOperator, LogicalOperation
from nhx.core.entities.app.repository import SQLAlchemyEntityRepository
from nhx.core.entities.app.repository.sqlalchemy import entity as entity_module
from nhx.core.entities.app.repository.sqlalchemy.or_branches import split_or_branches

TERMINAL = ["completed", "error"]


def _cmp(field: str, operator: FilterOperator, value) -> ComparisonOperation:
    return ComparisonOperation(field=field, operator=operator, value=value)


def _and(*operations: FilterOperation) -> LogicalOperation:
    return LogicalOperation(operator=FilterOperator.AND, operations=list(operations))


def _or(*operations: FilterOperation) -> LogicalOperation:
    return LogicalOperation(operator=FilterOperator.OR, operations=list(operations))


# "in flight, or recently finished": the second branch overlaps the first for in-flight rows with a high rank.
IN_FLIGHT = _cmp("data.status", FilterOperator.NIN, TERMINAL)
RECENT = _cmp("data.rank", FilterOperator.GTE, 40)
NOT_HIDDEN = _cmp("data.source", FilterOperator.NIN, ["system"])


def test_split_or_branches_splits_the_single_or_under_an_and():
    branches = split_or_branches(_and(NOT_HIDDEN, _or(IN_FLIGHT, RECENT)))

    assert branches is not None
    assert [branch.to_dict() for branch in branches] == [
        _and(NOT_HIDDEN, IN_FLIGHT).to_dict(),
        _and(NOT_HIDDEN, RECENT).to_dict(),
    ]


def test_split_or_branches_looks_through_nested_and_and_a_bare_or():
    nested = _and(_and(NOT_HIDDEN), _or(IN_FLIGHT, RECENT))
    assert split_or_branches(nested) is not None
    assert split_or_branches(_or(IN_FLIGHT, RECENT)) is not None


@pytest.mark.parametrize(
    "filter_op",
    [
        None,
        IN_FLIGHT,
        _and(NOT_HIDDEN, IN_FLIGHT),
        _and(_or(IN_FLIGHT, RECENT), _or(IN_FLIGHT, NOT_HIDDEN)),
        _and(NOT_HIDDEN, LogicalOperation(operator=FilterOperator.NOT, operations=[_or(IN_FLIGHT, RECENT)])),
        _and(NOT_HIDDEN, _or(IN_FLIGHT)),
    ],
)
def test_split_or_branches_leaves_other_filters_alone(filter_op):
    assert split_or_branches(filter_op) is None


async def _seed(entity_repo: SQLAlchemyEntityRepository) -> None:
    for i in range(60):
        await entity_repo.create_entity(
            workspace="workspace-1",
            entity_type="job",
            name=f"job-{i:02d}",
            data={
                "status": TERMINAL[i % 2] if i % 3 else "running",
                "rank": i,
                "source": "system" if i % 10 == 0 else "user",
            },
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("sort", [None, "-created_at", "created_at", "name", "-data.rank"])
@pytest.mark.parametrize("page_size", [7, 20])
async def test_or_branch_paging_matches_the_single_query(
    entity_repo: SQLAlchemyEntityRepository, setup_workspaces, monkeypatch, sort, page_size
):
    await _seed(entity_repo)
    filter_op = _and(NOT_HIDDEN, _or(IN_FLIGHT, RECENT))

    used_branches: list[bool] = []
    real_execute_page = entity_module.execute_page

    async def spy(*args, **kwargs):
        used_branches.append(kwargs.get("id_branches") is not None)
        return await real_execute_page(*args, **kwargs)

    monkeypatch.setattr(entity_module, "execute_page", spy)

    async def every_page() -> list[tuple[list[str], int]]:
        pages = []
        for page in range(1, 8):
            entities, total = await entity_repo.list_entities(
                workspace="workspace-1",
                entity_type="job",
                filter_op=filter_op,
                sort=sort,
                page=page,
                page_size=page_size,
            )
            pages.append(([entity.name for entity in entities], total))
        return pages

    split_pages = await every_page()
    assert all(used_branches)

    monkeypatch.setattr(entity_module, "MAX_OR_SPLIT_WINDOW_ROWS", 0)
    used_branches.clear()
    single_pages = await every_page()
    assert not any(used_branches)

    assert split_pages == single_pages
    assert any(names for names, _ in split_pages)
    seen = [name for names, _ in split_pages for name in names]
    assert len(seen) == len(set(seen)), "a row matching both branches must appear once"


async def test_or_with_too_many_branches_keeps_the_single_query(
    entity_repo: SQLAlchemyEntityRepository, setup_workspaces, monkeypatch
):
    await _seed(entity_repo)
    used_branches: list[bool] = []
    real_execute_page = entity_module.execute_page

    async def spy(*args, **kwargs):
        used_branches.append(kwargs.get("id_branches") is not None)
        return await real_execute_page(*args, **kwargs)

    monkeypatch.setattr(entity_module, "execute_page", spy)
    names = [f"job-{i:02d}" for i in range(entity_module.MAX_OR_SPLIT_BRANCHES + 1)]
    filter_op = _and(NOT_HIDDEN, _or(*[_cmp("name", FilterOperator.EQ, name) for name in names]))

    entities, total = await entity_repo.list_entities(
        workspace="workspace-1", entity_type="job", filter_op=filter_op, page_size=100
    )

    assert used_branches == [False]
    assert total == len(entities) == len([n for n in names if int(n[-2:]) % 10 != 0])
