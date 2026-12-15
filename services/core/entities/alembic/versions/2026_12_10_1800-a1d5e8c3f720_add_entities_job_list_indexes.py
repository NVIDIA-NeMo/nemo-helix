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

On PostgreSQL both indexes are built ``CONCURRENTLY`` (outside the migration transaction, so writes
to ``entities`` are not blocked while they build) and the migration is idempotent: a valid index
that already exists is left alone, and an invalid one left by an interrupted build is dropped and
rebuilt, so a retry after a failure converges. SQLite builds them in the migration transaction.

Revision ID: a1d5e8c3f720
Revises: a7d3e5b8c2f1
Create Date: 2026-12-10 18:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a1d5e8c3f720"
down_revision: Union[str, Sequence[str], None] = "a7d3e5b8c2f1"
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


def _postgres_index_is_valid(name: str) -> bool | None:
    """``None`` when the index does not exist, otherwise whether PostgreSQL considers it usable."""
    return (
        op.get_bind()
        .execute(sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"), {"name": name})
        .scalar()
    )


def _create_postgres_index_concurrently(name: str, definition: str) -> None:
    """Build ``name`` without blocking writes; skip a valid index, rebuild an invalid one."""
    # Offline (`--sql`) there is no connection to ask; emit the idempotent DDL only.
    valid = None if op.get_context().as_sql else _postgres_index_is_valid(name)
    if valid:
        return
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction block.
    with op.get_context().autocommit_block():
        if valid is False:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} {definition}")


def upgrade() -> None:
    """Upgrade schema."""
    type_created_columns = ["workspace", "entity_type", sa.text("created_at DESC"), "id"]
    if _is_postgresql():
        _create_postgres_index_concurrently(
            TYPE_CREATED_INDEX, "ON entities (workspace, entity_type, created_at DESC, id)"
        )
        _create_postgres_index_concurrently(
            OPEN_JOBS_INDEX, f"ON entities (workspace, created_at DESC, id) WHERE {_OPEN_JOBS_PREDICATE}"
        )
    else:
        op.create_index(TYPE_CREATED_INDEX, "entities", type_created_columns, if_not_exists=True)


def downgrade() -> None:
    """Downgrade schema."""
    if _is_postgresql():
        op.execute(f"DROP INDEX IF EXISTS {OPEN_JOBS_INDEX}")
    op.drop_index(TYPE_CREATED_INDEX, table_name="entities", if_exists=True)
