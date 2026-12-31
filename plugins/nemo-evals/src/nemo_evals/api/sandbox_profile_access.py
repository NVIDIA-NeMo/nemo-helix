# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Who may submit a run with a sandbox profile the operator marked ``restricted``.

One permission covers every restricted profile. Submit and the profile listing ask the same
``RestrictedProfileAccess``, so the listing's ``can_use`` agrees with what submit decides about the profile.
"""

from dataclasses import dataclass

from fastapi import HTTPException, Request
from nemo_evals.config import get_config
from nemo_helix_plugin.auth import RuntimeAuthClient, current_auth_client
from nemo_helix_plugin.authz import PermissionSet, perm

RESTRICTED_SANDBOX_ROLE = "EvalsRestrictedSandbox"
"""The role this plugin adds: it grants the restricted-profile permission and nothing else, so a workspace
admin can bind it to a user or an identity-provider group on top of their Viewer or Editor role."""

RESTRICTED_SANDBOX_ERROR_CODE = "restricted_sandbox_profile"
"""Leads the 403 detail a refused submit returns."""

ADMIN_GUIDE_SECTION = "Restricted sandbox profiles"
"""The admin guide section (docs/set-up/helm/harbor-sandbox-profiles.mdx) the refusal points at."""


class RestrictedSandboxPerms(PermissionSet, namespace="evaluator.sandbox-profiles"):
    """The permission to use a restricted sandbox profile.

    The ID ends in ``.admin`` because the plugin role merge grants every other suffix to Editor, and
    ``.admin`` to no role. The service grants it to Admin and to ``RESTRICTED_SANDBOX_ROLE`` explicitly.
    """

    RESTRICTED = perm("Submit runs with a sandbox profile the operator marked restricted", suffix="restricted.admin")


class RestrictedSandboxProfileError(PermissionError):
    """The caller may not submit with a restricted sandbox profile. Submit reports it as a 403."""

    def __init__(self, profile: str, workspace: str, reason: str) -> None:
        super().__init__(f'{RESTRICTED_SANDBOX_ERROR_CODE}: {reason} (see "{ADMIN_GUIDE_SECTION}").')
        self.profile = profile
        self.workspace = workspace


@dataclass(frozen=True)
class RestrictedProfileAccess:
    """Answer whether the request's caller may use restricted sandbox profiles in a workspace.

    Attributes:
        auth_client: The request's auth client; None where there is no caller to check, which refuses
            every restricted profile.
    """

    auth_client: RuntimeAuthClient | None = None

    @property
    def auth_enabled(self) -> bool:
        """Whether a permission check can hold: False with authentication off or no auth client."""
        return self.auth_client is not None and self.auth_client.auth_enabled

    async def granted(self, workspace: str) -> bool:
        """Whether the caller holds the restricted-profile permission in ``workspace``.

        False when no permission check can hold, and neither case is an error. A deployment may run with
        authentication off, where the platform's permission check allows every caller, so its answer says
        nothing about a grant. A service built outside a request has no auth client at all.
        """
        if self.auth_client is None or not self.auth_client.auth_enabled:
            return False
        return await self.auth_client.has_permissions(workspace, [RestrictedSandboxPerms.RESTRICTED.id])

    async def require(self, profile: str, workspace: str) -> None:
        """Refuse the restricted ``profile`` unless the caller was granted it in ``workspace``.

        Raises:
            RestrictedSandboxProfileError: The caller holds no grant, or no grant can exist because
                authentication is off. The message says which, and what the caller can do about it.
        """
        if await self.granted(workspace):
            return
        if self.auth_enabled:
            reason = (
                f"{profile!r} needs {RestrictedSandboxPerms.RESTRICTED.id} in workspace {workspace!r}. Ask a "
                f"workspace admin to grant role {RESTRICTED_SANDBOX_ROLE}"
            )
        else:
            reason = (
                f"{profile!r} is a restricted sandbox profile, and authentication is off in this deployment, "
                f"so no caller can be granted {RestrictedSandboxPerms.RESTRICTED.id}. Use a profile that isn't "
                "restricted, or ask the operator"
            )
        raise RestrictedSandboxProfileError(profile, workspace, reason)

    async def require_request_egress(self, workspace: str) -> None:
        """Refuse a request's own ``execution.sandbox.egress_allow`` unless the caller was granted the permission.

        Added hosts widen what the run's sandboxes may reach on any profile, so they need the same grant a
        restricted profile does.

        Raises:
            RestrictedSandboxProfileError: The caller holds no grant, or no grant can exist because
                authentication is off.
        """
        if await self.granted(workspace):
            return
        permission = RestrictedSandboxPerms.RESTRICTED.id
        if self.auth_enabled:
            reason = (
                f"execution.sandbox.egress_allow needs {permission} in workspace {workspace!r}. Ask a workspace "
                f"admin to grant role {RESTRICTED_SANDBOX_ROLE}, or omit it"
            )
        else:
            reason = (
                "execution.sandbox.egress_allow adds hosts to a profile's egress, and authentication is off in "
                f"this deployment, so no caller can be granted {permission}. Omit it, or ask the operator to add "
                "the hosts to the profile"
            )
        raise RestrictedSandboxProfileError("execution.sandbox.egress_allow", workspace, reason)


def get_restricted_profile_access(request: Request) -> RestrictedProfileAccess:
    """FastAPI dependency: the restricted-profile check bound to the request's caller."""
    return RestrictedProfileAccess(current_auth_client(request))


async def authorize_agent_job_profile(request: Request, workspace: str, profile: str | None) -> None:
    """Check the workspace grant before resolving tasks, files or credentials."""
    name = profile or "default"
    limits = get_config().sandboxed_gym_limits.get(name)
    if limits is not None and limits.restricted:
        try:
            await get_restricted_profile_access(request).require(name, workspace)
        except RestrictedSandboxProfileError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
