# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Assemble the authorization document from core, plugin, deployment, and binding data."""

import copy
import logging
from functools import lru_cache
from pathlib import Path

import yaml
from nhx.common.auth import ALL_WORKSPACES
from nhx.common.auth.authz_format import validate_static_authz_data
from nhx.common.config import get_service_config
from nhx.common.entities import EntityClient
from nhx.core.auth.app.roles import apply_configured_workspace_roles
from nhx.core.auth.app.scope_families import with_scope_families
from nhx.core.auth.config import AuthServiceConfig
from nhx.core.auth.entities import RoleBindingEntity

logger = logging.getLogger(__name__)
_STATIC_DATA_PATH = Path(__file__).resolve().parents[1] / "assets" / "static-authz.yaml"

# Plugin validation failures from the most recent completed discovery pass.
_degraded_plugins: dict[str, list[str]] = {}


def get_degraded_plugins() -> dict[str, list[str]]:
    """Return the plugin keys and problems recorded during authorization-data assembly."""
    return dict(_degraded_plugins)


def _quarantine_contribution(contribution_dict: dict) -> dict:
    """Deny every route of a quarantined plugin and remove its grants."""
    return {
        "permissions": {},
        "endpoints": {
            path: {method: {"deny": True} for method in methods}
            for path, methods in contribution_dict.get("endpoints", {}).items()
        },
        "role_permissions": {},
    }


def _merge_plugin_authz_contributions(static_data: dict) -> tuple[dict, set[str]]:
    """Overlay installed plugins under the configured hard-fail, quarantine, or deny-route mode.

    Metadata warnings alone never quarantine a plugin. A plugin whose routes could not
    be enumerated, or whose entire contribution is quarantined, gets a namespace-wide
    deny even for routes only visible to the runner.
    """
    global _degraded_plugins
    try:
        from nemo_helix_plugin.authz_discovery import discover_plugin_authz
        from nhx.common.auth.authz_merge import merge_authz_contributions
    except ImportError:
        logger.debug("Plugin authz discovery unavailable; using static authz only")
        _degraded_plugins = {}
        return static_data, set()

    results = discover_plugin_authz()
    on_invalid = get_service_config(AuthServiceConfig).on_invalid_plugin
    degraded: dict[str, list[str]] = {}
    contributions: list[dict] = []
    denied_prefixes: list[str] = []
    quarantined_permissions: set[str] = set()
    for result in results:
        contribution = result.contribution.to_dict()
        if result.problems:
            degraded[result.key] = result.problems
            logger.error(
                "Plugin %r contributed invalid authz (%s): %s", result.key, on_invalid, "; ".join(result.problems)
            )
            if on_invalid == "hard_fail":
                raise RuntimeError(
                    f"Plugin {result.key!r} contributed invalid authz and "
                    f"authz.on_invalid_plugin=hard_fail: {'; '.join(result.problems)}"
                )
            no_endpoints = not contribution.get("endpoints")
            if on_invalid == "quarantine":
                quarantined_permissions.update(result.contribution.permissions)
                contribution = _quarantine_contribution(contribution)
            if no_endpoints or on_invalid == "quarantine":
                # The entry-point key and actual service mount name need not agree.
                denied_prefixes.append(f"/apis/{result.key}")
                if result.mount_name and result.mount_name != result.key:
                    denied_prefixes.append(f"/apis/{result.mount_name}")
        if result.warnings:
            logger.warning(
                "Plugin %r has %d authz warning(s) (non-deny — e.g. missing or conflicting "
                "permission descriptions): %s",
                result.key,
                len(result.warnings),
                "; ".join(result.warnings),
            )
        if contribution.get("permissions") or contribution.get("endpoints"):
            contributions.append(contribution)

    _degraded_plugins = degraded
    merged = merge_authz_contributions(static_data, contributions) if contributions else static_data
    if denied_prefixes:
        logger.error("Fencing degraded plugin namespace(s) (deny-all): %s", ", ".join(sorted(set(denied_prefixes))))
        config = merged.setdefault("authz", {}).setdefault("config", {})
        existing = config.get("denied_plugin_prefixes")
        config["denied_plugin_prefixes"] = sorted(
            set(existing if isinstance(existing, list) else []) | set(denied_prefixes)
        )
    return merged, quarantined_permissions


def merge_plugin_authz_contributions(static_data: dict) -> dict:
    """Merge plugin authorization data for callers that do not apply configured roles."""
    merged, _ = _merge_plugin_authz_contributions(static_data)
    return merged


def _merge_role_bindings(principals: dict, bindings: list[RoleBindingEntity]) -> None:
    for binding in bindings:
        if binding.revoked_at is not None:
            continue
        workspaces = principals.setdefault(binding.principal, {"workspaces": {}})["workspaces"]
        roles = workspaces.setdefault(binding.workspace, [])
        if binding.role not in roles:
            roles.append(binding.role)


@lru_cache(maxsize=1)
def _static_principals(source: bytes) -> dict:
    # Key by content so replacing the packaged file cannot leave a stale grant projection.
    return yaml.safe_load(source)["authz"].get("principals", {})


def build_workspace_grant_boundary_data(bindings: list[RoleBindingEntity]) -> dict:
    """Direct assignments only: plugin discovery and role definitions do not assign principals."""
    principals = copy.deepcopy(_static_principals(_STATIC_DATA_PATH.read_bytes()))
    _merge_role_bindings(principals, bindings)
    return {"authz": {"principals": principals}}


async def build_authorization_data(
    entities_client: EntityClient | None = None,
    *,
    role_bindings: list[RoleBindingEntity] | None = None,
) -> dict:
    """Build policy data without publishing it.

    Complete authoritative bindings, including an explicit empty list, take precedence
    over an optional entity client. With neither, return the configured static policy
    data (used by callers that only need role, scope or permission declarations).
    """
    with _STATIC_DATA_PATH.open() as source:
        static_data = yaml.safe_load(source)
    bundled_roles = static_data["authz"]["roles"]
    static_data, quarantined_permissions = _merge_plugin_authz_contributions(static_data)
    authz = static_data["authz"]
    configured_roles = get_service_config(AuthServiceConfig).roles
    if configured_roles:
        merged_roles = authz["roles"]
        plugin_role_grants = {
            name: set(merged_roles.get(name, {}).get("permissions", []))
            - set(bundled_roles.get(name, {}).get("permissions", []))
            for name in configured_roles
        }
        apply_configured_workspace_roles(
            authz,
            configured_roles,
            bundled_role_names=bundled_roles.keys(),
            plugin_role_grants=plugin_role_grants,
            quarantined_permissions=quarantined_permissions,
        )
    validate_static_authz_data(static_data)
    authz.setdefault("workspaces", {})
    principals = authz.setdefault("principals", {})

    if role_bindings is None and entities_client is not None:
        role_bindings = []
        page = 1
        while True:
            result = await entities_client.list(
                RoleBindingEntity, workspace=ALL_WORKSPACES, page=page, page_size=1000, sort="created_at"
            )
            role_bindings.extend(result.data)
            if len(result.data) < 1000:
                break
            page += 1

    _merge_role_bindings(principals, role_bindings or [])
    return with_scope_families(static_data)
