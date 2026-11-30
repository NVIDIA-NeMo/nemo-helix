# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Concurrent intake with fail-fast deletion admission across workers."""

import hashlib
import json
import logging
from collections.abc import AsyncGenerator, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import ClassVar
from uuid import uuid4

from nhx.common.entities.client import EntityBase, EntityClient, EntityConflictError, EntityNotFoundError

logger = logging.getLogger(__name__)


class IntakeWriteLock(EntityBase):
    """Private, non-expiring claim in the system workspace."""

    __entity_type__: ClassVar[str] = "intake_write_lock"
    target_workspace: str
    owner: str
    acquired_at: datetime


class IntakeWriteUnavailableError(RuntimeError):
    """Intake cannot commit while deletion is in progress or needs recovery."""


class IntakeDeletionBusyError(RuntimeError):
    """Deletion is refused while intake or another deletion is in progress."""


class IntakeIngestActivity(IntakeWriteLock):
    """One independent upload; activity records do not exclude other uploads."""

    __entity_type__: ClassVar[str] = "intake_ingest_activity"


@dataclass
class IntakeWriteClaim:
    # Reads may fail safely. After the first write starts, an exception (including
    # cancellation) may leave a ClickHouse operation running on the server.
    writes_started: bool = False

    def start_writes(self) -> None:
        self.writes_started = True


class IntakeWriteCoordinator:
    """Uploads run concurrently; deletion requires an idle workspace.

    Uploads publish activity BEFORE checking the deletion gate. Deletion closes
    that gate BEFORE looking for activity. Either ordering therefore prevents
    overlap, without an exclusive lock or polling between ordinary uploads.
    Workspace scope covers root-index keys shared across sessions/source formats.
    Claims live in ``system`` under Intake's service identity and never expire:
    an uncertain ClickHouse write must finish before deletion can proceed.
    """

    def __init__(self, entity_client: EntityClient) -> None:
        self._client = entity_client

    @staticmethod
    def _gate_name(workspace: str) -> str:
        return "write-" + hashlib.sha256(workspace.encode()).hexdigest()[:48]

    @asynccontextmanager
    async def ingesting(self, workspaces: Iterable[str]) -> AsyncGenerator[IntakeWriteClaim]:
        claim = IntakeWriteClaim()
        async with AsyncExitStack() as stack:
            for workspace in sorted(set(workspaces)):
                await stack.enter_async_context(self._ingesting_workspace(workspace, claim))
            yield claim

    @asynccontextmanager
    async def _ingesting_workspace(self, workspace: str, claim: IntakeWriteClaim) -> AsyncGenerator[None]:
        owner = uuid4().hex
        activity = await self._client.create(
            IntakeIngestActivity(
                name="ingest-" + owner,
                workspace="system",
                target_workspace=workspace,
                owner=owner,
                acquired_at=datetime.now(UTC),
            )
        )
        async with self._release_when_safe(activity, claim):
            try:
                await self._client.get(IntakeWriteLock, self._gate_name(workspace), workspace="system")
            except EntityNotFoundError:
                yield
            else:
                raise IntakeWriteUnavailableError("Session deletion is in progress or needs recovery.")

    @asynccontextmanager
    async def hold(self, workspaces: Iterable[str]) -> AsyncGenerator[IntakeWriteClaim]:
        claim = IntakeWriteClaim()
        async with AsyncExitStack() as stack:
            for workspace in sorted(set(workspaces)):
                await stack.enter_async_context(self._hold_workspace(workspace, claim))
            yield claim

    @asynccontextmanager
    async def _hold_workspace(self, workspace: str, claim: IntakeWriteClaim) -> AsyncGenerator[None]:
        lock = IntakeWriteLock(
            name=self._gate_name(workspace),
            workspace="system",
            target_workspace=workspace,
            owner=uuid4().hex,
            acquired_at=datetime.now(UTC),
        )
        try:
            lock = await self._client.create(lock)
        except EntityConflictError as exc:
            raise IntakeDeletionBusyError("Session deletion is already in progress or needs recovery.") from exc
        async with self._release_when_safe(lock, claim):
            active = await self._client.list(
                IntakeIngestActivity,
                workspace="system",
                page_size=1,
                filter_str=json.dumps({"data.target_workspace": {"$eq": workspace}}),
            )
            if active.data:
                raise IntakeDeletionBusyError(
                    "Intake is in progress in this workspace. Retry deletion after it completes."
                )
            yield

    @asynccontextmanager
    async def _release_when_safe(
        self,
        lock: IntakeWriteLock,
        claim: IntakeWriteClaim,
    ) -> AsyncGenerator[None]:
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
        await self._client.delete_by_id(type(lock), lock.id, expected_db_version=lock.db_version)
