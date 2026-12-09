# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared SQLAlchemy pagination for Entities and Workspaces."""

from collections.abc import Sequence
from typing import TypeVar

from nhx.core.entities.app.database import QuerySummary
from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity, DBWorkspace
from sqlalchemy import Select, func, select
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
) -> tuple[Sequence[_Model], int]:
    """Count all matches and fetch one page from an ordered, unpaginated query.

    Each execution carries its own fixed query summary for metrics.
    """
    count_summary, page_summary = _PAGE_SUMMARIES[model]
    count_query = select(func.count()).select_from(query.order_by(None).subquery())
    count_result = await session.execute(count_query, execution_options={"entities_query_summary": count_summary})
    total = count_result.scalar() or 0

    page_query = query.offset((page - 1) * page_size).limit(page_size)
    page_result = await session.execute(page_query, execution_options={"entities_query_summary": page_summary})
    return page_result.scalars().all(), total
