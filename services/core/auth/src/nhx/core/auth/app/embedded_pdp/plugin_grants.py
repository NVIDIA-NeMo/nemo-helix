# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Project consented plugin permissions into existing workspace RBAC roles.

An IAM binding locates a candidate, but cannot supply its permissions. Only a
matching active installation in the private system registry supplies those.
Neither the unredacted snapshot nor its env values may enter the PDP document.
"""

import hmac
from typing import Any

from nemo_helix_plugin.auth.workload_delegations import SYSTEM_WORKSPACE
from nemo_helix_plugin.community_plugins.callback_identity import (
    PLUGIN_PRINCIPAL_PREFIX,
    callback_role_name,
    canonical_installation_id,
)
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting, review_manifest
from nhx.core.auth.app.account_resolution import get_account_session_maker
from nhx.core.auth.app.bundle import build_authorization_data
from nhx.core.auth.entities import RoleBindingEntity
from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity
from pydantic import ValidationError
from sqlalchemy import select


def _known_permission(catalog: dict, permission: str) -> bool:
    entry = catalog
    for segment in permission.split("."):
        value = entry.get(segment)
        if not isinstance(value, dict):
            return False
        entry = value
    return isinstance(entry.get("description"), str)


def _consented_snapshot(name: str, data: dict) -> tuple[str, DeploymentManifest[EnvSetting]] | None:
    approver = data.get("approved_by")
    resources = data.get("resources")
    if (
        data.get("authenticated_workload") is not True
        or data.get("desired") != "enabled"
        or not isinstance(approver, str)
        or not approver.strip()
        or approver == "local-operator"
        or not isinstance(resources, dict)
        or not isinstance(data.get("consent_sha256"), str)
    ):
        return None
    generation = canonical_installation_id(resources.get("installation_id"))
    if not generation:
        return None
    try:
        snapshot = DeploymentManifest[EnvSetting].model_validate(data.get("snapshot"))
    except ValidationError:
        return None
    if snapshot.plugin.name != name or not hmac.compare_digest(
        review_manifest(snapshot)[1].encode(), data["consent_sha256"].encode()
    ):
        return None
    return generation, snapshot


async def validate_callback_binding(principal: str, workspace: str, role: str) -> bool:
    """Validate a proposed binding before IAM writes it; ready is only needed for *use*."""
    if not principal.startswith(PLUGIN_PRINCIPAL_PREFIX):
        return False
    name = principal.removeprefix(PLUGIN_PRINCIPAL_PREFIX)
    maker = await get_account_session_maker()
    async with maker() as session:
        data = await session.scalar(
            select(DBEntity.data).where(
                DBEntity.name == name,
                DBEntity.workspace == SYSTEM_WORKSPACE,
                DBEntity.entity_type == "plugins_installation",
                DBEntity.parent.is_(None),
            )
        )
    if not isinstance(data, dict) or not (consent := _consented_snapshot(name, data)):
        return False
    generation, snapshot = consent
    if workspace not in snapshot.plugin.callback_workspaces or role != callback_role_name(
        principal, generation, workspace
    ):
        return False
    catalog = (await build_authorization_data(role_bindings=[]))["authz"]["permissions"]
    return bool(snapshot.plugin.permissions) and all(_known_permission(catalog, p) for p in snapshot.plugin.permissions)


def project_callback_roles(document: dict, bindings: list[RoleBindingEntity], registrations: dict[str, dict]) -> None:
    authz = document["authz"]
    by_principal: dict[str, list[RoleBindingEntity]] = {}
    for binding in bindings:
        if binding.revoked_at is None and binding.workspace not in {"", "-"}:
            by_principal.setdefault(binding.principal, []).append(binding)
    for name, data in registrations.items():
        if data.get("phase") != "ready" or not (consent := _consented_snapshot(name, data)):
            continue
        generation, snapshot = consent
        resources = data.get("resources")
        if not isinstance(resources, dict) or not resources.get("deployment_id") or not resources.get("config_id"):
            continue
        permissions = snapshot.plugin.permissions
        if not permissions or not all(_known_permission(authz["permissions"], p) for p in permissions):
            continue
        principal = PLUGIN_PRINCIPAL_PREFIX + name
        for binding in by_principal.get(principal, ()):
            if binding.workspace not in snapshot.plugin.callback_workspaces:
                # A binding alone cannot widen a consented service grant. In
                # particular, legacy snapshots with no workspace list grant nothing.
                continue
            role = callback_role_name(principal, generation, binding.workspace)
            if binding.role == role:
                authz["roles"][role] = {"service_only": True, "permissions": list(permissions)}


async def load_callback_roles(document: dict[str, Any], bindings: list[RoleBindingEntity]) -> None:
    candidates = [
        b
        for b in bindings
        if b.revoked_at is None
        and b.principal.startswith(PLUGIN_PRINCIPAL_PREFIX)
        and b.role.startswith("PluginCallback:")
    ]
    if not candidates:
        return
    names = {b.principal.removeprefix(PLUGIN_PRINCIPAL_PREFIX) for b in candidates}
    maker = await get_account_session_maker()
    async with maker() as session:
        rows = await session.execute(
            select(DBEntity.name, DBEntity.data).where(
                DBEntity.entity_type == "plugins_installation",
                DBEntity.workspace == SYSTEM_WORKSPACE,
                DBEntity.parent.is_(None),
                DBEntity.name.in_(names),
            )
        )
        registrations = {name: data for name, data in rows if isinstance(data, dict)}
    project_callback_roles(document, candidates, registrations)
