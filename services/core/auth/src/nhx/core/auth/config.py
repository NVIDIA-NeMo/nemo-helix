# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Configuration for the Auth service (v2)."""

from typing import Literal, Optional

from nhx.common.config import AuthConfig as SharedAuthConfig
from pydantic import BaseModel, ConfigDict, Field


class WorkspaceRoleConfig(BaseModel):
    """A deployment-defined workspace role and its plugin grant policy."""

    model_config = ConfigDict(extra="forbid")

    permissions: list[str] = Field(description="Permission names granted directly by the role.")
    includes: list[str] = Field(default_factory=list, description="Workspace roles whose permissions are inherited.")
    description: str = Field(default="", description="Purpose of the role.")
    preserve_plugin_grants: bool = Field(
        default=True, description="Keep direct grants added to this role by installed plugins."
    )


class AuthServiceConfig(SharedAuthConfig):
    """
    Configuration for the Auth Service.

    Extends the shared AuthConfig (which has enabled, policy_decision_point_base_url,
    policy_decision_point_provider) with auth-service-specific fields.

    Environment variables use the NHX_AUTH_ prefix.
    """

    port: int = Field(
        default=8000,
        description="Port to run the service on",
    )

    # Refresh interval for policy data (seconds) - only used when provider=embedded
    policy_data_refresh_interval: float = Field(
        default=30,
        description="Refresh interval for policy data in seconds",
    )

    bundle_cache_seconds: float = Field(
        default=5,
        description="Seconds to cache the OPA bundle",
    )

    # With several auth replicas, a binding written on one replica is invisible to the
    # others until their next refresh tick.
    deny_refresh_enabled: bool = Field(
        default=True,
        description="When a workspace-scoped authorization check is denied, reload that workspace's "
        "role bindings from the database and evaluate once more. Lets a replica honor a role binding "
        "written by another replica before its next policy data refresh.",
    )
    deny_refresh_min_interval_seconds: float = Field(
        default=1.0,
        ge=0,
        description="Minimum seconds between deny-triggered role binding reloads for one workspace "
        "on one replica. Denials inside the interval are answered from the current policy data.",
    )

    # Platform admin bootstrap
    admin_email: Optional[str] = Field(
        default=None,
        description="Bootstrap admin email for platform setup",
    )

    # Default workspace for all-users Editor role
    default_workspace: str = Field(
        default="default",
        description="Name of the default workspace where all authenticated users get Editor role",
    )

    roles: dict[str, WorkspaceRoleConfig] = Field(
        default_factory=dict,
        description="Workspace roles keyed by name. Configured roles replace core defaults and keep plugin grants by default.",
        json_schema_extra={"exclude_from_docs": True},
    )

    # Embedded PDP resource limits
    embedded_pdp_regorus_timeout_ms: int = Field(
        default=1000,
        gt=0,
        description="Cooperative execution timeout in milliseconds for a Regorus decision.",
    )
    embedded_pdp_cpu_limit: int = Field(
        default=1500,
        description="CPU budget for embedded PDP policy evaluation, in millions of WASM fuel units. "
        "Default of 1500 keeps a platform-scoped service-principal check within budget on a "
        "production-sized route/scope table (full plugin-merged authorization data).",
    )
    embedded_pdp_memory_limit_mb: int = Field(
        default=256,
        gt=0,
        description="Memory budget in MiB. Wasmtime limits linear memory per store. "
        "Regorus uses a cooperative process-wide limit on allocations tracked by the native extension.",
    )

    # Plugin HTTP authz fail-mode: what to do when a plugin contributes invalid authz
    # (an unruled route, or a rule referencing an undeclared / out-of-namespace permission).
    # The offending routes are always emitted as explicit denies; this controls the blast
    # radius. hard_fail: refuse to build the OPA bundle (default — fail closed at the platform
    # level, matching the 743 spec's "a missing path rule is a validation error"). quarantine:
    # deny the whole offending plugin but keep the platform up. deny_route: deny only the bad
    # routes. A deployment that loads dynamically-discovered or third-party plugins CI never
    # vetted can downgrade to quarantine/deny_route so one bad plugin can't wedge the platform.
    on_invalid_plugin: Literal["deny_route", "quarantine", "hard_fail"] = Field(
        default="hard_fail",
        description="Fail-mode for a plugin that contributes invalid HTTP authz.",
    )

    allowed_service_principals: list[str] = Field(
        default_factory=list,
        description=(
            "Additional service principal names allowed for stable account materialization. "
            "Built-in Helix services, plugin services, and inference middleware installed where the auth "
            "service runs (and passing the plugin allowlist there) are allowed automatically. When the "
            "inference gateway runs separately from auth, add each middleware entry-point name here."
        ),
    )


# Backward compatibility alias
AuthConfig = AuthServiceConfig
