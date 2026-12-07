# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Attribute retained managed Files bytes to live Jobs."""

from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import ClassVar, Self, TypeVar

from nemo_helix_plugin.jobs.types import job_artifact_base_path
from nhx.common.entities.client import EntityBase, EntityClient
from nhx.common.files.storage_config import LocalStorageConfig, S3StorageConfig
from nhx.core.files.app.backends.base import FileInfo
from nhx.core.files.app.backends.factory import StorageConfig
from nhx.core.files.entities import Fileset

_PAGE_SIZE = 100
_EntityT = TypeVar("_EntityT", bound=EntityBase)
_JobKey = tuple[str, str]  # Workspace and immutable Job ID.
_FilesetKey = tuple[str, str]  # Workspace and Fileset name.
_SharedScope = tuple[str, str, str]  # Workspace, Fileset name, and artifact prefix.


class JobArtifactOwner(EntityBase):
    """Fields from a stored Job that identify its artifact scope."""

    __entity_type__: ClassVar[str] = "platform_job"

    fileset: str | None = None
    fileset_id: str | None = None
    output_location: str | None = None


@dataclass(frozen=True)
class JobArtifactSize:
    workspace: str
    job_id: str
    retained_bytes: int


class JobArtifactInventory:
    """Tally an inventory whose paths are relative to the managed filesets root."""

    def __init__(self, dedicated: dict[_FilesetKey, _JobKey], shared: dict[_SharedScope, _JobKey]) -> None:
        self._dedicated = dedicated
        self._shared = shared
        self._totals = dict.fromkeys(dedicated.values(), 0)
        self._totals.update(dict.fromkeys(shared.values(), 0))

    def add_file(self, file: FileInfo) -> None:
        parts = file.path.split("/", 4)
        if len(parts) < 3:
            return

        workspace, fileset = parts[:2]
        owner = None
        if len(parts) == 5 and parts[4]:
            prefix = f"{parts[2]}/{parts[3]}"
            owner = self._shared.get((workspace, fileset, prefix))
        if owner is None:
            owner = self._dedicated.get((workspace, fileset))
        if owner is not None:
            self._totals[owner] += file.size

    @property
    def has_shared_scopes(self) -> bool:
        return bool(self._shared)

    def discard_unverified_shared_samples(self, current: Self | None) -> None:
        for scope, owner in self._shared.items():
            if current is None or current._shared.get(scope) != owner:
                self._totals.pop(owner, None)

    def samples(self) -> Iterator[JobArtifactSize]:
        for (workspace, job_id), size in self._totals.items():
            yield JobArtifactSize(workspace, job_id, size)


async def _list_entities(entities: EntityClient, entity_type: type[_EntityT]) -> AsyncIterator[_EntityT]:
    page = 1
    while True:
        result = await entities.list(entity_type, workspace="-", page=page, page_size=_PAGE_SIZE, sort="id")
        for entity in result.data:
            yield entity
        if page >= result.pagination.total_pages:
            return
        page += 1


def _matches_managed_storage(actual: StorageConfig, expected: StorageConfig) -> bool:
    if isinstance(actual, LocalStorageConfig) and isinstance(expected, LocalStorageConfig):
        return actual.path == expected.path
    if isinstance(actual, S3StorageConfig) and isinstance(expected, S3StorageConfig):
        return (
            actual.bucket == expected.bucket
            and actual.prefix.rstrip("/") == expected.prefix.rstrip("/")
            and actual.endpoint_url == expected.endpoint_url
            and actual.use_sdk_auth == expected.use_sdk_auth
            and actual.get_secret_references() == expected.get_secret_references()
        )
    return False


async def build_job_artifact_inventory(
    entities: EntityClient,
    default_storage: StorageConfig,
) -> JobArtifactInventory:
    """Use existing Job and Fileset records to identify managed artifact scopes."""
    managed_filesets = {}
    async for fileset in _list_entities(entities, Fileset):
        expected_storage = default_storage.copy_config(f"filesets/{fileset.workspace}/{fileset.name}")
        if fileset.id and _matches_managed_storage(fileset.storage, expected_storage):
            managed_filesets[(fileset.workspace, fileset.name)] = fileset.id

    dedicated = {}
    shared = {}
    async for job in _list_entities(entities, JobArtifactOwner):
        if job.fileset is None or not job.id:
            continue
        key = (job.workspace, job.fileset)
        fileset_id = managed_filesets.get(key)
        if fileset_id is None:
            continue

        owner = (job.workspace, job.id)
        if job.output_location is None:
            if job.fileset_id == fileset_id:
                dedicated[key] = owner
        elif job.output_location == job.fileset:
            prefix = job_artifact_base_path(job.name, job.output_location)
            if prefix is not None:
                shared[(*key, prefix)] = owner

    return JobArtifactInventory(dedicated, shared)
