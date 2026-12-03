# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""add service_account_workspaces

Revision ID: d3a9c6e1f2b4
Revises: f3a9c2d1b7e4
Create Date: 2026-11-10 17:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "d3a9c6e1f2b4"
down_revision: Union[str, Sequence[str], None] = "f3a9c2d1b7e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "service_account_workspaces",
        sa.Column("account_id", sa.String(length=255), nullable=False),
        sa.Column("workspace_id", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("account_id", "workspace_id"),
    )
    op.create_index(
        "idx_service_account_workspaces_workspace",
        "service_account_workspaces",
        ["workspace_id", "account_id"],
    )


def downgrade() -> None:
    """Downgrade schema."""
    # Without the rows a limited service account is unlimited again. Offline (--sql) mode has no connection to query.
    if (
        not context.is_offline_mode()
        and op.get_bind().execute(sa.text("SELECT 1 FROM service_account_workspaces LIMIT 1")).first() is not None
    ):
        raise RuntimeError("Remove the workspace limit of every service account before downgrading: it would be lost")
    op.drop_index("idx_service_account_workspaces_workspace", table_name="service_account_workspaces")
    op.drop_table("service_account_workspaces")
