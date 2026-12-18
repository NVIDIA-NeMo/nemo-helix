# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Validate NeMo Helix permission vs OAuth scope string formats.

Permissions use dot-separated segments (e.g. ``secrets.read``, ``models.create``).
NeMo Helix platform scopes use colon-separated area/action pairs (e.g.
``secrets:read``, ``platform:write``).

Mixing formats in authored policy config fails silently in policy checks; this module
rejects invalid config inputs early. Runtime token scopes are left to the PDP, which
ignores provider-specific names such as dotted scopes, URNs, and unconfigured families.
"""

from __future__ import annotations

import re
from typing import Any

from nemo_helix_plugin.auth import is_service_principal_id


class InvalidPermissionFormatError(ValueError):
    """Raised when a string is not valid NeMo Helix permission syntax (dot-separated segments)."""


class InvalidScopeFormatError(ValueError):
    """Raised when a string is not valid NeMo Helix scope syntax, or a permission was used as a scope."""


# One segment: lowercase alphanumerics with optional internal hyphens (e.g. data-designer).
_SEGMENT = r"[a-z0-9]+(?:-[a-z0-9]+)*"
# Permission IDs: one or more dot-separated segments.
PERMISSION_ID_PATTERN = re.compile(rf"^{_SEGMENT}(\.{_SEGMENT})+$")
# NeMo Helix OAuth scopes in static-authz: ``area:verb`` (e.g. ``platform:read``, ``data-designer:write``).
NHX_SCOPE_PATTERN = re.compile(rf"^{_SEGMENT}:{_SEGMENT}$")


def is_valid_permission_id(value: str) -> bool:
    """Return True if *value* matches NeMo Helix permission syntax (dot-separated)."""
    if not isinstance(value, str) or not value:
        return False
    return PERMISSION_ID_PATTERN.fullmatch(value) is not None


def is_valid_nhx_scope_id(value: str) -> bool:
    """Return True if *value* matches NeMo Helix scope syntax used in ``static-authz.yaml`` (colon-separated)."""
    if not isinstance(value, str) or not value:
        return False
    return NHX_SCOPE_PATTERN.fullmatch(value) is not None


def looks_like_mistaken_scope_for_permission(value: str) -> bool:
    """True if *value* uses scope syntax (contains ``:``) where a permission was expected."""
    return ":" in value


def is_wildcard_permission(value: str) -> bool:
    """True for the role-level ``*`` entry meaning *all* API permissions in OPA (see ``common.rego``)."""
    return value == "*"


def looks_like_mistaken_permission_for_scope(value: str) -> bool:
    """True if *value* looks like a permission (valid permission id) but was passed as a scope."""
    return is_valid_permission_id(value)


def validate_permission_strings(permissions: list[str], *, context: str) -> None:
    """Ensure each string is a valid NeMo Helix permission id.

    Raises:
        InvalidPermissionFormatError: If any entry is not dot-separated permission syntax,
            or appears to use scope syntax (colon).
    """
    for p in permissions:
        if looks_like_mistaken_scope_for_permission(p):
            raise InvalidPermissionFormatError(
                f"Invalid permission {p!r} in {context}: permission strings use dots "
                f"(e.g. 'secrets.read'), not colons. Did you mean scope syntax like 'secrets:read'?"
            )
        if is_wildcard_permission(p):
            continue
        if not is_valid_permission_id(p):
            raise InvalidPermissionFormatError(
                f"Invalid permission {p!r} in {context}: expected dot-separated segments "
                f"(e.g. 'models.create', 'audit.configs.read'), or '*' for all permissions."
            )


def validate_nhx_scope_strings_for_config(scopes: list[str], *, context: str) -> None:
    """Validate scope strings from ``static-authz.yaml`` (strict NeMo Helix ``area:verb`` form).

    Raises:
        InvalidScopeFormatError: If any entry is not valid NeMo Helix scope syntax, or looks like a permission.
    """
    for s in scopes:
        if is_valid_permission_id(s):
            raise InvalidScopeFormatError(
                f"Invalid scope {s!r} in {context}: scope strings use colons "
                f"(e.g. 'secrets:read', 'platform:write'), not dots. Put dot-separated "
                f"identifiers only under 'permissions', not 'scopes'."
            )
        if not is_valid_nhx_scope_id(s):
            raise InvalidScopeFormatError(
                f"Invalid scope {s!r} in {context}: expected 'area:action' with a single colon "
                f"(e.g. 'jobs:read', 'platform:write')."
            )


def validate_static_authz_data(data: dict[str, Any]) -> None:
    """Validate permission, scope, and caller-kind string formats in loaded static authz data.

    Call after parsing ``static-authz.yaml``. Validates ``roles[*].permissions``,
    explicit endpoint contracts and restricted-service role and method grants. Raises the same exceptions as the granular
    validators above (and ``ValueError`` for an unknown caller kind) — catching a hand-edited
    bad value at load/build time rather than letting it fail silently in policy checks.
    """
    authz = data.get("authz")
    if not isinstance(authz, dict):
        return

    roles = authz.get("roles")
    if isinstance(roles, dict):
        for role_name, role_cfg in roles.items():
            if not isinstance(role_cfg, dict):
                continue
            perms = role_cfg.get("permissions")
            if isinstance(perms, list):
                validate_permission_strings(
                    [p for p in perms if isinstance(p, str)],
                    context=f"roles[{role_name!r}].permissions",
                )

    restricted_roles = authz.get("restricted_service_roles", {})
    if not isinstance(restricted_roles, dict):
        raise ValueError("restricted_service_roles must map service principals to roles")
    for principal, role in restricted_roles.items():
        if not isinstance(principal, str) or not principal.startswith("service:") or principal == "service:":
            raise ValueError(f"Invalid restricted service principal: {principal!r}")
        if not isinstance(role, str) or not isinstance(roles, dict) or role not in roles:
            raise ValueError(f"Unknown role {role!r} for restricted service {principal!r}")

    endpoints = authz.get("endpoints")
    if "endpoints" in authz and not isinstance(endpoints, dict):
        raise ValueError("endpoints must map paths to explicit HTTP method contracts")
    if isinstance(endpoints, dict):
        for path, methods in endpoints.items():
            if not isinstance(methods, dict):
                raise ValueError(f"endpoints[{path!r}] must map HTTP methods to explicit contracts")
            for method_name, op in methods.items():
                method_context = f"endpoints[{path!r}].{method_name}"
                if not isinstance(op, dict):
                    raise ValueError(f"{method_context} must be an explicit contract")
                allowed_services = op.get("allowed_restricted_services", [])
                restricted_only = op.get("restricted_services_only", False)
                if not isinstance(restricted_only, bool) or (restricted_only and not allowed_services):
                    raise ValueError(
                        f"{method_context}.restricted_services_only "
                        "must be a boolean and requires allowed_restricted_services when true"
                    )
                exact_service_only = (
                    restricted_only
                    and "direct" in op
                    and "delegated" not in op
                    and op.get("callers") == ["service_principal"]
                )
                if not isinstance(allowed_services, list) or not all(
                    isinstance(principal, str)
                    and principal == principal.strip()
                    and is_service_principal_id(principal)
                    and (exact_service_only or principal in restricted_roles)
                    for principal in allowed_services
                ):
                    raise ValueError(
                        f"{method_context}.allowed_restricted_services must list service principals, "
                        "which must be declared in restricted_service_roles outside direct service-only methods"
                    )
                if "on_behalf_of" in op:
                    raise ValueError("Use explicit direct/delegated authorization branches instead of on_behalf_of")
                explicit = "direct" in op or "delegated" in op
                if "permissions" in op:
                    raise ValueError(
                        "Endpoint permissions shorthand is unsupported; declare explicit direct/delegated branches"
                    )
                if not explicit and op.get("deny") is not True:
                    raise ValueError(f"{method_context} requires an explicit direct/delegated branch")
                for branch_name in ("direct", "delegated"):
                    if branch_name not in op:
                        continue
                    branch = op[branch_name]
                    context = f"{method_context}.{branch_name}"
                    allowed_keys = {"actor_perms"} if branch_name == "direct" else {"actor_perms", "subject_perms"}
                    if not isinstance(branch, dict) or "actor_perms" not in branch or not set(branch) <= allowed_keys:
                        raise ValueError(f"{context} requires actor_perms and permits only {sorted(allowed_keys)}")
                    for key, required in branch.items():
                        if not isinstance(required, list) or not all(isinstance(item, str) for item in required):
                            raise ValueError(f"{context}.{key} must be a list of permission strings")
                        validate_permission_strings(required, context=f"{context}.{key}")
                sc_list = op.get("scopes")
                if isinstance(sc_list, list):
                    validate_nhx_scope_strings_for_config(
                        [s for s in sc_list if isinstance(s, str)],
                        context=f"{method_context}.scopes",
                    )
                callers_list = op.get("callers")
                if isinstance(callers_list, list):
                    # Validate caller-kind strings (e.g. hand-edited static-authz.yaml). Local
                    # import keeps this format module light and avoids importing the authoring
                    # surface unless callers are actually present.
                    from nemo_helix_plugin.authz import validate_caller_strings

                    validate_caller_strings(
                        [c for c in callers_list if isinstance(c, str)],
                        context=f"{method_context}.callers",
                    )
