# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""How a build Job writes its record through the job-runtime routes, and what a write may change.

Shared by task-image builds and agent layers. A Job reads its record once and writes progress against the record's
immutable ID and the version it last saw:

- a write to another record, a newer version or a record already ``ready`` or ``failed`` is refused (409), and the
  Job stops without writing again;
- a write that already committed, sent again after its response was lost, returns the stored record (200).
"""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Generic, Protocol, Self, TypeVar

from nemo_evals.image_builds.models import BuildStatus
from nemo_helix_plugin.client.errors import ConflictError
from nemo_helix_plugin.client.response import NemoResponse
from nemo_helix_plugin.entities import EntityBase
from pydantic import BaseModel, ConfigDict, Field

RecordT = TypeVar("RecordT", bound=EntityBase)
LoadedT = TypeVar("LoadedT", covariant=True)

_IDENTITY = frozenset({"id", "db_version"})


class RecordConflictError(Exception):
    """The record changed, ended or was replaced since the Job last read or wrote it: the Job stops."""


class RecordProgress(BaseModel):
    """A Job's write to its record: which record and version it read, and the fields it may change."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, description="The record's immutable ID, from the Job's first read.")
    db_version: int = Field(ge=0, description="The record's version the Job last read or wrote.")
    status: BuildStatus
    error: str | None = None

    @classmethod
    def of(cls, acknowledged: EntityBase, record: EntityBase) -> Self:
        """The write of ``record``'s changes, against ``acknowledged``'s ID and version."""
        changes = {name: getattr(record, name) for name in cls._changes()}
        return cls(id=acknowledged.id, db_version=acknowledged.db_version, **changes)

    def apply(self, record: EntityBase) -> None:
        """Copy the fields this write changes onto ``record``."""
        for name in self._changes():
            setattr(record, name, getattr(self, name))

    def replays(self, record: EntityBase) -> bool:
        """Whether ``record`` is this write, already committed: the next version, with the same fields."""
        return (
            record.id == self.id
            and record.db_version == self.db_version + 1
            and all(getattr(record, name) == getattr(self, name) for name in self._changes())
        )

    @classmethod
    def _changes(cls) -> list[str]:
        return [name for name in cls.model_fields if name not in _IDENTITY]


class JobRecords(Protocol[RecordT, LoadedT]):
    """Where one build Job reads its record, and what it builds from, and records its progress.

    ``save`` writes at the version last read or written and raises ``RecordConflictError`` when the record has changed,
    ended or been replaced since; ``acknowledged`` is the record as last stored.
    """

    @property
    def acknowledged(self) -> RecordT: ...

    async def load(self) -> tuple[RecordT, LoadedT]: ...

    async def save(self, record: RecordT, /) -> RecordT: ...


class RuntimeRecords(Generic[RecordT]):
    """A Job's record as the server last acknowledged it, kept apart from the changes the Job proposes.

    Each read or write hands back a copy, so a refused write can't leave the Job reporting a state that was never
    stored. A 409 becomes :class:`RecordConflictError`.
    """

    acknowledged: RecordT

    def _acknowledge(self, record: RecordT) -> RecordT:
        self.acknowledged = record
        return record.model_copy(deep=True)

    async def _write(self, response: Awaitable[NemoResponse[RecordT]]) -> RecordT:
        try:
            record = (await response).data()
        except ConflictError as e:
            raise RecordConflictError(str(e)) from e
        return self._acknowledge(record)
