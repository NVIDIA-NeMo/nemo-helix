# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Alembic data migration that swaps Intake's stored entity names to match the API's."""

import importlib.util
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.command import downgrade, upgrade
from alembic.config import Config
from nhx.core.entities.initialize import _find_alembic_ini

PRE_REVISION = "f3a9c2d1b7e4"
RENAME_REVISION = "a7d3e5b8c2f1"

# Old storage: the API's Experiment is stored as ``experiment_group`` and the API's Evaluation as ``experiment``.
GROUP = {"description": "a group", "is_deleted": False}
EVALUATION = {"dataset_name": "ds", "experiment_ids": ["experiment_group-g1"], "metadata": {}}


@pytest.fixture
def config(tmp_path: Path) -> Config:
    ini = _find_alembic_ini()
    assert ini is not None
    cfg = Config(str(ini))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{tmp_path / 'entities.db'}".replace("%", "%%"))
    return cfg


@contextmanager
def _connect(config: Config) -> Iterator[sa.Connection]:
    engine = sa.create_engine(config.get_main_option("sqlalchemy.url").replace("%%", "%"))
    try:
        with engine.begin() as connection:
            yield connection
    finally:
        engine.dispose()


def _seed(connection: sa.Connection, rows: list[tuple[str, str, str, dict[str, Any]]]) -> None:
    """Insert ``(id, entity_type, name, data)`` rows into the pre-migration store."""
    metadata = sa.MetaData()
    workspaces = sa.Table("workspaces", metadata, autoload_with=connection)
    entities = sa.Table("entities", metadata, autoload_with=connection)
    connection.execute(sa.insert(workspaces).values(id="workspace-default", name="default"))
    connection.execute(
        sa.insert(entities),
        [
            {"id": row_id, "workspace": "default", "entity_type": entity_type, "name": name, "data": data}
            for row_id, entity_type, name, data in rows
        ],
    )


def _snapshot(connection: sa.Connection) -> dict[str, tuple[str, str, dict[str, Any], int]]:
    """``id -> (entity_type, name, data, db_version)`` for every entity."""
    entities = sa.Table("entities", sa.MetaData(), autoload_with=connection)
    return {
        row.id: (row.entity_type, row.name, row.data, row.db_version) for row in connection.execute(sa.select(entities))
    }


LEGACY_ROWS = [
    ("experiment_group-g1", "experiment_group", "shared-name", GROUP),
    ("experiment_group-g2", "experiment_group", "second-group", GROUP),
    # An Evaluation may share a name with an Experiment: uniqueness includes the entity type.
    (
        "experiment-e1",
        "experiment",
        "shared-name",
        {**EVALUATION, "parent_experiment_id": "experiment-e2"},
    ),
    # A row that predates many-to-many membership: only the legacy scalar, no experiment_ids.
    (
        "experiment-e2",
        "experiment",
        "legacy-evaluation",
        {"dataset_name": "ds", "experiment_group_id": "experiment_group-g1"},
    ),
    ("task-t1", "task", "unrelated", {"x": 1}),
]


def test_upgrade_swaps_the_stored_names_and_renames_the_parent_key(config: Config) -> None:
    upgrade(config, PRE_REVISION)
    with _connect(config) as connection:
        _seed(connection, LEGACY_ROWS)

    upgrade(config, RENAME_REVISION)

    with _connect(config) as connection:
        rows = _snapshot(connection)
    # Experiments (formerly ``experiment_group``) now own ``experiment``; Evaluations moved to ``evaluation``.
    assert rows["experiment_group-g1"][:2] == ("experiment", "shared-name")
    assert rows["experiment_group-g2"][:2] == ("experiment", "second-group")
    assert rows["experiment-e1"][:2] == ("evaluation", "shared-name")
    assert rows["experiment-e2"][:2] == ("evaluation", "legacy-evaluation")
    # The Evaluation's stored parent key is renamed, and nothing else in its body changes.
    assert rows["experiment-e1"][2] == {**EVALUATION, "parent_evaluation_id": "experiment-e2"}
    assert rows["experiment-e2"][2] == {"dataset_name": "ds", "experiment_group_id": "experiment_group-g1"}
    # Changed rows bump db_version so a writer holding a pre-migration copy fails its optimistic lock.
    assert {row_id: rows[row_id][3] for row_id in rows} == {
        "experiment_group-g1": 2,
        "experiment_group-g2": 2,
        "experiment-e1": 2,
        "experiment-e2": 2,
        "task-t1": 1,
    }
    # Unrelated entities are untouched.
    assert rows["task-t1"][:3] == ("task", "unrelated", {"x": 1})


def test_rerunning_the_migration_changes_nothing(config: Config) -> None:
    """After the swap ``experiment`` holds Experiments, which must not be mistaken for Evaluations."""
    spec = importlib.util.spec_from_file_location(
        "rename_migration",
        next(Path(__file__).parents[1].glob("alembic/versions/*_rename_intake_experiment_entities.py")),
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    upgrade(config, PRE_REVISION)
    with _connect(config) as connection:
        _seed(connection, LEGACY_ROWS)
    upgrade(config, RENAME_REVISION)
    with _connect(config) as connection:
        once = _snapshot(connection)

    with _connect(config) as connection:
        migration.migrate_up(connection)
        twice = _snapshot(connection)

    assert twice == once


def test_downgrade_restores_the_legacy_names_and_upgrade_reapplies(config: Config) -> None:
    upgrade(config, PRE_REVISION)
    with _connect(config) as connection:
        _seed(connection, LEGACY_ROWS)
    upgrade(config, RENAME_REVISION)
    with _connect(config) as connection:
        migrated = _snapshot(connection)

    downgrade(config, PRE_REVISION)

    with _connect(config) as connection:
        restored = _snapshot(connection)
    assert {row_id: row[:3] for row_id, row in restored.items()} == {
        row_id: (entity_type, name, data) for row_id, entity_type, name, data in LEGACY_ROWS
    }

    upgrade(config, RENAME_REVISION)
    with _connect(config) as connection:
        assert {row_id: row[:3] for row_id, row in _snapshot(connection).items()} == {
            row_id: row[:3] for row_id, row in migrated.items()
        }


def test_upgrade_on_an_empty_store_is_a_no_op(config: Config) -> None:
    upgrade(config, RENAME_REVISION)
    with _connect(config) as connection:
        assert _snapshot(connection) == {}
