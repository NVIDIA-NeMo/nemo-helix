# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""add entities (workspace, entity_type, created_at, id) index

Serves ``WHERE workspace = ? AND entity_type = ? ORDER BY created_at DESC, id`` list queries
(e.g. the Studio dashboard's recent jobs) so ``LIMIT`` can stop early instead of sorting every
entity of the type.

Revision ID: a1d5e8c3f720
Revises: f3a9c2d1b7e4
Create Date: 2026-12-10 18:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a1d5e8c3f720"
down_revision: Union[str, Sequence[str], None] = "f3a9c2d1b7e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX_NAME = "idx_entities_type_created"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index(
        INDEX_NAME,
        "entities",
        ["workspace", "entity_type", sa.text("created_at DESC"), "id"],
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(INDEX_NAME, table_name="entities")
