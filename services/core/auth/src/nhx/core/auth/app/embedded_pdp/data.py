# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authoritative policy data loading for the embedded WASM policy engine."""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any
from weakref import WeakKeyDictionary

from nhx.core.auth.app.account_resolution import get_account_session_maker
from nhx.core.auth.entities import RoleBindingEntity
from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity
from pydantic import ValidationError
from sqlalchemy import select

from ..bundle import build_authorization_data
from .engine import set_policy_data
from .plugin_grants import load_callback_roles

logger = logging.getLogger(__name__)


# Each service worker has one serving event loop, as do its database sessions.
# Serialize background and per-request reads/publication on that loop, so an older
# refresh cannot overwrite a newer one. Separate worker processes own separate PDPs.
@dataclass
class _RefreshState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    started: int = 0
    published: int = 0
    document: dict[str, Any] | None = None


_refresh_states: WeakKeyDictionary[asyncio.AbstractEventLoop, _RefreshState] = WeakKeyDictionary()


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
        bindings = []
        for row in rows:
            # Only the stored workspace determines where a binding grants access.
            try:
                binding = RoleBindingEntity.model_validate({**row.data, "workspace": row.workspace, "name": row.name})
            except (ValidationError, TypeError):
                principal = row.data.get("principal") if isinstance(row.data, dict) else None
                # Omitting an ordinary grant cannot add permissions. But omitting a
                # service restriction restores ServiceSystem, so never skip a row
                # unless we can identify it as a non-service grant.
                if not isinstance(principal, str) or not principal.strip() or principal.startswith("service:"):
                    raise ValueError(
                        f"Invalid potentially restrictive role binding {row.workspace}/{row.name}"
                    ) from None
                logger.warning("Ignoring invalid role binding %s/%s", row.workspace, row.name)
                continue
            bindings.append(binding)
        return bindings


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
        await load_callback_roles(data, bindings)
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
