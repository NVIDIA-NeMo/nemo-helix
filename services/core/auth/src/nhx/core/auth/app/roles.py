# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Validate and apply workspace role definitions from deployment configuration."""

import logging
from collections.abc import Mapping, Set
from graphlib import CycleError, TopologicalSorter
from typing import Any

from nhx.core.auth.config import WorkspaceRoleConfig

logger = logging.getLogger(__name__)

BUNDLED_WORKSPACE_ROLES = frozenset({"Viewer", "Editor", "Admin"})
# Matches the Cedar snapshot compiler: the bound role plus four include edges.
MAX_ROLE_CHAIN_LENGTH = 5


def _registered_permissions(registry: dict[str, Any], prefix: str = "") -> set[str]:
    permissions = set()
    for key, node in registry.items():
        if not isinstance(node, dict):
            continue
        name = f"{prefix}.{key}" if prefix else key
        if isinstance(node.get("description"), str):
            permissions.add(name)
        permissions.update(_registered_permissions(node, name))
    return permissions


def apply_configured_workspace_roles(
    authz: dict[str, Any],
    configured_roles: dict[str, WorkspaceRoleConfig],
    *,
    bundled_role_names: Set[str],
    plugin_role_grants: Mapping[str, set[str]],
    quarantined_permissions: Set[str] = frozenset(),
) -> None:
    roles = authz["roles"]
    reserved_roles = bundled_role_names - BUNDLED_WORKSPACE_ROLES
    workspace_roles = {name: role for name, role in roles.items() if name in BUNDLED_WORKSPACE_ROLES}
    registered = _registered_permissions(authz["permissions"])

    for name, role in configured_roles.items():
        if not name.strip():
            raise ValueError("Configured workspace role names must not be blank")
        if name in reserved_roles:
            raise ValueError(f"Cannot replace reserved role {name!r}")
        unavailable = set(role.permissions) - registered
        unknown_permissions = unavailable - quarantined_permissions
        if unknown_permissions:
            raise ValueError(f"Unknown permissions for workspace role {name!r}: {sorted(unknown_permissions)}")
        if unavailable:
            logger.warning("Omitting quarantined plugin permissions from role %r: %s", name, sorted(unavailable))
        plugin_grants = plugin_role_grants.get(name, set()) if role.preserve_plugin_grants else set()
        workspace_roles[name] = {
            **role.model_dump(),
            "permissions": [
                *(permission for permission in role.permissions if permission not in unavailable),
                *sorted(plugin_grants.difference(role.permissions)),
            ],
        }

    inheritance: dict[str, list[str]] = {name: role.get("includes", []) for name, role in workspace_roles.items()}
    for name, includes in inheritance.items():
        unavailable = set(includes) - workspace_roles.keys()
        if unavailable:
            raise ValueError(f"Workspace role {name!r} includes unavailable workspace roles: {sorted(unavailable)}")

    try:
        ordered = list(TopologicalSorter(inheritance).static_order())
    except CycleError as error:
        raise ValueError(f"Workspace role inheritance cycle: {' -> '.join(error.args[1])}") from error

    chain_lengths: dict[str, int] = {}
    for name in ordered:
        chain_lengths[name] = 1 + max((chain_lengths[parent] for parent in inheritance[name]), default=0)
        if chain_lengths[name] > MAX_ROLE_CHAIN_LENGTH:
            raise ValueError(
                f"Workspace role {name!r} exceeds the maximum inheritance chain of {MAX_ROLE_CHAIN_LENGTH}"
            )

    roles.update(workspace_roles)
