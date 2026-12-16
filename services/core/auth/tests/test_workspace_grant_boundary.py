# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The grant boundary exposes one boolean to direct internal workloads, never a list of identities."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nhx.common.auth import AuthClient, get_auth_client
from nhx.common.auth.models import Principal
from nhx.common.auth.token_claims import ActorClaims, TokenClaims
from nhx.common.auth.token_resolver import ResolvedBearerToken, ResolvedTokenKind
from nhx.common.config import AuthConfig
from nhx.core.auth.api.v2.iam import endpoints
from nhx.core.auth.app.embedded_pdp import engine
from nhx.core.auth.app.scope_families import with_scope_families

SERVICE = "service:openshell"
PATH = "/v2/iam/workspace-grant-boundaries/team"


def make_caller(
    *,
    enabled=True,
    principal=SERVICE,
    subject=SERVICE,
    email=None,
    represented=None,
    token_kind=ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN,
    actor=None,
):
    token = (
        ResolvedBearerToken(
            token_kind=token_kind,
            claims=TokenClaims(subject=subject, email=email, groups=[], scopes=[], raw_claims={}, actor=actor),
        )
        if token_kind is not None
        else None
    )
    return AuthClient(
        principal=Principal(id=principal, email=email, on_behalf_of=represented),
        config=AuthConfig(enabled=enabled),
        resolved_bearer_token=token,
    )


def make_app(caller):
    app = FastAPI()
    app.include_router(endpoints.router)
    app.dependency_overrides[get_auth_client] = lambda: caller
    return app


@pytest.mark.parametrize(
    "auth",
    [
        {"token_kind": None},
        {"token_kind": ResolvedTokenKind.ACCESS_KEY},
        {"token_kind": ResolvedTokenKind.OIDC_ACCESS_TOKEN},
        {"token_kind": ResolvedTokenKind.WORKLOAD_SUBJECT_TOKEN},
        {"principal": "admin", "subject": "admin"},
        {"subject": "service:different"},
        {"actor": ActorClaims(subject="runtime", groups=[])},
        {"represented": "creator"},
        {"email": "creator@example.com"},
    ],
)
def test_boundary_rejects_non_direct_service_workloads(auth, monkeypatch):
    read = AsyncMock()
    monkeypatch.setattr(endpoints, "inspect_workspace_grant_boundary", read)
    with TestClient(make_app(make_caller(**auth))) as client:
        assert client.get(PATH).status_code == 403
    read.assert_not_awaited()


@pytest.mark.parametrize(("enabled", "name", "status"), [(False, "team", 503), (True, "bad--name", 422)])
def test_unavailable_or_invalid_boundary_denies_before_read(enabled, name, status, monkeypatch):
    read = AsyncMock()
    monkeypatch.setattr(endpoints, "inspect_workspace_grant_boundary", read)
    with TestClient(make_app(make_caller(enabled=enabled))) as client:
        assert client.get(f"/v2/iam/workspace-grant-boundaries/{name}").status_code == status
    read.assert_not_awaited()


@pytest.mark.parametrize("limited", [True, False])
def test_boundary_serializes_only_workspace_and_verdict(limited, monkeypatch):
    read = AsyncMock(return_value=limited)
    monkeypatch.setattr(endpoints, "inspect_workspace_grant_boundary", read)
    with TestClient(make_app(make_caller(email=SERVICE))) as client:
        response = client.get(PATH)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"workspace": "team", "only_service_or_platform_admin_grantees": limited}
    read.assert_awaited_once_with("team", SERVICE)


def test_observation_failure_never_returns_a_private_verdict_or_grantee_id(monkeypatch):
    monkeypatch.setattr(
        endpoints,
        "inspect_workspace_grant_boundary",
        AsyncMock(side_effect=ValueError("invalid grant for private-user-id")),
    )
    with TestClient(make_app(make_caller())) as client:
        response = client.get(PATH)
    assert response.status_code == 503
    assert "private-user-id" not in response.text
    assert "only_service_or_platform_admin_grantees" not in response.json()


@pytest.mark.parametrize(
    ("bindings", "limited"),
    [
        ({}, True),
        ({"service:worker": {"team": ["Viewer"]}}, True),
        ({"human": {"team": ["Admin"]}}, False),
        ({"human": {"team": ["Viewer"], "system": ["HelixAdmin"]}}, True),
        ({"*": {"team": ["Reader"], "system": ["HelixAdmin"]}}, False),
        ({"service:bad name": {"team": ["Viewer"]}}, False),
        ({"group:lab": {"other": ["Viewer"]}}, True),
    ],
)
def test_classification_uses_concrete_system_admin_and_service_grants(bindings, limited):
    document = {
        "authz": {
            "roles": {},
            "endpoints": {},
            "principals": {principal: {"workspaces": workspaces} for principal, workspaces in bindings.items()},
        }
    }
    before = engine.get_published_policy_version()
    assert engine.classify_workspace_grants(document, "team", SERVICE) is limited
    assert engine.get_published_policy_version() == before


def test_boundary_route_requires_system_permission_and_matching_scope():
    data = yaml.safe_load((Path(__file__).parents[1] / "src/nhx/core/auth/assets/static-authz.yaml").read_text())
    data["authz"]["roles"]["Inspect"] = {"permissions": ["iam.read"]}
    data["authz"]["principals"] = {
        "service:target": {"workspaces": {"system": ["Viewer"], "team": ["Inspect"]}},
        "service:inspector": {"workspaces": {"system": ["Inspect"]}},
    }
    policy = engine.CedarPolicy()
    policy.set_data(with_scope_families(data))
    query = {"method": "GET", "path": "/apis/auth" + PATH, "scopes": ["auth:read"]}
    assert not policy.decision("allow", {**query, "principal_id": "service:target"})["allowed"]
    assert policy.decision("allow", {**query, "principal_id": "service:inspector"})["allowed"]
    assert not policy.decision("allow", {**query, "principal_id": "service:inspector", "scopes": ["files:read"]})[
        "allowed"
    ]
    assert not policy.decision(
        "allow", {**query, "principal_id": "service:inspector", "on_behalf_of_principal_id": "service:inspector"}
    )["allowed"]
