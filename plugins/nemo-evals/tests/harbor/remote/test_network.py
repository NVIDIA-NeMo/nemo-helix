# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""How a sandbox profile and a task's own network policy combine into the hosts a sandbox may reach."""

import pytest
from harbor.models.task.config import NetworkMode, NetworkPolicy, TaskConfig
from nemo_evals.harbor.remote.network import (
    agent_setup_hosts,
    sandbox_egress_targets,
    task_network_plan,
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


VERIFIER_ENV = {"network_mode": "allowlist", "allowed_hosts": ["pypi.org"]}


def sandboxes(task: dict) -> list[tuple[str, tuple[str, ...], str]]:
    plan = task_network_plan(TaskConfig.model_validate(task))
    return [(sandbox.role, sandbox.steps, sandbox.policy.network_mode.value) for sandbox in plan.sandboxes]


def changes(task: dict) -> list[tuple[str | None, str, str, str, str]]:
    plan = task_network_plan(TaskConfig.model_validate(task))
    return [
        (change.step, change.role, change.sandbox, change.phase.network_mode.value, change.baseline.network_mode.value)
        for change in plan.phase_changes
    ]


def test_a_task_that_sets_nothing_has_one_public_agent_sandbox_and_no_change():
    assert sandboxes({}) == [("agent", (), "public")]
    assert changes({}) == []


def test_the_environment_policy_is_the_agent_sandboxes():
    task = {"environment": {"network_mode": "allowlist", "allowed_hosts": ["pypi.org"]}}
    plan = task_network_plan(TaskConfig.model_validate(task))
    (sandbox,) = plan.sandboxes
    assert (sandbox.role, sandbox.policy.network_mode, sandbox.policy.allowed_hosts) == (
        "agent",
        NetworkMode.ALLOWLIST,
        ["pypi.org"],
    )
    assert plan.phase_changes == ()


def test_an_agent_phase_override_is_a_change_to_the_agent_sandbox():
    task = {"agent": {"network_mode": "no-network"}}
    assert sandboxes(task) == [("agent", (), "public")]
    assert changes(task) == [(None, "agent", "agent", "no-network", "public")]


def test_a_shared_verifiers_override_is_a_change_to_the_agent_sandbox():
    task = {"verifier": {"network_mode": "no-network"}}
    assert sandboxes(task) == [("agent", (), "public")]
    assert changes(task) == [(None, "verifier", "agent", "no-network", "public")]


def test_a_separate_verifier_gets_its_own_sandbox_with_its_own_baseline():
    """A verifier baseline that differs from the agent's is two sandboxes, not a change to either."""
    task = {"verifier": {"environment": VERIFIER_ENV}}
    plan = task_network_plan(TaskConfig.model_validate(task))
    assert sandboxes(task) == [("agent", (), "public"), ("verifier", (), "allowlist")]
    assert plan.sandboxes[1].policy.allowed_hosts == ["pypi.org"]
    assert plan.phase_changes == ()


def test_a_separate_verifiers_override_is_a_change_to_its_own_sandbox():
    task = {"verifier": {"network_mode": "no-network", "environment": VERIFIER_ENV}}
    assert sandboxes(task) == [("agent", (), "public"), ("verifier", (), "allowlist")]
    assert changes(task) == [(None, "verifier", "verifier", "no-network", "allowlist")]


def test_every_step_is_checked_and_a_change_names_its_step():
    task = {"steps": [{"name": "build"}, {"name": "solve", "agent": {"network_mode": "no-network"}}]}
    assert sandboxes(task) == [("agent", (), "public")]
    assert changes(task) == [("solve", "agent", "agent", "no-network", "public")]


def test_steps_whose_verifier_sandboxes_start_alike_share_an_entry_that_names_them_all():
    other = {"network_mode": "no-network"}
    task = {
        "steps": [
            {"name": "build", "verifier": {"environment": VERIFIER_ENV}},
            {"name": "solve", "verifier": {"environment": VERIFIER_ENV}},
            {"name": "report", "verifier": {"environment": other}},
            {"name": "notes"},
        ]
    }
    assert sandboxes(task) == [
        ("agent", (), "public"),
        ("verifier", ("build", "solve"), "allowlist"),
        ("verifier", ("report",), "no-network"),
    ]
    assert changes(task) == []
