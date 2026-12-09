# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""List the sandbox profiles a Harbor taskset run may name, under agent-evaluate."""

from fastapi import APIRouter, Depends
from nemo_evals.api.sandbox_profile_schemas import SandboxProfileList, list_public_profiles
from nemo_evals.authz import scope
from nemo_evals.config import EvaluatorConfig, get_config
from nemo_helix_plugin.authz import CallerKind, PermissionSet, path_rule, perm


class SandboxProfilePerms(PermissionSet, namespace="evaluator.sandbox-profiles"):
    """Permissions for reading the deployment's sandbox profile catalog."""

    LIST = perm("List sandbox profiles")


router = APIRouter()


@router.get(
    "/agent-evaluate/sandbox-profiles",
    summary="List Sandbox Profiles",
    response_model=SandboxProfileList,
    responses={403: {"description": "Caller lacks permission to list sandbox profiles in this workspace."}},
)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[SandboxProfilePerms.LIST])
async def list_sandbox_profiles(
    workspace: str,
    config: EvaluatorConfig = Depends(get_config),
) -> SandboxProfileList:
    """List the sandbox profiles a taskset run may name as ``execution.sandbox.profile``, in name order.

    Profiles belong to the deployment, not to a workspace: every workspace gets the same list, and the
    workspace only decides who may read it. Exactly one profile has ``is_default``: the one a run gets when
    it names none. A ceiling the operator left unset is ``null``.

    Each profile shows its rules, not what one task gets: a task's own network policy can narrow its
    sandbox's access further.

    When Kubernetes taskset runs aren't configured in this deployment, ``data`` is empty. A deployment that
    has them on always offers at least one profile, so an empty list means submit would be refused.

    Args:
        workspace: Workspace the caller is authorized in.
        config: The evals plugin configuration, holding ``runs.harbor``.

    Returns:
        The public fields of every configured profile; operator internals such as setup egress and
        client settings are left out.
    """
    return list_public_profiles(config.runs.harbor)
