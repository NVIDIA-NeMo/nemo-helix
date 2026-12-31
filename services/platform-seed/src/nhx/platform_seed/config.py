# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Configuration for platform seeding."""

import os
from pathlib import Path

from nemo_helix_plugin import seed
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class HelixSeedConfig(BaseSettings):
    """
    Configuration for platform seed runs.

    Environment variables use the NHX_PLATFORM_SEED_ prefix.
    """

    model_config = SettingsConfigDict(
        env_prefix="NHX_PLATFORM_SEED_",
        env_nested_delimiter="_",
        extra="ignore",
    )

    enabled: bool = Field(default=True, description="Master switch: run platform seeding when true")
    auth_enabled: bool = Field(
        default=True,
        description="Seed auth role bindings",
    )
    guardrails_enabled: bool = Field(default=True, description="Seed guardrail configs from config store")
    model_provider_enabled: bool = Field(
        default=False, description="Opt-in seed for the legacy nvidia-build model provider"
    )

    guardrails_config_store_path: Path = Field(
        default_factory=lambda: Path(os.getenv("CONFIG_STORE_PATH", "/dev/null")),
        description="Path to guardrails config store directory",
    )
    wait_for_ready_enabled: bool = Field(
        default=True,
        description="Wait for dependency services (entities, auth, files) via /status before seeding",
    )
    wait_for_ready_retries: int = Field(
        default=60,
        description="Max number of readiness checks (each spaced by wait_for_ready_interval_seconds)",
    )
    wait_for_ready_interval_seconds: float = Field(
        default=5.0,
        description="Seconds between readiness checks",
    )

    plugin_seed_enabled_env_var = staticmethod(seed.plugin_seed_enabled_env_var)
    is_plugin_seed_enabled = staticmethod(seed.is_plugin_seed_enabled)
