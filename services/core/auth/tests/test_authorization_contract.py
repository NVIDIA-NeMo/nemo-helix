# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authorization decisions at the public PDP boundary, independent of policy implementation."""

from collections.abc import Iterator
from typing import Any

import pytest
from nhx.core.auth.app.embedded_pdp.engine import evaluate, reload_policy, set_policy_data

MODELS = "/apis/models/v2/workspaces/{workspace}/models"
PRIVATE = MODELS.format(workspace="private")
PUBLIC = MODELS.format(workspace="public")
ALL = MODELS.format(workspace="-")
LEGACY = "/v1/legacy"


@pytest.fixture
def snapshot() -> Iterator[dict[str, Any]]:
    read = {
        "direct": {"actor_perms": ["models.read"]},
        "delegated": {"actor_perms": ["models.delegate"], "subject_perms": ["models.read"]},
        "scopes": ["models:read", "platform:read"],
    }
    write = {"direct": {"actor_perms": ["models.write"]}, "scopes": ["models:write", "platform:write"]}
    open_route = {"direct": {"actor_perms": []}}
    data = {
        "authz": {
            "workspaces": {"private": {}, "public": {}, "system": {}},
            "roles": {
                "Reader": {"permissions": ["models.read"]},
                "Editor": {"includes": ["Reader"], "permissions": ["models.write"]},
                "Maintainer": {"includes": ["Editor"]},
                "All": {"permissions": ["*"]},
                "HelixAdmin": {"permissions": ["*"]},
                "ServiceSystem": {"permissions": ["*"], "service_only": True},
            },
            "principals": {
                "editor": {"workspaces": {"private": ["Maintainer"]}},
                "owner": {"workspaces": {"private": ["All"]}},
                "admin": {"workspaces": {"system": ["HelixAdmin"]}},
                "service:reader": {"workspaces": {"private": ["Reader"]}},
                "*": {"workspaces": {"public": ["Reader"]}},
            },
            "restricted_service_roles": {"service:restricted": "Reader"},
            "endpoints": {
                MODELS: {"get": read, "head": read, "post": write, "delete": write},
                "/catalog": {"get": open_route},
                "/internal": {"get": {**open_route, "callers": ["service_principal"]}},
                "/self": {"get": {**open_route, "callers": ["principal"]}},
                "/blocked": {"get": {**open_route, "deny": True}},
                "/reserved": {
                    "get": {
                        **open_route,
                        "restricted_services_only": True,
                        "allowed_restricted_services": ["service:restricted"],
                    }
                },
            },
        }
    }
    set_policy_data(data)
    yield data
    # Don't leave any of these synthetic grants in the process-wide snapshot.
    set_policy_data({"authz": {"roles": {}, "principals": {}, "endpoints": {}, "workspaces": {}}})


def assert_route(request: dict[str, Any], allowed: bool) -> None:
    assert evaluate("allow", request) == {
        "allowed": allowed,
        "headers": {"X-NHX-Authorized": "true" if allowed else "false"},
    }


@pytest.mark.parametrize(
    ("principal", "path", "method", "allowed"),
    [
        ("editor", PRIVATE, "POST", True),
        ("editor", PRIVATE + "?page=2", "GET", True),
        ("visitor", PRIVATE, "GET", False),
        ("visitor", PUBLIC, "GET", True),
        ("visitor", PUBLIC, "POST", False),
        ("", PUBLIC, "GET", False),
        ("visitor", ALL, "GET", False),
        ("visitor", ALL, "HEAD", False),
        ("editor", ALL, "POST", False),
        ("owner", ALL, "DELETE", False),
        ("service:worker", ALL, "DELETE", True),
        ("service:worker", PRIVATE, "POST", True),
        ("service:reader", PRIVATE, "GET", True),
        ("service:reader", PRIVATE, "POST", False),
        ("service:reader", LEGACY, "PATCH", True),
        ("service:restricted", LEGACY, "PATCH", False),
        ("service:restricted", PRIVATE, "GET", False),
        ("service:restricted", "/reserved", "GET", True),
        ("service:worker", "/reserved", "GET", False),
        ("admin", "/reserved", "GET", False),
        ("service:", LEGACY, "PATCH", False),
        ("visitor", LEGACY, "GET", False),
        ("visitor", "/catalog", "GET", True),
        ("", "/catalog", "GET", False),
        ("service:worker", "/catalog", "PATCH", False),
        ("admin", "/catalog", "PATCH", False),
        ("admin", "/blocked", "GET", False),
        ("service:worker", "/blocked", "GET", False),
        ("service:worker", "/internal", "GET", True),
        ("visitor", "/internal", "GET", False),
        ("admin", "/internal", "GET", True),
        ("service:worker", "/self", "GET", False),
        ("visitor", "/self", "GET", True),
    ],
)
@pytest.mark.usefixtures("snapshot")
def test_routes(principal, path, method, allowed):
    assert_route({"principal_id": principal, "path": path, "method": method}, allowed)


@pytest.mark.parametrize(
    ("principal", "workspace", "permissions", "allowed"),
    [
        ("editor", "private", ["models.read", "models.write"], True),
        ("editor", "private", ["models.read", "models.writer"], False),
        ("editor", "private", ["*"], False),
        ("editor", "private", ["models.*"], False),
        ("owner", "private", ["future.unknown"], True),
        ("owner", "public", ["future.unknown"], False),
        ("editor", "system", ["private/models.write"], True),
        ("editor", "private", ["system/models.write"], False),
        ("visitor", "public", ["models.read"], True),
        ("visitor", "private", ["models.read"], False),
        ("visitor", "system", ["public/models.read"], False),  # Public fallback is for implicit workspace only.
        ("service:reader", "private", ["future.unknown"], False),
        ("service:reader", "system", ["future.unknown"], True),  # Explicit binding is workspace-local.
        ("admin", "private", "models.read", False),
        ("admin", "private", [None], False),
    ],
)
@pytest.mark.usefixtures("snapshot")
def test_permission_queries(principal, workspace, permissions, allowed):
    assert evaluate(
        "has_permissions", {"principal_id": principal, "workspace": workspace, "permissions": permissions}
    ) == {"allowed": allowed}


@pytest.mark.parametrize(
    ("principal", "workspace", "role", "member"),
    [
        ("editor", "private", "Maintainer", True),
        ("editor", "private", "Reader", False),  # Permissions inherit; role membership is exact.
        ("editor", "public", "Maintainer", False),
        ("visitor", "public", "Reader", False),  # Public access is not a personal role binding.
        ("service:worker", "private", "ServiceSystem", True),
        ("service:reader", "private", "ServiceSystem", False),
        ("service:reader", "private", "Reader", True),
    ],
)
@pytest.mark.usefixtures("snapshot")
def test_role_queries(principal, workspace, role, member):
    assert evaluate("has_role", {"principal_id": principal, "workspace": workspace, "role": role}) == {
        "has_role": member
    }


@pytest.mark.parametrize(
    ("workspaces", "expected"),
    [(["system", "public", "private"], ["public", "private"]), ([], []), (["private", None], [])],
)
@pytest.mark.usefixtures("snapshot")
def test_batch_permissions(workspaces, expected):
    assert evaluate(
        "has_permissions", {"principal_id": "editor", "permissions": ["models.read"], "workspaces": workspaces}
    ) == {"allowed_workspaces": expected}


@pytest.mark.parametrize(
    ("scopes", "optional", "required"),
    [
        (["models:read"], True, True),
        (["openid", "platform:read"], True, True),
        (["models:write"], False, False),
        (["models:reader"], False, False),
        (["models:*"], False, False),
        (["*:read", "models:write"], False, False),
        (["*"], True, False),
        (["*:read"], True, False),
        (["models-extra:read"], True, False),
        (["models:read:extra"], True, False),
        ([], True, False),
    ],
)
@pytest.mark.parametrize("principal", ["editor", "admin"])
@pytest.mark.usefixtures("snapshot")
def test_scopes_constrain_even_admin(principal, scopes, optional, required):
    # Recognized API families always narrow the credential. Non-API scopes alone
    # fall back to RBAC only when this credential does not require an API scope.
    request = {"principal_id": principal, "path": PRIVATE, "method": "GET", "scopes": scopes}
    assert_route(request, optional)
    assert_route({**request, "require_api_scope": True}, required)


@pytest.mark.parametrize(
    ("actor", "subject", "allowed"),
    [("service:worker", "editor", True), ("service:reader", "editor", False), ("service:worker", "visitor", False)],
)
@pytest.mark.usefixtures("snapshot")
def test_delegation_requires_both_grants(actor, subject, allowed):
    identity = {"principal_id": actor, "on_behalf_of_principal_id": subject}
    assert_route({**identity, "path": PRIVATE, "method": "GET"}, allowed)
    assert evaluate(
        "has_permissions",
        {
            **identity,
            "workspace": "private",
            "actor_permissions": ["models.delegate"],
            "subject_permissions": ["models.read"],
        },
    ) == {"allowed": allowed}
    assert_route({**identity, "path": LEGACY, "method": "GET"}, False)
    assert_route({**identity, "path": PRIVATE, "method": "POST"}, False)  # No delegated POST branch.


@pytest.mark.parametrize(
    ("claims", "allowed"),
    [
        ({"principal_groups": ["editor"]}, True),
        ({"actor_aliases": ["editor"]}, True),
        ({"actor_account_id": "editor"}, True),
        ({"principal_groups": ["editors"]}, False),
        ({"scopes": ["models:read"]}, False),  # Scope is a ceiling, not an RBAC grant.
        ({"subject_account_id": "editor", "subject_aliases": ["editor"]}, False),
    ],
)
@pytest.mark.usefixtures("snapshot")
def test_direct_identity_claims(claims, allowed):
    assert_route({"principal_id": "unbound", "method": "GET", "path": PRIVATE, **claims}, allowed)


@pytest.mark.usefixtures("snapshot")
def test_header_input_keeps_actor_and_subject_separate():
    headers = {"X-NHX-Principal-ID": "service:worker", "X-NHX-Principal-On-Behalf-Of": "unbound"}
    for claims, allowed in [
        ({"X-NHX-Actor-Aliases": "editor"}, False),
        ({"X-NHX-Subject-Aliases": "alias,editor"}, True),
    ]:
        http = {"method": "GET", "path": PRIVATE, "headers": {**headers, **claims}}
        assert_route({"attributes": {"request": {"http": http}}}, allowed)


@pytest.mark.parametrize(
    "request_body", [{}, {"path": "/catalog", "method": "GET"}, {"principal_id": "editor", "path": PRIVATE}]
)
@pytest.mark.usefixtures("snapshot")
def test_incomplete_requests_deny(request_body):
    assert_route(request_body, False)


def test_replacing_snapshot_revokes_grants_and_removes_routes(snapshot):
    private_read = {"principal_id": "editor", "method": "GET", "path": PRIVATE}
    public_read = {"principal_id": "visitor", "method": "GET", "path": PUBLIC}
    catalog = {"principal_id": "visitor", "method": "GET", "path": "/catalog"}
    for request in [private_read, public_read, catalog]:
        assert_route(request, True)

    replacement = {
        **snapshot["authz"],
        "principals": {"new-reader": {"workspaces": {"private": ["Reader"]}}},
        "endpoints": {MODELS: snapshot["authz"]["endpoints"][MODELS]},
    }
    set_policy_data({"authz": replacement})

    def assert_replacement():
        for request in [private_read, public_read, catalog]:
            assert_route(request, False)
        assert_route({**private_read, "principal_id": "new-reader"}, True)

    assert_replacement()
    reload_policy()
    assert_replacement()
