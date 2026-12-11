# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""How a sandbox profile and a task's own network policy combine into the hosts a sandbox may reach."""

import pytest
from harbor.models.task.config import NetworkMode, NetworkPolicy, TaskConfig
from nemo_evals.harbor.remote.network import (
    agent_setup_hosts,
    sandbox_egress_targets,
    task_network_phases,
    trusted_hosts,
)

TRUSTED = ("api.svc", "*.wikipedia.org")
CHANNEL = ("api.svc",)
NO_NETWORK = NetworkPolicy(network_mode=NetworkMode.NO_NETWORK)
ALLOWLIST = NetworkPolicy(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=["en.wikipedia.org"])


def test_a_public_task_gets_the_profiles_hosts_and_no_channel_on_top():
    assert sandbox_egress_targets(NetworkPolicy(), TRUSTED, ("gateway.svc",)) == TRUSTED


def test_a_no_network_task_gets_the_agent_channel_only():
    assert sandbox_egress_targets(NO_NETWORK, TRUSTED, CHANNEL) == CHANNEL
    assert sandbox_egress_targets(NO_NETWORK, TRUSTED, ()) == ()


def test_an_allowlist_task_gets_its_own_hosts_plus_the_agent_channel():
    assert sandbox_egress_targets(ALLOWLIST, TRUSTED, CHANNEL) == ("en.wikipedia.org", "api.svc")
    assert sandbox_egress_targets(ALLOWLIST, TRUSTED, ()) == ("en.wikipedia.org",)


def test_trusted_hosts_are_the_profiles_egress_allow(sandbox_policy):
    assert trusted_hosts(sandbox_policy) == ["igw.svc.cluster.local"]


@pytest.mark.parametrize(
    "verification,preinstalled,hosts",
    [
        ("strict", False, ["pypi.org"]),
        ("default_action", False, ["pypi.org"]),
        # Installed on the agent layer: setup reaches nothing.
        ("strict", True, []),
        # No policy to open them in.
        ("off", False, []),
    ],
)
def test_setup_hosts_open_only_for_an_install_the_sandbox_can_open_them_for(
    sandbox_policy, verification, preinstalled, hosts
):
    policy = sandbox_policy.model_copy(
        update={"agent_setup_egress": ("pypi.org",), "egress_verification": verification}
    )
    assert agent_setup_hosts(policy, agent_preinstalled=preinstalled) == hosts


def modes(task: dict) -> list[tuple[str | None, str, str]]:
    return [
        (phase.step, phase.phase, phase.policy.network_mode.value)
        for phase in task_network_phases(TaskConfig.model_validate(task))
    ]


def test_a_task_that_sets_nothing_is_public_in_every_phase():
    assert modes({}) == [(None, "environment", "public"), (None, "agent", "public"), (None, "verifier", "public")]


def test_the_environment_mode_is_the_baseline_of_every_phase():
    task = {"environment": {"network_mode": "allowlist", "allowed_hosts": ["pypi.org"]}}
    phases = task_network_phases(TaskConfig.model_validate(task))
    assert [phase.policy.network_mode for phase in phases] == [NetworkMode.ALLOWLIST] * 3
    assert all(phase.policy.allowed_hosts == ["pypi.org"] for phase in phases)


def test_an_agent_phase_override_changes_the_agent_run_only():
    assert modes({"agent": {"network_mode": "no-network"}}) == [
        (None, "environment", "public"),
        (None, "agent", "no-network"),
        (None, "verifier", "public"),
    ]


def test_each_step_has_its_own_phases():
    task = {"steps": [{"name": "build"}, {"name": "solve", "agent": {"network_mode": "no-network"}}]}
    assert modes(task) == [
        ("build", "environment", "public"),
        ("build", "agent", "public"),
        ("build", "verifier", "public"),
        ("solve", "environment", "public"),
        ("solve", "agent", "no-network"),
        ("solve", "verifier", "public"),
    ]


def test_a_separate_verifier_adds_the_policy_its_sandbox_starts_with():
    """Harbor checks the verifier sandbox's startup policy even when the verifier phase closes the network."""
    verifier = {
        "network_mode": "no-network",
        "environment": {"network_mode": "allowlist", "allowed_hosts": ["pypi.org"]},
    }
    phases = task_network_phases(TaskConfig.model_validate({"verifier": verifier}))
    assert [(phase.phase, phase.policy.network_mode.value) for phase in phases] == [
        ("environment", "public"),
        ("agent", "public"),
        ("verifier_environment", "allowlist"),
        ("verifier", "no-network"),
    ]
    assert phases[2].policy.allowed_hosts == ["pypi.org"]
