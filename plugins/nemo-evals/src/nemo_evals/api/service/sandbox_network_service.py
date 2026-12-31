# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Preview the network each task of a stored taskset would get under a sandbox profile, before a run.

Nothing here decides a policy: the profile is frozen by submit's ``resolve_sandbox_policy``, each sandbox's
policy comes from Harbor's trial planner, the hosts from the functions the task Job's sandboxes are built
with, and whether a phase may change a sandbox's network from the capability the environment declares.
"""

from collections.abc import Sequence
from urllib.parse import quote

from harbor.models.task.config import NetworkMode, NetworkPolicy, TaskConfig
from nemo_evals.api.fields import TasksetRef, parse_subentity_ref
from nemo_evals.api.sandbox_profile_schemas import (
    NetworkRefusal,
    SandboxNetworkPreview,
    TaskSandbox,
    TaskSandboxNetwork,
)
from nemo_evals.api.service.taskset_run_service import TasksetRunResolutionError
from nemo_evals.config import HarborTaskJobsConfig
from nemo_evals.harbor.remote.network import (
    agent_setup_hosts,
    sandbox_egress_targets,
    task_network_plan,
    trusted_hosts,
)
from nemo_evals.harbor.remote.profile import ResolvedHarborSandboxPolicy, SandboxSelection
from nemo_evals.harbor.remote.sandbox_policy import SandboxPolicyError, resolve_sandbox_policy
from nemo_evals.harbor.resolution import pinned_members, resolve_harbor_members, taskset_revision
from nemo_evals.revisions import RevisionNotFoundError
from nemo_helix_plugin.config import NemoHelixConfig
from nemo_helix_plugin.dependencies import RequestAuthorizer
from nemo_helix_plugin.entities import EntityClient
from nemo_helix_plugin.entity_client import NemoEntityNotFoundError
from nhx_sandbox.harbor_network_policy import network_capabilities, uncovered_allowlist_hosts
from pydantic import ValidationError


class UnknownSandboxProfileError(LookupError):
    """The deployment has no sandbox profile of that name. The route reports it as a 404."""


_SandboxHosts = tuple[list[str], list[str]]
"""A sandbox's allowed hosts and its uncovered allowlist hosts."""


def _describe(policy: NetworkPolicy) -> str:
    """A policy in words: its mode, with the hosts of an allowlist."""
    mode = policy.network_mode.value
    return f"{mode} ({', '.join(policy.allowed_hosts)})" if policy.network_mode == NetworkMode.ALLOWLIST else mode


def _sandbox_label(role: str, steps: Sequence[str]) -> str:
    return f"the {role} sandbox" + (f" of step(s) {', '.join(steps)}" if steps else "")


def task_sandbox_network(
    task: str,
    task_index: int,
    config: TaskConfig,
    policy: ResolvedHarborSandboxPolicy,
    *,
    hosts_cache: dict[tuple[str, tuple[str, ...]], _SandboxHosts] | None = None,
) -> TaskSandboxNetwork:
    """What each sandbox of ``config``'s trials may reach under ``policy``, and why its trials would be refused.

    Args:
        task: The stored task, as workspace/name.
        task_index: Its position in the taskset.
        config: The task's ``task.toml`` config.
        policy: The frozen sandbox profile.
        hosts_cache: Allowed and uncovered hosts by network policy, shared across the tasks of one preview
            so tasks and sandboxes with the same policy are worked out once.
    """
    trusted = trusted_hosts(policy)
    cache = hosts_cache if hosts_cache is not None else {}

    def hosts(network_policy: NetworkPolicy) -> _SandboxHosts:
        key = (network_policy.network_mode.value, tuple(network_policy.allowed_hosts))
        if key not in cache:
            allowed = sandbox_egress_targets(network_policy, trusted, policy.agent_channel)
            uncovered = uncovered_allowlist_hosts(
                network_policy, trusted, allow_extension=policy.allow_task_egress_extension
            )
            cache[key] = (list(dict.fromkeys(allowed)), uncovered)
        return cache[key]

    plan = task_network_plan(config)
    sandboxes: list[TaskSandbox] = []
    refusals: list[NetworkRefusal] = []
    for sandbox in plan.sandboxes:
        allowed, uncovered = hosts(sandbox.policy)
        sandboxes.append(
            TaskSandbox(
                sandbox=sandbox.role,
                steps=list(sandbox.steps),
                network_mode=sandbox.policy.network_mode.value,
                allowed_hosts=allowed,
                uncovered_hosts=uncovered,
            )
        )
        if uncovered:
            refusals.append(
                NetworkRefusal(
                    reason="uncovered_hosts",
                    step=None,
                    role=sandbox.role,
                    detail=(
                        f"{_sandbox_label(sandbox.role, sandbox.steps)} asks for hosts the profile doesn't "
                        f"cover: {', '.join(uncovered)}"
                    ),
                )
            )
    can_change = network_capabilities()["dynamic_network_policy"]
    for change in plan.phase_changes:
        where = f"step {change.step}: " if change.step is not None else ""
        # Harbor checks the hosts a phase asks for before it checks whether the sandbox can change at all,
        # so an override with uncovered hosts fails on those first: both reasons are reported.
        _, uncovered = hosts(change.phase)
        if uncovered:
            refusals.append(
                NetworkRefusal(
                    reason="uncovered_hosts",
                    step=change.step,
                    role=change.role,
                    detail=(
                        f"{where}the {change.role} phase asks for hosts the profile doesn't cover: "
                        f"{', '.join(uncovered)}"
                    ),
                )
            )
        if not can_change:
            refusals.append(
                NetworkRefusal(
                    reason="unsupported_network_change",
                    step=change.step,
                    role=change.role,
                    detail=(
                        f"{where}the {change.role} phase asks for network {_describe(change.phase)}, but the "
                        f"{change.sandbox} sandbox it runs in starts with {_describe(change.baseline)}, and a "
                        "sandbox's network can't change after it starts"
                    ),
                )
            )
    return TaskSandboxNetwork(
        task=task, task_index=task_index, refused=bool(refusals), refusals=refusals, sandboxes=sandboxes
    )


async def preview_sandbox_network(
    *,
    workspace: str,
    profile: str,
    taskset: TasksetRef,
    harbor: HarborTaskJobsConfig | None,
    platform: NemoHelixConfig,
    entity_client: EntityClient,
    authorize: RequestAuthorizer,
) -> SandboxNetworkPreview:
    """Resolve ``taskset`` as the caller and describe each task's network under ``profile``.

    Args:
        workspace: Workspace an unqualified ``taskset`` belongs to.
        profile: Name of an operator sandbox profile.
        taskset: Stored Harbor taskset, optionally with a revision.
        harbor: The deployment's ``runs.harbor`` config; None when Kubernetes taskset runs are off.
        platform: Platform configuration, as submit freezes the profile against.
        entity_client: Reads the taskset and its member tasks.
        authorize: Checks, as the caller, each source before its content is used.

    Raises:
        UnknownSandboxProfileError: The deployment has no such profile.
        TasksetRunResolutionError: Runs are off, the platform can't run the profile, the profile runs on a sandbox
            backend, the taskset or a member is missing, a member isn't a Harbor task, or its task.toml config is
            invalid.
        HTTPException: The caller can't read the taskset or one of its tasks (403).
    """
    if harbor is None:
        raise TasksetRunResolutionError("Kubernetes taskset runs aren't configured in this deployment")
    if profile not in harbor.sandbox_profiles:
        names = ", ".join(sorted(harbor.sandbox_profiles))
        raise UnknownSandboxProfileError(f"unknown sandbox profile {profile!r}; this deployment offers: {names}")
    try:
        policy = resolve_sandbox_policy(harbor, platform, SandboxSelection(profile=profile))
    except SandboxPolicyError as exc:
        raise TasksetRunResolutionError(str(exc)) from exc

    # The preview describes OpenSandbox's rules: how they're verified and the setup window. A backend sets a
    # sandbox's network itself, so its profiles have no egress_verification to report.
    verification = policy.egress_verification
    if verification is None:
        raise TasksetRunResolutionError(
            f"sandbox profile {profile!r} runs on the {policy.backend!r} sandbox backend, and the network preview "
            "covers OpenSandbox profiles only"
        )

    source_workspace, name, _ = parse_subentity_ref(taskset.root, workspace)
    await authorize(
        "GET", f"/apis/evals/v2/workspaces/{quote(source_workspace, safe='')}/tasksets/{quote(name, safe='')}"
    )
    # One read of the taskset gives the pinned revision and its members; every later read is by those refs.
    # A taskset, member or revision deleted meanwhile is the same answer as one that never existed: a 422.
    try:
        revision = await taskset_revision(taskset, entity_client=entity_client, workspace=workspace)
        refs = pinned_members(revision)
        # The entity client reads with service credentials, so every member is checked as the caller before
        # any is read: a member the caller can't see must not show through a resolution error either.
        for ref in refs:
            task_workspace, task_name, _ = parse_subentity_ref(ref.root, workspace)
            await authorize(
                "GET", f"/apis/evals/v2/workspaces/{quote(task_workspace, safe='')}/tasks/{quote(task_name, safe='')}"
            )
        members = await resolve_harbor_members(refs, entity_client=entity_client)
    except (ValueError, NemoEntityNotFoundError, RevisionNotFoundError) as exc:
        raise TasksetRunResolutionError(str(exc)) from exc

    tasks: list[TaskSandboxNetwork] = []
    hosts_cache: dict[tuple[str, tuple[str, ...]], _SandboxHosts] = {}
    for index, member in enumerate(members):
        try:
            config = TaskConfig.model_validate(member.definition.config)
        except ValidationError as exc:
            raise TasksetRunResolutionError(
                f"task {member.entity_name} has an invalid task.toml config: {exc}"
            ) from exc
        tasks.append(task_sandbox_network(member.entity_name, index, config, policy, hosts_cache=hosts_cache))

    return SandboxNetworkPreview(
        profile=policy.profile,
        taskset=f"{source_workspace}/{name}#{revision.content_hash}",
        egress_verification=verification,
        enforced=verification != "off",
        agent_setup_hosts=agent_setup_hosts(policy, agent_preinstalled=False),
        tasks=tasks,
    )
