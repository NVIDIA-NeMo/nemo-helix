# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""rename intake experiment entities

Intake's stored entity names were crossed with the API's: the API's Experiment (a named container) was
stored as ``experiment_group`` and the API's Evaluation (one run) was stored as ``experiment``. This
swaps the stored names to match the API:

- ``experiment``       -> ``evaluation``  (and the data key ``parent_experiment_id`` -> ``parent_evaluation_id``)
- ``experiment_group`` -> ``experiment``

Because ``experiment`` means a different thing before and after, old and new Intake code must not serve
the same database at the same time. Stop every old API pod before upgrading; the release notes say so.

Idempotent by data shape: after this runs, ``experiment`` legitimately holds the migrated Experiments, so a
rerun must not treat them as Evaluations. Only ``experiment`` rows that look like an Evaluation are moved
(an Evaluation always carries ``dataset_name`` and ``experiment_ids``, or the legacy scalar
``experiment_group_id``; an Experiment carries none of them), so a rerun finds nothing to do.

The legacy scalar ``experiment_group_id`` on an Evaluation is folded into ``experiment_ids`` here too, so
migrated rows no longer need read-time coercion. A row that already has a non-empty list keeps its scalar
untouched: the model reads the list, and the migration cannot restore a value it drops.

Before changing anything the migration refuses to run, with a message naming the rows, when it cannot
tell the rows apart safely: an ``evaluation`` row that does not look like an Intake Evaluation, or a row
that would land on a ``(workspace, name)`` already taken in its destination type. Nothing in the platform
writes those, but the generic Entity Store accepts any type string, and a unique-index error halfway
through would block API startup with no hint why. The downgrade moves back only rows shaped like Intake
Evaluations, for the same reason.

Row ids are left alone: nothing parses the type out of an id, and rewriting them would break references
(for example ``Insight.resolved_by_evaluation_id``). ``db_version`` is bumped on every changed row so a
writer still holding a pre-migration copy fails its optimistic-lock check instead of overwriting the row.

Revision ID: a7d3e5b8c2f1
Revises: f3a9c2d1b7e4
Create Date: 2026-12-11 10:00:00.000000

"""

import json
import logging
from collections.abc import Callable
from typing import Any, Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a7d3e5b8c2f1"
down_revision: Union[str, Sequence[str], None] = "f3a9c2d1b7e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger("alembic.runtime.migration")

_BATCH_SIZE = 500

# Keys only an Evaluation has. ``experiment_group_id`` is the legacy scalar that predates ``experiment_ids``.
_EVALUATION_KEYS = ("dataset_name", "experiment_ids", "experiment_group_id")

# A minimal view of the table: a migration must not import the application's models, which keep changing.
_entities = sa.table(
    "entities",
    sa.column("id", sa.String),
    sa.column("workspace", sa.String),
    sa.column("name", sa.String),
    sa.column("parent", sa.String),
    sa.column("entity_type", sa.String),
    sa.column("data", sa.JSON),
    sa.column("db_version", sa.Integer),
)


def _as_dict(data: Any) -> dict[str, Any] | None:
    """The row's JSON body as a dict, tolerating drivers that hand back the raw JSON text."""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


def _looks_like_evaluation(data: Any) -> bool:
    body = _as_dict(data)
    return body is not None and any(key in body for key in _EVALUATION_KEYS)


def _looks_like_experiment(data: Any) -> bool:
    return not _looks_like_evaluation(data)


def _rename_key(old: str, new: str) -> Callable[[Any], Any]:
    """A body transform that renames ``old`` to ``new``; the new key wins if both are present."""

    def transform(data: Any) -> Any:
        body = _as_dict(data)
        if body is None or old not in body:
            return data
        renamed = dict(body)
        legacy_value = renamed.pop(old)
        renamed.setdefault(new, legacy_value)
        return renamed

    return transform


def _keep(data: Any) -> Any:
    return data


def _evaluation_body_up(data: Any) -> Any:
    """Rename ``parent_experiment_id`` and fold the legacy ``experiment_group_id`` into ``experiment_ids``."""
    body = _as_dict(_rename_key("parent_experiment_id", "parent_evaluation_id")(data))
    if body is None or "experiment_group_id" not in body:
        return data if body is None else body
    if body.get("experiment_ids"):
        # The list already says everything the scalar did, and the model reads the list. Leave the
        # scalar where it is rather than destroy a value the migration cannot restore.
        return body
    folded = dict(body)
    legacy_group = folded.pop("experiment_group_id")
    # Always leave ``experiment_ids`` behind, even empty: it is the marker that keeps the row
    # recognisable as an Evaluation to the downgrade and to a rerun of the preflight.
    folded["experiment_ids"] = [legacy_group] if legacy_group else []
    return folded


def _retype(
    connection: sa.Connection,
    *,
    from_type: str,
    to_type: str,
    matches: Callable[[Any], bool],
    transform: Callable[[Any], Any],
) -> int:
    """Move every ``from_type`` row whose body satisfies ``matches`` to ``to_type``; return how many moved.

    Walks the table by primary key in batches so memory stays flat on large stores. Moved rows leave the
    ``from_type`` filter, which is why paging is by id rather than by offset.
    """
    update = (
        sa.update(_entities)
        .where(_entities.c.id == sa.bindparam("row_id"))
        .values(
            entity_type=to_type,
            data=sa.bindparam("new_data", type_=sa.JSON()),
            db_version=_entities.c.db_version + 1,
        )
    )
    moved = 0
    last_id = ""
    while True:
        rows = connection.execute(
            sa.select(_entities.c.id, _entities.c.data)
            .where(_entities.c.entity_type == from_type, _entities.c.id > last_id)
            .order_by(_entities.c.id)
            .limit(_BATCH_SIZE)
        ).all()
        if not rows:
            return moved
        last_id = rows[-1].id
        changes = [{"row_id": row.id, "new_data": transform(row.data)} for row in rows if matches(row.data)]
        if changes:
            connection.execute(update, changes)
            moved += len(changes)


def _lock_entities(connection: sa.Connection) -> None:
    """Block concurrent writers, and a second migrator, for the length of the swap (PostgreSQL only).

    SQLite has no table locks and serializes writers on its own.
    """
    if connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE entities IN SHARE ROW EXCLUSIVE MODE"))


class UnsafeEntityRenameError(RuntimeError):
    """The store holds rows the rename cannot place without guessing or colliding."""


_MAX_REPORTED = 10


def _describe(rows: Sequence[Any]) -> str:
    shown = ", ".join(f"{row.workspace}/{row.name}" for row in rows[:_MAX_REPORTED])
    more = f" (and {len(rows) - _MAX_REPORTED} more)" if len(rows) > _MAX_REPORTED else ""
    return shown + more


def _collisions(connection: sa.Connection, *, source: str, destination: str, source_matches: Callable[[Any], bool]):
    """Rows of ``source`` (satisfying ``source_matches``) whose ``(workspace, name, parent)`` is taken in ``destination``."""
    taken = _entities.alias("taken")
    candidates = connection.execute(
        sa.select(_entities.c.workspace, _entities.c.name, _entities.c.parent, _entities.c.data)
        .select_from(
            _entities.join(
                taken,
                sa.and_(
                    taken.c.workspace == _entities.c.workspace,
                    taken.c.name == _entities.c.name,
                    sa.func.coalesce(taken.c.parent, "") == sa.func.coalesce(_entities.c.parent, ""),
                ),
            )
        )
        .where(_entities.c.entity_type == source, taken.c.entity_type == destination)
    ).all()
    return [row for row in candidates if source_matches(row.data)]


def _check_can_migrate_up(connection: sa.Connection) -> None:
    """Refuse, before any write, to run over rows that would be misread or would collide."""
    foreign = [
        row
        for row in connection.execute(
            sa.select(_entities.c.workspace, _entities.c.name, _entities.c.data).where(
                _entities.c.entity_type == "evaluation"
            )
        )
        if not _looks_like_evaluation(row.data)
    ]
    problems: list[str] = []
    if foreign:
        problems.append(
            "existing 'evaluation' rows that are not Intake Evaluations (Intake would start trusting them): "
            + _describe(foreign)
        )
    evaluation_clashes = _collisions(
        connection, source="experiment", destination="evaluation", source_matches=_looks_like_evaluation
    )
    if evaluation_clashes:
        problems.append(
            "Intake Evaluations whose name is already an 'evaluation' row: " + _describe(evaluation_clashes)
        )
    experiment_clashes = _collisions(
        connection, source="experiment_group", destination="experiment", source_matches=lambda _data: True
    )
    # ``experiment`` rows that look like Evaluations are about to vacate it, so only the rest can clash.
    experiment_clashes = [
        row
        for row in experiment_clashes
        if not _evaluation_is_vacating(connection, row.workspace, row.name, row.parent)
    ]
    if experiment_clashes:
        problems.append(
            "Intake Experiments whose name is already an 'experiment' row: " + _describe(experiment_clashes)
        )
    if problems:
        raise UnsafeEntityRenameError(
            "Cannot rename Intake entities safely; resolve these rows first (rename or delete them), then retry. "
            + " | ".join(problems)
        )


def _evaluation_is_vacating(connection: sa.Connection, workspace: str, name: str, parent: str | None) -> bool:
    """Whether the ``experiment`` row at ``(workspace, name, parent)`` is an Evaluation that step 1 will move away."""
    rows = connection.execute(
        sa.select(_entities.c.data).where(
            _entities.c.entity_type == "experiment",
            _entities.c.workspace == workspace,
            _entities.c.name == name,
            sa.func.coalesce(_entities.c.parent, "") == (parent or ""),
        )
    ).all()
    return bool(rows) and all(_looks_like_evaluation(row.data) for row in rows)


def migrate_up(connection: sa.Connection) -> None:
    """Swap the stored names. Order matters: Evaluations vacate ``experiment`` before Experiments take it."""
    _lock_entities(connection)
    _check_can_migrate_up(connection)
    evaluations = _retype(
        connection,
        from_type="experiment",
        to_type="evaluation",
        matches=_looks_like_evaluation,
        transform=_evaluation_body_up,
    )
    experiments = _retype(
        connection,
        from_type="experiment_group",
        to_type="experiment",
        matches=lambda _data: True,
        transform=_keep,
    )
    logger.info("Renamed Intake entities: %d evaluations, %d experiments", evaluations, experiments)


def migrate_down(connection: sa.Connection) -> None:
    """Restore the crossed names. The reverse order: Experiments vacate ``experiment`` first."""
    _lock_entities(connection)
    experiments = _retype(
        connection,
        from_type="experiment",
        to_type="experiment_group",
        matches=_looks_like_experiment,
        transform=_keep,
    )
    evaluations = _retype(
        connection,
        from_type="evaluation",
        to_type="experiment",
        matches=_looks_like_evaluation,
        transform=_rename_key("parent_evaluation_id", "parent_experiment_id"),
    )
    logger.info("Restored legacy Intake entity names: %d experiments, %d evaluations", experiments, evaluations)


def upgrade() -> None:
    """Upgrade data."""
    migrate_up(op.get_bind())


def downgrade() -> None:
    """Downgrade data."""
    migrate_down(op.get_bind())
