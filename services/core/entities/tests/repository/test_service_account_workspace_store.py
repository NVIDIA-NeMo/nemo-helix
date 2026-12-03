# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The service_account_workspaces migration and ServiceAccountWorkspaceStore against a migrated SQLite database."""

import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from nhx.core.entities.app.repository import AccountIdentityStore, ServiceAccountWorkspaceStore
from nhx.core.entities.app.repository.sqlalchemy.models import DBServiceAccountWorkspace, DBWorkspace
from sqlalchemy import create_engine, inspect, select, text

TEAM_A_ID = "workspace-TeamA1111111111111111111"
TEAM_B_ID = "workspace-TeamB1111111111111111111"
# The revision before the one that adds the table.
DOWN_REVISION = "f3a9c2d1b7e4"
ALEMBIC_INI = Path(__file__).resolve().parent.parent.parent / "alembic.ini"


def _config(tmp_path) -> tuple[Config, str]:
    url = f"sqlite:///{tmp_path / 'entities.db'}"
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg, url


def test_migration_upgrades_and_downgrades(tmp_path) -> None:
    cfg, url = _config(tmp_path)

    command.upgrade(cfg, "head")
    engine = create_engine(url)
    assert "service_account_workspaces" in inspect(engine).get_table_names()
    assert {index["name"] for index in inspect(engine).get_indexes("service_account_workspaces")} == {
        "idx_service_account_workspaces_workspace"
    }
    # No foreign key to workspaces: deleting or recreating a workspace must not touch the rows.
    foreign_keys = inspect(engine).get_foreign_keys("service_account_workspaces")
    assert [key["referred_table"] for key in foreign_keys] == ["accounts"]

    command.downgrade(cfg, "-1")
    assert "service_account_workspaces" not in inspect(engine).get_table_names()
    engine.dispose()


def test_migration_downgrade_refuses_while_a_service_account_is_limited(tmp_path) -> None:
    cfg, url = _config(tmp_path)
    command.upgrade(cfg, "head")
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO service_account_workspaces (account_id, workspace_id) VALUES ('account-1', :workspace)"),
            {"workspace": TEAM_A_ID},
        )

    with pytest.raises(RuntimeError, match="Remove the workspace limit of every service account"):
        command.downgrade(cfg, "-1")

    assert "service_account_workspaces" in inspect(engine).get_table_names()
    engine.dispose()


def test_migration_on_postgresql_upgrades_enforces_the_account_key_and_guards_the_downgrade() -> None:
    url = os.environ.get("P123_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set P123_TEST_POSTGRES_URL for the isolated PostgreSQL integration run")
    sync_url = url.replace("postgresql+asyncpg", "postgresql")
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", sync_url)
    engine = create_engine(sync_url)
    account_id = f"account-migration-{uuid4().hex}"
    try:
        command.upgrade(cfg, "head")
        assert "service_account_workspaces" in inspect(engine).get_table_names()
        with engine.begin() as connection:
            if connection.execute(text("SELECT 1 FROM service_account_workspaces LIMIT 1")).first() is not None:
                pytest.skip("The database already holds service account limits, which block the downgrade")
            connection.execute(
                text(
                    "INSERT INTO accounts (id, type, status, display_name) "
                    "VALUES (:id, 'service', 'active', 'migration test')"
                ),
                {"id": account_id},
            )
            connection.execute(
                text("INSERT INTO service_account_workspaces (account_id, workspace_id) VALUES (:id, :workspace)"),
                {"id": account_id, "workspace": TEAM_A_ID},
            )

        with pytest.raises(RuntimeError, match="Remove the workspace limit of every service account"):
            command.downgrade(cfg, DOWN_REVISION)
        assert "service_account_workspaces" in inspect(engine).get_table_names()

        with engine.begin() as connection:
            # The account's rows go with it, so nothing blocks the downgrade any more.
            connection.execute(text("DELETE FROM accounts WHERE id = :id"), {"id": account_id})
            remaining = connection.execute(text("SELECT count(*) FROM service_account_workspaces")).scalar()
        assert remaining == 0
        command.downgrade(cfg, DOWN_REVISION)
        assert "service_account_workspaces" not in inspect(engine).get_table_names()
    finally:
        try:
            command.upgrade(cfg, "head")
            with engine.begin() as connection:
                connection.execute(text("DELETE FROM accounts WHERE id = :id"), {"id": account_id})
        finally:
            engine.dispose()


async def _service_account(session_maker, subject: str = "ci") -> str:
    identity = await AccountIdentityStore(session_maker).resolve_or_materialize(
        issuer="nemo:service-account",
        subject=subject,
        subject_claim="service_account_id",
        account_type="service",
    )
    return identity.account_id


async def _limit(session_maker, account_id: str, *workspace_ids: str) -> None:
    async with session_maker() as session:
        session.add_all(DBServiceAccountWorkspace(account_id=account_id, workspace_id=ws) for ws in workspace_ids)
        await session.commit()


@pytest.mark.asyncio
async def test_store_reads_the_accounts_workspace_ids(session_maker) -> None:
    limited = await _service_account(session_maker, "ci")
    unlimited = await _service_account(session_maker, "other")
    await _limit(session_maker, limited, TEAM_B_ID, TEAM_A_ID)
    store = ServiceAccountWorkspaceStore(session_maker)

    assert await store.workspace_ids_for_account(limited) == [TEAM_A_ID, TEAM_B_ID]
    assert await store.workspace_ids_for_account(unlimited) == []
    assert await store.workspace_ids_for_account("account-unknown") == []


@pytest.mark.asyncio
async def test_active_workspace_names_skip_deleted_and_deleting_workspaces(session_maker) -> None:
    async with session_maker() as session:
        session.add(DBWorkspace(id=TEAM_A_ID, name="team-a"))
        session.add(DBWorkspace(id=TEAM_B_ID, name="team-b", deletion_stage="pending"))
        await session.commit()
    store = ServiceAccountWorkspaceStore(session_maker)

    assert await store.active_workspace_names([TEAM_A_ID, TEAM_B_ID, "workspace-Gone11111111111111111"]) == ["team-a"]
    assert await store.active_workspace_names([]) == []


@pytest.mark.asyncio
async def test_a_recreated_workspace_with_the_same_name_is_not_reachable(session_maker) -> None:
    """The limit holds IDs: a workspace recreated under the old name has a new ID and is outside it."""
    account_id = await _service_account(session_maker)
    await _limit(session_maker, account_id, TEAM_A_ID)
    async with session_maker() as session:
        session.add(DBWorkspace(id="workspace-TeamA2222222222222222222", name="team-a"))
        await session.commit()
    store = ServiceAccountWorkspaceStore(session_maker)

    assert await store.active_workspace_names(await store.workspace_ids_for_account(account_id)) == []


@pytest.mark.asyncio
async def test_the_limit_survives_workspace_deletion(session_maker) -> None:
    account_id = await _service_account(session_maker)
    await _limit(session_maker, account_id, TEAM_A_ID)
    async with session_maker() as session:
        session.add(DBWorkspace(id=TEAM_A_ID, name="team-a"))
        await session.commit()
        workspace = await session.get(DBWorkspace, TEAM_A_ID)
        await session.delete(workspace)
        await session.commit()

    async with session_maker() as session:
        assert [row.workspace_id for row in await session.scalars(select(DBServiceAccountWorkspace))] == [TEAM_A_ID]
