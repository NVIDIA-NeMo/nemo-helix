# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What a caller may know about the deployment's Harbor sandbox profiles before submitting a run.

A profile's public view is built field by field from the operator's ``HarborSandboxProfileConfig``, so a key
added to that config stays private until it is added here too.
"""

from typing import Annotated, Literal

from nemo_evals.config import HarborSandboxProfileConfig, HarborTaskJobsConfig
from nemo_helix_plugin.schema import NullInSpec
from pydantic import BaseModel, ConfigDict, Field


class SandboxProfile(BaseModel):
    """One sandbox profile a taskset run may name as `execution.sandbox.profile`: the rules the operator configured.

    A task's own network policy (`task.toml`) can narrow what its sandbox reaches further, never widen it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(description="The name to pass as execution.sandbox.profile (`--sandbox-profile`).")
    is_default: bool = Field(description="True for the one profile a run gets when it names none.")
    egress_allow: list[str] = Field(
        description=(
            "Configured egress rule: the hostnames, IPs or CIDRs the sandbox of a public task is allowed to "
            "reach, with everything else denied. An allowlist task is allowed its own hosts instead, and every "
            "one of them must be covered by an entry here or the trial fails; the agent_channel hosts are "
            "added on top. How far the rules are checked on each sandbox is egress_verification."
        )
    )
    agent_channel: list[str] = Field(
        description=(
            "Configured egress rule: hosts the sandbox of a no-network or allowlist task is also allowed to "
            "reach, so an agent in the sandbox can call its model. Empty leaves no-network tasks no host."
        )
    )
    egress_verification: Literal["strict", "default_action", "off"] = Field(
        description=(
            "How egress_allow and agent_channel are checked on each sandbox after it is created. With strict "
            "and default_action the sandbox's egress policy is read back, and the trial fails if it can't be "
            "read or its default isn't deny. strict also fails the trial if a requested rule is missing or "
            "the sandbox allows a host that wasn't requested; an extra deny rule is accepted. default_action "
            "only logs those two differences. off: nothing is read back, for a cluster whose sandboxes can't "
            "enforce the policy; the hosts are then not enforced, and a sandbox reaches whatever the "
            "cluster's network lets it."
        )
    )
    max_cpus: Annotated[int | None, NullInSpec()] = Field(
        description="Most CPUs a sandbox may ask for; null means no ceiling."
    )
    max_memory_mb: Annotated[int | None, NullInSpec()] = Field(
        description="Most memory, in MB, a sandbox may ask for; null means no ceiling."
    )
    max_storage_mb: Annotated[int | None, NullInSpec()] = Field(
        description=(
            "Most storage, in MB, a run may request for a sandbox (execution.sandbox.storage_mb): the lower of "
            "the profile's storage ceiling and its enforced disk cap, as submit checks it. null means no ceiling."
        )
    )


class SandboxProfileList(BaseModel):
    """Every sandbox profile the deployment offers, by name; empty when Kubernetes taskset runs are off."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    data: list[SandboxProfile]


def public_profile(name: str, profile: HarborSandboxProfileConfig, *, is_default: bool) -> SandboxProfile:
    """``profile``'s public view. Every field is named here: nothing else of the config is copied."""
    storage_ceilings = [limit for _, limit in profile.storage_request_ceilings()]
    return SandboxProfile(
        name=name,
        is_default=is_default,
        egress_allow=list(profile.egress_allow),
        agent_channel=list(profile.agent_channel),
        egress_verification=profile.egress_verification,
        max_cpus=profile.max_cpus,
        max_memory_mb=profile.max_memory_mb,
        max_storage_mb=min(storage_ceilings, default=None),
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
