# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Zero-cache policy refresh against the authoritative store, including real HTTP."""

import asyncio
import contextvars
import socket
import threading
from datetime import datetime, timezone

import httpx
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI
from nemo_helix_plugin.config import Configuration
from nhx.common.config.base import DatabaseConfig
from nhx.core.auth.api.v2.authz.endpoints import router
from nhx.core.auth.app.embedded_pdp import data as policy_data
from nhx.core.auth.app.embedded_pdp.engine import _reset_policy_state_for_testing, evaluate
from nhx.core.auth.config import AuthServiceConfig
from nhx.core.entities.app.repository import (
    dispose_async_engine,
    get_async_engine,
    get_async_session_maker,
    initialize_async_engine,
)
from nhx.core.entities.app.repository.sqlalchemy.base import Base
from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity, DBWorkspace
from nhx.core.entities.config import EntitiesConfig
from sqlalchemy import delete, update


@pytest_asyncio.fixture
async def policy_store(tmp_path, monkeypatch):
    config = EntitiesConfig(database_config=DatabaseConfig(url=f"sqlite:///{tmp_path}/entities.db"))
    await initialize_async_engine(config)
    engine = await get_async_engine()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    session_maker = await get_async_session_maker()
    async with session_maker() as session:
        session.add(DBWorkspace(id="workspace-default", name="default"))
        await session.commit()
    # Installed third-party plugins are not part of this core-policy regression.
    monkeypatch.setattr(
        "nhx.core.auth.app.authorization_data._merge_plugin_authz_contributions", lambda data: (data, set())
    )
    Configuration.set_override(AuthServiceConfig(enabled=True, policy_data_refresh_on_request=True))
    _reset_policy_state_for_testing()
    try:
        yield session_maker
    finally:
        _reset_policy_state_for_testing()
        Configuration.clear_override(AuthServiceConfig)
        await dispose_async_engine()


async def add_binding(
    session_maker, *, name="viewer", principal="viewer@example.com", role="Viewer", stored_workspace="default", **data
):
    now = datetime.now(timezone.utc).isoformat()
    async with session_maker() as session:
        session.add(
            DBEntity(
                id=name,
                name=name,
                workspace=stored_workspace,
                entity_type="role_binding",
                data={"principal": principal, "role": role, "granted_by": "admin", "granted_at": now, **data},
            )
        )
        await session.commit()


def read_input(principal="viewer@example.com", method="GET"):
    return {"principal_id": principal, "method": method, "path": "/apis/entities/v2/workspaces/default"}


@pytest.mark.asyncio
async def test_zero_cache_over_independent_http_contexts(policy_store):
    """TCP request tasks must not inherit the calling task's reload-depth context.

    Use the real endpoint, database reader, account resolver, static policy builder,
    and embedded evaluator. No Entities HTTP route is provided: a recursive policy fetch
    must fail rather than accidentally succeeding via an inherited ContextVar.
    """
    await add_binding(policy_store)
    caller_context = contextvars.ContextVar("reload_caller", default=False)
    observed = []
    app = FastAPI()
    app.include_router(router, prefix="/apis/auth")

    @app.middleware("http")
    async def observe_context(request, call_next):
        observed.append(caller_context.get())
        return await call_next(request)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    sock.setblocking(False)
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
    task = asyncio.create_task(server.serve(sockets=[sock]), context=contextvars.Context())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    await task
                await asyncio.sleep(0.01)
        caller_context.set(True)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{sock.getsockname()[1]}", timeout=5) as client:

            async def check(principal="viewer@example.com", method="GET"):
                response = await client.post("/apis/auth/v2/authz/allow", json={"input": read_input(principal, method)})
                assert response.status_code == 200, response.text
                return response.json()["result"]["allowed"]

            assert await check()  # Cold load, with no static bootstrap publication.
            assert await check()  # Warm load.
            async with policy_store() as session:
                await session.execute(
                    update(DBEntity)
                    .where(DBEntity.id == "viewer")
                    .values(
                        data={
                            "principal": "viewer@example.com",
                            "role": "Viewer",
                            "granted_by": "admin",
                            "granted_at": datetime.now(timezone.utc).isoformat(),
                            "revoked_at": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                )
                await session.commit()
            assert not await check()
            async with policy_store() as session:
                await session.execute(
                    update(DBEntity)
                    .where(DBEntity.id == "viewer")
                    .values(
                        data={
                            "principal": "viewer@example.com",
                            "role": "Viewer",
                            "granted_by": "admin",
                            "granted_at": datetime.now(timezone.utc).isoformat(),
                            "revoked_at": None,
                        }
                    )
                )
                await session.commit()
            assert await check()
            assert not await check("stranger@example.com")
            assert not await check(method="PUT")
            await add_binding(policy_store, name="editor", principal="editor@example.com", role="Editor")
            assert await check("editor@example.com", "PUT")
            async with policy_store() as session:
                await session.execute(delete(DBEntity).where(DBEntity.id == "viewer"))
                await session.commit()
            assert not await check()  # No propagation sleeps or retries.
            await add_binding(policy_store)
            assert await check()
            assert all(await asyncio.gather(*(check() for _ in range(6))))
        assert observed and not any(observed)
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)
        sock.close()


@pytest.mark.asyncio
async def test_refresh_failure_does_not_publish_or_authorize_stale_grants(policy_store, monkeypatch):
    await add_binding(policy_store)
    assert await policy_data.load_policy_data()
    assert evaluate("allow", read_input())["allowed"]
    async with policy_store() as session:
        await session.execute(delete(DBEntity).where(DBEntity.id == "viewer"))
        await session.commit()

    real_reader = policy_data._read_role_bindings

    async def unavailable():
        raise ConnectionError("database unavailable")

    monkeypatch.setattr(policy_data, "_read_role_bindings", unavailable)
    assert not await policy_data.load_policy_data()
    # Last snapshot is preserved for cached callers; zero-cache must not use it.
    assert evaluate("allow", read_input())["allowed"]
    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/v2/authz/allow", json={"input": read_input()})
        assert response.status_code == 503
        monkeypatch.setattr(policy_data, "_read_role_bindings", real_reader)
        response = await client.post("/v2/authz/allow", json={"input": read_input()})
        assert response.status_code == 200
        assert response.json()["result"]["allowed"] is False


@pytest.mark.asyncio
async def test_invalid_ordinary_grant_does_not_block_other_bindings(policy_store, caplog):
    await add_binding(policy_store, granted_at="invalid")
    await add_binding(policy_store, name="another", principal="other@example.com")
    assert await policy_data.load_policy_data()
    assert not evaluate("allow", read_input())["allowed"]
    assert evaluate("allow", read_input("other@example.com"))["allowed"]
    assert "default/viewer" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_data", [{"principal": "service:auth"}, {}])
async def test_invalid_potential_restriction_prevents_publication(policy_store, invalid_data):
    await add_binding(policy_store)
    # An explicit dynamic restriction on the auth service must not be lost through
    # workspace/iam.list filtering of the policy source itself.
    await add_binding(policy_store, name="restricted-auth", principal="service:auth", role="Viewer")
    await policy_data.apply_embedded_policy_document()
    assert not evaluate("allow", read_input("service:auth", "PUT"))["allowed"]
    async with policy_store() as session:
        await session.execute(update(DBEntity).where(DBEntity.id == "restricted-auth").values(data=invalid_data))
        await session.commit()
    assert not await policy_data.load_policy_data()
    assert evaluate("allow", read_input())["allowed"]
    assert not evaluate("allow", read_input("service:auth", "PUT"))["allowed"]  # No ServiceSystem fallback.


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_background", [False, True])
async def test_background_and_required_refresh_are_ordered(policy_store, monkeypatch, cancel_background):
    await add_binding(policy_store)
    await policy_data.apply_embedded_policy_document()
    original_reader = policy_data._read_role_bindings
    first_read = asyncio.Event()
    release = asyncio.Event()
    arrivals = [asyncio.Event() for _ in range(6)]
    reads = 0

    async def controlled_reader():
        nonlocal reads
        reads += 1
        bindings = await original_reader()
        if reads == 1:
            first_read.set()
            await release.wait()
        return bindings

    async def required_refresh(arrived):
        arrived.set()
        return await policy_data.load_policy_data()

    monkeypatch.setattr(policy_data, "_read_role_bindings", controlled_reader)
    background = asyncio.create_task(policy_data.apply_embedded_policy_document())
    required = []
    try:
        await asyncio.wait_for(first_read.wait(), 5)
        async with policy_store() as session:
            await session.execute(delete(DBEntity).where(DBEntity.id == "viewer"))
            await session.commit()
        required = [asyncio.create_task(required_refresh(arrived)) for arrived in arrivals]
        await asyncio.wait_for(asyncio.gather(*(arrived.wait() for arrived in arrivals)), 5)
        assert reads == 1  # Required refresh cannot read/publish ahead of the old read.
        assert not any(task.done() for task in required)
        if cancel_background:
            background.cancel()
            with pytest.raises(asyncio.CancelledError):
                await background
        else:
            release.set()
            await background
        assert all(await asyncio.wait_for(asyncio.gather(*required), 5))
        assert reads == 2
        assert not evaluate("allow", read_input())["allowed"]
    finally:
        release.set()
        for task in (background, *required):
            if not task.done():
                task.cancel()
        await asyncio.gather(background, *required, return_exceptions=True)


@pytest.mark.asyncio
async def test_authoritative_reader_is_complete_and_fixed_scope(policy_store):
    now = datetime.now(timezone.utc).isoformat()
    async with policy_store() as session:
        session.add(DBWorkspace(id="workspace-other", name="other"))
        await session.flush()
        session.add_all(
            [
                DBEntity(
                    id=f"binding-{i}",
                    name=f"binding-{i}",
                    entity_type="role_binding",
                    workspace="default" if i < 1000 else "other",
                    data={
                        "principal": f"user-{i}",
                        "role": "Viewer",
                        "granted_by": "admin",
                        "granted_at": now,
                        "workspace": "forged-workspace",
                        "name": "forged-name",
                    },
                )
                for i in range(1001)
            ]
        )
        session.add(DBEntity(id="decoy", name="decoy", workspace="default", entity_type="access_key", data={}))
        await session.commit()
    bindings = await policy_data._read_role_bindings()
    assert len(bindings) == 1001
    assert {binding.workspace for binding in bindings} == {"default", "other"}
    assert all(binding.name.startswith("binding-") for binding in bindings)
    document = await policy_data.apply_embedded_policy_document()
    assert len(document["authz"]["principals"]) == 1001
    assert document["authz"]["principals"]["user-1000"]["workspaces"] == {"other": ["Viewer"]}


@pytest.mark.asyncio
async def test_boundary_reads_fresh_grants_and_system_admins_without_publication(policy_store, monkeypatch, tmp_path):
    async with policy_store() as session:
        session.add_all([DBWorkspace(id="sys", name="system"), DBWorkspace(id="other", name="other")])
        await session.commit()

    static_file = tmp_path / "static-authz.yaml"
    static_file.write_text("authz: {principals: {alice: {workspaces: {default: [Viewer]}}}}")
    monkeypatch.setattr("nhx.core.auth.app.authorization_data._STATIC_DATA_PATH", static_file)
    monkeypatch.setattr(
        "nhx.core.auth.app.authorization_data._merge_plugin_authz_contributions",
        lambda *_: pytest.fail("inspection must not discover plugins"),
    )
    loop_thread = threading.get_ident()
    classify = policy_data.classify_workspace_grants

    def check_worker(document, workspace, caller):
        assert threading.get_ident() != loop_thread
        return classify(document, workspace, caller)

    monkeypatch.setattr(policy_data, "classify_workspace_grants", check_worker)
    await add_binding(policy_store, name="unrelated", stored_workspace="other", granted_at="invalid")
    assert not await policy_data.inspect_workspace_grant_boundary("default", "service:probe")
    await add_binding(policy_store, name="root", principal="alice", stored_workspace="system", role="HelixAdmin")
    assert await policy_data.inspect_workspace_grant_boundary("default", "service:probe")
    await add_binding(policy_store, name="revoked", principal="bob", revoked_at=datetime.now(timezone.utc).isoformat())
    assert await policy_data.inspect_workspace_grant_boundary("default", "service:probe")
    await add_binding(policy_store, name="live", principal="bob")
    assert not await policy_data.inspect_workspace_grant_boundary("default", "service:probe")
    monkeypatch.setattr(policy_data, "_MAX_BOUNDARY_ROWS", 1)
    with pytest.raises(ValueError, match="limit"):
        await policy_data.inspect_workspace_grant_boundary("default", "service:probe")
    assert policy_data.get_published_policy_data() is None


@pytest.mark.asyncio
async def test_revoked_history_does_not_exhaust_active_boundary_budget(policy_store, monkeypatch):
    monkeypatch.setattr(policy_data, "_MAX_BOUNDARY_ROWS", 1)
    now = datetime.now(timezone.utc).isoformat()
    # More than one cursor batch of historical rows must not crowd out a live grant.
    async with policy_store() as session:
        session.add_all(
            DBEntity(
                id=f"old-{i}",
                name=f"old-{i}",
                workspace="default",
                entity_type="role_binding",
                data={
                    "principal": "former",
                    "role": "Viewer",
                    "granted_by": "admin",
                    "granted_at": now,
                    "revoked_at": now,
                },
            )
            for i in range(1025)
        )
        await session.commit()
    await add_binding(policy_store, name="service", principal="service:probe")
    assert await policy_data.inspect_workspace_grant_boundary("default", "service:probe")
    await add_binding(policy_store, name="broken", revoked_at="not-a-date")
    with pytest.raises(ValueError, match="Invalid role binding"):
        await policy_data.inspect_workspace_grant_boundary("default", "service:probe")


@pytest.mark.asyncio
async def test_malformed_envoy_http_request_is_a_denial(policy_store):
    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post(
            "/v2/authz/has_role", json={"input": {"attributes": None, "workspace": "default", "role": "Viewer"}}
        )
    assert response.status_code == 200
    assert response.json()["result"]["has_role"] is False


@pytest.mark.asyncio
async def test_fresh_boundary_does_not_update_serving_replica(policy_store):
    await add_binding(policy_store)
    await policy_data.apply_embedded_policy_document()
    before = policy_data.get_published_policy_data()
    async with policy_store() as session:
        row = await session.get_one(DBEntity, "viewer")
        row.data = {**row.data, "revoked_at": datetime.now(timezone.utc).isoformat()}
        await session.commit()
    assert await policy_data.inspect_workspace_grant_boundary("default", "service:probe")
    assert policy_data.get_published_policy_data() == before
    role = {"principal_id": "viewer@example.com", "role": "Viewer", "workspace": "default"}
    assert evaluate("has_role", role)["has_role"] is True
    await policy_data.apply_embedded_policy_document()
    assert evaluate("has_role", role)["has_role"] is False


@pytest.mark.asyncio
async def test_boundary_refuses_invalid_ordinary_grants_and_unavailable_store(policy_store, monkeypatch):
    # A previously-published safe snapshot is not evidence for this operation.
    await policy_data.apply_embedded_policy_document()
    before = policy_data.get_published_policy_data()
    await add_binding(policy_store, granted_at="invalid")
    with pytest.raises(ValueError, match="Invalid role binding"):
        await policy_data.inspect_workspace_grant_boundary("default", "service:probe")

    async def unavailable():
        raise ConnectionError("database unavailable")

    monkeypatch.setattr(policy_data, "get_account_session_maker", unavailable)
    with pytest.raises(ConnectionError, match="unavailable"):
        await policy_data.inspect_workspace_grant_boundary("default", "service:probe")
    assert policy_data.get_published_policy_data() == before
