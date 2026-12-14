# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""List the sandbox profiles a Harbor taskset run may name, and preview a taskset's network under one."""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from nemo_evals.api.fields import TasksetRef
from nemo_evals.api.sandbox_profile_access import RestrictedProfileAccess, get_restricted_profile_access
from nemo_evals.api.sandbox_profile_schemas import (
    HarborSandboxProfileList,
    SandboxNetworkPreview,
    list_public_profiles,
)
from nemo_evals.api.service.sandbox_network_service import UnknownSandboxProfileError, preview_sandbox_network
from nemo_evals.api.service.taskset_run_service import TasksetRunResolutionError
from nemo_evals.authz import scope
from nemo_evals.config import EvaluatorConfig, get_config, platform_config
from nemo_helix_plugin.authz import CallerKind, PermissionSet, path_rule, perm
from nemo_helix_plugin.config import NemoHelixConfig
from nemo_helix_plugin.dependencies import RequestAuthorizer, get_request_authorizer
from nemo_helix_plugin.entity_client import NemoEntitiesClient, get_entity_client


class SandboxProfilePerms(PermissionSet, namespace="evaluator.sandbox-profiles"):
    """Permissions for reading the deployment's sandbox profile catalog."""

    LIST = perm("List sandbox profiles")
    READ = perm("Preview the network a taskset's tasks get under a sandbox profile")


def get_sandbox_platform() -> NemoHelixConfig:
    """The platform configuration a profile is frozen against, as at submit."""
    return platform_config


# The cross-workspace path segment. Core Auth admits a GET on it without checking a workspace permission
# and leaves the filtering to the handler; the catalog has nothing to filter by workspace, so it is refused.
ALL_WORKSPACES = "-"

router = APIRouter()


@router.get(
    "/agent-evaluate/sandbox-profiles",
    summary="List Sandbox Profiles",
    response_model=HarborSandboxProfileList,
    responses={
        400: {"description": "The workspace is `-`: name the workspace to list the profiles in."},
        403: {"description": "Caller lacks permission to list sandbox profiles in this workspace."},
    },
)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[SandboxProfilePerms.LIST])
async def list_sandbox_profiles(
    workspace: str,
    config: EvaluatorConfig = Depends(get_config),
    restricted_profiles: RestrictedProfileAccess = Depends(get_restricted_profile_access),
) -> HarborSandboxProfileList:
    """List the sandbox profiles a taskset run may name as `execution.sandbox.profile`, in name order.

    Profiles belong to the deployment, not to a workspace: every workspace gets the same list, and the
    workspace only decides who may read it. Exactly one profile has `is_default`: the one a run gets when
    it names none. A ceiling the operator left unset is `null`.

    A profile with `restricted` needs a permission to submit with, which a workspace admin grants;
    `can_use` says whether the caller passes that profile check in this workspace, the same check submit
    runs. It covers the profile only: submitting a run needs its own permission as well. With
    authentication off no restricted profile can be used.

    Each profile shows its rules, not what one task gets: a task's own network policy can narrow its
    sandbox's access further. Only a profile's public fields are returned.

    The cross-workspace path (`-` as the workspace) is refused with 400: the caller's permission is
    checked in the workspace the path names.

    When Kubernetes taskset runs aren't configured in this deployment, `data` is empty. A deployment that
    has them on always offers at least one profile, so an empty list means submit would be refused.
    """
    if workspace == ALL_WORKSPACES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Sandbox profiles can't be listed across workspaces; name a workspace you can read.",
        )
    harbor = config.runs.harbor
    # One permission covers every restricted profile, so it is asked once, and only when one is configured.
    any_restricted = harbor is not None and any(profile.restricted for profile in harbor.sandbox_profiles.values())
    can_use_restricted = any_restricted and await restricted_profiles.granted(workspace)
    return list_public_profiles(harbor, can_use_restricted=can_use_restricted)


@router.get(
    "/agent-evaluate/sandbox-profiles/{profile}/network",
    summary="Preview Sandbox Network",
    response_model=SandboxNetworkPreview,
    responses={
        400: {"description": "The workspace is `-`: name the workspace to preview in."},
        403: {"description": "Caller lacks permission to preview, or to read the taskset or one of its tasks."},
        404: {"description": "The deployment has no sandbox profile of that name."},
        422: {
            "description": (
                "Kubernetes taskset runs aren't configured, the taskset or one of its tasks is missing or isn't "
                "a Harbor task, or a task's task.toml config is invalid."
            )
        },
    },
)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[SandboxProfilePerms.READ])
async def preview_sandbox_profile_network(
    workspace: str,
    profile: str,
    taskset: str = Query(
        description=(
            "The stored Harbor taskset to preview: `name` or `workspace/name`, optionally with `#revision` "
            "(a tag or content digest). Without a revision, the latest."
        ),
        examples=["default/sort-suite"],
    ),
    config: EvaluatorConfig = Depends(get_config),
    platform: NemoHelixConfig = Depends(get_sandbox_platform),
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    authorize: RequestAuthorizer = Depends(get_request_authorizer),
) -> SandboxNetworkPreview:
    """Preview the network each task of a taskset would get under a sandbox profile, before submitting a run.

    A profile's listing shows its configured rules. What one task's sandbox may reach also depends on the
    network mode in its `task.toml`: a `public` task gets the profile's `egress_allow`, an `allowlist` task
    its own hosts plus the profile's `agent_channel`, and a `no-network` task the `agent_channel` only.
    This combines them with the code task Jobs build each sandbox's policy with, for the deployment's
    current configuration, and writes nothing.

    Each task lists the sandboxes a trial creates, each with the one network it keeps: the agent's
    sandbox, and a verifier's own sandbox when the task gives its verifier a separate environment. A task
    is `refused`, with every reason in `refusals`, when its trials would fail:

    - a sandbox, or a phase that overrides its sandbox's policy, asks for allowlist hosts the profile
      doesn't cover (`uncovered_hosts`);
    - `task.toml` gives the agent's run or the verifier a network policy that differs from the one its
      sandbox starts with. A sandbox's network can't change after it starts, so such a trial is refused
      whichever step sets it.

    A submit does not check either: they are reported here so they can be fixed first. A task that isn't
    `refused` passes these network checks only; it can still fail to run for other reasons, such as its
    image build.

    Only host names are reported. The policy a sandbox is sent also denies private address ranges,
    except addresses the profile allows and the cluster's DNS resolver addresses, which aren't listed, so
    the preview doesn't show which private addresses a sandbox can reach. The one exception is a
    `no-network` task under a profile with no `agent_channel`: its sandbox is denied everything. When
    `enforced` is false the profile's rules are never read back from the sandbox, so treat the hosts as
    unenforced. With `egress_verification` `default_action`, a sandbox that allows more than the hosts
    listed is only logged, so the list is what was requested, not a verified complete one.

    The caller must be able to read the taskset and each of its tasks.
    """
    if workspace == ALL_WORKSPACES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="A sandbox network can't be previewed across workspaces; name a workspace you can read.",
        )
    try:
        ref = TasksetRef(taskset)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"invalid taskset {taskset!r}") from exc
    try:
        return await preview_sandbox_network(
            workspace=workspace,
            profile=profile,
            taskset=ref,
            harbor=config.runs.harbor,
            platform=platform,
            entity_client=entity_client,
            authorize=authorize,
        )
    except UnknownSandboxProfileError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except TasksetRunResolutionError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
