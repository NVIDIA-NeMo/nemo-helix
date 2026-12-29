# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""move stored agent-evaluation runner targets to target.source

Before 0.8, a Fabric, Harbor or Gym target selected its agent with fields on the target itself
(``config``, ``agent_name``, ``agent``, ...). Since 0.8 that choice is under ``target.source``, and
Evals only reads that shape. This rewrites the ``spec`` of agent-evaluation jobs and of their
attempts, which is what Evals shows when it opens a job. Releases since 0.10 read the result.

Execution configs keep the old fields on purpose: ``platform_spec`` on jobs and attempts, and
``config`` on steps. They were compiled before 0.8 for the ``nemo_evaluator`` worker, in the image
the job names, and a retry runs that same worker. It refuses ``source``, so rewriting them would break
the retry. No later worker reads them: the worker was renamed to ``nemo_evals`` after ``source`` landed.

Only targets with old fields and no ``source`` change, so a rerun finds nothing to do and a target that
mixes both shapes is left as it is. Rows are locked while they are rewritten (PostgreSQL), and
``db_version`` is bumped so a writer still holding an old copy fails its optimistic-lock check.

No server older than 0.10 may run against the database during or after this migration. Before 0.8 it
can't read the new shape and still stores the old one; 0.8 and 0.9 can't read a built-in Harbor agent's
``model`` object.

Revision ID: c4b7e2f9a1d6
Revises: a1d5e8c3f720
Create Date: 2026-12-28 12:00:00.000000

"""

import json
import logging
from typing import Any, Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c4b7e2f9a1d6"
down_revision: Union[str, Sequence[str], None] = "a1d5e8c3f720"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger("alembic.runtime.migration")

# Specs can hold every task inline, so keep few of them in memory at once.
_BATCH_SIZE = 100

# The source of agent-evaluation jobs before and after Evaluator was renamed to Evals.
_AGENT_EVAL_SOURCES = ("nemo-evaluator.agent-evaluate", "nemo-evals.agent-evaluate")

# A minimal view of the table: a migration must not import the application's models, which keep changing.
_entities = sa.table(
    "entities",
    sa.column("id", sa.String),
    sa.column("parent", sa.String),
    sa.column("entity_type", sa.String),
    sa.column("data", sa.JSON),
    sa.column("db_version", sa.Integer),
)


def _is_agent_eval(data: sa.ColumnElement[Any]) -> sa.ColumnElement[bool]:
    """Whether a job's body names an agent-evaluation source, compared as JSON text, quotes included.

    Not ``as_string()``: PostgreSQL's ``->>`` decodes every string in the document, so one job of any kind
    that holds a NUL, which releases before 0.10 could store, would fail the whole migration.
    """
    return sa.cast(data["source"], sa.String).in_([json.dumps(source) for source in _AGENT_EVAL_SOURCES])


def _with_source(target: dict[str, Any]) -> dict[str, Any] | None:
    """The target with its agent under ``source``, or ``None`` when there is nothing to move."""
    if "source" in target:
        return None
    moved = dict(target)
    kind = target.get("kind")
    if kind == "fabric" and "config" in target:
        source = {"config": moved.pop("config"), "model": moved.pop("model", None)}
    elif kind == "harbor" and not {"agent_name", "agent_import_path", "agent_model_name"}.isdisjoint(target):
        name = moved.pop("agent_name", None)
        import_path = moved.pop("agent_import_path", None)
        model = moved.pop("agent_model_name", None)
        # An import path took precedence over the built-in name, even when both were stored.
        if import_path is not None:
            source = {"import_path": import_path, "model_name": model}
        else:
            # Without either, Harbor ran its default agent.
            source = {"name": name if name is not None else "oracle"}
            if model is not None:
                source["model"] = {"name": model}
    elif kind == "gym" and "agent" in target:
        source = {
            "component": moved.pop("agent"),
            "config": moved.pop("agent_config", None),
            "instance": moved.pop("agent_ref_name", None),
        }
    else:
        return None
    moved["source"] = source
    return moved


def _migrated(data: Any) -> dict[str, Any] | None:
    """The job or attempt body with its spec's target moved, or ``None`` when it stays as it is."""
    spec = data.get("spec") if isinstance(data, dict) else None
    if not isinstance(spec, dict) or not isinstance(spec.get("target"), dict):
        return None
    moved = _with_source(spec["target"])
    return None if moved is None else {**data, "spec": {**spec, "target": moved}}


def _rewrite(connection: sa.Connection, rows: sa.Select) -> int:
    """Rewrite the ``(id, data)`` rows that need it, in batches by primary key; return how many changed."""
    update = (
        sa.update(_entities)
        .where(_entities.c.id == sa.bindparam("row_id"))
        .values(data=sa.bindparam("new_data", type_=sa.JSON()), db_version=_entities.c.db_version + 1)
    )
    changed = 0
    last_id = ""
    while True:
        batch = connection.execute(
            rows.where(_entities.c.id > last_id)
            .order_by(_entities.c.id)
            .limit(_BATCH_SIZE)
            .with_for_update(of=_entities)
        ).all()
        if not batch:
            return changed
        last_id = batch[-1].id
        changes = [{"row_id": row.id, "new_data": new} for row in batch if (new := _migrated(row.data)) is not None]
        if changes:
            connection.execute(update, changes)
            changed += len(changes)


def migrate_up(connection: sa.Connection) -> None:
    """Move the old target fields under ``source`` on agent-evaluation jobs and their attempts."""
    job = _entities.alias("job")
    jobs = _rewrite(
        connection,
        sa.select(_entities.c.id, _entities.c.data).where(
            _entities.c.entity_type == "platform_job",
            _is_agent_eval(_entities.c.data),
        ),
    )
    # An attempt doesn't record the source; its parent job does.
    attempts = _rewrite(
        connection,
        sa.select(_entities.c.id, _entities.c.data)
        .select_from(_entities.join(job, job.c.id == _entities.c.parent))
        .where(
            _entities.c.entity_type == "platform_job_attempt",
            job.c.entity_type == "platform_job",
            _is_agent_eval(job.c.data),
        ),
    )
    logger.info("Moved stored runner targets to target.source: %d jobs, %d attempts", jobs, attempts)


def upgrade() -> None:
    """Upgrade data."""
    migrate_up(op.get_bind())


def downgrade() -> None:
    """Nothing to undo: every release that can run on the previous revision reads ``target.source``."""
