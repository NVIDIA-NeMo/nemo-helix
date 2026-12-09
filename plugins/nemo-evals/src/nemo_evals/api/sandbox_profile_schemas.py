# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What a caller may know about the deployment's Harbor sandbox profiles before submitting a run.

A profile's public view is built field by field from the operator's ``HarborSandboxProfileConfig``, so a key
added to that config stays private until it is added here too.
"""

from nemo_evals.config import HarborSandboxProfileConfig, HarborTaskJobsConfig
from pydantic import BaseModel, ConfigDict, Field


class SandboxProfile(BaseModel):
    """One sandbox profile a taskset run may name as ``execution.sandbox.profile``.

    It describes the profile's rules. A task's own network policy (``task.toml``) can narrow what its
    sandbox reaches further, never widen it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(description="The name to pass as execution.sandbox.profile (`--sandbox-profile`).")
    is_default: bool = Field(description="True for the one profile a run gets when it names none.")
    egress_allow: list[str] = Field(
        description=(
            "Hostnames, IPs or CIDRs the sandbox of a public or allowlist task may reach; everything else is "
            "denied. An allowlist task reaches only those of its own hosts that these cover."
        )
    )
    agent_channel: list[str] = Field(
        description=(
            "Hosts the sandbox of a no-network or allowlist task may also reach, so an agent in the sandbox "
            "can call its model. Empty keeps no-network tasks fully closed."
        )
    )
    max_cpus: int | None = Field(description="Most CPUs a sandbox may ask for; null means no ceiling.")
    max_memory_mb: int | None = Field(description="Most memory, in MB, a sandbox may ask for; null means no ceiling.")
    max_storage_mb: int | None = Field(description="Most storage, in MB, a sandbox may ask for; null means no ceiling.")


class SandboxProfileList(BaseModel):
    """Every sandbox profile the deployment offers, by name; empty when Kubernetes taskset runs are off."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    data: list[SandboxProfile]


def public_profile(name: str, profile: HarborSandboxProfileConfig, *, is_default: bool) -> SandboxProfile:
    """``profile``'s public view. Every field is named here: nothing else of the config is copied."""
    return SandboxProfile(
        name=name,
        is_default=is_default,
        egress_allow=list(profile.egress_allow),
        agent_channel=list(profile.agent_channel),
        max_cpus=profile.max_cpus,
        max_memory_mb=profile.max_memory_mb,
        max_storage_mb=profile.max_storage_mb,
    )


def list_public_profiles(harbor: HarborTaskJobsConfig | None) -> SandboxProfileList:
    """The deployment's profiles in name order; none when ``runs.harbor`` is unset (taskset runs are off)."""
    if harbor is None:
        return SandboxProfileList(data=[])
    return SandboxProfileList(
        data=[
            public_profile(name, profile, is_default=name == harbor.default_sandbox_profile)
            for name, profile in sorted(harbor.sandbox_profiles.items())
        ]
    )
