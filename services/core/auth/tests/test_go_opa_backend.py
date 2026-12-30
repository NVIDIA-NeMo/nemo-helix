# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise the selected Go backend through the same embedded PDP API used by Auth."""

from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import PackageNotFoundError
from threading import Event

import pytest
from nhx.common.config import Configuration
from nhx.core.auth.app.embedded_pdp import engine, go_opa
from nhx.core.auth.config import AuthServiceConfig
from pydantic import ValidationError

Q = {"principal_id": "user", "workspace": "team", "permissions": ["items.read"]}


def document(member: bool):
    return {
        "authz": {
            "roles": {"Viewer": {"permissions": ["items.read"]}},
            "principals": {"user": {"workspaces": {"team": ["Viewer"]}}} if member else {},
            "endpoints": {
                "/items/{workspace}": {"get": {"direct": {"actor_perms": ["items.read"]}, "scopes": ["items:read"]}}
            },
        }
    }


@pytest.fixture
def selected(monkeypatch):
    engine._reset_policy_state_for_testing()
    Configuration.set_override(AuthServiceConfig(enabled=True, embedded_pdp_backend="go-opa"))
    monkeypatch.setattr(engine, "ensure_embedded_policy_wasm", lambda **_: pytest.fail("unexpected WASM fallback"))
    try:
        yield
    finally:
        engine._reset_policy_state_for_testing()
        Configuration.clear_override(AuthServiceConfig)


@pytest.fixture
def native(selected):
    pytest.importorskip("opa_bindings", reason="install opa-golib-python-bindings==0.5.0 to test the native evaluator")
    return engine.get_policy()


def test_missing_go_binding_fails_at_preflight(selected, monkeypatch):
    def missing(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(go_opa, "version", missing)
    with pytest.raises(engine.PolicyEngineError, match="install opa-golib-python-bindings==0.5.0"):
        engine.get_policy()
    assert not engine.has_policy_data()


@pytest.mark.parametrize(
    "settings",
    [
        {"embedded_pdp_cpu_limit": 1500},
        {"embedded_pdp_memory_limit_mb": 256},
        {"policy_decision_point_provider": "opa"},
    ],
)
def test_go_rejects_incompatible_configuration(settings):
    with pytest.raises(ValidationError):
        AuthServiceConfig.model_validate({"embedded_pdp_backend": "go-opa", **settings})


def test_publication_revocation_and_compare_and_swap(native):
    assert isinstance(native, go_opa.GoPolicyRuntime)
    assert not engine.has_policy_data()
    with pytest.raises(engine.PolicyEngineError, match="not loaded"):
        engine.evaluate("has_permissions", Q)
    raw = document(True)
    engine.set_policy_data(raw)
    published = engine.get_published_policy_data()
    assert published is not None
    copy_of_doc, version = published
    for d in (copy_of_doc, raw):
        d["authz"]["principals"].clear()
    route = {"principal_id": "user", "path": "/items/team", "method": "GET"}
    assert engine.evaluate("allow", route) == {"allowed": True, "headers": {"X-NHX-Authorized": "true"}}
    assert engine.evaluate("allow", {**route, "scopes": ["items:write"]})["allowed"] is False
    assert engine.evaluate("has_role", {**Q, "role": "Viewer"}) == {"has_role": True}
    assert engine.evaluate("has_permissions", {**Q, "workspaces": ["other", "team", "team"]}) == {
        "allowed_workspaces": ["team", "team"]
    }
    assert engine.set_policy_data_if_version(document(False), version)
    assert not engine.set_policy_data_if_version(raw, version)
    assert engine.get_published_policy_version() == version + 1
    assert native.evaluate(Q, 1) == [{"result": {"allowed": False}}]
    engine.reload_policy()
    assert engine.evaluate("has_permissions", Q) == {"allowed": False}


def test_failed_build_keeps_previous_generation(native, tmp_path, monkeypatch):
    engine.set_policy_data(document(True))
    previous = engine.get_published_policy_data()
    for path in go_opa.POLICIES.glob("*.rego"):
        (tmp_path / path.name).write_bytes(path.read_bytes())
    (tmp_path / "authz.rego").write_text("package invalid xyz")
    monkeypatch.setattr(go_opa, "POLICIES", tmp_path)
    with pytest.raises(engine.PolicyEngineError, match="preparation failed"):
        engine.reload_policy()
    with pytest.raises(ValueError):
        engine.set_policy_data({"authz": {"endpoints": {"/bad": {"get": {"permissions": ["items.read"]}}}}})
    assert engine.get_published_policy_data() == previous
    assert engine.evaluate("has_permissions", Q) == {"allowed": True}


def test_inflight_read_is_not_closed_during_publication(native, monkeypatch):
    engine.set_policy_data(document(True))
    active = native._engine
    assert active is not None
    original = active.eval_document
    entered, resume, prepared = Event(), Event(), Event()

    def blocking(*args):
        entered.set()
        assert resume.wait(10)
        return original(*args)

    prepare = go_opa._prepare

    def ready(*args):
        replacement = prepare(*args)
        prepared.set()
        return replacement

    monkeypatch.setattr(active, "eval_document", blocking)
    monkeypatch.setattr(go_opa, "_prepare", ready)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(engine.evaluate, "has_permissions", Q)
        try:
            assert entered.wait(10)
            replacing = pool.submit(engine.set_policy_data, document(False))
            assert prepared.wait(10)
            assert not replacing.done()
        finally:
            resume.set()
        assert first.result(10) == {"allowed": True}
        replacing.result(10)
        assert pool.submit(engine.evaluate, "has_permissions", Q).result(10) == {"allowed": False}
