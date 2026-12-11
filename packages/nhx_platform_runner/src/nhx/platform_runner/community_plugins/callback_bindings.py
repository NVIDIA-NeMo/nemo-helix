# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reconcile only the IAM binding names owned by one immutable consent snapshot."""

from nemo_helix_plugin.client.errors import (
    BadRequestError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableEntityError,
)
from nemo_helix_plugin.community_plugins.callback_identity import PLUGIN_PRINCIPAL_PREFIX, callback_role_name
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest
from nemo_helix_plugin.iam.client import AsyncIAMClient
from nemo_helix_plugin.iam.naming import role_binding_name
from nemo_helix_plugin.iam.types import RoleBindingInput
from nhx.platform_runner.community_plugins.registration import PluginInstallation


async def sync_callback_bindings(iam_client: AsyncIAMClient, record: PluginInstallation) -> None:
    if not isinstance(record.snapshot, DeploymentManifest) or not record.snapshot.plugin.permissions:
        return
    plugin = record.snapshot.plugin
    if (
        not record.authenticated_workload
        or not plugin.callback_workspaces
        or not record.approved_by.strip()
        or record.approved_by == "local-operator"
    ):
        raise ValueError("Callback grants require authenticated consent to named workspaces")
    principal = PLUGIN_PRINCIPAL_PREFIX + record.name
    for workspace in plugin.callback_workspaces:
        role = callback_role_name(principal, str(record.resources.installation_id), workspace)
        name = role_binding_name(principal, workspace, role)
        try:
            binding = (await iam_client.get_role_binding(name=name)).data()
        except NotFoundError:
            binding = None
        if binding and (binding.principal, binding.workspace, binding.role) != (principal, workspace, role):
            raise ValueError("Refusing to modify a foreign role binding")
        active = binding is not None and binding.revoked_at is None
        # The plugin intentionally never passes the IAM has_role query, so do
        # not wait on that query. Authorization requires the registry AND binding.
        if record.desired == "enabled" and not active:
            try:
                await iam_client.create_role_binding(
                    body=RoleBindingInput(workspace=workspace, principal=principal, role=role),
                    query_params={"wait_role_propagation": False},
                )
            except (BadRequestError, NotFoundError, PermissionDeniedError, UnprocessableEntityError) as exc:
                raise ValueError("IAM refused the consented callback role; check workspace and permissions") from exc
        elif record.desired != "enabled" and active:
            await iam_client.revoke_role_binding(name=name, query_params={"wait_role_propagation": False})
