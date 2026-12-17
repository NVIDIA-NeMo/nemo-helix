# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Prepare the private Helix workspace for gateway-owned credential values."""

import re

from nemo_helix_plugin.auth import is_service_principal_id
from nemo_helix_plugin.auth.client import AsyncAuthenticationClient
from nemo_helix_plugin.client.errors import ConflictError, NemoClientError, NotFoundError
from nemo_helix_plugin.entity_naming import NAME_PATTERN
from nemo_helix_plugin.iam.client import AsyncIAMClient
from nemo_helix_plugin.iam.types import AuthzRequest, RoleBindingInput
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nemo_helix_plugin.workspaces.client import AsyncWorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceRequest
from pydantic import ValidationError

DEFAULT_OWNED_SECRETS_WORKSPACE = "openshell-internal"


class OwnedWorkspaceError(ValueError):
    """The owned-credential workspace cannot be used privately by this driver."""


async def _require_private_grants(iam_client: AsyncIAMClient, workspace: str) -> None:
    # Inspect fresh static AND persisted grants without exporting the policy graph.
    # This is a point-in-time check, not a lock against future role changes.
    boundary = (await iam_client.get_workspace_grant_boundary(name=workspace)).data()
    if boundary.workspace != workspace or boundary.only_service_or_platform_admin_grantees is not True:
        raise OwnedWorkspaceError("Owned-credential workspace grants access to ordinary principals.")


async def ensure_owned_workspace(
    secrets_client: AsyncSecretsClient,
    *,
    auth_enabled: bool,
    workspace: str = DEFAULT_OWNED_SECRETS_WORKSPACE,
) -> str:
    """Create the storage scope or validate it without changing existing access grants."""
    if re.fullmatch(NAME_PATTERN, workspace) is None:
        raise OwnedWorkspaceError("Invalid owned-credential workspace name.")
    try:
        return await _ensure_owned_workspace(secrets_client, auth_enabled=auth_enabled, workspace=workspace)
    except (NemoClientError, ValidationError, KeyError):
        raise OwnedWorkspaceError("Could not validate the owned-credential workspace.") from None


async def _ensure_owned_workspace(secrets_client: AsyncSecretsClient, *, auth_enabled: bool, workspace: str) -> str:
    workspaces_client = AsyncWorkspacesClient.from_client(secrets_client)
    iam_client = AsyncIAMClient.from_client(secrets_client)
    principal: str | None = None
    if auth_enabled:
        identity = (await AsyncAuthenticationClient.from_client(secrets_client).authenticate_bearer_token_get()).data()
        if (
            not is_service_principal_id(identity.principal)
            or identity.token_kind != "workload_access_token"
            or identity.on_behalf_of is not None
            or (identity.email is not None and identity.email != identity.principal)
        ):
            raise OwnedWorkspaceError("Owned credentials require a direct internal service workload identity.")
        principal = identity.principal
        await _require_private_grants(iam_client, workspace)

    created = False
    try:
        await workspaces_client.get_workspace(name=workspace)
    except NotFoundError:
        response = await workspaces_client.create_workspace(
            body=CreateWorkspaceRequest(name=workspace, description="OpenShell gateway-owned credentials."),
            exist_ok=True,
        )
        created = response.http_response.status_code == 201
    if not auth_enabled:
        return workspace

    if created:
        # Workspace creation grants Admin, which replaces a service's default
        # ServiceSystem role and does not include Secrets value access.
        assert principal is not None
        try:
            await iam_client.create_role_binding(
                body=RoleBindingInput(principal=principal, workspace=workspace, role="ServiceSystem"),
                query_params={"wait_role_propagation": True},
            )
        except ConflictError:
            pass
    # Recheck after creation/role setup. The server includes static grants and
    # fresh persisted bindings, unlike the paginated members view.
    await _require_private_grants(iam_client, workspace)
    permissions = (
        await iam_client.evaluate_authorization(
            entrypoint="has_permissions",
            body=AuthzRequest(
                input={
                    "principal_id": principal,
                    "workspace": workspace,
                    "permissions": ["secrets.create", "secrets.access", "secrets.update", "secrets.delete"],
                }
            ),
        )
    ).data()
    if permissions.result.get("allowed") is not True:
        raise OwnedWorkspaceError("The internal service lacks owned-credential storage permissions.")
    return workspace
