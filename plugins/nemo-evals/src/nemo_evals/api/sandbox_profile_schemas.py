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


class HarborSandboxProfile(BaseModel):
    """One sandbox profile a taskset run may name as `execution.sandbox.profile`: the rules the operator configured.

    A task's own network policy (`task.toml`) can narrow what its sandbox reaches further, never widen it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(description="The name to pass as execution.sandbox.profile (`--sandbox-profile`).")
    is_default: bool = Field(description="True for the one profile a run gets when it names none.")
    restricted: bool = Field(
        description=(
            "True when the operator limits who may use the profile: submitting with it needs the permission "
            "evaluator.sandbox-profiles.restricted.admin in the run's workspace, which the workspace Admin role "
            "and the EvalsRestrictedSandbox role grant."
        )
    )
    can_use: bool = Field(
        description=(
            "Whether the caller passes this profile's access check in this workspace, the check submit runs: "
            "always true for a profile that isn't restricted, and for a restricted one true only when the caller "
            "holds the permission. It answers for the profile only: submitting a run also needs the permission "
            "to create taskset runs. With authentication off no restricted profile can be used."
        )
    )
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
    agent_setup_egress: list[str] = Field(
        description=(
            "Configured egress rule: hosts opened in the sandbox only while the agent installs itself, such as "
            "package registries, in any network mode, and removed before the agent runs. They aren't opened "
            "when the agent is already installed on the task's image, or when egress_verification is off."
        )
    )
    egress_verification: Literal["strict", "default_action", "off"] = Field(
        description=(
            "How the egress rules are checked on each sandbox after it is created. With strict "
            "and default_action the sandbox's egress policy is read back, and the trial fails if it can't be "
            "read or its default isn't deny. strict also fails the trial if a requested rule is missing or "
            "the sandbox allows a host that wasn't requested; an extra deny rule is accepted. default_action "
            "only logs those two differences. off: the rules are still sent to the sandbox, but its "
            "policy is never read back, so nothing confirms the sandbox enforces them; it is for a cluster "
            "whose sandboxes can't run the egress sidecar. Treat such a profile's rules as unenforced."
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
    max_gpus: int = Field(
        description="Most GPUs a task's sandbox may ask for (task.toml gpus); 0 means the profile refuses GPU tasks."
    )
    gpu_types: list[str] = Field(
        description=(
            "GPU types the profile's sandboxes get, as tasks name them in gpu_types. A task that accepts only "
            "other types is refused; a task that names no type accepts any."
        )
    )
    max_sandbox_lifetime_s: int = Field(
        description="Longest a sandbox lives, in seconds; it is deleted after that, whatever is still running in it."
    )


class HarborSandboxProfileList(BaseModel):
    """Every sandbox profile the deployment offers, by name; empty when Kubernetes taskset runs are off."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    data: list[HarborSandboxProfile]


def public_profile(
    name: str, profile: HarborSandboxProfileConfig, *, is_default: bool, can_use_restricted: bool = False
) -> HarborSandboxProfile:
    """``profile``'s public view. Every field is named here: nothing else of the config is copied.

    ``can_use_restricted`` is whether the caller holds the restricted-profile permission; it only matters
    for a restricted profile.
    """
    storage_ceilings = [limit for _, limit in profile.storage_request_ceilings()]
    return HarborSandboxProfile(
        name=name,
        is_default=is_default,
        restricted=profile.restricted,
        can_use=can_use_restricted or not profile.restricted,
        egress_allow=list(profile.egress_allow),
        agent_channel=list(profile.agent_channel),
        agent_setup_egress=list(profile.agent_setup_egress),
        egress_verification=profile.egress_verification,
        max_cpus=profile.max_cpus,
        max_memory_mb=profile.max_memory_mb,
        max_storage_mb=min(storage_ceilings, default=None),
        max_gpus=profile.max_gpus,
        gpu_types=list(profile.gpu_types),
        max_sandbox_lifetime_s=profile.max_sandbox_lifetime_s,
    )


def list_public_profiles(
    harbor: HarborTaskJobsConfig | None, *, can_use_restricted: bool = False
) -> HarborSandboxProfileList:
    """The deployment's profiles in name order; none when ``runs.harbor`` is unset (taskset runs are off).

    ``can_use_restricted`` is whether the caller may use restricted profiles; by default they are listed
    with ``can_use`` false.
    """
    if harbor is None:
        return HarborSandboxProfileList(data=[])
    return HarborSandboxProfileList(
        data=[
            public_profile(
                name,
                profile,
                is_default=name == harbor.default_sandbox_profile,
                can_use_restricted=can_use_restricted,
            )
            for name, profile in sorted(harbor.sandbox_profiles.items())
        ]
    )


class TaskPhaseNetwork(BaseModel):
    """What one phase of a task's trial may reach under the profile."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    step: Annotated[str | None, NullInSpec()] = Field(description="The task step, for a multi-step task; else null.")
    phase: Literal["environment", "agent", "verifier_environment", "verifier"] = Field(
        description=(
            "environment: the policy the agent's sandbox is created with, which also holds during agent setup. "
            "agent: while the agent runs. verifier_environment: the policy a separate verifier sandbox is created "
            "with; absent when the verifier shares the agent's sandbox. verifier: while the verifier runs, in the "
            "agent's sandbox or its own."
        )
    )
    network_mode: Literal["public", "allowlist", "no-network"] = Field(
        description="The network mode task.toml gives this phase."
    )
    allowed_hosts: list[str] = Field(
        description=(
            "The hosts the sandbox is allowed to reach in this phase, with everything else denied: the profile's "
            "egress_allow for a public task, the task's own hosts plus the profile's agent_channel for an "
            "allowlist task, and the agent_channel alone for a no-network task. Empty means no host."
        )
    )
    uncovered_hosts: list[str] = Field(
        description=(
            "Hosts an allowlist task asks for that no egress_allow entry of the profile covers. Any entry here "
            "fails the trial: a task may narrow the profile's hosts, never extend them."
        )
    )


class TaskSandboxNetwork(BaseModel):
    """The network one task of the taskset gets under the profile."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task: str = Field(description="The stored task, as workspace/name.")
    task_index: int = Field(description="The task's position in the taskset, as a run numbers its tasks.")
    refused: bool = Field(description="True when some phase has uncovered_hosts, so the task's trials would fail.")
    phases: list[TaskPhaseNetwork] = Field(description="Each phase of the trial, per step, in the order it runs.")


class SandboxNetworkPreview(BaseModel):
    """The network each task of a taskset would get under one sandbox profile, as the deployment is configured now.

    Host names only: the policy a sandbox is sent also denies private address ranges, which depends on DNS
    answers inside the task Job and isn't reproduced here.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: str = Field(description="The sandbox profile the preview is for.")
    taskset: str = Field(description="The taskset revision previewed, pinned as workspace/name#digest.")
    egress_verification: Literal["strict", "default_action", "off"] = Field(
        description="How the profile's rules are checked on each sandbox; see the profile listing."
    )
    enforced: bool = Field(
        description=(
            "False when egress_verification is off: the rules are sent to each sandbox but never read back, so "
            "nothing confirms the hosts listed here are the only ones reachable."
        )
    )
    agent_setup_hosts: list[str] = Field(
        description=(
            "Hosts opened on top of a phase's allowed_hosts only while the agent installs itself, then removed. "
            "Empty when the profile configures none or egress_verification is off. They also aren't opened in a "
            "trial that runs on its agent layer, where the agent is already installed."
        )
    )
    tasks: list[TaskSandboxNetwork] = Field(description="Every task of the taskset, in taskset order.")
