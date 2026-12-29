# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Alembic data migration that moves stored agent-evaluation targets to ``target.source``."""

import importlib.util
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.command import upgrade
from alembic.config import Config
from nhx.core.entities.initialize import _find_alembic_ini
from sqlalchemy.dialects import postgresql

PRE_REVISION = "a1d5e8c3f720"
REVISION = "c4b7e2f9a1d6"
AGENT_EVAL = "nemo-evaluator.agent-evaluate"

# What releases before 0.8 stored: every field of the target, unset ones as null.
FLAT = {"kind": "harbor", "agent_name": "codex", "agent_import_path": None, "agent_model_name": "m", "n_attempts": 2}
MOVED = {"kind": "harbor", "source": {"name": "codex", "model": {"name": "m"}}, "n_attempts": 2}


@pytest.fixture
def config(tmp_path: Path) -> Config:
    ini = _find_alembic_ini()
    assert ini is not None
    cfg = Config(str(ini))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{tmp_path / 'entities.db'}".replace("%", "%%"))
    return cfg


@pytest.fixture(scope="module")
def migration() -> ModuleType:
    [path] = (Path(__file__).parents[1] / "alembic" / "versions").glob("*_move_stored_runner_targets_to_source.py")
    spec = importlib.util.spec_from_file_location("runner_target_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextmanager
def _connect(config: Config) -> Generator[sa.Connection]:
    url = config.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = sa.create_engine(url.replace("%%", "%"))
    try:
        with engine.begin() as connection:
            yield connection
    finally:
        engine.dispose()


def _execution(target: dict[str, Any]) -> dict[str, Any]:
    return {"steps": [{"name": "agent-evaluate", "config": {"tasks": [], "target": target}}]}


def _job(job_id: str, target: Any, *, source: str = AGENT_EVAL) -> list[dict[str, Any]]:
    """A stored job with one attempt and one step, as the Jobs service keeps them."""
    body = {"spec": {"tasks": [], "target": target}, "platform_spec": _execution(target)}
    rows = [
        (job_id, "platform_job", None, {"source": source, **body}),
        (f"{job_id}-attempt", "platform_job_attempt", job_id, {"job": job_id, **body}),
        (f"{job_id}-step", "platform_job_step", f"{job_id}-attempt", {"config": {"tasks": [], "target": target}}),
    ]
    return [
        {"id": row_id, "workspace": "default", "entity_type": kind, "name": row_id, "parent": parent, "data": data}
        for row_id, kind, parent, data in rows
    ]


def _seed(connection: sa.Connection, rows: list[dict[str, Any]]) -> None:
    metadata = sa.MetaData()
    workspaces = sa.Table("workspaces", metadata, autoload_with=connection)
    entities = sa.Table("entities", metadata, autoload_with=connection)
    connection.execute(sa.insert(workspaces).values(id="workspace-default", name="default"))
    connection.execute(sa.insert(entities), rows)


def _snapshot(connection: sa.Connection) -> dict[str, tuple[dict[str, Any], int]]:
    """``id -> (data, db_version)`` for every entity."""
    entities = sa.Table("entities", sa.MetaData(), autoload_with=connection)
    return {row.id: (row.data, row.db_version) for row in connection.execute(sa.select(entities))}


def test_jobs_and_attempts_move_their_target_and_keep_what_a_retry_runs(config: Config) -> None:
    upgrade(config, PRE_REVISION)
    with _connect(config) as connection:
        _seed(connection, _job("old", FLAT))

    upgrade(config, REVISION)

    with _connect(config) as connection:
        rows = _snapshot(connection)
    # A retry copies `platform_spec` into its step and runs the old worker, which reads only the old fields.
    body = {"spec": {"tasks": [], "target": MOVED}, "platform_spec": _execution(FLAT)}
    assert rows == {
        "old": ({"source": AGENT_EVAL, **body}, 2),
        "old-attempt": ({"job": "old", **body}, 2),
        "old-step": ({"config": {"tasks": [], "target": FLAT}}, 1),
    }


def test_other_records_are_left_alone(config: Config) -> None:
    unchanged = [
        *_job("current", {"kind": "harbor", "source": {"name": "codex"}}),
        *_job("mixed", {**FLAT, "source": {"name": "oracle"}}),
        *_job("endpoint", {"kind": "agent", "agent": {"name": "a", "url": "https://example.com"}}),
        *_job("offline", None),
        *_job("other-plugin", FLAT, source="another-plugin"),
        *_job("nul", {"kind": "harbor", "source": {"name": "a\x00b"}}),
    ]
    upgrade(config, PRE_REVISION)
    with _connect(config) as connection:
        _seed(connection, unchanged)
        before = _snapshot(connection)

    upgrade(config, REVISION)

    with _connect(config) as connection:
        assert _snapshot(connection) == before


def test_every_batch_is_migrated_and_a_rerun_changes_nothing(
    config: Config, migration: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(migration, "_BATCH_SIZE", 2)
    upgrade(config, PRE_REVISION)
    with _connect(config) as connection:
        # A batch with nothing to change must not end the walk.
        _seed(connection, [row for i in range(5) for row in _job(f"job-{i}", MOVED if i < 2 else FLAT)])
        migration.migrate_up(connection)
        once = _snapshot(connection)
        migration.migrate_up(connection)
        twice = _snapshot(connection)

    assert twice == once
    for i in range(5):
        for row_id in (f"job-{i}", f"job-{i}-attempt"):
            data, version = once[row_id]
            assert data["spec"]["target"] == MOVED
            assert version == (1 if i < 2 else 2)


def test_an_interrupted_migration_leaves_nothing_behind_and_can_run_again(
    config: Config, migration: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    upgrade(config, PRE_REVISION)
    with _connect(config) as connection:
        _seed(connection, _job("old", FLAT))
        before = _snapshot(connection)
    rewrite = migration._rewrite

    def fail_after_the_jobs(connection: sa.Connection, rows: sa.Select) -> int:
        if "platform_job_attempt" in rows.compile().params.values():
            raise RuntimeError("interrupted")
        return rewrite(connection, rows)

    with monkeypatch.context() as patch:
        patch.setattr(migration, "_rewrite", fail_after_the_jobs)
        with pytest.raises(RuntimeError, match="interrupted"), _connect(config) as connection:
            migration.migrate_up(connection)
    with _connect(config) as connection:
        assert _snapshot(connection) == before

    upgrade(config, REVISION)

    with _connect(config) as connection:
        rows = _snapshot(connection)
    assert [rows[row_id][0]["spec"]["target"] for row_id in ("old", "old-attempt")] == [MOVED, MOVED]


def test_postgresql_never_decodes_the_strings_of_a_stored_job(migration: ModuleType) -> None:
    """``->>`` fails on a document with a NUL anywhere in it, which old releases could store."""
    condition = migration._is_agent_eval(migration._entities.c.data)
    sql = str(condition.compile(dialect=postgresql.dialect()))
    assert "->" in sql
    assert "->>" not in sql


@pytest.mark.parametrize(
    ("flat", "source"),
    [
        ({"kind": "fabric", "config": {"harness": {}}, "model": "p/m"}, {"config": {"harness": {}}, "model": "p/m"}),
        # An import path took precedence over the built-in name, which defaulted to oracle.
        (
            {"kind": "harbor", "agent_name": "oracle", "agent_import_path": "x:Y", "agent_model_name": "m"},
            {"import_path": "x:Y", "model_name": "m"},
        ),
        ({"kind": "harbor", "agent_model_name": "m"}, {"name": "oracle", "model": {"name": "m"}}),
        ({"kind": "harbor", "agent_name": None}, {"name": "oracle"}),
        (
            {"kind": "gym", "agent": "a", "agent_config": "c.yaml", "agent_ref_name": None},
            {"component": "a", "config": "c.yaml", "instance": None},
        ),
    ],
)
def test_each_runner_selects_the_same_agent(migration: ModuleType, flat: dict, source: dict) -> None:
    assert migration._with_source({**flat, "reward_key": "r"}) == {
        "kind": flat["kind"],
        "reward_key": "r",
        "source": source,
    }
