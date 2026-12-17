# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Cedar runtime boundaries: validated reloads, isolated snapshots and complete native results."""

from types import SimpleNamespace

import pytest
from nhx.core.auth.app.embedded_pdp import cedar_engine, engine


@pytest.fixture(autouse=True)
def reset_policy():
    engine._reset_policy_state_for_testing()
    yield
    engine._reset_policy_state_for_testing()


@pytest.fixture
def reader_snapshot():
    data = {
        "authz": {
            "roles": {"Reader": {"permissions": ["items.read"]}},
            "principals": {"member": {"workspaces": {"system": ["Reader"]}}},
            "endpoints": {"/items": {"get": {"direct": {"actor_perms": ["items.read"]}}}},
        }
    }
    engine.set_policy_data(data)
    return data


@pytest.mark.usefixtures("reader_snapshot")
def test_invalid_schema_reload_preserves_previous_valid_policy(tmp_path, monkeypatch):
    query = {"principal_id": "member", "method": "GET", "path": "/items"}
    handle = engine.get_policy()
    assert handle.decision("allow", query)["allowed"] is True
    for name in ("identity.cedar", "routes.cedar"):
        (tmp_path / name).write_bytes((cedar_engine.ASSETS / name).read_bytes())
    monkeypatch.setattr(cedar_engine, "ASSETS", tmp_path)
    route_policies = tmp_path / "routes.cedar"
    original = route_policies.read_text()
    route_policies.write_text(
        original + '\nforbid(principal, action == Action::"route", resource) when { context.nonexistent };'
    )
    with pytest.raises(engine.PolicyEngineError, match="Invalid Cedar policies"):
        engine.reload_policy()
    assert handle.decision("allow", query)["allowed"] is True

    route_policies.write_text(original + '\nforbid(principal, action == Action::"route", resource);')
    engine.reload_policy()
    assert handle.decision("allow", query)["allowed"] is False


def test_route_document_is_detached_from_evaluator(reader_snapshot):
    query = {"principal_id": "unbound", "method": "GET", "path": "/items"}
    current = engine.get_published_policy_data()
    assert current is not None
    published, version = current
    for document in [reader_snapshot, published]:
        document["authz"]["endpoints"]["/items"]["get"]["direct"]["actor_perms"].clear()
    assert engine.evaluate("allow", query)["allowed"] is False
    assert engine.get_published_policy_version() == version
    engine.set_policy_data(published)
    assert engine.evaluate("allow", query)["allowed"] is True


def test_standalone_and_published_policy_derive_same_scope_families(reader_snapshot):
    reader_snapshot["authz"]["endpoints"]["/items"]["get"]["scopes"] = ["items:read"]
    standalone = engine.CedarPolicy()
    standalone.set_data(reader_snapshot)
    engine.set_policy_data(reader_snapshot)
    for scopes, expected in [([], True), (["items:read"], True), (["items:write"], False)]:
        request = {"principal_id": "member", "method": "GET", "path": "/items", "scopes": scopes}
        assert standalone.decision("allow", request)["allowed"] is expected
        assert engine.evaluate("allow", request)["allowed"] is expected
    assert "scope_families" not in reader_snapshot["authz"]


@pytest.mark.usefixtures("reader_snapshot")
@pytest.mark.parametrize(
    "attributes", [None, [], {"request": 1}, {"request": {"http": False}}, {"request": {"http": {"headers": []}}}]
)
def test_invalid_envoy_record_returns_negative_decision(attributes):
    query = {"principal_id": "member", "workspace": "system", "role": "Reader"}
    assert engine.evaluate("has_role", query) == {"has_role": True}
    assert engine.evaluate("has_role", {**query, "attributes": attributes}) == {"has_role": False}


@pytest.mark.usefixtures("reader_snapshot")
def test_role_budget_includes_final_membership_check(monkeypatch):
    monkeypatch.setattr(engine, "MAX_CHECKS_PER_DECISION", 1)
    monkeypatch.setattr(cedar_engine, "is_authorized_batch", lambda *_a, **_kw: pytest.fail("unexpected native call"))
    with pytest.raises(engine.PolicyEngineError, match="budget"):
        engine.evaluate("has_role", {"principal_id": "member", "workspace": "system", "role": "Reader"})


@pytest.mark.usefixtures("reader_snapshot")
def test_budget_counts_logical_work_before_deduplication(monkeypatch):
    query = {"principal_id": "member", "permissions": ["items.read"], "workspaces": ["system"] * 4}
    # Permission, covers-all, query per row. Identical bindings still cost 4 * 3.
    monkeypatch.setattr(engine, "MAX_CHECKS_PER_DECISION", 12)
    assert engine.evaluate("has_permissions", query) == {"allowed_workspaces": ["system"] * 4}
    monkeypatch.setattr(engine, "MAX_CHECKS_PER_DECISION", 11)
    with pytest.raises(engine.PolicyEngineError, match="budget"):
        engine.evaluate("has_permissions", query)


@pytest.mark.parametrize("fault", ["incomplete", "diagnostic"])
def test_late_native_chunk_error_rejects_entire_workspace_batch(monkeypatch, fault):
    # Distinct bindings require multiple native chunks. An error after positive
    # subdecisions must not return a partial set of allowed workspaces.
    roles = {f"Reader{i}": {"permissions": ["items.read"]} for i in range(129)}
    workspaces = {f"w{i}": [role] for i, role in enumerate(roles)}
    engine.set_policy_data(
        {"authz": {"roles": roles, "principals": {"member": {"workspaces": workspaces}}, "endpoints": {}}}
    )
    authorize = cedar_engine.is_authorized_batch
    good_rows = 0

    def authorize_with_late_fault(requests, *args, **kwargs):
        nonlocal good_rows
        decisions = authorize(requests, *args, **kwargs)
        if good_rows:
            if fault == "incomplete":
                return []
            return [SimpleNamespace(allowed=True, diagnostics=SimpleNamespace(errors=["failed decision"]))] * len(
                requests
            )
        assert all(decision.allowed for decision in decisions)
        good_rows += len(requests)
        return decisions

    monkeypatch.setattr(cedar_engine, "is_authorized_batch", authorize_with_late_fault)
    with pytest.raises(
        engine.PolicyEngineError, match="Incomplete Cedar evaluation batch|Cedar evaluation diagnostics"
    ):
        engine.evaluate(
            "has_permissions", {"principal_id": "member", "permissions": ["items.read"], "workspaces": list(workspaces)}
        )
    assert 0 < good_rows < len(workspaces)
