# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Contributor is Editor without secret management or secret values, and nothing else differs."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from nhx.core.auth.app.bundle import merge_plugin_authz_contributions
from nhx.core.auth.app.embedded_pdp import OPAPolicy

ASSETS = Path(__file__).parents[1] / "src/nhx/core/auth/assets"
# The only permissions Editor holds that Contributor must not.
EDITOR_ONLY = {"secrets.create", "secrets.delete", "secrets.update", "secrets.value.read"}


def _static_data() -> dict[str, Any]:
    return yaml.safe_load((ASSETS / "static-authz.yaml").read_text())


def _effective_permissions(roles: dict[str, Any], role_name: str) -> set[str]:
    role = roles[role_name]
    permissions = set(role.get("permissions", []))
    for included in role.get("includes", []):
        permissions |= _effective_permissions(roles, included)
    return permissions


def test_contributor_matches_editor_except_secret_management_and_values() -> None:
    roles = _static_data()["authz"]["roles"]

    assert _effective_permissions(roles, "Editor") - _effective_permissions(roles, "Contributor") == EDITOR_ONLY
    assert _effective_permissions(roles, "Contributor") <= _effective_permissions(roles, "Editor")


def test_contributor_keeps_up_with_editor_after_plugins_merge() -> None:
    """A plugin's write permissions reach Contributor too, so it does not fall behind Editor."""
    roles = merge_plugin_authz_contributions(_static_data())["authz"]["roles"]

    assert _effective_permissions(roles, "Editor") - _effective_permissions(roles, "Contributor") == EDITOR_ONLY


@pytest.mark.parametrize(
    ("permission", "expected"),
    [
        # Run jobs and register a model provider that names a secret.
        ("jobs.create", True),
        ("inference.providers.create", True),
        ("inference.providers.update", True),
        ("inference.gateway.model.exec", True),
        ("secrets.read", True),
        ("secrets.list", True),
        # Neither receive a secret's value nor manage secrets.
        ("secrets.value.read", False),
        ("secrets.create", False),
        ("secrets.update", False),
        ("secrets.delete", False),
        ("workspaces.members.create", False),
    ],
)
def test_contributor_permissions_through_policy(permission: str, expected: bool) -> None:
    data = _static_data()
    data["authz"]["principals"] = {"member": {"workspaces": {"team": ["Contributor"]}}}
    policy = OPAPolicy(str(ASSETS / "policy.wasm"))
    policy.set_data(data)

    result = policy.evaluate(
        {"principal_id": "member", "workspace": "team", "permissions": [permission]},
        entrypoint=1,
    )

    assert result[0]["result"]["allowed"] is expected
