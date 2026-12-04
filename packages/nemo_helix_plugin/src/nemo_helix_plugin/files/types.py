# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared request/response types for the Files service.

These types define the HTTP contract for filesets and file operations.
Both the server (FastAPI routes) and the client (NemoClient endpoints)
import from here, so there is one source of truth.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, NotRequired, Self, TypedDict

from nemo_helix_plugin.entity_naming import NAME_MAX_LENGTH, NAME_PATTERN, NAME_PATTERN_DESCRIPTION
from nemo_helix_plugin.files.metadata import FilesetMetadata
from nemo_helix_plugin.files.storage_config import (
    GithubStorageConfig,
    GitLookupStorageConfig,
    StorageConfig,
    StorageConfigType,
)
from nemo_helix_plugin.schema import Page
from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, field_validator, model_validator


class FilesetPurpose(StrEnum):
    DATASET = "dataset"
    ENVIRONMENT = "environment"
    GENERIC = "generic"
    MODEL = "model"


class CacheStatus(StrEnum):
    """Cache status for files in external storage backends."""

    CACHED = "cached"
    CACHING = "caching"
    NOT_CACHED = "not_cached"
    NOT_CACHEABLE = "not_cacheable"


# ---------------------------------------------------------------------------
# Response types
# ---------------------------------------------------------------------------


class FilesetOutput(BaseModel):
    """Response DTO for fileset operations."""

    id: str
    name: str
    workspace: str
    description: str
    purpose: FilesetPurpose
    storage: StorageConfig
    metadata: FilesetMetadata
    custom_fields: dict[str, Any]
    project: str
    created_at: str
    created_by: str | None = Field(
        default=None,
        json_schema_extra={"nullable": True},
        description="Principal id for the fileset creator.",
    )
    updated_at: str
    updated_by: str | None = Field(
        default=None,
        json_schema_extra={"nullable": True},
        description="Principal id for the last fileset update.",
    )


class FilesetFileOutput(BaseModel):
    file_ref: str
    file_url: str
    path: str
    size: int
    cache_status: CacheStatus | None = None


class ListFilesetFilesResponse(BaseModel):
    data: list[FilesetFileOutput]


FilesetPage = Page[FilesetOutput]


# ---------------------------------------------------------------------------
# Request types
# ---------------------------------------------------------------------------

MAX_LENGTH = 255


class CreateFilesetRequest(BaseModel):
    model_config = ConfigDict(regex_engine="python-re")

    name: str = Field(
        description=f"The name of the fileset. {NAME_PATTERN_DESCRIPTION}",
        max_length=NAME_MAX_LENGTH,
        pattern=NAME_PATTERN,
        examples=["training-data-v1", "llama-checkpoint"],
    )
    description: str | None = Field(
        default=None,
        description="The description of the fileset.",
        max_length=MAX_LENGTH,
    )
    project: str | None = Field(
        default=None,
        description="The name of the project associated with this fileset.",
    )
    storage: StorageConfig | None = Field(
        default=None,
        description="The storage configuration for the fileset. If not provided, uses default storage.",
    )
    purpose: FilesetPurpose = Field(
        default=FilesetPurpose.GENERIC,
        description="The purpose of the fileset.",
    )
    metadata: FilesetMetadata = Field(
        default_factory=FilesetMetadata,
        description="Purpose-specific metadata. Use the purpose as the key (e.g., {dataset: {...}}).",
    )
    custom_fields: dict[str, Any] = Field(
        default_factory=dict,
        description="Custom fields for the fileset.",
    )
    cache: bool = Field(
        default=False,
        description="Cache all files after creation. Only applies to external storage.",
    )


class UpdateFilesetRequest(BaseModel):
    description: str | None = Field(
        default=None,
        description="The description of the fileset.",
        max_length=MAX_LENGTH,
    )
    project: str | None = Field(
        default=None,
        description="The name of the project associated with this fileset.",
    )
    purpose: FilesetPurpose | None = Field(
        default=None,
        description="The purpose of the fileset.",
    )
    metadata: FilesetMetadata | None = Field(
        default=None,
        description="Purpose-specific metadata. Use the purpose as the key (e.g., {dataset: {...}}).",
    )
    custom_fields: dict[str, Any] | None = Field(
        default=None,
        description="Custom fields for the fileset.",
    )


# ---------------------------------------------------------------------------
# Query parameter types
# ---------------------------------------------------------------------------


class ListFilesetsQueryParams(TypedDict, total=False):
    page: NotRequired[int]
    page_size: NotRequired[int]
    sort: NotRequired[str]
    filter: NotRequired[str]


class ListFilesQueryParams(TypedDict, total=False):
    path: NotRequired[str]
    include_cache_status: NotRequired[bool]


class UploadOtlpLogsQueryParams(TypedDict, total=False):
    artifact_base_path: NotRequired[str]


# ---------------------------------------------------------------------------
# OTLP types
# ---------------------------------------------------------------------------


class OtlpLogQueryRequest(BaseModel):
    filters: dict[str, str] = Field(default_factory=dict)
    limit: int | None = None
    page_cursor: str | None = None
    tail: int | None = None
    artifact_base_path: str | None = None


class OtlpExportLogsPartialSuccess(BaseModel):
    error_message: str | None = Field(default=None, alias="errorMessage")
    rejected_log_records: int | None = Field(default=None, alias="rejectedLogRecords")


class OtlpExportLogsResponse(BaseModel):
    partial_success: OtlpExportLogsPartialSuccess | None = Field(default=None, alias="partialSuccess")


# ---------------------------------------------------------------------------
# Git repository preview types
# ---------------------------------------------------------------------------


class SshHostKey(BaseModel):
    key_type: str = Field(description="Key algorithm, e.g. 'ssh-ed25519'")
    fingerprint: str = Field(description="SHA256 fingerprint, in the form ssh prints it")
    known_hosts_line: str = Field(
        description="The key as a known_hosts line. Store only the line of the key whose fingerprint was confirmed"
    )


FIND_FILES_MAX_READS = 20
FIND_FILES_MAX_READ_BYTES = 64 * 1024

_FILE_NAME_PATTERN = r"^[^/]+$"


def _repository_storage_type(value: Any) -> str:
    # Git storage was the only kind before GitHub, so a storage without a type is still git.
    found = value.get("type") if isinstance(value, dict) else getattr(value, "type", None)
    return str(found or StorageConfigType.GIT)


RepositoryLookupStorage = Annotated[
    Annotated[GitLookupStorageConfig, Tag(StorageConfigType.GIT.value)]
    | Annotated[GithubStorageConfig, Tag(StorageConfigType.GITHUB.value)],
    Discriminator(_repository_storage_type),
]


class FindGitRepositoryFilesRequest(BaseModel):
    storage: RepositoryLookupStorage = Field(
        description="The storage a git or GitHub fileset would be created with. For git, leave known_hosts empty "
        "to get the host's keys; that needs only the url."
    )
    file_name: str | None = Field(
        default=None,
        min_length=1,
        pattern=_FILE_NAME_PATTERN,
        description="A file name, without a directory, to look for anywhere under the storage path. "
        "This or file_patterns is required to read the repository.",
    )
    file_patterns: list[Annotated[str, Field(min_length=1, pattern=_FILE_NAME_PATTERN)]] = Field(
        default_factory=list,
        max_length=10,
        description="Glob patterns matched, ignoring case, against a file's name without its directory, "
        "e.g. '*.yaml'. With file_name, a directory holding file_name contributes only that file.",
    )
    exclude: list[Annotated[str, Field(min_length=1, pattern=_FILE_NAME_PATTERN)]] = Field(
        default_factory=list,
        max_length=50,
        description="Glob patterns matched against each directory and file name in a path; a file is skipped "
        "when any of them matches, e.g. '.*' for hidden files and directories.",
    )
    read_limit: int = Field(
        default=0,
        ge=0,
        le=FIND_FILES_MAX_READS,
        description="Return the text of up to this many matches, shallowest directory first and a directory's "
        f"matches all or none. Files over {FIND_FILES_MAX_READ_BYTES // 1024} KiB are not read. "
        "Reading a GitHub repository costs one GitHub API request per file.",
    )

    @field_validator("storage")
    @classmethod
    def send_the_storage_type(
        cls, storage: GitLookupStorageConfig | GithubStorageConfig
    ) -> GitLookupStorageConfig | GithubStorageConfig:
        # Clients serialize with exclude_unset, which would drop a defaulted type and read GitHub storage as git.
        storage.model_fields_set.add("type")
        return storage

    @model_validator(mode="after")
    def require_what_reading_needs(self) -> Self:
        storage = self.storage
        if isinstance(storage, GitLookupStorageConfig) and not storage.known_hosts.strip():
            return self
        missing = []
        if isinstance(storage, GitLookupStorageConfig) and storage.ssh_key_secret is None:
            missing.append("storage.ssh_key_secret")
        if self.file_name is None and not self.file_patterns:
            missing.append("file_name (or file_patterns)")
        if missing:
            when = "when storage.known_hosts is set" if isinstance(storage, GitLookupStorageConfig) else "to read"
            raise ValueError(f"{' and '.join(missing)} must be set {when}")
        return self


class FindGitRepositoryFilesResponse(BaseModel):
    host_keys: list[SshHostKey] = Field(
        default_factory=list,
        description="Set when the storage had no known_hosts: the keys the host presents, ed25519 first. "
        "Each was fetched over its own unverified connection, so confirm one key's fingerprint and repeat the "
        "request with only that key's known_hosts_line. The repository is not read.",
    )
    revision: str | None = Field(
        default=None, description="The commit SHA the storage's revision resolved to. Unset when host_keys is set."
    )
    paths: list[str] = Field(
        default_factory=list,
        description="Paths of every matching file, relative to the storage path. Empty when host_keys is set: "
        "the repository was not read, so an empty list then says nothing about its files.",
    )
    contents: dict[str, str] = Field(
        default_factory=dict,
        description="The text of the matches that were read, by path. A path missing here was not read: "
        "read_limit was reached, the file is too large, or it is not UTF-8 text.",
    )
