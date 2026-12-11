# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Preview the network each task of a stored taskset would get under a sandbox profile, before a run.

Nothing here decides a policy: the profile is frozen by submit's ``resolve_sandbox_policy``, the phases come
from Harbor's trial planner, and the hosts from the functions the task Job's sandboxes are built with.
"""

from urllib.parse import quote

from harbor.models.task.config import TaskConfig
from nemo_evals.api.fields import TasksetRef, parse_subentity_ref
from nemo_evals.api.sandbox_profile_schemas import SandboxNetworkPreview, TaskPhaseNetwork, TaskSandboxNetwork
from nemo_evals.api.service.taskset_run_service import TasksetRunResolutionError, pin_taskset_ref
from nemo_evals.config import HarborTaskJobsConfig
from nemo_evals.harbor.remote.network import (
    agent_setup_hosts,
    sandbox_egress_targets,
    task_network_phases,
    trusted_hosts,
)
from nemo_evals.harbor.remote.profile import ResolvedHarborSandboxPolicy, SandboxSelection
from nemo_evals.harbor.remote.sandbox_policy import SandboxPolicyError, resolve_sandbox_policy
from nemo_evals.harbor.resolution import resolve_harbor_taskset, taskset_member_refs
from nemo_evals.revisions import RevisionNotFoundError
from nemo_helix_plugin.config import NemoHelixConfig
from nemo_helix_plugin.dependencies import RequestAuthorizer
from nemo_helix_plugin.entities import EntityClient
from nemo_helix_plugin.entity_client import NemoEntityNotFoundError
from nhx_sandbox.harbor_network_policy import uncovered_allowlist_hosts
from pydantic import ValidationError


class UnknownSandboxProfileError(LookupError):
    """The deployment has no sandbox profile of that name. The route reports it as a 404."""


def task_sandbox_network(
    task: str, task_index: int, config: TaskConfig, policy: ResolvedHarborSandboxPolicy
) -> TaskSandboxNetwork:
    """What each phase of ``config``'s trial may reach under ``policy``, and whether its trials would be refused."""
    trusted = trusted_hosts(policy)
    phases = [
        TaskPhaseNetwork(
            step=phase.step,
            phase=phase.phase,
            network_mode=phase.policy.network_mode.value,
            allowed_hosts=list(dict.fromkeys(sandbox_egress_targets(phase.policy, trusted, policy.agent_channel))),
            uncovered_hosts=uncovered_allowlist_hosts(phase.policy, trusted),
        )
        for phase in task_network_phases(config)
    ]
    return TaskSandboxNetwork(
        task=task, task_index=task_index, refused=any(phase.uncovered_hosts for phase in phases), phases=phases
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
        TasksetRunResolutionError: Runs are off, the platform can't run the profile, the taskset or a member
            is missing, a member isn't a Harbor task, or its task.toml config is invalid.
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

    source_workspace, name, _ = parse_subentity_ref(taskset.root, workspace)
    await authorize(
        "GET", f"/apis/evals/v2/workspaces/{quote(source_workspace, safe='')}/tasksets/{quote(name, safe='')}"
    )
    pinned = await pin_taskset_ref(entity_client, taskset, workspace)
    try:
        refs = await taskset_member_refs(pinned, entity_client=entity_client, workspace=workspace)
    except ValueError as exc:
        raise TasksetRunResolutionError(str(exc)) from exc
    # The entity client reads with service credentials, so every member is checked as the caller before any
    # is read: a member the caller can't see must not show through a resolution error either.
    for ref in refs:
        task_workspace, task_name, _ = parse_subentity_ref(ref.root, workspace)
        await authorize(
            "GET", f"/apis/evals/v2/workspaces/{quote(task_workspace, safe='')}/tasks/{quote(task_name, safe='')}"
        )
    try:
        members = await resolve_harbor_taskset(pinned, entity_client=entity_client, workspace=workspace)
    except (ValueError, NemoEntityNotFoundError, RevisionNotFoundError) as exc:
        raise TasksetRunResolutionError(str(exc)) from exc

    tasks: list[TaskSandboxNetwork] = []
    for index, member in enumerate(members):
        try:
            config = TaskConfig.model_validate(member.definition.config)
        except ValidationError as exc:
            raise TasksetRunResolutionError(
                f"task {member.entity_name} has an invalid task.toml config: {exc}"
            ) from exc
        tasks.append(task_sandbox_network(member.entity_name, index, config, policy))

    return SandboxNetworkPreview(
        profile=policy.profile,
        taskset=pinned.root,
        egress_verification=policy.egress_verification,
        enforced=policy.egress_verification != "off",
        agent_setup_hosts=agent_setup_hosts(policy, agent_preinstalled=False),
        tasks=tasks,
    )
