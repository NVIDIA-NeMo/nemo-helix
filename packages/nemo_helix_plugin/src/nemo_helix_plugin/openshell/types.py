# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Configure service credentials for Helix workloads running in OpenShell.

An OpenShell provider supplies credentials for a service. Its profile defines where
and how credentials are injected.
The Helix credential driver retrieves the values for those providers from Secrets.
"""

from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Credential slot of the platform access profile. The gateway injects the workload
# creator's delegated Helix access token for it; the sandbox holds only a placeholder.
PLATFORM_ACCESS_TOKEN_ENV = "NHX_PLATFORM_ACCESS_TOKEN"

# The credential driver stops serving a delegated access token this long before it expires.
PLATFORM_ACCESS_EXPIRY_MARGIN_SECONDS = 30


def platform_access_renewal_interval(token_ttl_seconds: int) -> float:
    """Return how often a controller renews platform access under Helix renewal.

    A renewal makes the gateway resolve a fresh token, and OpenShell closes the
    sandbox's open connections when it applies one. Renewing at half the served
    lifetime keeps that rare and leaves room for a missed controller pass.
    """
    return max(1.0, (token_ttl_seconds - PLATFORM_ACCESS_EXPIRY_MARGIN_SECONDS) / 2)


class GatewayWorkload(BaseModel):
    """Identify the job step/attempt or deployment whose lifecycle permits secret use."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_min_length=1)

    kind: Literal["job", "deployment"]
    workspace: str
    name: str
    id: str
    attempt_id: str | None = None
    step_name: str | None = None


class GatewayProviderBinding(BaseModel):
    """Select a provider profile and map its credential slots to Helix secret references."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: str = Field(min_length=1)
    credentials: dict[str, str] = Field(min_length=1)


class GatewayInjectionProfile(BaseModel):
    """Limit a provider profile to approved Helix workspaces and credential slots."""

    model_config = ConfigDict(extra="forbid")

    workspaces: set[str] = Field(min_length=1)
    credential_keys: set[str] = Field(min_length=1)
    profile_workspace: str = ""


class ProviderAccessRevoked(RuntimeError):
    """Required providers were removed; existing workload processes may continue."""


class GatewayCredentialConfig(BaseModel):
    """Configure backend provider registration: gateway identity, signing key and profiles."""

    model_config = ConfigDict(extra="forbid")

    gateway_id: str = Field(min_length=1)
    registration_key_file: Path
    profiles: dict[str, GatewayInjectionProfile] = Field(
        default_factory=dict,
        description="Approved injection profiles for secret bindings. May be empty when platform_profile is set.",
    )
    renewal_mode: Literal["gateway", "helix"] = Field(
        default="gateway",
        description="Use gateway-managed renewal, or Helix controller updates for active sandboxes, including idle ones.",
    )
    renewal_interval_seconds: int = Field(
        default=10,
        ge=1,
        le=15,
        description="Minimum time between Helix provider updates; allow controller polling and propagation within the configured driver cache lifetime.",
    )
    platform_profile: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Endpointless gateway profile with one bearer credential, NHX_PLATFORM_ACCESS_TOKEN, that carries the "
            "workload creator's delegated Helix access token. Required for workloads when auth.oidc.workload is set."
        ),
    )
    platform_profile_workspace: str = Field(
        default="",
        description="Gateway workspace that owns platform_profile; empty for a global profile.",
    )
    credential_refresh_verified: bool = Field(
        default=False,
        description="Operator attestation that the selected renewal mode refreshes expiring external credentials and preserves running placeholders on this gateway build.",
    )

    @model_validator(mode="after")
    def require_a_profile(self) -> Self:
        if not self.profiles and self.platform_profile is None:
            raise ValueError("Configure at least one injection profile, or platform_profile.")
        return self
