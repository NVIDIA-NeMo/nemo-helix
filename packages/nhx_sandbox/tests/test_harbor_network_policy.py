# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Which hosts a task's network policy allows, given the operator's trusted hosts."""

import pytest
from harbor.environments.capabilities import EnvironmentCapabilities
from harbor.models.task.config import NetworkMode, NetworkPolicy
from nhx_sandbox.harbor_network_policy import egress_targets, network_capabilities, uncovered_allowlist_hosts

TRUSTED = ("api.svc", "*.wikipedia.org", "10.0.0.0/8")


def allowlist(*hosts: str) -> NetworkPolicy:
    return NetworkPolicy(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=list(hosts))


def test_a_public_policy_gets_the_trusted_hosts():
    assert egress_targets(NetworkPolicy(), TRUSTED) == TRUSTED


def test_an_allowlist_policy_gets_its_own_hosts_only():
    assert egress_targets(allowlist("en.wikipedia.org", "api.svc"), TRUSTED) == ("en.wikipedia.org", "api.svc")


def test_a_no_network_policy_gets_no_host():
    assert egress_targets(NetworkPolicy(network_mode=NetworkMode.NO_NETWORK), TRUSTED) == ()


@pytest.mark.parametrize(
    "hosts,uncovered",
    [
        (("api.svc",), []),
        (("en.wikipedia.org", "10.1.2.3"), []),
        # A wildcard covers subdomains, not the bare domain.
        (("wikipedia.org",), ["wikipedia.org"]),
        (("pypi.org", "api.svc", "example.com"), ["example.com", "pypi.org"]),
    ],
)
def test_allowlist_hosts_outside_the_trusted_hosts_are_reported_sorted(hosts, uncovered):
    assert uncovered_allowlist_hosts(allowlist(*hosts), TRUSTED) == uncovered


@pytest.mark.parametrize("mode", [NetworkMode.PUBLIC, NetworkMode.NO_NETWORK])
def test_only_an_allowlist_policy_can_have_uncovered_hosts(mode):
    assert uncovered_allowlist_hosts(NetworkPolicy(network_mode=mode), ()) == []


def test_an_operator_may_let_a_task_extend_the_trusted_hosts():
    asked = allowlist("pypi.org", "*.wikipedia.org")
    assert uncovered_allowlist_hosts(asked, TRUSTED) == ["pypi.org"]
    assert uncovered_allowlist_hosts(asked, TRUSTED, allow_extension=True) == []
    # The sandbox still gets only the task's own hosts: extension refuses nothing, and adds no operator host.
    assert egress_targets(asked, TRUSTED) == ("pypi.org", "*.wikipedia.org")


def test_the_declared_network_capabilities_rule_out_changing_a_sandboxes_network():
    """Harbor refuses a phase policy that differs from its sandbox's baseline unless this is declared True."""
    declared = network_capabilities()
    assert declared["dynamic_network_policy"] is False
    assert declared["network_allowlist"] is True and declared["disable_internet"] is True
    # Every name the installed Harbor defines is a real capability field.
    known = {name: value for name, value in declared.items() if name in EnvironmentCapabilities.model_fields}
    assert EnvironmentCapabilities(**known).dynamic_network_policy is False
