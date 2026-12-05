# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Actor grants cannot satisfy represented-user permissions in permission queries and routes."""

from typing import Any

import pytest
from nhx.core.auth.app.embedded_pdp import OPAPolicy


@pytest.mark.parametrize("actor", ["service:intake", "service:admin", "service:platform-admin", "workload:powerful"])
@pytest.mark.parametrize("subject", ["viewer", "non-member"])
@pytest.mark.parametrize("permission", ["iam.list", "workspaces.members.create"])
def test_delegated_query_cannot_use_actor_grants(policy: OPAPolicy, actor: str, subject: str, permission: str) -> None:
    result = policy.evaluate(
        {
            "principal_id": actor,
            "on_behalf_of_principal_id": subject,
            "workspace": "private",
            "permissions": [permission],
        },
        entrypoint=1,
    )
    assert result[0]["result"]["allowed"] is False


@pytest.mark.parametrize("actor", ["service:intake", "service:admin", "service:platform-admin", "workload:powerful"])
@pytest.mark.parametrize("subject", ["viewer", "non-member"])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/apis/auth/v2/iam/role-bindings"),
        ("GET", "/apis/entities/v2/workspaces/private/members"),
        ("POST", "/apis/entities/v2/workspaces/private/members"),
    ],
)
def test_delegated_route_cannot_use_actor_grants(
    policy: OPAPolicy, actor: str, subject: str, method: str, path: str
) -> None:
    result = policy.evaluate(
        {"principal_id": actor, "on_behalf_of_principal_id": subject, "method": method, "path": path},
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is False


@pytest.mark.parametrize("actor", ["service:intake", "service:platform-admin"])
def test_delegated_private_workspace_read_needs_subject_membership(policy: OPAPolicy, actor: str) -> None:
    for subject, expected in [("viewer", True), ("non-member", False)]:
        result = policy.evaluate(
            {
                "principal_id": actor,
                "on_behalf_of_principal_id": subject,
                "method": "GET",
                "path": "/apis/entities/v2/workspaces/private",
            },
            entrypoint=0,
        )
        assert result[0]["result"]["allowed"] is expected


@pytest.mark.parametrize("source", ["id", "email", "group", "account", "alias"])
def test_authorized_subject_identity_grants(policy: OPAPolicy, policy_data: dict[str, Any], source: str) -> None:
    policy_data["authz"]["principals"]["grant"] = {"workspaces": {"private": ["Admin"]}}
    policy.set_data(policy_data)
    body = {
        "principal_id": "service:viewer",
        "on_behalf_of_principal_id": "unbound",
        "workspace": "private",
        "permissions": ["iam.create"],
    }
    match source:
        case "id":
            body["on_behalf_of_principal_id"] = "grant"
        case "email":
            body["principal_email"] = "grant"
        case "group":
            body["principal_groups"] = ["grant"]
        case "account":
            body["subject_account_id"] = "grant"
        case "alias":
            body["subject_aliases"] = ["grant"]
    assert policy.evaluate(body, entrypoint=1)[0]["result"]["allowed"] is True
    body.update(method="POST", path="/apis/entities/v2/workspaces/private/members")
    assert policy.evaluate(body, entrypoint=0)[0]["result"]["allowed"] is True


@pytest.mark.parametrize(
    ("actor", "subject", "expected"),
    [
        ("service:intake", "viewer", True),
        ("service:intake", "non-member", False),
        ("service:viewer", "viewer", False),
        ("service:viewer", "platform-admin", False),
    ],
)
def test_secret_route_requires_both_distinct_permissions(
    policy: OPAPolicy, actor: str, subject: str, expected: bool
) -> None:
    result = policy.evaluate(
        {
            "principal_id": actor,
            "on_behalf_of_principal_id": subject,
            "method": "GET",
            "path": "/apis/secrets/v2/workspaces/private/secrets/example/access",
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is expected


@pytest.mark.parametrize("scopes", [["models:read"], ["entities:read"]])
def test_actor_admin_does_not_bypass_route_scopes(policy: OPAPolicy, scopes: list[str]) -> None:
    result = policy.evaluate(
        {
            "principal_id": "service:platform-admin",
            "on_behalf_of_principal_id": "administrator",
            "method": "POST",
            "path": "/apis/entities/v2/workspaces/private/members",
            "scopes": scopes,
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is False


def test_unknown_delegated_route_cannot_use_service_fallback(policy: OPAPolicy) -> None:
    result = policy.evaluate(
        {"principal_id": "service:intake", "on_behalf_of_principal_id": "viewer", "method": "GET", "path": "/unknown"},
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is False


@pytest.mark.parametrize("source", ["id", "account", "alias", "email", "group"])
def test_actor_identity_grants_do_not_supply_subject_permission(
    policy: OPAPolicy, policy_data: dict[str, Any], source: str
) -> None:
    policy_data["authz"]["principals"]["actor-grant"] = {"workspaces": {"system": ["HelixAdmin"]}}
    policy.set_data(policy_data)
    body: dict[str, Any] = {
        "principal_id": "actor",
        "on_behalf_of_principal_id": "viewer",
        "workspace": "private",
        "actor_permissions": ["iam.create"],
        "subject_permissions": ["iam.create"],
    }
    match source:
        case "id":
            body["principal_id"] = "actor-grant"
        case "account":
            body["actor_account_id"] = "actor-grant"
        case "alias":
            body["actor_aliases"] = ["actor-grant"]
        case "email":
            body["actor_email"] = "actor-grant"
        case "group":
            body["actor_groups"] = ["actor-grant"]
    assert policy.evaluate(body, entrypoint=1)[0]["result"]["allowed"] is False
    del body["subject_permissions"]
    assert policy.evaluate(body, entrypoint=1)[0]["result"]["allowed"] is True
