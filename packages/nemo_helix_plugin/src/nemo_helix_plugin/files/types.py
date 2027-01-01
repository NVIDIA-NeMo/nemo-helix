# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared request/response types for the Files service.

These types define the HTTP contract for filesets and file operations.
Both the server (FastAPI routes) and the client (NemoClient endpoints)
import from here, so there is one source of truth.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, NotRequired, Self, TypedDict

from nemo_helix_plugin.entity_naming import NAME_MAX_LENGTH, NAME_PATTERN, NAME_PATTERN_DESCRIPTION
from nemo_helix_plugin.files.metadata import FilesetMetadata
from nemo_helix_plugin.files.storage_config import GitLookupStorageConfig, StorageConfig
from nemo_helix_plugin.schema import Page
from pydantic import BaseModel, ConfigDict, Field, model_validator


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
    custom_fields: dict[str, Any] = Field(
        default_factory=dict,
        description="Custom fields for the fileset. Omit to leave them unchanged.",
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


class FindGitRepositoryFilesRequest(BaseModel):
    storage: GitLookupStorageConfig = Field(
        description="The storage a git fileset would be created with. Leave known_hosts empty to get the host's "
        "keys; that needs only the url."
    )
    file_name: str | None = Field(
        default=None,
        min_length=1,
        pattern=r"^[^/]+$",
        description="A file name, without a directory, to look for anywhere under the storage path. "
        "Required with known_hosts.",
    )

    @model_validator(mode="after")
    def require_what_reading_needs(self) -> Self:
        if not self.storage.known_hosts.strip():
            return self
        missing = [
            name
            for name, value in (("storage.ssh_key_secret", self.storage.ssh_key_secret), ("file_name", self.file_name))
            if value is None
        ]
        if missing:
            raise ValueError(f"{' and '.join(missing)} must be set when storage.known_hosts is set")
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
        description="Paths of every file with that name, relative to the storage path. Empty when host_keys is set: "
        "the repository was not read, so an empty list then says nothing about its files.",
    )
