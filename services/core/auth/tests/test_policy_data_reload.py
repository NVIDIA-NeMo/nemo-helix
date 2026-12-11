# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Zero-cache policy refresh against the authoritative store, including real HTTP."""

import asyncio
import contextvars
import json
import socket
from datetime import datetime, timezone

import httpx
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting, review_manifest
from nemo_helix_plugin.config import Configuration
from nhx.common.config.base import DatabaseConfig
from nhx.core.auth.api.v2.authz.endpoints import router
from nhx.core.auth.app.embedded_pdp import data as policy_data
from nhx.core.auth.app.embedded_pdp.engine import _reset_policy_state_for_testing, evaluate
from nhx.core.auth.app.embedded_pdp.plugin_grants import validate_callback_binding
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
    monkeypatch.setattr("nhx.core.auth.app.bundle._merge_plugin_authz_contributions", lambda data: (data, set()))
    Configuration.set_override(AuthServiceConfig(enabled=True, bundle_cache_seconds=0))
    _reset_policy_state_for_testing()
    try:
        yield session_maker
    finally:
        _reset_policy_state_for_testing()
        Configuration.clear_override(AuthServiceConfig)
        await dispose_async_engine()


async def add_binding(
    session_maker, *, name="viewer", principal="viewer@example.com", role="Viewer", workspace="default", **data
):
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


def read_input(principal="viewer@example.com", method="GET"):
    return {"principal_id": principal, "method": method, "path": "/apis/entities/v2/workspaces/default"}


@pytest.mark.asyncio
async def test_zero_cache_over_independent_http_contexts(policy_store):
    """TCP request tasks must not inherit the calling task's reload-depth context.

    Use the real endpoint, database reader, account resolver, static policy builder,
    and WASM evaluator. No Entities HTTP route is provided: a recursive policy fetch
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
async def test_plugin_roles_require_consent_and_live_workspace_binding(policy_store):
    actor = "service:plugin-phoenix"
    generation = "aaaaaaaa-1111-4222-8333-444444444444"
    role = f"PluginCallback:{actor}:{generation}:default"
    await add_binding(policy_store, name="plugin-callback", principal=actor, role=role)
    snapshot = DeploymentManifest[EnvSetting].model_validate(
        {
            "schema_version": 2,
            "plugin": {
                "name": "phoenix",
                "title": "Phoenix",
                "permissions": ["intake.spans.list"],
                "callback_workspaces": ["default"],
                "components": {
                    "api": {
                        "source": {"image": "repo/phoenix@sha256:" + "a" * 64},
                        "port": 6007,
                        "health": "/health",
                        "env": [{"name": "MODE", "value": "private-snapshot-value"}],
                    }
                },
            },
        }
    )
    state = {
        "snapshot": snapshot.model_dump(mode="json", by_alias=True),
        "consent_sha256": review_manifest(snapshot)[1],
        "desired": "enabled",
        "phase": "ready",
        "approved_by": "admin",
        "authenticated_workload": True,
        "resources": {"installation_id": generation, "deployment_id": "dep", "config_id": "cfg"},
    }
    async with policy_store() as session:
        session.add(DBWorkspace(id="workspace-system", name="system"))
        session.add(DBWorkspace(id="workspace-other", name="other"))
        await session.commit()
        session.add(
            DBEntity(
                id="registration", name="phoenix", workspace="system", entity_type="plugins_installation", data=state
            )
        )
        await session.commit()
    other_role = f"PluginCallback:{actor}:{generation}:other"
    await add_binding(policy_store, name="out-of-scope", principal=actor, role=other_role, workspace="other")
    Configuration.set_override(AuthServiceConfig(enabled=True, bundle_cache_seconds=60))
    document = await policy_data.apply_embedded_policy_document()
    assert document["authz"]["roles"][role] == {"service_only": True, "permissions": ["intake.spans.list"]}
    assert await validate_callback_binding(actor, "default", role)
    assert not await validate_callback_binding(actor, "other", other_role)
    assert not await validate_callback_binding(actor, "default", "Editor")
    assert other_role not in document["authz"]["roles"]
    assert "private-snapshot-value" not in json.dumps(document)
    legacy_doc = snapshot.model_dump(mode="json", by_alias=True, exclude={"plugin": {"callback_workspaces"}})
    legacy_snapshot = DeploymentManifest[EnvSetting].model_validate(legacy_doc)
    unknown_doc = snapshot.model_dump(mode="json", by_alias=True)
    unknown_doc["plugin"]["permissions"] = ["intake.not-in-catalog"]
    unknown_snapshot = DeploymentManifest[EnvSetting].model_validate(unknown_doc)
    for invalid in (
        {"snapshot": legacy_doc, "consent_sha256": review_manifest(legacy_snapshot)[1]},
        {"snapshot": unknown_doc, "consent_sha256": review_manifest(unknown_snapshot)[1]},
        {"approved_by": "local-operator"},
        {"authenticated_workload": False},
        {"phase": "pending"},
        {"desired": "disabled"},
        {"consent_sha256": "0" * 64},
    ):
        async with policy_store() as session:
            await session.execute(update(DBEntity).where(DBEntity.id == "registration").values(data=state | invalid))
            await session.commit()
        assert role not in (await policy_data.apply_embedded_policy_document())["authz"]["roles"]
        assert (await validate_callback_binding(actor, "default", role)) == (invalid.get("phase") == "pending")
    async with policy_store() as session:
        await session.execute(update(DBEntity).where(DBEntity.id == "registration").values(data=state))
        await session.commit()
    await policy_data.apply_embedded_policy_document()
    app = FastAPI()
    app.include_router(router, prefix="/apis/auth")
    query = {
        "principal_id": actor,
        "verified_plugin_installation_id": generation,
        "method": "GET",
        "path": "/apis/intake/v2/workspaces/default/spans",
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://pdp") as client:

        async def allowed(**overrides):
            result = await client.post("/apis/auth/v2/authz/allow", json={"input": query | overrides})
            assert result.status_code == 200, result.text
            return result.json()["result"]["allowed"]

        assert await allowed()
        assert not await allowed(path=query["path"] + "/groups")
        assert not await allowed(path="/apis/intake/v2/workspaces/other/spans")
        assert not await allowed(verified_plugin_installation_id="bbbbbbbb-1111-4222-8333-444444444444")
        async with policy_store() as session:
            await session.execute(delete(DBEntity).where(DBEntity.id == "registration"))
            await session.commit()
        # Neither a stale IAM binding nor a cached policy allow can outlive uninstall.
        assert not await allowed()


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
