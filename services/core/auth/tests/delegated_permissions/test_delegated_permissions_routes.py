# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Envoy claims, cross-workspace and by-ID routes keep actor and represented-user grants apart."""

from typing import Any

import pytest
from nhx.core.auth.app.embedded_pdp import OPAPolicy


@pytest.mark.parametrize("claim", ["email", "groups"])
def test_envoy_actor_claims_cannot_supply_subject_permissions(
    policy: OPAPolicy, policy_data: dict[str, Any], claim: str
) -> None:
    grant = "actor-admin@example.com" if claim == "email" else "actor-admins"
    policy_data["authz"]["principals"][grant] = {"workspaces": {"private": ["Admin"]}}
    policy.set_data(policy_data)
    result = policy.evaluate(
        {
            "attributes": {
                "request": {
                    "http": {
                        "method": "POST",
                        "path": "/apis/entities/v2/workspaces/private/members",
                        "headers": {
                            "X-NHX-Principal-Id": "service:viewer",
                            "X-NHX-Principal-On-Behalf-Of": "viewer",
                            f"X-NHX-Principal-{claim}": grant,
                        },
                    }
                }
            }
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is False


@pytest.mark.parametrize("claim", ["email", "groups"])
def test_envoy_subject_claims_supply_only_subject_permissions(
    policy: OPAPolicy, policy_data: dict[str, Any], claim: str
) -> None:
    grant = "subject-admin@example.com" if claim == "email" else "subject-admins"
    policy_data["authz"]["principals"][grant] = {"workspaces": {"private": ["Admin"]}}
    policy.set_data(policy_data)
    result = policy.evaluate(
        {
            "attributes": {
                "request": {
                    "http": {
                        "method": "POST",
                        "path": "/apis/entities/v2/workspaces/private/members",
                        "headers": {
                            "X-NHX-Principal-Id": "service:viewer",
                            "X-NHX-Principal-On-Behalf-Of": "viewer",
                            f"X-NHX-Principal-On-Behalf-Of-{claim}": grant,
                        },
                    }
                }
            }
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is True


@pytest.mark.parametrize("claim", ["email", "groups"])
def test_envoy_dual_secret_checks_keep_actor_claims(policy: OPAPolicy, policy_data: dict[str, Any], claim: str) -> None:
    grant = "actor-access@example.com" if claim == "email" else "actor-accessors"
    policy_data["authz"]["roles"]["SecretAccessor"] = {"permissions": ["secrets.access"]}
    policy_data["authz"]["principals"][grant] = {"workspaces": {"private": ["SecretAccessor"]}}
    policy.set_data(policy_data)
    result = policy.evaluate(
        {
            "attributes": {
                "request": {
                    "http": {
                        "method": "GET",
                        "path": "/apis/secrets/v2/workspaces/private/secrets/example/access",
                        "headers": {
                            "X-NHX-Principal-Id": "service:viewer",
                            "X-NHX-Principal-On-Behalf-Of": "viewer",
                            f"X-NHX-Principal-{claim}": grant,
                        },
                    }
                }
            }
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is True


@pytest.mark.parametrize("claim", ["email", "groups"])
def test_envoy_direct_caller_keeps_own_claims(policy: OPAPolicy, policy_data: dict[str, Any], claim: str) -> None:
    grant = "direct-admin@example.com" if claim == "email" else "direct-admins"
    policy_data["authz"]["principals"][grant] = {"workspaces": {"private": ["Admin"]}}
    policy.set_data(policy_data)
    result = policy.evaluate(
        {
            "attributes": {
                "request": {
                    "http": {
                        "method": "POST",
                        "path": "/apis/entities/v2/workspaces/private/members",
                        "headers": {"X-NHX-Principal-Id": "viewer", f"X-NHX-Principal-{claim}": grant},
                    }
                }
            }
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is True


@pytest.mark.parametrize("subject", ["viewer", "non-member"])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/apis/models/v2/workspaces/-/models"),
        ("HEAD", "/apis/files/v2/workspaces/-/filesets/example/-/file.txt"),
    ],
)
def test_delegated_wildcard_reads_preserve_existing_admission(
    policy: OPAPolicy, subject: str, method: str, path: str
) -> None:
    result = policy.evaluate(
        {
            "principal_id": "service:models",
            "on_behalf_of_principal_id": subject,
            "method": method,
            "path": path,
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is True


@pytest.mark.parametrize("actor_allowed", [True, False])
@pytest.mark.parametrize("subject", ["non-member", "platform-admin"])
def test_delegated_cross_workspace_reads_keep_actor_requirements(
    policy: OPAPolicy, policy_data: dict[str, Any], actor_allowed: bool, subject: str
) -> None:
    declaration = policy_data["authz"]["endpoints"]["/apis/models/v2/workspaces/{workspace}/models"]["get"]
    declaration["delegated"] = {"actor_perms": ["entities.read"], "subject_perms": ["models.read"]}
    policy_data["authz"]["principals"]["service:restricted"] = {
        "workspaces": {"-": ["ServiceEntityStore" if actor_allowed else "Viewer"]}
    }
    policy.set_data(policy_data)
    result = policy.evaluate(
        {
            "principal_id": "service:restricted",
            "on_behalf_of_principal_id": subject,
            "method": "GET",
            "path": "/apis/models/v2/workspaces/-/models",
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is actor_allowed


@pytest.mark.parametrize(
    ("method", "resource"),
    [("POST", "models"), ("PUT", "prompts/example"), ("PATCH", "models/example"), ("DELETE", "models/example")],
)
def test_delegated_cross_workspace_mutations_cannot_use_actor_admin(
    policy: OPAPolicy, method: str, resource: str
) -> None:
    result = policy.evaluate(
        {
            "principal_id": "service:platform-admin",
            "on_behalf_of_principal_id": "viewer",
            "method": method,
            "path": f"/apis/models/v2/workspaces/-/{resource}",
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is False


@pytest.mark.parametrize("restriction", ["scope", "missing-branch", "explicit-deny", "quarantine"])
def test_delegated_cross_workspace_read_keeps_mandatory_denials(
    policy: OPAPolicy, policy_data: dict[str, Any], restriction: str
) -> None:
    declaration = policy_data["authz"]["endpoints"]["/apis/models/v2/workspaces/{workspace}/models"]["get"]
    body = {
        "principal_id": "service:platform-admin",
        "on_behalf_of_principal_id": "viewer",
        "method": "GET",
        "path": "/apis/models/v2/workspaces/-/models",
    }
    match restriction:
        case "scope":
            body["scopes"] = ["models:write"]
        case "missing-branch":
            declaration.pop("delegated", None)
            declaration["direct"] = {"actor_perms": []}
        case "explicit-deny":
            declaration["deny"] = True
        case "quarantine":
            policy_data["authz"].setdefault("config", {})["denied_plugin_prefixes"] = ["/apis/models"]
    policy.set_data(policy_data)
    assert policy.evaluate(body, entrypoint=0)[0]["result"]["allowed"] is False


@pytest.mark.parametrize("actor", ["service:intake", "service:platform-admin"])
@pytest.mark.parametrize(
    ("workspace", "subject", "allowed"),
    [("-", "viewer", True), ("-", "non-member", True), ("private", "viewer", True), ("private", "non-member", False)],
)
def test_delegated_projects_list_preserves_wildcard_admission_and_named_workspace_checks(
    policy: OPAPolicy, actor: str, workspace: str, subject: str, allowed: bool
) -> None:
    """Check route admission only; project-result filtering is separate enforcement."""
    result = policy.evaluate(
        {
            "principal_id": actor,
            "on_behalf_of_principal_id": subject,
            "method": "GET",
            "path": f"/apis/entities/v2/workspaces/{workspace}/projects",
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is allowed


@pytest.mark.parametrize("method", ["DELETE", "PUT"])
@pytest.mark.parametrize(
    ("actor", "subject", "expected"),
    [
        ("service:storage", None, True),
        ("service:storage", "viewer", True),
        ("service:viewer", None, False),
        ("service:viewer", "administrator", False),
    ],
)
def test_by_id_entity_mutations_require_actor_storage_grants(
    policy: OPAPolicy, method: str, actor: str, subject: str | None, expected: bool
) -> None:
    """By-ID storage mutations require the service grant even when a user is represented."""
    result = policy.evaluate(
        {
            "principal_id": actor,
            "on_behalf_of_principal_id": subject or "",
            "method": method,
            "path": "/apis/entities/v2/workspaces/private/entities/default/by-id/default-id",
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is expected


@pytest.mark.parametrize(
    ("method", "actor", "subject", "expected"),
    [
        ("GET", "service:viewer", None, True),
        ("DELETE", "service:viewer", None, False),
        ("DELETE", "service:admin", None, True),
        ("GET", "service:admin", "non-member", False),
        ("GET", "service:admin", "viewer", True),
        ("DELETE", "service:admin", "viewer", False),
        ("DELETE", "service:viewer", "administrator", True),
    ],
)
def test_by_id_filesets_use_subject_grants_for_delegated_requests(
    policy: OPAPolicy, method: str, actor: str, subject: str | None, expected: bool
) -> None:
    """A privileged actor cannot supply a represented user's fileset permissions."""
    result = policy.evaluate(
        {
            "principal_id": actor,
            "on_behalf_of_principal_id": subject or "",
            "method": method,
            "path": "/apis/files/v2/workspaces/private/filesets/by-id/default-id",
        },
        entrypoint=0,
    )
    assert result[0]["result"]["allowed"] is expected
