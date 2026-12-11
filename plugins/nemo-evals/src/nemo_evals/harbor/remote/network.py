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

NetworkPhase = Literal["environment", "agent", "verifier_environment", "verifier"]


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


class PhaseNetworkPolicy(BaseModel):
    """The network policy ``task.toml`` gives one phase of a trial, before the sandbox profile is applied."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    step: str | None
    phase: NetworkPhase
    policy: NetworkPolicy


def task_network_phases(task: TaskConfig) -> list[PhaseNetworkPolicy]:
    """Every network policy a task's trial runs under, in order: per step, sandbox start, agent run, verifier.

    ``environment`` is the policy the agent sandbox is created with, which also holds during agent setup.
    ``verifier_environment`` is the policy a separate verifier sandbox is created with; a verifier that
    shares the agent sandbox has none. ``verifier`` is the policy while the verifier runs, in the agent
    sandbox or in its own. Resolved by Harbor's own trial planner with no run-level host additions, as task
    Jobs run it.
    """
    phases: list[PhaseNetworkPolicy] = []
    steps: Sequence[StepConfig | None] = task.steps or [None]
    for step in steps:
        mode = resolve_step_verifier_mode(task, step) if step is not None else resolve_task_verifier_mode(task)
        plan = resolve_trial_network_plan(task, TrialAgentConfig(), TrialEnvironmentConfig(), step, verifier_mode=mode)
        name = step.name if step is not None else None
        phases += [
            PhaseNetworkPolicy(step=name, phase="environment", policy=plan.agent_env_baseline),
            PhaseNetworkPolicy(step=name, phase="agent", policy=plan.agent_phase),
        ]
        if plan.verifier_env_baseline is not None:
            # Harbor validates this policy when it starts the verifier's sandbox, whatever the verifier phase sets.
            phases.append(
                PhaseNetworkPolicy(step=name, phase="verifier_environment", policy=plan.verifier_env_baseline)
            )
        phases.append(PhaseNetworkPolicy(step=name, phase="verifier", policy=plan.verifier_phase))
    return phases
