# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Competing endpoint patterns and wildcard grants at the authorization API boundary."""

from collections.abc import Iterator

import pytest
from nhx.core.auth.app.embedded_pdp.engine import evaluate, set_policy_data

GATEWAY = "/apis/inference-gateway/v2/workspaces/{workspace}/openai"
HF = "/apis/files/v2/hf"
BOTH = ["models.read", "models.write"]


@pytest.fixture(autouse=True)
def publish_routes_and_grants() -> Iterator[None]:
    read = {"direct": {"actor_perms": ["models.read"]}}
    write = {"direct": {"actor_perms": ["models.write"]}}
    # Match the shipped inference gateway and Hugging Face path shapes. Give the
    # alternatives distinct requirements so selecting the wrong one is observable.
    set_policy_data(
        {
            "authz": {
                "roles": {"Read": {"permissions": ["models.read"]}, "Write": {"permissions": ["models.write"]}},
                "workspaces": {"private": {}, "public": {}},
                "principals": {
                    "reader": {"workspaces": {"private": ["Read"]}},
                    "writer": {"workspaces": {"private": ["Write"], "public": ["Write"]}},
                    "both": {"workspaces": {"private": ["Read", "Write"]}},
                    "*": {"workspaces": {"public": ["Read"]}},
                },
                "endpoints": {
                    GATEWAY + "/-/v1/models": {"get": read},
                    GATEWAY + "/-/{trailing_uri}": {"get": write, "post": write},
                    HF + "/{workspace}/{name}/resolve/{revision}/{path:path}": {"get": read},
                    HF + "/api/models/{workspace}/{name}/revision/{revision}": {"get": read},
                    HF + "/api/models/{path:path}": {"get": {"deny": True}},
                    "/jobs/{workspace}/{name}": {"get": write},
                    "/jobs/{workspace}/status": {"get": read},
                    "/checks/{workspace}": {
                        "get": {
                            "direct": {"actor_perms": BOTH},
                            "delegated": {"actor_perms": BOTH, "subject_perms": BOTH},
                        }
                    },
                },
            }
        }
    )
    yield
    set_policy_data({"authz": {"roles": {}, "workspaces": {}, "principals": {}, "endpoints": {}}})


def assert_route(principal, path, method, expected, **claims):
    assert evaluate("allow", {"principal_id": principal, "method": method, "path": path, **claims}) == {
        "allowed": expected,
        "headers": {"X-NHX-Authorized": "true" if expected else "false"},
    }


@pytest.mark.parametrize(
    ("principal", "method", "suffix", "expected"),
    [
        ("reader", "GET", "/-/v1/models?next=/other", True),
        ("writer", "GET", "/-/v1/models", False),  # Cannot choose the broader GET.
        ("writer", "POST", "/-/v1/models", True),  # Only catch-all supports POST.
        ("writer", "GET", "/-/v1/chat/completions", True),
        ("reader", "GET", "/-/v1/modelset", False),
        ("reader", "GET", "/-/v1/models/", False),
        ("writer", "GET", "/-/v1/models/", True),
        ("writer", "GET", "/v1/models", False),  # Missing literal '-' separator.
        ("writer", "GET", "/-", False),
        ("writer", "GET", "-other/-/v1/models", False),
    ],
)
def test_gateway_suffix_selection(principal, method, suffix, expected):
    assert_route(principal, GATEWAY.format(workspace="private") + suffix, method, expected)


@pytest.mark.parametrize(
    ("principal", "path", "expected"),
    [
        ("writer", "/jobs/private/experiment", True),
        ("writer", "/jobs/private/status", False),
        ("reader", "/jobs/private/status", True),
        ("reader", "/jobs/private/status/", False),
        ("reader", HF + "/private/model/resolve/main/deep/weights.bin", True),
        ("reader", HF + "/api/models/private/model/revision/main", True),
        ("reader", HF + "/api/models/private/model/resolve/main/weights.bin", False),
        (
            "service:worker",
            HF + "/api/models/resolve/main/private/file",
            False,
        ),  # Metadata fence beats the download pattern.
        ("service:worker", HF + "/api/models", False),
    ],
)
def test_variable_segments_and_path_converter(principal, path, expected):
    assert_route(principal, path, "GET", expected)


@pytest.mark.parametrize(
    ("workspace", "principal", "alias", "expected"),
    [
        ("private", "reader", "writer", False),  # Can't union permissions across identity IDs.
        ("private", "unbound", "both", True),  # Can union multiple roles of one ID.
        ("public", "reader", "writer", True),  # The wildcard's read can complement the writer's own permission.
        ("public", "visitor", "reader", False),  # Wildcard alone lacks write.
    ],
)
def test_one_actor_must_cover_all_requirements(workspace, principal, alias, expected):
    claims = {"actor_aliases": [alias]}
    assert_route(principal, f"/checks/{workspace}", "GET", expected, **claims)
    assert evaluate(
        "has_permissions", {"principal_id": principal, "workspace": workspace, "permissions": BOTH, **claims}
    ) == {"allowed": expected}


@pytest.mark.parametrize(
    ("actor", "actor_alias", "subject", "subject_alias", "expected"),
    [
        ("reader", "writer", "both", "unbound", False),
        ("both", "unbound", "writer", "reader", False),
        ("unbound", "both", "unbound", "both", True),
    ],
)
def test_delegated_sides_each_need_a_complete_grant(actor, actor_alias, subject, subject_alias, expected):
    claims = {"actor_aliases": [actor_alias], "on_behalf_of_principal_id": subject, "subject_aliases": [subject_alias]}
    assert_route(actor, "/checks/private", "GET", expected, **claims)
    assert evaluate(
        "has_permissions",
        {
            "principal_id": actor,
            "workspace": "private",
            "actor_permissions": BOTH,
            "subject_permissions": BOTH,
            **claims,
        },
    ) == {"allowed": expected}
