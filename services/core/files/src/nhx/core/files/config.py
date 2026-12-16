# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Configuration for the Files service."""

from functools import cache
from typing import Literal
from urllib.parse import urlparse

from nhx.common.config import (
    create_service_config_class,
    get_service_config,
)
from nhx.common.files.storage_config import S3StorageConfig
from nhx.core.files.app.backends.factory import StorageConfigField
from nhx.core.files.app.backends.local import LocalStorageConfig
from pydantic import Field, model_validator


# TODO(v2): CONFIG
class FilesConfig(create_service_config_class("files")):  # type: ignore
    """
    Configuration for the Files Service.

    Environment variables use the NHX_FILES_ prefix.
    """

    default_storage_config: StorageConfigField = Field(
        default_factory=lambda: LocalStorageConfig(path="/data/files_storage")
    )

    retained_bytes_mode: Literal["off", "aggregate", "per-job"] = Field(
        default="off",
        description="Retained Files byte telemetry for local or S3 storage. "
        "Use 'off' to disable the inventory, 'aggregate' for total bytes and inventory freshness gauges, "
        "or 'per-job' to also emit Job snapshots when OTLP log export is enabled.",
    )
    retained_bytes_refresh_seconds: int = Field(
        default=60,
        ge=1,
        description="Seconds to wait after each retained-byte inventory scan finishes before starting the next.",
    )

    @model_validator(mode="after")
    def validate_retained_bytes_storage(self) -> "FilesConfig":
        if self.retained_bytes_mode != "off" and not isinstance(
            self.default_storage_config, (LocalStorageConfig, S3StorageConfig)
        ):
            raise ValueError("Retained-byte inventory requires local or S3 default storage")
        return self

    allowed_external_hosts: str = Field(
        default="https://api.ngc.nvidia.com,https://huggingface.co,https://api.github.com",
        description="Comma-separated list of external hosts the Files service is allowed to access.",
    )

    def get_allowed_external_hosts(self) -> list[str]:
        """Return the list of allowed external hosts (trimmed, non-empty)."""
        return [host.strip() for host in self.allowed_external_hosts.split(",") if host.strip()]

    @model_validator(mode="after")
    def validate_allowed_external_hosts(self) -> "FilesConfig":
        """Ensure each allowed external host is a valid URL."""
        for host in self.get_allowed_external_hosts():
            parsed = urlparse(host)
            if not parsed.scheme or not parsed.netloc:
                raise ValueError(f"Allowed external host {host!r} must be a valid URL (scheme and netloc required)")
        return self

    allow_user_local_storage: bool = Field(
        default=False,
        description="Allow users to explicitly create filesets with local storage config. "
        "Security-sensitive: enable only in trusted deployments.",
    )

    file_lock_ttl_seconds: int = Field(
        default=300,
        description="TTL for file locks in seconds (default 5 minutes)",
    )

    cache_warming_max_concurrent: int = Field(
        default=3,
        description="Maximum concurrent downloads during cache warming",
    )

    s3_metadata_cache_ttl_seconds: float = Field(
        default=10.0,
        ge=0.0,
        allow_inf_nan=False,
        description="Seconds to reuse S3 object metadata before checking freshness with HEAD. "
        "0 checks every request. API mutations invalidate this process's metadata immediately; "
        "direct bucket changes and writes through other processes may remain stale until expiry.",
    )

    s3_cache_max_versions_per_object: int = Field(
        default=2,
        ge=1,
        description="Maximum completed versions retained per S3 object in the local content cache. "
        "Superseded versions are pruned after a successful cache write.",
    )

    hf_retry_attempts: int = Field(
        default=4,
        ge=1,
        description="Maximum Hugging Face request attempts for transient failures.",
    )

    hf_retry_initial_delay_seconds: float = Field(
        default=0.5,
        ge=0.0,
        description="Initial Hugging Face retry delay in seconds before exponential backoff.",
    )

    hf_retry_max_delay_seconds: float = Field(
        default=5.0,
        ge=0.0,
        description="Maximum Hugging Face retry delay in seconds.",
    )


# TODO(v2): CONFIG
@cache
def files_config() -> FilesConfig:
    return get_service_config(FilesConfig)
