# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Workspace-scoped policy refresh when a cached authorization decision is a deny."""

import asyncio
from datetime import datetime, timezone
from typing import Literal

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from nemo_helix_plugin.config import Configuration
from nhx.common.config.base import DatabaseConfig
from nhx.core.auth.api.v2.authz.endpoints import _denied_workspace, router
from nhx.core.auth.app.bundle import build_authorization_data
from nhx.core.auth.app.embedded_pdp import data as policy_data
from nhx.core.auth.app.embedded_pdp.engine import _reset_policy_state_for_testing, set_policy_data
from nhx.core.auth.config import AuthServiceConfig
from nhx.core.auth.entities import RoleBindingEntity
from nhx.core.entities.app.repository import (
    dispose_async_engine,
    get_async_engine,
    get_async_session_maker,
    initialize_async_engine,
)
from nhx.core.entities.app.repository.sqlalchemy.base import Base
from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity, DBWorkspace
from nhx.core.entities.config import EntitiesConfig
from sqlalchemy import update


def configure(**overrides):
    Configuration.set_override(AuthServiceConfig(enabled=True, **overrides))


@pytest_asyncio.fixture
async def policy_store(tmp_path, monkeypatch):
    config = EntitiesConfig(database_config=DatabaseConfig(url=f"sqlite:///{tmp_path}/entities.db"))
    await initialize_async_engine(config)
    engine = await get_async_engine()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    session_maker = await get_async_session_maker()
    async with session_maker() as session:
        session.add_all(
            [DBWorkspace(id="workspace-default", name="default"), DBWorkspace(id="workspace-new", name="new")]
        )
        await session.commit()
    monkeypatch.setattr("nhx.core.auth.app.bundle.merge_plugin_authz_contributions", lambda data: data)
    configure(deny_refresh_min_interval_seconds=0)
    _reset_policy_state_for_testing()
    try:
        yield session_maker
    finally:
        _reset_policy_state_for_testing()
        Configuration.clear_override(AuthServiceConfig)
        await dispose_async_engine()


@pytest_asyncio.fixture
async def client(policy_store):
    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        yield client


@pytest.fixture
def workspace_reads(monkeypatch):
    reads: list[str] = []
    reader = policy_data._read_workspace_role_bindings

    async def counting_reader(workspace):
        reads.append(workspace)
        return await reader(workspace)

    monkeypatch.setattr(policy_data, "_read_workspace_role_bindings", counting_reader)
    return reads


async def add_binding(session_maker, *, name, workspace="new", principal="creator@example.com", role="Viewer", **data):
    now = datetime.now(timezone.utc).isoformat()
    async with session_maker() as session:
        session.add(
            DBEntity(
                id=name,
                name=name,
                workspace=workspace,
                entity_type="role_binding",
                data={"principal": principal, "role": role, "granted_by": "admin", "granted_at": now, **data},
            )
        )
        await session.commit()


async def allowed(client, workspace="new", principal="creator@example.com", method="GET"):
    policy_input = {"principal_id": principal, "method": method, "path": f"/apis/entities/v2/workspaces/{workspace}"}
    response = await client.post("/v2/authz/allow", json={"input": policy_input})
    assert response.status_code == 200, response.text
    return response.json()["result"]["allowed"]


@pytest.mark.parametrize("backend", ["wasmtime", "regorus"])
@pytest.mark.asyncio
async def test_deny_picks_up_binding_written_by_another_replica(
    policy_store, client, workspace_reads, backend: Literal["wasmtime", "regorus"]
):
    if backend == "regorus":
        pytest.importorskip("helix_regorus_pdp")
    configure(embedded_pdp_backend=backend, deny_refresh_min_interval_seconds=0)
    await add_binding(policy_store, name="other-ws", workspace="default", principal="other@example.com")
    await policy_data.apply_embedded_policy_document()
    # Written after this replica's last full refresh, as by a create on another replica.
    await add_binding(policy_store, name="creator")

    assert await allowed(client)
    assert workspace_reads == ["new"]
    assert await allowed(client)  # Now served from the patched document.
    assert workspace_reads == ["new"]
    assert await allowed(client, workspace="default", principal="other@example.com")


@pytest.mark.parametrize("backend", ["wasmtime", "regorus"])
@pytest.mark.asyncio
async def test_has_role_deny_uses_input_workspace(
    policy_store, client, workspace_reads, backend: Literal["wasmtime", "regorus"]
):
    if backend == "regorus":
        pytest.importorskip("helix_regorus_pdp")
    configure(embedded_pdp_backend=backend, deny_refresh_min_interval_seconds=0)
    await policy_data.apply_embedded_policy_document()
    await add_binding(policy_store, name="creator", role="Editor")

    policy_input = {"principal_id": "creator@example.com", "workspace": "new", "role": "Editor"}
    response = await client.post("/v2/authz/has_role", json={"input": policy_input})

    assert response.status_code == 200, response.text
    assert response.json()["result"]["has_role"] is True
    assert workspace_reads == ["new"]


@pytest.mark.parametrize("backend", ["wasmtime", "regorus"])
@pytest.mark.asyncio
async def test_unchanged_workspace_keeps_deny(
    policy_store, client, workspace_reads, backend: Literal["wasmtime", "regorus"]
):
    if backend == "regorus":
        pytest.importorskip("helix_regorus_pdp")
    configure(embedded_pdp_backend=backend, deny_refresh_min_interval_seconds=0)
    await add_binding(policy_store, name="creator")
    await policy_data.apply_embedded_policy_document()

    assert not await allowed(client, method="PUT")  # Viewer cannot write.
    assert workspace_reads == ["new"]


@pytest.mark.asyncio
async def test_deny_refreshes_are_rate_limited_per_workspace(policy_store, client, workspace_reads):
    configure(deny_refresh_min_interval_seconds=60)
    await policy_data.apply_embedded_policy_document()

    assert not await allowed(client)
    await add_binding(policy_store, name="creator")
    assert not await allowed(client)  # Inside the interval: no second read.
    assert not await allowed(client, workspace="default")
    assert workspace_reads == ["new", "default"]


@pytest.mark.asyncio
async def test_concurrent_denials_share_one_read(policy_store, client, workspace_reads, monkeypatch):
    await policy_data.apply_embedded_policy_document()
    await add_binding(policy_store, name="creator")
    reader = policy_data._read_workspace_role_bindings
    release = asyncio.Event()

    async def slow_reader(workspace):
        await release.wait()
        return await reader(workspace)

    monkeypatch.setattr(policy_data, "_read_workspace_role_bindings", slow_reader)
    checks = [asyncio.create_task(allowed(client)) for _ in range(8)]
    await asyncio.sleep(0.05)
    release.set()

    assert all(await asyncio.gather(*checks))
    assert workspace_reads == ["new"]


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [{"deny_refresh_enabled": False}, {"bundle_cache_seconds": 0}])
async def test_refresh_skipped_when_disabled_or_zero_cache(policy_store, client, workspace_reads, overrides):
    configure(deny_refresh_min_interval_seconds=0, **overrides)
    await policy_data.apply_embedded_policy_document()
    await add_binding(policy_store, name="creator")

    expected = overrides.get("bundle_cache_seconds") == 0  # Zero cache reloads everything per request.
    assert await allowed(client) is expected
    assert workspace_reads == []


@pytest.mark.parametrize(
    ("entrypoint", "policy_input", "result", "expected"),
    [
        ("allow", {"path": "/apis/files/v2/workspaces/ws/filesets"}, {"allowed": False}, "ws"),
        ("allow", {"path": "/apis/files/v2/workspaces/ws?page=2"}, {"allowed": False}, "ws"),
        ("allow", {"path": "/apis/files/v2/hf/api/models/ws/my-model/revision/main"}, {"allowed": False}, "ws"),
        ("allow", {"path": "/apis/files/v2/hf/ws/my-model/resolve/main/weights.bin"}, {"allowed": False}, "ws"),
        (
            "allow",
            {"path": "/apis/files/v2/hf/ws-a/repo/resolve/main/data/v2/workspaces/ws-b/config.json"},
            {"allowed": False},
            "ws-a",
        ),
        (
            "allow",
            {"path": "/apis/files/v2/hf/api/models/ws-a/repo/revision/data/v2/workspaces/ws-b"},
            {"allowed": False},
            "ws-a",
        ),
        ("allow", {"path": "/apis/files/v2/workspaces/ws/filesets"}, {"allowed": True}, None),
        ("allow", {"path": "/apis/entities/v2/workspaces/-"}, {"allowed": False}, None),
        ("allow", {"path": "/apis/entities/v2/workspaces/*"}, {"allowed": False}, None),
        ("allow", {"path": "/apis/entities/v2/workspaces"}, {"allowed": False}, None),
        ("has_permissions", {"workspace": "ws", "path": "/v2/workspaces/other"}, {"allowed": False}, "ws"),
        ("has_role", {"workspace": "ws"}, {"has_role": False}, "ws"),
        ("has_role", {"workspace": "ws"}, {"has_role": True}, None),
        ("unknown", {"workspace": "ws"}, {}, None),
    ],
)
def test_denied_workspace(entrypoint, policy_input, result, expected):
    assert _denied_workspace(entrypoint, policy_input, result) == expected


@pytest.mark.asyncio
async def test_no_patch_before_first_full_publication(policy_store, workspace_reads):
    await add_binding(policy_store, name="creator")

    assert not await policy_data.refresh_workspace_role_bindings("new", min_interval_seconds=0)
    assert workspace_reads == []


async def publish_from_elsewhere():
    """Publish a full document the way a refresh on another event loop would, bypassing this loop's state."""
    bindings = await policy_data._read_role_bindings()
    set_policy_data(await build_authorization_data(role_bindings=bindings))


@pytest.mark.asyncio
async def test_patch_starts_from_the_published_document(policy_store, client):
    await policy_data.apply_embedded_policy_document()
    await add_binding(policy_store, name="other-ws", workspace="default", principal="other@example.com")
    await publish_from_elsewhere()
    await add_binding(policy_store, name="creator")

    assert await allowed(client)
    assert await allowed(client, workspace="default", principal="other@example.com")


@pytest.mark.asyncio
async def test_publication_during_read_is_not_overwritten(policy_store, client, monkeypatch):
    await policy_data.apply_embedded_policy_document()
    await add_binding(policy_store, name="creator")
    reader = policy_data._read_workspace_role_bindings

    async def racing_reader(workspace):
        bindings = await reader(workspace)
        await add_binding(policy_store, name="other-ws", workspace="default", principal="other@example.com")
        await publish_from_elsewhere()
        return bindings

    monkeypatch.setattr(policy_data, "_read_workspace_role_bindings", racing_reader)

    assert await allowed(client)  # Re-evaluated against the newer publication.
    assert await allowed(client, workspace="default", principal="other@example.com")


@pytest.mark.asyncio
async def test_concurrent_refreshes_of_two_workspaces_keep_both_grants(policy_store, client, monkeypatch):
    configure(deny_refresh_min_interval_seconds=60)
    await policy_data.apply_embedded_policy_document()
    await add_binding(policy_store, name="grant-new", workspace="new", principal="creator@example.com")
    await add_binding(policy_store, name="grant-default", workspace="default", principal="other@example.com")

    reader = policy_data._read_workspace_role_bindings
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def coordinated_reader(workspace):
        if workspace == "new":
            first_started.set()
            await release_first.wait()
        return await reader(workspace)

    monkeypatch.setattr(policy_data, "_read_workspace_role_bindings", coordinated_reader)

    first = asyncio.create_task(allowed(client, workspace="new", principal="creator@example.com"))
    await first_started.wait()
    second = asyncio.create_task(allowed(client, workspace="default", principal="other@example.com"))
    await asyncio.sleep(0.05)
    release_first.set()

    first_allowed, second_allowed = await asyncio.gather(first, second)
    assert first_allowed is True
    assert second_allowed is True


@pytest.mark.asyncio
async def test_full_publication_between_denial_and_first_snapshot_still_reevaluates(policy_store, client, monkeypatch):
    await policy_data.apply_embedded_policy_document()
    await add_binding(policy_store, name="creator")

    original_refresh = policy_data.refresh_workspace_role_bindings

    async def publish_before_snapshot(workspace, *, min_interval_seconds):
        # Simulate a full refresh publishing after the initial denial but before
        # the workspace loader captures its first snapshot.
        await publish_from_elsewhere()
        return await original_refresh(workspace, min_interval_seconds=min_interval_seconds)

    monkeypatch.setattr(
        "nhx.core.auth.api.v2.authz.endpoints.refresh_workspace_role_bindings",
        publish_before_snapshot,
    )

    assert await allowed(client) is True


@pytest.mark.asyncio
async def test_publication_during_read_with_unchanged_workspace_roles_still_signals_reevaluation(
    policy_store, monkeypatch
):
    await policy_data.apply_embedded_policy_document()

    async def stale_reader_with_concurrent_publish(workspace):
        # Publish a newer document while this read still returns the old empty
        # workspace bindings, so patched roles match the captured snapshot.
        await add_binding(policy_store, name="creator")
        await publish_from_elsewhere()
        return []

    monkeypatch.setattr(policy_data, "_read_workspace_role_bindings", stale_reader_with_concurrent_publish)

    assert await policy_data.refresh_workspace_role_bindings("new", min_interval_seconds=0) is True


@pytest.mark.asyncio
async def test_refresh_failure_keeps_deny(policy_store, client, monkeypatch):
    await policy_data.apply_embedded_policy_document()
    await add_binding(policy_store, name="creator")

    async def unavailable(workspace):
        raise ConnectionError("database unavailable")

    monkeypatch.setattr(policy_data, "_read_workspace_role_bindings", unavailable)
    assert not await allowed(client)


@pytest.mark.asyncio
async def test_invalid_service_restriction_blocks_workspace_patch(policy_store, client):
    await policy_data.apply_embedded_policy_document()
    await add_binding(policy_store, name="creator")
    await add_binding(policy_store, name="restricted", principal="service:auth")
    async with policy_store() as session:
        await session.execute(update(DBEntity).where(DBEntity.id == "restricted").values(data={}))
        await session.commit()

    assert not await allowed(client)


def binding(principal, role, workspace="new", revoked=False):
    now = datetime.now(timezone.utc)
    return RoleBindingEntity(
        name=f"{principal}-{role}",
        workspace=workspace,
        principal=principal,
        role=role,
        granted_by="admin",
        granted_at=now,
        revoked_at=now if revoked else None,
    )


@pytest.mark.asyncio
async def test_busy_workspace_load_survives_eviction_pressure(policy_store, monkeypatch):
    """Evicting the oldest loader must not drop a read still in flight. A later denial for
    that workspace joins the pending read; it does not start a duplicate."""
    monkeypatch.setattr(policy_data, "_MAX_TRACKED_WORKSPACE_REFRESHES", 4)
    await policy_data.apply_embedded_policy_document()
    await add_binding(policy_store, name="creator")
    reader = policy_data._read_workspace_role_bindings
    reads: list[str] = []
    first_started = asyncio.Event()
    release = asyncio.Event()

    async def gated_reader(workspace):
        reads.append(workspace)
        if workspace != "new":
            return []
        first_started.set()
        await release.wait()
        return await reader(workspace)

    monkeypatch.setattr(policy_data, "_read_workspace_role_bindings", gated_reader)
    refresh = policy_data.refresh_workspace_role_bindings

    first = asyncio.create_task(refresh("new", min_interval_seconds=0))
    await first_started.wait()
    pressure = [asyncio.create_task(refresh(f"ws-{index}", min_interval_seconds=0)) for index in range(10)]
    await asyncio.sleep(0)
    second = asyncio.create_task(refresh("new", min_interval_seconds=0))
    await asyncio.sleep(0)
    release.set()

    assert await first is True
    assert await second is True
    assert await asyncio.gather(*pressure) == [False] * 10
    assert reads.count("new") == 1

    # Once the pressure reads finish, they are idle and can be evicted to make room again.
    assert await refresh("late", min_interval_seconds=0) is False
    loaders = policy_data._refresh_states[asyncio.get_running_loop()].workspace_loaders
    assert len(loaders) <= 4


@pytest.mark.asyncio
async def test_pending_workspace_loads_are_capped(policy_store, monkeypatch):
    """Over the pending cap, a call that would start a new read returns False without reading.
    A call that joins a pending read is not affected by the cap."""
    monkeypatch.setattr(policy_data, "_MAX_PENDING_WORKSPACE_REFRESHES", 2)
    await policy_data.apply_embedded_policy_document()
    reads: list[str] = []
    release = asyncio.Event()

    async def blocked_reader(workspace):
        reads.append(workspace)
        await release.wait()
        return []

    monkeypatch.setattr(policy_data, "_read_workspace_role_bindings", blocked_reader)
    refresh = policy_data.refresh_workspace_role_bindings

    first = asyncio.create_task(refresh("ws-a", min_interval_seconds=0))
    second = asyncio.create_task(refresh("ws-b", min_interval_seconds=0))
    await asyncio.sleep(0)

    assert await refresh("ws-c", min_interval_seconds=0) is False
    rejoin = asyncio.create_task(refresh("ws-a", min_interval_seconds=0))
    await asyncio.sleep(0)
    release.set()

    assert await asyncio.gather(first, second, rejoin) == [False, False, False]
    assert reads == ["ws-a", "ws-b"]


def test_replace_workspace_bindings_is_scoped_and_copy_on_write():
    document = {
        "authz": {
            "roles": {"Viewer": {}},
            "principals": {
                "kept": {"workspaces": {"new": ["Editor"], "default": ["Viewer"]}},
                "revoked": {"workspaces": {"new": ["Viewer"]}},
                "elsewhere": {"workspaces": {"default": ["Editor"]}},
            },
        }
    }
    bindings = [
        binding("kept", "Viewer"),
        binding("kept", "Viewer"),
        binding("revoked", "Viewer", revoked=True),
        binding("added", "Editor"),
    ]

    patched = policy_data._replace_workspace_bindings(document, "new", bindings)

    assert patched["authz"]["principals"] == {
        "kept": {"workspaces": {"default": ["Viewer"], "new": ["Viewer"]}},
        "revoked": {"workspaces": {}},
        "elsewhere": {"workspaces": {"default": ["Editor"]}},
        "added": {"workspaces": {"new": ["Editor"]}},
    }
    assert patched["authz"]["roles"] is document["authz"]["roles"]
    assert document["authz"]["principals"]["kept"]["workspaces"] == {"new": ["Editor"], "default": ["Viewer"]}
    assert document["authz"]["principals"]["revoked"]["workspaces"] == {"new": ["Viewer"]}
