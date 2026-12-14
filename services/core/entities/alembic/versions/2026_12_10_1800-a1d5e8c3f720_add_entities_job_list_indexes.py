# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""add entity list indexes for the jobs list

Adds two indexes that serve the jobs list (e.g. the Studio dashboard's recent jobs):

* ``idx_entities_type_created`` on ``(workspace, entity_type, created_at DESC, id)``: serves
  ``WHERE workspace = ? AND entity_type = ? ORDER BY created_at DESC, id LIMIT n`` so ``LIMIT`` can
  stop early instead of sorting every entity of the type.
* ``idx_entities_open_jobs`` (PostgreSQL only): a partial index over jobs whose status is not
  terminal. Status lives inside the JSON ``data`` column, so without it every "in-flight jobs"
  query parses the JSON of every job in the workspace. The index predicate must match the SQL the
  entity store generates for ``status NOT IN (completed, cancelled, error)`` exactly, otherwise
  PostgreSQL cannot use it. It also only matches when PostgreSQL plans with the actual parameter
  values (custom plans); a generic plan for a prepared statement cannot use it.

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

TYPE_CREATED_INDEX = "idx_entities_type_created"
OPEN_JOBS_INDEX = "idx_entities_open_jobs"

# Keep in sync with the job statuses the Studio dashboard treats as terminal
# (HelixJobTerminalStatuses) and with how the entity store renders JSON field filters.
_OPEN_JOBS_PREDICATE = """
    entity_type = 'platform_job'
    AND NOT (CAST((data -> 'status') AS VARCHAR) = 'null' OR (data -> 'status') IS NULL)
    AND (trim(CAST((data -> 'status') AS VARCHAR), '"') NOT IN ('completed', 'cancelled', 'error'))
"""


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index(
        TYPE_CREATED_INDEX,
        "entities",
        ["workspace", "entity_type", sa.text("created_at DESC"), "id"],
    )
    if _is_postgresql():
        op.execute(
            f"CREATE INDEX {OPEN_JOBS_INDEX} ON entities (workspace, created_at DESC, id) WHERE {_OPEN_JOBS_PREDICATE}"
        )


def downgrade() -> None:
    """Downgrade schema."""
    if _is_postgresql():
        op.execute(f"DROP INDEX IF EXISTS {OPEN_JOBS_INDEX}")
    op.drop_index(TYPE_CREATED_INDEX, table_name="entities")
