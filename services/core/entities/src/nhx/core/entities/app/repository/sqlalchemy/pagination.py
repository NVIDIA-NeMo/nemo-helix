# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared SQLAlchemy pagination for Entities and Workspaces."""

from collections.abc import Sequence
from typing import Any, TypeVar

from nhx.core.entities.app.database import QuerySummary
from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity, DBWorkspace
from sqlalchemy import Select, func, select, union
from sqlalchemy.ext.asyncio import AsyncSession

_Model = TypeVar("_Model", DBEntity, DBWorkspace)

_PAGE_SUMMARIES = {
    DBEntity: (QuerySummary.ENTITY_COUNT, QuerySummary.ENTITY_PAGE),
    DBWorkspace: (QuerySummary.WORKSPACE_COUNT, QuerySummary.WORKSPACE_PAGE),
}


async def execute_page(
    session: AsyncSession,
    query: Select[tuple[_Model]],
    *,
    model: type[_Model],
    page: int,
    page_size: int,
    id_branches: Sequence[Select[tuple[_Model]]] | None = None,
    order_by: Sequence[Any] = (),
) -> tuple[Sequence[_Model], int]:
    """Count all matches and fetch one page from an ordered, unpaginated query.

    Each execution carries its own fixed query summary for metrics.

    ``id_branches`` optionally replaces the page query. Each branch is an unpaginated query already
    ordered by ``order_by`` whose union of matches equals ``query``'s. Each is cut to its first
    ``page * page_size`` rows, the ids are merged, and the rows are fetched by primary key. The first
    rows of a union lie within the union of each branch's first rows, so the page is identical to
    the one ``query`` returns. The count still runs on ``query``.
    """
    count_summary, page_summary = _PAGE_SUMMARIES[model]
    count_query = select(func.count()).select_from(query.order_by(None).subquery())
    count_result = await session.execute(count_query, execution_options={"entities_query_summary": count_summary})
    total = count_result.scalar() or 0

    if id_branches is not None:
        window = page * page_size
        branch_ids = [branch.with_only_columns(model.id).limit(window).subquery() for branch in id_branches]
        merged_ids = union(*[select(ids.c.id) for ids in branch_ids]).subquery()
        page_query = (
            select(model)
            .where(model.id.in_(select(merged_ids.c.id)))
            .order_by(*order_by)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    else:
        page_query = query.offset((page - 1) * page_size).limit(page_size)
    page_result = await session.execute(page_query, execution_options={"entities_query_summary": page_summary})
    return page_result.scalars().all(), total
