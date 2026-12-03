# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Workspace limits of workspace-limited service accounts."""

from __future__ import annotations

from collections.abc import Collection

from nhx.core.entities.app.repository.sqlalchemy.models import DBServiceAccountWorkspace, DBWorkspace
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


class ServiceAccountWorkspaceStore:
    """Read the ``service_account_workspaces`` rows that limit a service account to a set of workspace IDs."""

    def __init__(self, session_maker: async_sessionmaker[AsyncSession]) -> None:
        self.session_maker = session_maker

    async def workspace_ids_for_account(self, account_id: str) -> list[str]:
        """The workspace IDs an account is limited to; empty when the account has no limit."""
        async with self.session_maker() as session:
            rows = await session.scalars(
                select(DBServiceAccountWorkspace.workspace_id)
                .where(DBServiceAccountWorkspace.account_id == account_id)
                .order_by(DBServiceAccountWorkspace.workspace_id)
            )
            return list(rows)

    async def active_workspace_names(self, workspace_ids: Collection[str]) -> list[str]:
        """Current names of the given workspaces, skipping deleted ones and ones marked for deletion."""
        if not workspace_ids:
            return []
        async with self.session_maker() as session:
            rows = await session.scalars(
                select(DBWorkspace.name)
                .where(DBWorkspace.id.in_(list(workspace_ids)), DBWorkspace.deletion_stage.is_(None))
                .order_by(DBWorkspace.name)
            )
            return list(rows)
