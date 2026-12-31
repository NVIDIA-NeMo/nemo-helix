# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Which hosts a Harbor task's network policy lets its sandbox reach, given the hosts an operator trusts.

Pure functions of a task's ``NetworkPolicy`` and the operator's host list: no sandbox, no DNS. The OpenSandbox
environment builds each sandbox's egress policy from them, and callers that only describe a policy, such as
a preview before a run, use the same ones, so a description can't drift from what trials get.
"""

from collections.abc import Sequence

from harbor.models.task.config import NetworkMode, NetworkPolicy
from nhx_sandbox.opensandbox_policy import egress_target_covers


def network_capabilities() -> dict[str, bool]:
    """The network capabilities the OpenSandbox environment declares to Harbor, by capability field name.

    A pure declaration, so a caller without an environment reads the same one the environment advertises.
    ``dynamic_network_policy`` is False: a sandbox's egress policy is set when it is created and can't be
    replaced afterwards, so Harbor refuses a trial whose agent or verifier phase asks for a different
    policy than its sandbox started with.
    """
    return {
        "disable_internet": True,
        "network_allowlist": True,
        "network_allowlist_hostnames": True,
        "network_allowlist_wildcard_hostnames": True,
        "network_allowlist_ipv4_addresses": True,
        "network_allowlist_ipv6_addresses": True,
        "network_allowlist_ipv4_cidrs": True,
        "network_allowlist_ipv6_cidrs": True,
        "dynamic_network_policy": False,
    }


def uncovered_allowlist_hosts(
    policy: NetworkPolicy, trusted_hosts: Sequence[str], *, allow_extension: bool = False
) -> list[str]:
    """The hosts an ``allowlist`` policy asks for that no trusted host covers, sorted; empty in any other mode.

    A task may narrow the trusted hosts but not extend them, so a sandbox whose policy has any is refused. With
    ``allow_extension`` (the operator's ``allow_task_egress_extension``) a task may extend them: none is uncovered.
    """
    if allow_extension or policy.network_mode != NetworkMode.ALLOWLIST:
        return []
    return sorted(
        host
        for host in policy.allowed_hosts
        if not any(egress_target_covers(trusted, host) for trusted in trusted_hosts)
    )


def egress_targets(policy: NetworkPolicy, trusted_hosts: Sequence[str]) -> tuple[str, ...]:
    """The hosts the policy allows: none for ``no-network``, the task's own for ``allowlist``, else the trusted hosts."""
    if policy.network_mode == NetworkMode.NO_NETWORK:
        return ()
    if policy.network_mode == NetworkMode.ALLOWLIST:
        return tuple(policy.allowed_hosts)
    return tuple(trusted_hosts)
