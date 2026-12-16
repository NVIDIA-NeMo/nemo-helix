# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A verified workload receives a narrow Secret operation, not a general service role."""

import pytest
from nhx.core.auth.app.embedded_pdp.engine import evaluate, set_policy_data

SECRET = "/apis/secrets/v2/workspaces/{workspace}/secrets/{name}/access"
REQUEST = {
    "principal_id": "runtime",
    "on_behalf_of_principal_id": "creator",
    "principal_groups": ["readers"],
    "method": "GET",
    "path": SECRET.format(workspace="team", name="key"),
    "verified_workload_delegation": True,
    "scopes": ["secrets:read"],
}


@pytest.fixture
def capabilities():
    contract = {
        "get": {
            "direct": {"actor_perms": ["secrets.access"]},
            "delegated": {"actor_perms": ["secrets.access"], "subject_perms": ["secrets.read"]},
            "scopes": ["secrets:read"],
        }
    }
    authz = {
        "roles": {"DelegatedService": {"permissions": ["secrets.access"]}, "Reader": {"permissions": ["secrets.read"]}},
        "principals": {
            "readers": {"workspaces": {"team": ["Reader"]}},
            "service:limited": {"workspaces": {"team": ["Reader"]}},
        },
        "endpoints": {
            SECRET: contract,
            SECRET.replace("/apis/secrets", "/apis/other"): contract,
            "/jobs": {"get": {"direct": {"actor_perms": []}, "scopes": ["jobs:read"]}},
        },
    }
    for name, callers in [
        ("human", ["principal"]),
        ("mixed", ["principal", "service_principal"]),
        ("internal", ["service_principal"]),
    ]:
        authz["endpoints"]["/audit/{workspace}/" + name] = {
            "get": {"delegated": {"actor_perms": [], "subject_perms": ["secrets.read"]}, "callers": callers}
        }
    set_policy_data({"authz": authz})
    yield authz
    set_policy_data({"authz": {"roles": {}, "principals": {}, "endpoints": {}}})


@pytest.mark.usefixtures("capabilities")
@pytest.mark.parametrize(
    ("override", "allowed"),
    [
        ({}, True),
        ({"verified_workload_delegation": False}, False),
        ({"verified_workload_delegation": "true"}, False),
        ({"principal_groups": []}, False),
        ({"on_behalf_of_principal_id": ""}, False),
        ({"principal_id": "service:limited"}, False),
        ({"path": SECRET.format(workspace="other", name="key")}, False),
        ({"path": REQUEST["path"].replace("/apis/secrets", "/apis/other")}, False),
        ({"method": "POST"}, False),
        ({"scopes": ["jobs:read"]}, False),
    ],
)
def test_verified_secret_operation(override, allowed):
    assert evaluate("allow", {**REQUEST, **override})["allowed"] is allowed


def test_verified_secret_requires_configured_capability(capabilities):
    set_policy_data({"authz": {**capabilities, "roles": {"Reader": capabilities["roles"]["Reader"]}}})
    assert evaluate("allow", REQUEST)["allowed"] is False


@pytest.mark.usefixtures("capabilities")
@pytest.mark.parametrize("verified", [True, False])
def test_secret_fact_does_not_change_other_callers_or_permission_queries(verified):
    claims = {**REQUEST, "verified_workload_delegation": verified}
    for suffix, allowed in [("human", True), ("mixed", True), ("internal", False)]:
        assert evaluate("allow", {**claims, "path": f"/audit/team/{suffix}"})["allowed"] is allowed
    for permission in ["secrets.access", "iam.create", "workspaces.delete"]:
        assert evaluate("has_permissions", {**claims, "workspace": "team", "permissions": [permission]}) == {
            "allowed": False
        }
