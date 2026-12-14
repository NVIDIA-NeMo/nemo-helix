# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""List the sandbox profiles a Harbor taskset run may name, under agent-evaluate."""

from fastapi import APIRouter, Depends, HTTPException, status
from nemo_evals.api.sandbox_profile_access import RestrictedProfileAccess, get_restricted_profile_access
from nemo_evals.api.sandbox_profile_schemas import HarborSandboxProfileList, list_public_profiles
from nemo_evals.authz import scope
from nemo_evals.config import EvaluatorConfig, get_config
from nemo_helix_plugin.authz import CallerKind, PermissionSet, path_rule, perm


class SandboxProfilePerms(PermissionSet, namespace="evaluator.sandbox-profiles"):
    """Permissions for reading the deployment's sandbox profile catalog."""

    LIST = perm("List sandbox profiles")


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
