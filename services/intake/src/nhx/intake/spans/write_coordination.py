# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Cross-worker exclusion for Intake writes, using atomic entity creation."""

import asyncio
import hashlib
import logging
from collections.abc import AsyncGenerator, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import ClassVar
from uuid import uuid4

from nhx.common.entities.client import EntityBase, EntityClient, EntityConflictError

logger = logging.getLogger(__name__)


class IntakeWriteLock(EntityBase):
    """Private, non-expiring claim in the system workspace."""

    __entity_type__: ClassVar[str] = "intake_write_lock"
    target_workspace: str
    owner: str
    acquired_at: datetime


class IntakeWriteUnavailableError(RuntimeError):
    """A writer is busy, or a previous write needs operator recovery."""


@dataclass
class IntakeWriteClaim:
    # Reads may fail safely. After the first write starts, an exception (including
    # cancellation) may leave a ClickHouse operation running on the server.
    writes_started: bool = False

    def start_writes(self) -> None:
        self.writes_started = True


class IntakeWriteCoordinator:
    """Serialize writes per workspace across independent Intake processes.

    The workspace scope also covers trace-index keys shared by different sessions
    and source formats. Lock names live in ``system``, using Intake's service
    identity, so a workspace Editor cannot remove a claim via the entity API.

    There is deliberately no TTL/takeover: ClickHouse cannot fence a paused old
    writer. An interrupted/failed write retains its claim until an operator has
    stopped the owner and confirmed its ClickHouse writes finished or were killed.
    """

    def __init__(self, entity_client: EntityClient, *, wait_seconds: float = 5.0) -> None:
        self._client = entity_client
        self._wait_seconds = wait_seconds

    @asynccontextmanager
    async def hold(self, workspaces: Iterable[str]) -> AsyncGenerator[IntakeWriteClaim]:
        claim = IntakeWriteClaim()
        # Stable acquisition order prevents deadlock for multi-workspace batches.
        async with AsyncExitStack() as stack:
            for workspace in sorted(set(workspaces)):
                await stack.enter_async_context(self._hold_workspace(workspace, claim))
            yield claim

    @asynccontextmanager
    async def _hold_workspace(self, workspace: str, claim: IntakeWriteClaim) -> AsyncGenerator[None]:
        lock = IntakeWriteLock(
            name="write-" + hashlib.sha256(workspace.encode()).hexdigest()[:48],
            workspace="system",
            target_workspace=workspace,
            owner=uuid4().hex,
            acquired_at=datetime.now(UTC),
        )
        deadline = monotonic() + self._wait_seconds
        while True:
            try:
                lock = await self._client.create(lock)
                break
            except EntityConflictError as exc:
                if monotonic() >= deadline:
                    raise IntakeWriteUnavailableError("Telemetry writes are busy or need recovery.") from exc
                await asyncio.sleep(0.05)
        try:
            yield
        except BaseException:
            if claim.writes_started:
                # Log only system-generated identifiers, never caller input.
                logger.error("Intake write claim retained for recovery: %s owner=%s", lock.id, lock.owner)
                raise
            await self._release(lock)
            raise
        else:
            await self._release(lock)

    async def _release(self, lock: IntakeWriteLock) -> None:
        # Check both immutable ID and version, never delete a replacement claim.
        await self._client.delete_by_id(IntakeWriteLock, lock.id, expected_db_version=lock.db_version)
