# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The batch permission API is an ordered filter, with the same authority as scalar checks."""

import pytest
from nhx.core.auth.app.embedded_pdp.engine import evaluate, set_policy_data


@pytest.fixture(autouse=True)
def workspace_grants():
    set_policy_data(
        {
            "authz": {
                "roles": {
                    "Read": {"permissions": ["items.read"]},
                    "Write": {"permissions": ["items.write"]},
                    "Both": {"includes": ["Read", "Write"]},
                    "ServiceSystem": {"permissions": ["*"]},
                },
                "principals": {
                    "reader": {"workspaces": {"private": ["Read"], "anchor": ["Read"]}},
                    "owner": {"workspaces": {"other": ["Both"], "public": ["Write"], "anchor": ["Read"]}},
                    "writer": {"workspaces": {"private": ["Write"]}},
                    "*": {"workspaces": {"public": ["Read"]}},
                    "service:limited": {"workspaces": {"private": ["Read"]}},
                },
                "restricted_service_roles": {"service:restricted": "Read"},
                "endpoints": {},
            }
        }
    )
    yield
    set_policy_data({"authz": {"roles": {}, "principals": {}, "endpoints": {}}})


@pytest.mark.parametrize(
    ("query", "permitted"),
    [
        (
            {
                "principal_id": "reader",
                "actor_aliases": ["writer", "owner"],
                "permissions": ["items.read", "items.write"],
            },
            {"public", "other"},
        ),
        (
            {
                "principal_id": "reader",
                "actor_aliases": ["writer", "owner"],
                "permissions": ["anchor/items.read", "items.write"],
            },
            {"public", "other"},
        ),
        ({"principal_id": "service:limited", "permissions": ["items.write"]}, {"public", "other", "unknown"}),
        ({"principal_id": "service:restricted", "permissions": ["items.write"]}, set()),
        (
            {"principal_id": "service:restricted", "permissions": ["items.read"]},
            {"public", "private", "other", "unknown"},
        ),
        (
            {
                "principal_id": "reader",
                "actor_aliases": ["owner"],
                "on_behalf_of_principal_id": "unbound",
                "subject_aliases": ["writer"],
                "actor_permissions": ["items.read"],
                "subject_permissions": ["items.write"],
            },
            {"private"},
        ),
        (
            {
                "principal_id": "service:limited",
                "on_behalf_of_principal_id": "reader",
                "subject_aliases": ["owner", "writer"],
                "subject_permissions": ["items.read", "items.write"],
            },
            {"public", "other"},
        ),
    ],
)
def test_batch_matches_scalar_contract(query, permitted):
    workspaces = ["public", "private", "other", "unknown", "other", "public"]
    expected = [ws for ws in workspaces if ws in permitted]
    assert evaluate("has_permissions", {**query, "workspaces": workspaces}) == {"allowed_workspaces": expected}
    for ws in set(workspaces):
        assert evaluate("has_permissions", {**query, "workspace": ws}) == {"allowed": ws in permitted}


def test_batch_rejects_entire_malformed_workspace_list():
    assert evaluate(
        "has_permissions",
        {"principal_id": "owner", "permissions": ["items.write"], "workspaces": ["public", None, "other"]},
    ) == {"allowed_workspaces": []}


def test_many_distinct_workspace_bindings():
    # Every binding differs even when its authorization result matches its neighbor's.
    roles = {f"Role{i}": {"permissions": [f"items.slot{i}"] + (["items.read"] if i % 3 else [])} for i in range(150)}
    bindings = {f"ws-{i}": [f"Role{i}"] for i in range(150)}
    set_policy_data({"authz": {"roles": roles, "principals": {"member": {"workspaces": bindings}}, "endpoints": {}}})
    names = list(reversed(bindings))
    expected = [f"ws-{i}" for i in reversed(range(150)) if i % 3]
    query = {"principal_id": "member", "permissions": ["items.read"]}
    assert evaluate("has_permissions", {**query, "workspaces": names}) == {"allowed_workspaces": expected}
    for name in names:
        assert evaluate("has_permissions", {**query, "workspace": name}) == {"allowed": name in expected}
