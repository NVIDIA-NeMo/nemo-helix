# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authoritative policy data loading for the embedded WASM policy engine."""

import asyncio
import logging
from typing import Any
from weakref import WeakKeyDictionary

from nhx.common.entities import EntityClient
from nhx.core.auth.app.account_resolution import get_account_session_maker
from nhx.core.auth.entities import RoleBindingEntity
from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity
from sqlalchemy import select

from ..bundle import build_authorization_data
from .engine import set_policy_data

logger = logging.getLogger(__name__)

# Each service worker has one serving event loop, as do its database sessions.
# Serialize background and per-request reads/publication on that loop, so an older
# refresh cannot overwrite a newer one. Separate worker processes own separate PDPs.
_refresh_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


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
        # Validate every row before publishing anything. The stored workspace, not
        # an optional field inside data, determines where a binding grants access.
        return [
            RoleBindingEntity.model_validate({**row.data, "workspace": row.workspace, "name": row.name}) for row in rows
        ]


async def apply_embedded_policy_document() -> dict[str, Any]:
    """Read, validate, and atomically publish a complete authorization document.

    Both background refresh and zero-cache evaluations use this path. Failures
    leave the previous document untouched; there is no static-only publication,
    including on cold start. Required per-request refreshes must fail closed.
    """
    loop = asyncio.get_running_loop()
    lock = _refresh_locks.setdefault(loop, asyncio.Lock())
    async with lock:
        bindings = await _read_role_bindings()
        data = await build_authorization_data(role_bindings=bindings)
        set_policy_data(data)
        return data


async def load_policy_data(entities_client: EntityClient | None = None) -> bool:
    """Refresh embedded policy, returning False without publication on failure.

    ``entities_client`` is retained for existing internal callers, but policy reads
    always use the configured authoritative datastore, not the HTTP client.
    """
    try:
        await apply_embedded_policy_document()
        return True
    except Exception:
        logger.exception("Failed to load authoritative policy data")
        return False
