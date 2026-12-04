# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Direct storage for stable account identity resolution."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Literal
from weakref import WeakKeyDictionary

from nhx.core.entities.app.repository.sqlalchemy.models import DBAccount, DBAccountIdentity
from nhx.core.entities.cache import TTLCache
from nhx.core.entities.config import EntitiesConfig
from nhx.core.entities.utils.identifiers import generate_entity_id
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

AccountType = Literal["user", "service"]


@dataclass(frozen=True)
class _CachedIdentity:
    """A cached record and the monotonic time after which it must not be served."""

    record: AccountIdentityRecord
    deadline: float


class _IdentityCache(TTLCache):
    """TTL cache that counts evictions, so a fill that began before one can tell and skip caching."""

    evictions: int = 0


# Stores are built per request, so the cache is keyed by session maker. Each event loop owns one session
# maker and engine, so a cache never serves identities read from a different database.
_identity_caches: WeakKeyDictionary[async_sessionmaker[AsyncSession], _IdentityCache] = WeakKeyDictionary()
_identity_caches_lock = threading.Lock()


def _identity_cache(session_maker: async_sessionmaker[AsyncSession]) -> _IdentityCache | None:
    """Return the cache for ``session_maker``, or ``None`` if caching is disabled.

    TTL and size are fixed when a session maker's cache is created; only the enabled flag is re-read per call.
    """
    config = EntitiesConfig.get()
    if not config.account_identity_cache_enabled:
        return None
    with _identity_caches_lock:
        cache = _identity_caches.get(session_maker)
        if cache is None:
            cache = _IdentityCache(
                maxsize=config.account_identity_cache_max_size,
                ttl=config.account_identity_cache_ttl_sec,
            )
            _identity_caches[session_maker] = cache
        return cache


def _remember(
    cache: _IdentityCache | None,
    evictions_seen: int,
    lookup_started: float,
    issuer: str,
    subject: str,
    record: AccountIdentityRecord,
) -> AccountIdentityRecord:
    """Cache ``record`` for one TTL counted from when its lookup began.

    The entry is not cached if an eviction ran since the lookup began, because the lookup may hold the
    pre-eviction row. It is not cached if the TTL has already passed either: a lookup delayed after reading
    the row must not give an old read a fresh TTL. In both cases the caller still gets its record.
    """
    if cache is not None:
        deadline = lookup_started + cache.ttl
        with _identity_caches_lock:
            if cache.evictions == evictions_seen and cache.timer() < deadline:
                cache[(issuer, subject)] = _CachedIdentity(record, deadline)
    return record


def _evict(cache: _IdentityCache, issuer: str, subject: str) -> None:
    with _identity_caches_lock:
        cache.evictions += 1
        cache.pop((issuer, subject), None)


def evict_account_identity(session_maker: async_sessionmaker[AsyncSession], *, issuer: str, subject: str) -> None:
    """Drop one cached identity so its next resolution reads the database.

    Call after deactivating or relinking the identity. Lookups already reading the database when this runs
    skip caching their result. This only clears the cache behind ``session_maker``; other event loops and
    replicas keep serving the old record until it expires.
    """
    with _identity_caches_lock:
        cache = _identity_caches.get(session_maker)
    if cache is not None:
        _evict(cache, issuer, subject)


class AccountIdentityUnavailableError(RuntimeError):
    """Raised when an account or identity exists but is not active."""


class AccountIdentityConflictError(RuntimeError):
    """Raised when a concurrent write conflicts and no active identity can be reread."""


@dataclass(frozen=True)
class AccountIdentityRecord:
    """Resolved stable account identity."""

    account_id: str
    account_type: AccountType
    identity_id: str
    issuer: str
    subject: str


class AccountIdentityStore:
    """Resolve or materialize account identities against the entities database."""

    def __init__(self, session_maker: async_sessionmaker[AsyncSession]) -> None:
        self.session_maker = session_maker

    async def get_active_identity(self, *, issuer: str, subject: str) -> AccountIdentityRecord | None:
        """Return the active identity for ``issuer``/``subject`` if present."""
        async with self.session_maker() as session:
            return await self._get_active_identity(session, issuer=issuer, subject=subject)

    async def resolve_or_materialize(
        self,
        *,
        issuer: str,
        subject: str,
        subject_claim: str,
        account_type: AccountType,
        display_name: str | None = None,
        primary_email: str | None = None,
        link_key: str | None = None,
        link_key_claim: str | None = None,
        claims_snapshot: dict[str, Any] | None = None,
        linked_via: str = "resolver_materialization",
        linked_by: str | None = None,
        use_cache: bool = True,
    ) -> AccountIdentityRecord:
        """Resolve an identity, materializing account and identity rows on miss.

        Pass ``use_cache=False`` where a stale active identity is not acceptable, such as issuing a
        credential: the database decides, and a cached entry is not served. An inactive identity found this
        way is dropped from the cache so ordinary lookups on this replica reject it at once too.
        """
        cache = _identity_cache(self.session_maker)
        evictions_seen = cache.evictions if cache is not None else 0
        lookup_started = cache.timer() if cache is not None else 0.0
        if cache is not None and use_cache:
            cached = cache.get((issuer, subject))
            if cached is not None:
                if cache.timer() < cached.deadline:
                    return cached.record
                cache.pop((issuer, subject), None)

        try:
            existing = await self.get_active_identity(issuer=issuer, subject=subject)
        except AccountIdentityUnavailableError:
            if cache is not None:
                _evict(cache, issuer, subject)
            raise
        if existing is not None:
            return _remember(cache, evictions_seen, lookup_started, issuer, subject, existing)

        account_id = generate_entity_id("account")
        identity_id = generate_entity_id("account_identity")
        try:
            async with self.session_maker() as session:
                async with session.begin():
                    account = await self._get_active_account_by_link_key(session, link_key=link_key)
                    if account is None:
                        account = DBAccount(
                            id=account_id,
                            type=account_type,
                            link_key=link_key,
                            display_name=display_name,
                            primary_email=primary_email,
                            status="active",
                        )
                        session.add(account)
                    identity = DBAccountIdentity(
                        id=identity_id,
                        account_id=account.id,
                        issuer=issuer,
                        subject=subject,
                        subject_claim=subject_claim,
                        status="active",
                        linked_via=linked_via,
                        linked_by=linked_by,
                        last_seen_at=None,
                        link_key_claim_at_link_time=link_key_claim,
                        link_key_value_at_link_time=link_key,
                        claims_snapshot=claims_snapshot or {},
                    )
                    session.add(identity)
        except IntegrityError as exc:
            existing_after_conflict = await self.get_active_identity(issuer=issuer, subject=subject)
            if existing_after_conflict is not None:
                return _remember(cache, evictions_seen, lookup_started, issuer, subject, existing_after_conflict)
            if link_key is not None:
                linked_after_conflict = await self._link_identity_to_active_account_by_link_key(
                    issuer=issuer,
                    subject=subject,
                    subject_claim=subject_claim,
                    link_key=link_key,
                    link_key_claim=link_key_claim,
                    claims_snapshot=claims_snapshot,
                    linked_via=linked_via,
                    linked_by=linked_by,
                )
                if linked_after_conflict is not None:
                    return _remember(cache, evictions_seen, lookup_started, issuer, subject, linked_after_conflict)
            raise AccountIdentityConflictError(
                f"Account identity conflict for issuer={issuer!r}, subject={subject!r}"
            ) from exc

        created = await self.get_active_identity(issuer=issuer, subject=subject)
        if created is None:
            raise AccountIdentityConflictError(
                f"Account identity was not readable after materialization for issuer={issuer!r}, subject={subject!r}"
            )
        return _remember(cache, evictions_seen, lookup_started, issuer, subject, created)

    async def _link_identity_to_active_account_by_link_key(
        self,
        *,
        issuer: str,
        subject: str,
        subject_claim: str,
        link_key: str,
        link_key_claim: str | None,
        claims_snapshot: dict[str, Any] | None,
        linked_via: str,
        linked_by: str | None,
    ) -> AccountIdentityRecord | None:
        try:
            async with self.session_maker() as session:
                async with session.begin():
                    account = await self._get_active_account_by_link_key(session, link_key=link_key)
                    if account is None:
                        return None
                    session.add(
                        DBAccountIdentity(
                            id=generate_entity_id("account_identity"),
                            account_id=account.id,
                            issuer=issuer,
                            subject=subject,
                            subject_claim=subject_claim,
                            status="active",
                            linked_via=linked_via,
                            linked_by=linked_by,
                            last_seen_at=None,
                            link_key_claim_at_link_time=link_key_claim,
                            link_key_value_at_link_time=link_key,
                            claims_snapshot=claims_snapshot or {},
                        )
                    )
        except IntegrityError as exc:
            existing_after_conflict = await self.get_active_identity(issuer=issuer, subject=subject)
            if existing_after_conflict is not None:
                return existing_after_conflict
            raise AccountIdentityConflictError(
                f"Account identity conflict for issuer={issuer!r}, subject={subject!r}"
            ) from exc

        return await self.get_active_identity(issuer=issuer, subject=subject)

    async def _get_active_identity(
        self,
        session: AsyncSession,
        *,
        issuer: str,
        subject: str,
    ) -> AccountIdentityRecord | None:
        stmt = (
            select(DBAccountIdentity, DBAccount)
            .join(DBAccount, DBAccount.id == DBAccountIdentity.account_id)
            .where(DBAccountIdentity.issuer == issuer, DBAccountIdentity.subject == subject)
        )
        row = (await session.execute(stmt)).one_or_none()
        if row is None:
            return None

        identity, account = row
        if identity.status != "active" or account.status != "active":
            raise AccountIdentityUnavailableError(
                f"Account identity is not active for issuer={issuer!r}, subject={subject!r}"
            )
        return AccountIdentityRecord(
            account_id=account.id,
            account_type=account.type,
            identity_id=identity.id,
            issuer=identity.issuer,
            subject=identity.subject,
        )

    async def _get_active_account_by_link_key(self, session: AsyncSession, *, link_key: str | None) -> DBAccount | None:
        if link_key is None:
            return None
        stmt = select(DBAccount).where(DBAccount.link_key == link_key, DBAccount.status == "active")
        return (await session.execute(stmt)).scalar_one_or_none()
