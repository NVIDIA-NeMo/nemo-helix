# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nemo_helix_plugin.auth.access_keys.types import AccessKeyCreateResponse
from nemo_helix_plugin.workspaces.client import AsyncWorkspacesClient
from nhx.common.auth.models import Principal
from nhx.common.config import AuthConfig
from nhx.common.config.base import AccessKeyConfig
from nhx.common.entities import EntityNotFoundError
from nhx.core.auth.api.v2.access_keys.endpoints import get_access_key_issuer, router
from nhx.core.auth.app.access_key_credentials import AccessKeyCredentialAdapter
from nhx.core.auth.app.access_keys import AccessKeyNotFoundError, AccessKeyRegistry, PersistentAccessKeyIssuer
from nhx.core.auth.entities import AccessKeyEntity
from nhx.core.entities.app.repository import (
    AccountCredentialStore,
    AccountIdentityStore,
    AccountIdentityUnavailableError,
)
from nhx.core.entities.app.repository.sqlalchemy.base import Base
from nhx.core.entities.app.repository.sqlalchemy.models import DBAccountIdentity
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Relative to the real clock, which the registry's active check reads, so the keys stay unexpired.
NOW = datetime.now(UTC)


@pytest_asyncio.fixture
async def credential_backend():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    identity_store = AccountIdentityStore(session_maker)
    owner = await identity_store.resolve_or_materialize(
        issuer="https://idp.example.com",
        subject="alice",
        subject_claim="sub",
        account_type="user",
    )
    adapter = AccessKeyCredentialAdapter(AccountCredentialStore(session_maker), identity_store)
    try:
        yield adapter, owner.account_id
    finally:
        await engine.dispose()


def _key(jti: str = "ak_new") -> AccessKeyCreateResponse:
    return AccessKeyCreateResponse(
        jti=jti,
        name="new-key",
        principal="alice",
        created_at=NOW,
        expires_at=NOW + timedelta(days=30),
        description="stored in account credentials",
        status="ACTIVE",
        issuer="https://platform.example.com/apis/auth",
        audiences=["nemo-helix-access-key"],
        scope=["entities"],
        token="signed-token",
        token_type="Bearer",
    )


@pytest.mark.asyncio
async def test_new_access_key_writes_only_account_credentials(credential_backend) -> None:
    adapter, owner_account_id = credential_backend
    legacy_client = AsyncMock()
    registry = AccessKeyRegistry(legacy_client, adapter)

    await registry.add(_key(), owner_principal="alice", owner_account_id=owner_account_id)

    legacy_client.create.assert_not_awaited()
    assert await registry.is_active("ak_new", "alice") is True
    assert await registry.revoke("ak_new", "alice") is True
    assert await registry.is_active("ak_new", "alice") is False


@pytest.mark.asyncio
async def test_existing_legacy_access_key_remains_valid(credential_backend) -> None:
    adapter, _owner_account_id = credential_backend
    legacy = AccessKeyEntity(
        name="ak_legacy",
        workspace="system",
        principal="alice",
        issued_at=NOW,
        expires_at=datetime.now(tz=UTC) + timedelta(days=1),
        issuer="https://platform.example.com/apis/auth",
        audiences=["nemo-helix-access-key"],
        last_used_at=datetime.now(tz=UTC),
    )
    legacy_client = AsyncMock()
    legacy_client.get.return_value = legacy
    registry = AccessKeyRegistry(legacy_client, adapter)

    assert await registry.is_active("ak_legacy", "alice") is True
    legacy_client.get.assert_awaited()


@pytest.mark.asyncio
async def test_missing_new_and_legacy_records_fail_closed(credential_backend) -> None:
    adapter, _owner_account_id = credential_backend
    legacy_client = AsyncMock()
    legacy_client.get.side_effect = EntityNotFoundError("missing")
    registry = AccessKeyRegistry(legacy_client, adapter)

    assert await registry.is_active("ak_missing", "alice") is False


@pytest.mark.asyncio
async def test_a_stored_key_keeps_its_service_attributes(credential_backend) -> None:
    adapter, owner_account_id = credential_backend
    registry = AccessKeyRegistry(AsyncMock(), adapter)
    attributes = {"evals": {"kind": "trial", "attempt": 1, "policy": {"model_access": "closed"}}}

    await registry.add(
        _key().model_copy(update={"service_attributes": attributes}),
        owner_principal="alice",
        owner_account_id=owner_account_id,
    )

    stored = await registry.get_status("ak_new", "alice")
    assert stored.service_attributes == attributes


@pytest.mark.asyncio
async def test_a_legacy_record_never_vouches_for_service_attributes(credential_backend) -> None:
    """Legacy records are writable through the generic Entities API, so rotating one must not sign their attributes."""
    adapter, _owner_account_id = credential_backend
    forged = AccessKeyEntity(
        name="ak_legacy",
        workspace="system",
        principal="alice",
        issued_at=NOW,
        expires_at=datetime.now(tz=UTC) + timedelta(days=1),
        issuer="https://platform.example.com/apis/auth",
        audiences=["nemo-helix-access-key"],
        service_attributes={"evals": {"policy": "forged"}},
    )
    legacy_client = AsyncMock()
    legacy_client.get.return_value = forged
    registry = AccessKeyRegistry(legacy_client, adapter)

    assert (await registry.get_status("ak_legacy", "alice")).service_attributes == {}
    assert (await registry.get_rotatable("ak_legacy", "alice")).service_attributes == {}


@pytest.mark.asyncio
async def test_without_a_credential_store_entity_records_keep_their_attributes() -> None:
    """Then the entity store holds new keys, and is the only record of what a service vouched for."""
    record = AccessKeyEntity(
        name="ak_only",
        workspace="system",
        principal="alice",
        issued_at=NOW,
        expires_at=datetime.now(tz=UTC) + timedelta(days=1),
        issuer="https://platform.example.com/apis/auth",
        audiences=["nemo-helix-access-key"],
        service_attributes={"evals": {"kind": "trial"}},
    )
    entity_client = AsyncMock()
    entity_client.get.return_value = record
    registry = AccessKeyRegistry(entity_client)

    rotatable = await registry.get_rotatable("ak_only", "alice")

    assert rotatable.service_attributes == {"evals": {"kind": "trial"}}


@pytest.mark.asyncio
async def test_service_bound_key_is_not_issued_for_an_identity_disabled_after_it_was_cached(credential_backend) -> None:
    """The service identity is read from the database at issuance, even while a cached copy is still live."""
    adapter, owner_account_id = credential_backend
    legacy_client = AsyncMock()
    legacy_client.get.side_effect = EntityNotFoundError("missing")
    registry = AccessKeyRegistry(legacy_client, adapter)

    def service_key(jti: str) -> AccessKeyCreateResponse:
        return _key(jti).model_copy(update={"principal": "service-account:svc-1", "entity_type": "SERVICE_ACCOUNT"})

    await registry.add(service_key("ak_first"), owner_principal="alice", owner_account_id=owner_account_id)
    # Warm the cache the way ordinary authorization does, then disable only the identity.
    await adapter.identity_store.resolve_or_materialize(
        issuer="nemo:service-account", subject="svc-1", subject_claim="service_account_id", account_type="service"
    )
    async with adapter.identity_store.session_maker() as session, session.begin():
        await session.execute(
            update(DBAccountIdentity)
            .where(DBAccountIdentity.issuer == "nemo:service-account")
            .values(status="disabled")
        )

    with pytest.raises(AccountIdentityUnavailableError):
        await registry.add(service_key("ak_second"), owner_principal="alice", owner_account_id=owner_account_id)

    assert await registry.is_active("ak_second", "alice") is False


async def test_access_key_resources_survive_lifecycle_writes_and_replacement_lookup(credential_backend):
    adapter, owner_account_id = credential_backend
    registry = AccessKeyRegistry(AsyncMock(), adapter)
    resources = {"workspace": ["workspace-123", "workspace-456"]}
    await registry.add(_key(), owner_account_id=owner_account_id, resources=resources)

    await registry.suspend("ak_new", "alice")
    await registry.unsuspend("ak_new", "alice")

    assert (await registry.get_rotatable("ak_new", "alice")).resources == resources
    assert (await registry.get_for_rotation("ak_new", "alice")).resources == resources
    await registry.revoke("ak_new", "alice")
    assert (await registry.get_status("ak_new", "alice")).resources == resources


async def test_resource_key_cannot_rotate_from_generic_entity_fallback(credential_backend):
    adapter, _ = credential_backend
    client = AsyncMock()
    registry = AccessKeyRegistry(client, adapter)
    jti = "ak_00000000000080008000000000000000"

    with pytest.raises(AccessKeyNotFoundError, match="no protected credential record"):
        await registry.get_rotatable(jti, "alice")
    client.get.assert_not_awaited()


async def test_resource_key_cannot_rotate_after_metadata_is_lost(credential_backend):
    adapter, owner_id = credential_backend
    registry = AccessKeyRegistry(AsyncMock(), adapter)
    jti = "ak_00000000000080008000000000000000"
    await registry.add(_key(jti), owner_account_id=owner_id)

    issuer = PersistentAccessKeyIssuer(
        AuthConfig(access_keys=AccessKeyConfig(enabled=True)),
        Principal(id="alice"),
        registry,
        AsyncMock(spec=AsyncWorkspacesClient),
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_access_key_issuer] = lambda: issuer
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        create = await client.post("/v2/access-keys", json={"rotates": jti})
        rotate = await client.post(f"/v2/access-keys/{jti}/rotate")

    assert create.status_code == 400
    assert "rotates references a Scoped Access Key" in create.json()["detail"]
    assert rotate.status_code == 404
    assert "no protected resource limits" in rotate.json()["detail"]
    records, _ = await adapter.list_for_owner(owner_id, include_service_accounts=False, offset=0, limit=10)
    assert [record.name for record in records] == [jti]
    assert await registry.revoke(jti, "alice")
