# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Who may submit a run with a sandbox profile the operator marked ``restricted``.

One permission covers every restricted profile. Submit and the profile listing ask the same
``RestrictedProfileAccess``, so the listing's ``can_use`` agrees with what submit decides.
"""

from dataclasses import dataclass

from fastapi import Request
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

    The ID ends in ``.admin`` on purpose: the plugin role merge grants every other suffix to Editor, and
    ``.admin`` to no role. The service grants it to Admin and to ``RESTRICTED_SANDBOX_ROLE`` explicitly.
    """

    RESTRICTED = perm("Submit runs with a sandbox profile the operator marked restricted", suffix="restricted.admin")


class RestrictedSandboxProfileError(PermissionError):
    """The caller may not submit with a restricted sandbox profile. Submit reports it as a 403."""

    def __init__(self, profile: str, workspace: str, *, auth_enabled: bool) -> None:
        if auth_enabled:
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

    async def can_use(self, workspace: str) -> bool:
        """Whether the caller holds the restricted-profile permission in ``workspace``.

        Fails closed: with authentication off the platform's permission check allows everything, so it
        is never asked and the answer is no.
        """
        if self.auth_client is None or not self.auth_client.auth_enabled:
            return False
        return await self.auth_client.has_permissions(workspace, [RestrictedSandboxPerms.RESTRICTED.id])


def get_restricted_profile_access(request: Request) -> RestrictedProfileAccess:
    """FastAPI dependency: the restricted-profile check bound to the request's caller."""
    return RestrictedProfileAccess(current_auth_client(request))
