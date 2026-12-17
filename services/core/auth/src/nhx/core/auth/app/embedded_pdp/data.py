# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authoritative policy data loading for the embedded Cedar policy engine."""

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from weakref import WeakKeyDictionary

from nhx.common.auth.loading_cache import AsyncCoalescingLoader
from nhx.core.auth.app.account_resolution import get_account_session_maker
from nhx.core.auth.entities import RoleBindingEntity
from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity
from pydantic import ValidationError
from sqlalchemy import select

from ..authorization_data import build_authorization_data, build_workspace_grant_boundary_data
from .engine import classify_workspace_grants, get_published_policy_data, set_policy_data, set_policy_data_if_version

logger = logging.getLogger(__name__)

_MAX_TRACKED_WORKSPACE_REFRESHES = 1024
# Bounds new workspace reads in flight on this loop. Denials past the bound keep the deny
# and wait for the next periodic refresh.
_MAX_PENDING_WORKSPACE_REFRESHES = 32
_MAX_PATCH_ATTEMPTS = 3
# The boundary inspection must either classify every applicable binding or fail;
# never silently truncate the result to this limit.
_MAX_BOUNDARY_ROWS = 65_536


# Each service worker has one serving event loop, as do its database sessions.
# Serialize background and per-request reads/publication on that loop, so an older
# refresh cannot overwrite a newer one. Separate worker processes own separate PDPs.
@dataclass
class _RefreshState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    started: int = 0
    published: int = 0
    document: dict[str, Any] | None = None
    workspace_loaders: OrderedDict[str, AsyncCoalescingLoader[bool]] = field(default_factory=OrderedDict)


_refresh_states: WeakKeyDictionary[asyncio.AbstractEventLoop, _RefreshState] = WeakKeyDictionary()


def _binding_from_row(workspace: str, name: str, data: dict) -> RoleBindingEntity:
    # Only the stored workspace determines where a binding grants access.
    return RoleBindingEntity.model_validate({**data, "workspace": workspace, "name": name})


def _parse_role_binding_rows(rows: Sequence[DBEntity]) -> list[RoleBindingEntity]:
    bindings = []
    for row in rows:
        try:
            binding = _binding_from_row(row.workspace, row.name, row.data)
        except (ValidationError, TypeError):
            principal = row.data.get("principal") if isinstance(row.data, dict) else None
            # Omitting an ordinary grant cannot add permissions. But omitting a
            # service restriction restores ServiceSystem, so never skip a row
            # unless we can identify it as a non-service grant.
            if not isinstance(principal, str) or not principal.strip() or principal.startswith("service:"):
                raise ValueError(f"Invalid potentially restrictive role binding {row.workspace}/{row.name}") from None
            logger.warning("Ignoring invalid role binding %s/%s", row.workspace, row.name)
            continue
        bindings.append(binding)
    return bindings


async def _read_role_bindings() -> list[RoleBindingEntity]:
    """Read the complete policy source, never a caller-filtered Entities HTTP view.

    Auth already uses this configured database for account/credential resolution.
    Policy construction is likewise a root, read-only operation: authorizing this
    read through the PDP would recurse (and could silently omit restrictive bindings).
    No caller controls the entity type, workspace, filter, or database selection.
    A single SELECT avoids inconsistent offset pages during concurrent revocation.
    """
    session_maker = await get_account_session_maker()
    async with session_maker() as session:
        rows = (await session.scalars(select(DBEntity).where(DBEntity.entity_type == "role_binding"))).all()
        return _parse_role_binding_rows(rows)


def _active_boundary_bindings(workspace: str, rows: Sequence[tuple[str, str, dict]]) -> list[RoleBindingEntity]:
    active = []
    for stored_workspace, name, data in rows:
        if stored_workspace not in (workspace, "system"):
            raise ValueError("Unexpected workspace in grant boundary inspection")
        try:
            binding = _binding_from_row(stored_workspace, name, data)
        except (ValidationError, TypeError):
            # A malformed non-null revoked_at is not evidence that a grant was revoked.
            raise ValueError(f"Invalid role binding {stored_workspace}/{name}") from None
        if binding.revoked_at is None:
            active.append(binding)
    return active


def _classify_boundary(bindings: list[RoleBindingEntity], workspace: str, caller: str) -> bool:
    return classify_workspace_grants(build_workspace_grant_boundary_data(bindings), workspace, caller)


async def inspect_workspace_grant_boundary(workspace: str, caller: str) -> bool:
    """Inspect one fresh scoped read without publishing it or rebuilding application policy on the event loop."""
    session_maker = await get_account_session_maker()
    active: list[RoleBindingEntity] = []
    async with session_maker() as session:
        # Stream a single SELECT: bound memory and count only validated active bindings,
        # without treating arbitrary non-null JSON as a trustworthy revocation timestamp.
        statement = (
            select(DBEntity.workspace, DBEntity.name, DBEntity.data)
            .where(DBEntity.entity_type == "role_binding", DBEntity.workspace.in_({workspace, "system"}))
            .execution_options(yield_per=1024)
        )
        result = (await session.stream(statement)).tuples()
        try:
            while rows := await result.fetchmany(1024):
                active.extend(await asyncio.to_thread(_active_boundary_bindings, workspace, rows))
                if len(active) > _MAX_BOUNDARY_ROWS:
                    raise ValueError("Workspace boundary inspection exceeds the role binding limit")
        finally:
            await result.close()
    return await asyncio.to_thread(_classify_boundary, active, workspace, caller)


async def _read_workspace_role_bindings(workspace: str) -> list[RoleBindingEntity]:
    """Read every role binding stored in one workspace, with the same validation as the full read."""
    session_maker = await get_account_session_maker()
    async with session_maker() as session:
        rows = (
            await session.scalars(
                select(DBEntity).where(DBEntity.entity_type == "role_binding", DBEntity.workspace == workspace)
            )
        ).all()
        return _parse_role_binding_rows(rows)


def _workspace_roles(document: dict[str, Any], workspace: str) -> dict[str, list[str]]:
    return {
        principal: sorted(roles)
        for principal, entry in document["authz"]["principals"].items()
        if (roles := entry.get("workspaces", {}).get(workspace))
    }


def _replace_workspace_bindings(
    document: dict[str, Any], workspace: str, bindings: list[RoleBindingEntity]
) -> dict[str, Any]:
    """Return a copy of ``document`` whose grants in ``workspace`` come only from ``bindings``.

    Published documents are shared with in-flight evaluations, so nothing reachable
    from ``document`` is mutated.
    """
    authz = document["authz"]
    principals: dict[str, Any] = {}
    for principal, entry in authz["principals"].items():
        workspaces = entry.get("workspaces", {})
        if workspace in workspaces:
            entry = {**entry, "workspaces": {name: roles for name, roles in workspaces.items() if name != workspace}}
        principals[principal] = entry
    granted: dict[str, list[str]] = {}
    for binding in bindings:
        if binding.revoked_at is not None:
            continue
        roles = granted.setdefault(binding.principal, [])
        if binding.role not in roles:
            roles.append(binding.role)
    for principal, roles in granted.items():
        entry = principals.get(principal, {"workspaces": {}})
        principals[principal] = {**entry, "workspaces": {**entry.get("workspaces", {}), workspace: roles}}
    return {**document, "authz": {**authz, "principals": principals}}


async def apply_embedded_policy_document() -> dict[str, Any]:
    """Read, validate, and atomically publish a complete authorization document.

    Both background refresh and zero-cache evaluations use this path. Failures
    leave the previous document untouched; there is no static-only publication,
    including on cold start. Required per-request refreshes must fail closed.
    """
    loop = asyncio.get_running_loop()
    state = _refresh_states.setdefault(loop, _RefreshState())
    started_at_arrival = state.started
    async with state.lock:
        # Only share a successful read that *started* after this caller arrived.
        # A read already in flight could predate a revocation observed by the caller.
        if state.published > started_at_arrival and state.document is not None:
            return state.document
        state.started += 1
        bindings = await _read_role_bindings()
        data = await build_authorization_data(role_bindings=bindings)
        set_policy_data(data)
        state.document = data
        state.published = state.started
        return data


async def load_policy_data() -> bool:
    """Refresh embedded policy, returning False without publication on failure."""
    try:
        await apply_embedded_policy_document()
        return True
    except Exception:
        logger.exception("Failed to load authoritative policy data")
        return False


async def _apply_workspace_role_bindings(workspace: str, state: _RefreshState) -> bool:
    # Serialize with full refreshes and other workspace refreshes on this event
    # loop so an older full read cannot overwrite a scoped patch and two
    # concurrent workspace patches do not race on the same policy version.
    async with state.lock:
        initial_version: int | None = None
        for _ in range(_MAX_PATCH_ATTEMPTS):
            # Patch whatever is published process-wide: another event loop or thread
            # may have published a newer document than this loop's last full refresh.
            published = get_published_policy_data()
            # The background refresh owns the first publication.
            if published is None:
                return False
            document, version = published
            if initial_version is None:
                initial_version = version
            bindings = await _read_workspace_role_bindings(workspace)
            patched = _replace_workspace_bindings(document, workspace, bindings)
            if _workspace_roles(patched, workspace) == _workspace_roles(document, workspace):
                current = get_published_policy_data()
                return current is not None and current[1] != initial_version
            if set_policy_data_if_version(patched, version):
                state.document = patched
                return True
            # Another thread or event loop published during our read; re-read
            # authoritative bindings against the newer document instead of
            # discarding our grant or overwriting a newer update.
        current = get_published_policy_data()
        return current is not None and initial_version is not None and current[1] != initial_version


def _busy_workspace_loads(state: _RefreshState) -> int:
    return sum(1 for loader in state.workspace_loaders.values() if loader.is_busy)


def _evict_for_new_workspace_loader(state: _RefreshState) -> None:
    """Drop least recently used loaders until there is room for one more.

    Only loaders that can be evicted are dropped. A busy loader is never dropped, so a later
    denial joins its pending read instead of starting a duplicate. A loader still inside its
    rate-limit window keeps its cooldown.
    """
    for workspace in list(state.workspace_loaders):
        if len(state.workspace_loaders) < _MAX_TRACKED_WORKSPACE_REFRESHES:
            return
        if state.workspace_loaders[workspace].can_evict:
            del state.workspace_loaders[workspace]


async def refresh_workspace_role_bindings(workspace: str, *, min_interval_seconds: float) -> bool:
    """Reload one workspace's role bindings into the published policy document.

    Each replica refreshes its whole document on a timer, so a binding written on
    another replica is invisible here until the next tick. Callers use this on a
    deny to pick up such a binding without waiting. Loads for one workspace are
    coalesced and rate limited, so repeated denials cannot drive database reads.

    Returns True when the published document changed and the caller should
    evaluate again. Errors leave the published document in place and return False,
    as does a call that would start a read while too many workspace reads are pending.
    """
    state = _refresh_states.setdefault(asyncio.get_running_loop(), _RefreshState())
    loader = state.workspace_loaders.get(workspace)
    # A caller that does not join a pending read would start one, so bound those.
    if (loader is None or not loader.is_busy) and _busy_workspace_loads(state) >= _MAX_PENDING_WORKSPACE_REFRESHES:
        return False
    if loader is None:
        _evict_for_new_workspace_loader(state)
        loader = AsyncCoalescingLoader[bool](min_interval_seconds=min_interval_seconds)
        state.workspace_loaders[workspace] = loader
    else:
        state.workspace_loaders.move_to_end(workspace)
    try:
        return await loader.load(
            lambda: _apply_workspace_role_bindings(workspace, state),
            rate_limited_value=lambda: False,
        )
    except Exception:
        logger.exception("Failed to refresh role bindings for workspace %s", workspace)
        return False
