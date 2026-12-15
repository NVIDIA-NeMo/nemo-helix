# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""How a run's sandbox profile and a task's own network policy combine into the hosts a sandbox may reach.

Pure functions of the frozen profile and ``task.toml``. The dispatcher and the OpenSandbox environment build
every sandbox's egress from them, and the network preview describes a task with the same ones.

The preview stops at host names. The policy a sandbox is sent also carries deny rules for private address
ranges, computed from DNS answers in the task Job's pod, which nothing outside that pod can reproduce.
"""

from collections.abc import Sequence
from typing import Literal

from harbor.models.task.config import NetworkMode, NetworkPolicy, StepConfig, TaskConfig
from harbor.models.task.verifier_mode import resolve_step_verifier_mode, resolve_task_verifier_mode
from harbor.models.trial.config import AgentConfig as TrialAgentConfig
from harbor.models.trial.config import EnvironmentConfig as TrialEnvironmentConfig
from harbor.trial.network_policy import resolve_trial_network_plan
from nemo_evals.harbor.remote.profile import ResolvedHarborSandboxPolicy
from nhx_sandbox.harbor_network_policy import egress_targets
from pydantic import BaseModel, ConfigDict

SandboxRole = Literal["agent", "verifier"]


def trusted_hosts(policy: ResolvedHarborSandboxPolicy) -> list[str]:
    """The operator's hosts: what a public task's sandbox reaches, and what an allowlist task's hosts must be covered by."""
    return [*policy.egress_allow, *policy.request_egress_allow]


def agent_setup_hosts(policy: ResolvedHarborSandboxPolicy, *, agent_preinstalled: bool) -> list[str]:
    """The hosts opened while the agent installs itself; none when nothing is installed or nothing can open them.

    A trial on its agent layer finds the agent installed, so its setup reaches no setup host. With
    ``egress_verification`` off the sandbox has no policy to open them in.
    """
    if agent_preinstalled or policy.egress_verification == "off":
        return []
    return list(policy.agent_setup_egress)


def sandbox_egress_targets(
    network_policy: NetworkPolicy, trusted: Sequence[str], agent_channel: Sequence[str]
) -> tuple[str, ...]:
    """The hosts a sandbox under ``network_policy`` is allowed.

    A public task gets the trusted hosts. A no-network task gets the agent channel only, and an allowlist task
    its own hosts plus the agent channel, so an agent in the sandbox can still call its model.
    """
    if network_policy.network_mode == NetworkMode.PUBLIC or not agent_channel:
        return egress_targets(network_policy, trusted)
    task_hosts = network_policy.allowed_hosts if network_policy.network_mode == NetworkMode.ALLOWLIST else ()
    return (*task_hosts, *agent_channel)


class SandboxNetworkPolicy(BaseModel):
    """The network policy one sandbox of a task's trials is created with, before the sandbox profile is applied.

    Attributes:
        role: ``agent`` for the sandbox the agent runs in, ``verifier`` for a verifier's own sandbox.
        steps: The steps whose verifier gets a sandbox with this policy, for a multi-step task; empty for
            the agent sandbox, which every step shares, and for a task without steps.
        policy: The policy the sandbox starts with and keeps.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: SandboxRole
    steps: tuple[str, ...] = ()
    policy: NetworkPolicy


class PhaseNetworkChange(BaseModel):
    """A phase whose ``task.toml`` policy differs from the policy the sandbox it runs in was created with.

    Attributes:
        step: The step that sets it, for a multi-step task.
        role: Whose phase it is: the agent's run or the verifier's.
        sandbox: The sandbox the phase runs in; a verifier runs in the agent's unless it has its own.
        phase: The policy the phase asks for.
        baseline: The policy that sandbox starts with.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    step: str | None
    role: SandboxRole
    sandbox: SandboxRole
    phase: NetworkPolicy
    baseline: NetworkPolicy


class TaskNetworkPlan(BaseModel):
    """The sandboxes a task's trials create, and the phases that ask a sandbox to change its network."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sandboxes: tuple[SandboxNetworkPolicy, ...]
    phase_changes: tuple[PhaseNetworkChange, ...]


def task_network_plan(task: TaskConfig) -> TaskNetworkPlan:
    """One network policy per sandbox of a task's trials, with every phase that asks for a different one.

    Resolved by Harbor's own trial planner with no run-level host additions, as task Jobs run it, over
    every step of a multi-step task.

    - The agent sandbox comes first. Its policy is the task's ``[environment]`` baseline, which every step
      shares and which also holds during agent setup.
    - A verifier with its own environment gets its own sandbox, whose baseline may differ from the agent's.
      Steps whose verifier sandboxes start with the same policy share one entry that names them all.
    - A phase change is compared the way Harbor's trial does: the agent phase against the agent sandbox's
      baseline, and the verifier phase against the baseline of the sandbox it runs in. An environment that
      can't change a sandbox's network after it starts refuses a trial with any.
    """
    steps: Sequence[StepConfig | None] = task.steps or [None]
    agent_baseline: NetworkPolicy | None = None
    verifier_steps: dict[tuple[str, tuple[str, ...]], tuple[NetworkPolicy, list[str]]] = {}
    changes: list[PhaseNetworkChange] = []
    for step in steps:
        mode = resolve_step_verifier_mode(task, step) if step is not None else resolve_task_verifier_mode(task)
        plan = resolve_trial_network_plan(task, TrialAgentConfig(), TrialEnvironmentConfig(), step, verifier_mode=mode)
        name = step.name if step is not None else None
        agent_baseline = plan.agent_env_baseline
        if plan.agent_phase != plan.agent_env_baseline:
            changes.append(
                PhaseNetworkChange(
                    step=name, role="agent", sandbox="agent", phase=plan.agent_phase, baseline=plan.agent_env_baseline
                )
            )
        if plan.verifier_phase != plan.verifier_phase_baseline:
            changes.append(
                PhaseNetworkChange(
                    step=name,
                    role="verifier",
                    sandbox="agent" if plan.verifier_env_baseline is None else "verifier",
                    phase=plan.verifier_phase,
                    baseline=plan.verifier_phase_baseline,
                )
            )
        if plan.verifier_env_baseline is not None:
            baseline = plan.verifier_env_baseline
            key = (baseline.network_mode.value, tuple(baseline.allowed_hosts))
            verifier_steps.setdefault(key, (baseline, []))[1].extend([name] if name is not None else [])
    if agent_baseline is None:
        raise ValueError("a task has at least one trial plan")
    sandboxes = [SandboxNetworkPolicy(role="agent", policy=agent_baseline)]
    sandboxes += [
        SandboxNetworkPolicy(role="verifier", steps=tuple(names), policy=baseline)
        for baseline, names in verifier_steps.values()
    ]
    return TaskNetworkPlan(sandboxes=tuple(sandboxes), phase_changes=tuple(changes))
