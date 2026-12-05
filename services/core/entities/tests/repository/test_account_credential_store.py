# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from nhx.core.entities.app.repository.account_credential import (
    AccountCredentialConflictError,
    AccountCredentialStore,
    AccountCredentialType,
    credential_lookup_hash,
)
from nhx.core.entities.app.repository.account_identity import AccountIdentityStore
from nhx.core.entities.app.repository.sqlalchemy.models import DBAccount, DBAccountCredential, DBAccountIdentity
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def _identity(session_maker):
    return await AccountIdentityStore(session_maker).resolve_or_materialize(
        issuer="https://idp.example.com",
        subject="user-1",
        subject_claim="sub",
        account_type="user",
    )


@pytest.mark.asyncio
async def test_create_hashes_handle_and_active_lookup_checks_identity(session_maker) -> None:
    identity = await _identity(session_maker)
    store = AccountCredentialStore(session_maker)

    created = await store.create(
        credential_type="broker_refresh",
        handle="opaque-refresh",
        owner_account_id=identity.account_id,
        account_identity_id=identity.identity_id,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        encrypted_payload="encrypted",
    )

    assert created.lookup_hash == credential_lookup_hash("opaque-refresh")
    assert "opaque-refresh" not in created.lookup_hash
    assert await store.get_active("broker_refresh", "opaque-refresh") == created
    async with session_maker() as session:
        row = await session.get(DBAccountCredential, created.id)
        assert row is not None
        assert row.lookup_hash == credential_lookup_hash("opaque-refresh")

        identity_row = await session.get(DBAccountIdentity, identity.identity_id)
        assert identity_row is not None
        identity_row.status = "disabled"
        await session.commit()

    assert await store.get_active("broker_refresh", "opaque-refresh") is None


@pytest.mark.asyncio
async def test_active_lookup_rejects_inactive_account_and_expired_credential(session_maker) -> None:
    identity = await _identity(session_maker)
    store = AccountCredentialStore(session_maker)
    await store.create(
        credential_type="broker_refresh",
        handle="expired",
        owner_account_id=identity.account_id,
        account_identity_id=identity.identity_id,
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    await store.create(
        credential_type="broker_refresh",
        handle="active",
        owner_account_id=identity.account_id,
        account_identity_id=identity.identity_id,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )

    assert await store.get_active("broker_refresh", "expired") is None
    async with session_maker() as session:
        account = await session.get(DBAccount, identity.account_id)
        assert account is not None
        account.status = "suspended"
        await session.commit()
    assert await store.get_active("broker_refresh", "active") is None


@pytest.mark.asyncio
async def test_active_lookup_rejects_identity_bound_to_another_subject_account(session_maker) -> None:
    owner_identity = await _identity(session_maker)
    other_identity = await AccountIdentityStore(session_maker).resolve_or_materialize(
        issuer="https://idp.example.com",
        subject="user-2",
        subject_claim="sub",
        account_type="user",
    )
    store = AccountCredentialStore(session_maker)
    await store.create(
        credential_type="broker_refresh",
        handle="mismatched-identity",
        owner_account_id=owner_identity.account_id,
        subject_account_id=owner_identity.account_id,
        account_identity_id=other_identity.identity_id,
    )

    assert await store.get_active("broker_refresh", "mismatched-identity") is None


@pytest.mark.asyncio
async def test_consume_active_is_single_use_and_revoke_for_account_is_complete(session_maker) -> None:
    identity = await _identity(session_maker)
    store = AccountCredentialStore(session_maker)
    code = await store.create(
        credential_type="token_authorization_code",
        handle="one-time",
        owner_account_id=identity.account_id,
        account_identity_id=identity.identity_id,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
    )
    await store.create(
        credential_type="broker_refresh",
        handle="refresh",
        owner_account_id=identity.account_id,
        account_identity_id=identity.identity_id,
    )

    assert await store.consume_active("token_authorization_code", "one-time") == code
    assert await store.consume_active("token_authorization_code", "one-time") is None
    assert await store.revoke_for_account(identity.account_id, revoked_by="admin") == 1
    revoked = await store.get("broker_refresh", "refresh")
    assert revoked is not None
    assert revoked.status == "REVOKED"
    assert revoked.revoked_by == "admin"
    assert revoked.db_version == 2


@pytest.mark.asyncio
async def test_versioned_update_replaces_encrypted_payload(session_maker) -> None:
    identity = await _identity(session_maker)
    store = AccountCredentialStore(session_maker)
    created = await store.create(
        credential_type="broker_refresh",
        handle="refresh-handle",
        owner_account_id=identity.account_id,
        encrypted_payload="first",
    )

    updated = await store.update(replace(created, encrypted_payload="second"))

    assert updated.db_version == created.db_version + 1
    stored = await store.get_active("broker_refresh", "refresh-handle")
    assert stored is not None
    assert stored.encrypted_payload == "second"
    async with session_maker() as session:
        hashes = list(await session.scalars(select(DBAccountCredential.lookup_hash)))
    assert hashes == [credential_lookup_hash("refresh-handle")]


@pytest.mark.asyncio
@pytest.mark.parametrize("old_credential_type", ["broker_refresh", "token_authorization_code"])
@pytest.mark.parametrize("encrypted_payload", ["encrypted-provider-refresh", None])
async def test_rotate_active_replaces_credential_with_a_single_refresh_handle(
    session_maker, old_credential_type: AccountCredentialType, encrypted_payload: str | None
) -> None:
    identity = await _identity(session_maker)
    store = AccountCredentialStore(session_maker)
    old_handle = "original-handle"
    created = await store.create(
        credential_type=old_credential_type,
        handle=old_handle,
        owner_account_id=identity.account_id,
        account_identity_id=identity.identity_id,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
        encrypted_payload=encrypted_payload,
        public_metadata={"oidc_client": "confidential"},
    )
    expires_at = datetime.now(timezone.utc) + timedelta(hours=1)

    rotated = await store.rotate_active(
        created,
        new_credential_type="broker_refresh",
        new_handle="new-refresh-handle",
        expires_at=expires_at,
        valid_until=expires_at,
        public_metadata=created.public_metadata,
    )
    replay = await store.rotate_active(
        created,
        new_credential_type="broker_refresh",
        new_handle="replay-refresh-handle",
        expires_at=expires_at,
        valid_until=expires_at,
        public_metadata=created.public_metadata,
    )

    assert rotated is not None
    assert rotated.id != created.id
    assert rotated.db_version == 1
    assert rotated.credential_type == "broker_refresh"
    assert rotated.account_identity_id == created.account_identity_id
    assert rotated.owner_account_id == created.owner_account_id
    assert rotated.subject_account_id == created.subject_account_id
    assert rotated.encrypted_payload == encrypted_payload
    assert await store.get_active(old_credential_type, old_handle) is None
    assert await store.get_active("broker_refresh", "new-refresh-handle") == rotated
    assert replay is None
    assert await store.get("broker_refresh", "replay-refresh-handle") is None

    async with session_maker() as session:
        hashes = list(await session.scalars(select(DBAccountCredential.lookup_hash)))
    assert hashes == [credential_lookup_hash("new-refresh-handle")]


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry", ["credential", "grant", "during_write", None])
async def test_rotate_active_checks_expiry_after_lookup(session_maker, time_machine, expiry: str | None) -> None:
    time_machine.move_to(datetime(2026, 6, 1, tzinfo=timezone.utc), tick=False)
    identity = await _identity(session_maker)
    store = AccountCredentialStore(session_maker)
    now = datetime.now(timezone.utc)
    created = await store.create(
        credential_type="token_authorization_code",
        handle="original-code",
        owner_account_id=identity.account_id,
        account_identity_id=identity.identity_id,
        expires_at=now + timedelta(seconds=1 if expiry == "credential" else 60),
    )
    assert await store.get_active("token_authorization_code", "original-code") == created
    if expiry == "during_write":

        class ExpiringSession(AsyncSession):
            async def flush(self, objects=None) -> None:
                await super().flush(objects)
                time_machine.shift(2)

        store = AccountCredentialStore(
            async_sessionmaker(bind=session_maker.kw["bind"], class_=ExpiringSession, expire_on_commit=False)
        )
    else:
        time_machine.shift(2)

    rotated = await store.rotate_active(
        created,
        new_credential_type="broker_refresh",
        new_handle="new-refresh-handle",
        expires_at=now + timedelta(hours=1),
        valid_until=now + timedelta(seconds=1 if expiry in {"grant", "during_write"} else 60),
        public_metadata=created.public_metadata,
    )

    assert (rotated is None) is (expiry is not None)
    assert (await store.get("token_authorization_code", "original-code") is not None) is (expiry is not None)


@pytest.mark.asyncio
async def test_revocation_fences_renewal_and_does_not_depend_on_a_stale_read(session_maker, monkeypatch) -> None:
    identity = await _identity(session_maker)
    store = AccountCredentialStore(session_maker)
    created = await store.create(
        credential_type="web_session", handle="browser-session", owner_account_id=identity.account_id
    )
    get = store.get

    async def stale_read(credential_type: AccountCredentialType, handle: str):
        original = await get(credential_type, handle)
        assert original is not None
        await store.update(replace(original, status="ROTATING"))
        return original

    with monkeypatch.context() as patcher:
        patcher.setattr(store, "get", stale_read)
        assert await store.revoke("web_session", "browser-session")

    with pytest.raises(AccountCredentialConflictError):
        await store.update(replace(created, status="ACTIVE"))
    assert await store.get_active("web_session", "browser-session") is None
    assert not await store.revoke("web_session", "browser-session")
