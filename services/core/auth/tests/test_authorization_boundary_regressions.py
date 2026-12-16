# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Small authorization boundary regressions checked against the pre-migration runtime."""

from collections.abc import Iterator

import pytest
from nhx.core.auth.app.embedded_pdp.engine import PolicyEngineError, evaluate, get_policy, set_policy_data


@pytest.fixture
def data() -> Iterator[dict]:
    snapshot = {
        "authz": {
            "endpoints": {},
            "principals": {"member": {"workspaces": {"team": ["Reader"]}}},
            "workspaces": {"team": {}},
            "roles": {"Reader": {"permissions": ["items.read"]}},
        }
    }
    set_policy_data(snapshot)
    yield snapshot
    set_policy_data({"authz": {"roles": {}, "principals": {}, "workspaces": {}, "endpoints": {}}})


@pytest.mark.parametrize(
    ("identity", "expected"), [({}, False), ({"principal_id": ""}, True), ({"principal_id": "unbound"}, True)]
)
@pytest.mark.usefixtures("data")
def test_role_query_distinguishes_missing_identity_from_explicit_value(identity, expected):
    result = evaluate("has_role", {**identity, "actor_aliases": ["member"], "workspace": "team", "role": "Reader"})
    assert result == {"has_role": expected}


def test_held_policy_observes_same_thread_revocation(data):
    handle = get_policy()
    query = {"principal_id": "member", "workspace": "team", "permissions": ["items.read"]}
    assert handle.evaluate(query, 1) == [{"result": {"allowed": True}}]
    set_policy_data({"authz": {**data["authz"], "principals": {}}})
    assert handle.evaluate(query, 1) == [{"result": {"allowed": False}}]


@pytest.mark.parametrize("reverse_declarations", [False, True])
@pytest.mark.parametrize("swap_contracts", [False, True])
def test_equally_specific_conflicting_routes_do_not_grant(data, reverse_declarations, swap_contracts):
    # Each pattern is individually valid and matches this GET. Adding a second
    # with the same specificity must not silently pick a winner by string order.
    open_route = {"get": {"direct": {"actor_perms": []}}}
    closed_route = {"get": {"deny": True}}
    methods = (open_route, closed_route) if swap_contracts else (closed_route, open_route)
    routes = [("/x/{id}/fixed", methods[0]), ("/x/specific/{tail}", methods[1])]
    query = {"principal_id": "member", "method": "GET", "path": "/x/specific/fixed"}
    for path, method in routes:
        set_policy_data({"authz": {**data["authz"], "endpoints": {path: method}}})
        assert evaluate("allow", query)["allowed"] is (method is open_route)
    try:
        set_policy_data(
            {"authz": {**data["authz"], "endpoints": dict(reversed(routes) if reverse_declarations else routes)}}
        )
        result = evaluate("allow", query)
    except PolicyEngineError:
        # A configuration/evaluation error is also fail-closed; only an actual grant breaks the contract.
        return
    assert result == {"allowed": False, "headers": {"X-NHX-Authorized": "false"}}
