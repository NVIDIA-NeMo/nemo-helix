# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import contextlib
import logging
import threading
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, patch

import httpx
import jwt
import pytest
import respx
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nhx.common.auth.jwt import JWTValidator
from nhx.common.auth.token_claims import ActorClaims, TokenClaims
from nhx.common.auth.token_resolver import ResolvedBearerToken
from nhx.common.config import AuthConfig, Configuration, HelixConfig
from nhx.common.config.base import (
    AccessKeyConfig,
    OIDCConfidentialClientConfig,
    OIDCConfig,
    OIDCPublicClientConfig,
    OIDCServerSessionsConfig,
    OIDCWorkloadConfig,
    TokenSigningConfig,
)
from nhx.core.auth.api.v2 import authenticate as authenticate_module
from nhx.core.auth.api.v2.authenticate import TokenIssuerBoundaryMisconfigurationError, router
from nhx.core.auth.api.v2.workload_token_exchange import (
    WorkloadTokenExchangeService,
    get_workload_token_exchange_service,
)
from nhx.core.auth.app.access_keys import get_access_key_registry
from nhx.core.auth.app.embedded_pdp import OPAPolicy, evaluate
from nhx.core.auth.app.scope_families import with_scope_families
from nhx.core.auth.oidc_broker.routes import get_credential_store
from nhx.core.auth.oidc_broker.web_session import _principal_from_record
from nhx.core.entities.app.repository import AccountCredentialRecord, AccountCredentialStore


def _private_key_pem() -> bytes:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _assert_no_principal_response_headers(response) -> None:
    for header_name in (
        "X-NHX-Principal-Id",
        "X-NHX-Actor-Account-Id",
        "X-NHX-Principal-Email",
        "X-NHX-Principal-Groups",
        "X-NHX-Actor-Aliases",
        "X-NHX-Principal-On-Behalf-Of",
        "X-NHX-Subject-Account-Id",
        "X-NHX-Subject-Aliases",
        "X-NHX-Principal-On-Behalf-Of-Email",
        "X-NHX-Principal-On-Behalf-Of-Groups",
        "X-NHX-Scopes",
    ):
        assert header_name not in response.headers


class AlwaysActiveAccessKeyRegistry:
    async def is_active(self, jti: str, principal: str, **kwargs) -> bool:
        return True


class RevokedAccessKeyRegistry:
    async def is_active(self, jti: str, principal: str, **kwargs) -> bool:
        return False


class ClaimAwareAccessKeyRegistry:
    def __init__(self) -> None:
        self.claims = None

    async def is_active(self, jti: str, principal: str, **kwargs) -> bool:
        self.claims = kwargs.get("claims")
        return True


@contextmanager
def _test_client(
    config: AuthConfig,
    *,
    workload_token_exchange_service: WorkloadTokenExchangeService | None = None,
    access_key_registry: object | None = None,
    credential_store: AccountCredentialStore | None = None,
) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(router)
    registry = access_key_registry or AlwaysActiveAccessKeyRegistry()
    app.dependency_overrides[get_access_key_registry] = lambda: registry
    if credential_store is None:
        session_store = AsyncMock(spec=AccountCredentialStore)
        session_store.get_active.return_value = None
    else:
        session_store = credential_store
    app.dependency_overrides[get_credential_store] = lambda: session_store
    if workload_token_exchange_service is not None:
        app.dependency_overrides[get_workload_token_exchange_service] = lambda: workload_token_exchange_service
    Configuration.set_override(HelixConfig(base_url="http://testserver"))
    try:
        # Entered so every request shares one event loop, as under a real server; otherwise each
        # request gets its own loop and background work started by one request dies with it.
        with (
            patch("nhx.core.auth.api.v2.authenticate.get_auth_config", return_value=config),
            TestClient(app) as client,
        ):
            yield client
    finally:
        Configuration.clear_override(HelixConfig)


def _auth_config_with_workload_exchange(
    tmp_path,
    *,
    oidc_issuer: str = "https://sso.example.com",
    additional_issuers: list[str] | None = None,
    oidc_jwks_uri: str | None = "https://sso.example.com/jwks",
    token_issuer: str | None = "http://testserver/apis/auth",
) -> AuthConfig:
    private_key_file = tmp_path / "private.pem"
    private_key_file.write_bytes(_private_key_pem())
    return AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            issuer=token_issuer,
            key_id="test-workload",
            private_key_file=str(private_key_file),
        ),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer=oidc_issuer,
            additional_issuers=additional_issuers or [],
            jwks_uri=oidc_jwks_uri,
            workload=OIDCWorkloadConfig(client_id="nemo-helix-workload", audience="nemo-helix"),
        ),
    )


def test_authenticate_access_key_returns_principal_json(tmp_path):
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            issuer="http://testserver/apis/auth",
            key_id="test-access-key",
            private_key_file=str(tmp_path / "private.pem"),
        ),
        access_keys=AccessKeyConfig(enabled=True),
    )
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    claims = TokenClaims(
        subject="alice@example.com",
        email="alice@example.com",
        groups=["team-ml"],
        scopes=["models:read"],
        raw_claims={"jti": "ak_example", "nhx_token_type": "access_key"},
    )
    resolved = ResolvedBearerToken(claims=claims, token_kind="access_key")
    with (
        _test_client(config) as client,
        patch(
            "nhx.core.auth.api.v2.authenticate.resolve_bearer_token",
            new=AsyncMock(return_value=resolved),
        ) as resolver,
    ):
        response = client.post(
            "/authenticate",
            headers={"Authorization": "Bearer signed.jwt.token"},
        )

    assert response.status_code == 200
    assert response.json() == {
        "principal": "alice@example.com",
        "email": "alice@example.com",
        "groups": ["team-ml"],
        "scopes": ["models:read"],
        "jti": "ak_example",
        "token_kind": "access_key",
        "on_behalf_of": None,
        "on_behalf_of_email": None,
        "on_behalf_of_groups": [],
    }
    _assert_no_principal_response_headers(response)
    resolver_call = resolver.await_args
    assert resolver_call is not None
    assert resolver_call.args[:2] == (config, "signed.jwt.token")
    assert len(resolver_call.kwargs["extra_resolvers"]) == 2


def test_authenticate_passes_access_key_claims_for_legacy_record_backfill(tmp_path):
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")),
        access_keys=AccessKeyConfig(enabled=True),
    )
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    claims = TokenClaims(
        subject="alice@example.com",
        email=None,
        groups=[],
        scopes=[],
        raw_claims={
            "iss": "http://testserver/apis/auth",
            "aud": ["nemo-helix-access-key"],
            "sub": "alice@example.com",
            "iat": 1_785_280_000,
            "nbf": 1_785_280_000,
            "jti": "ak_legacy",
            "nhx_token_type": "access_key",
            "nhx_access_key": {"version": 1, "name": "legacy"},
        },
    )
    resolved = ResolvedBearerToken(claims=claims, token_kind="access_key")
    registry = ClaimAwareAccessKeyRegistry()
    with (
        _test_client(config, access_key_registry=registry) as client,
        patch("nhx.core.auth.api.v2.authenticate.resolve_bearer_token", new=AsyncMock(return_value=resolved)),
    ):
        response = client.get("/authenticate", headers={"Authorization": "Bearer signed.jwt.token"})

    assert response.status_code == 200
    assert registry.claims is claims


def test_authenticate_rejects_revoked_access_key(tmp_path):
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")),
        access_keys=AccessKeyConfig(enabled=True),
    )
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    claims = TokenClaims(
        subject="alice@example.com",
        email=None,
        groups=[],
        scopes=[],
        raw_claims={"jti": "ak_revoked", "nhx_token_type": "access_key"},
    )
    resolved = ResolvedBearerToken(claims=claims, token_kind="access_key")
    with (
        _test_client(config, access_key_registry=RevokedAccessKeyRegistry()) as client,
        patch("nhx.core.auth.api.v2.authenticate.resolve_bearer_token", new=AsyncMock(return_value=resolved)),
    ):
        response = client.get("/authenticate", headers={"Authorization": "Bearer signed.jwt.token"})

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid bearer token"


@pytest.mark.parametrize("method", ["DELETE", "HEAD"])
@pytest.mark.parametrize("path", ["/ext-authz", "/ext-authz/apis/entities/v2/workspaces/default"])
def test_ext_authz_accepts_original_request_methods_and_returns_principal_headers(tmp_path, method: str, path: str):
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")),
        access_keys=AccessKeyConfig(enabled=True),
    )
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    claims = TokenClaims(
        subject="writer@example.com",
        email=None,
        groups=[],
        scopes=["models:write"],
        raw_claims={"jti": "ak_writer", "nhx_token_type": "access_key"},
    )
    resolved = ResolvedBearerToken(claims=claims, token_kind="access_key")
    with (
        _test_client(config) as client,
        patch(
            "nhx.core.auth.api.v2.authenticate.resolve_bearer_token",
            new=AsyncMock(return_value=resolved),
        ) as resolver,
    ):
        response = client.request(
            method,
            path,
            headers={"Authorization": "Bearer signed.jwt.token"},
        )

    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["X-NHX-Principal-Id"] == "writer@example.com"
    assert response.headers["X-NHX-Actor-Aliases"] == "writer@example.com"
    assert response.headers["X-NHX-Scopes"] == "models:write"
    resolver.assert_awaited_once()


@pytest.mark.parametrize(
    ("path", "accepted"),
    [
        ("/ext-authz/apis/inference-gateway/v2/workspaces/default/anthropic/-/v1/messages", True),
        ("/ext-authz/apis/entities/v2/workspaces/default", False),
    ],
    ids=["model route", "other route"],
)
def test_ext_authz_reads_x_api_key_only_for_model_routes(tmp_path, path: str, accepted: bool):
    """Anthropic-style clients send their key as `x-api-key`; the gateway accepts it only where they call models."""
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")),
        access_keys=AccessKeyConfig(enabled=True),
    )
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    claims = TokenClaims(
        subject="writer@example.com",
        email=None,
        groups=[],
        scopes=["inference"],
        raw_claims={"jti": "ak_writer", "nhx_token_type": "access_key"},
    )
    resolved = ResolvedBearerToken(claims=claims, token_kind="access_key")
    with (
        _test_client(config) as client,
        patch(
            "nhx.core.auth.api.v2.authenticate.resolve_bearer_token",
            new=AsyncMock(return_value=resolved),
        ) as resolver,
    ):
        response = client.post(path, headers={"x-api-key": "signed.jwt.token"})

    if accepted:
        assert response.status_code == 200
        assert response.headers["X-NHX-Principal-Id"] == "writer@example.com"
        assert resolver.await_args.args[1] == "signed.jwt.token"
    else:
        assert response.status_code == 401
        assert response.json()["detail"] == "Missing bearer token"
        resolver.assert_not_awaited()


def _web_session_config(tmp_path) -> AuthConfig:
    return AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            confidential_client=OIDCConfidentialClientConfig(
                client_id="studio",
                client_secret_env_var="NHX_OIDC_CLIENT_SECRET",
                login_redirect_uri="https://platform.example.com/apis/auth/v2/login/callback",
                authorization_endpoint="https://sso.example.com/authorize",
                token_endpoint="http://sso.example.com/token",
            ),
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="NHX_AUTH_SESSION_ENCRYPTION_KEY"),
        ),
    )


def _web_session_record() -> AccountCredentialRecord:
    now = datetime.now(tz=UTC)
    return AccountCredentialRecord(
        id="account-credential-1",
        owner_account_id="account-1",
        subject_account_id="account-1",
        account_identity_id="identity-1",
        credential_type="web_session",
        lookup_hash="lookup-hash",
        status="ACTIVE",
        issued_at=now,
        expires_at=now + timedelta(hours=8),
        last_used_at=None,
        revoked_at=None,
        revoked_by=None,
        public_metadata={
            "principal_id": "user-1",
            "email": "user@example.com",
            "session_version": 1,
            "groups": ["users"],
            "authz_aliases": ["user-1", "user@example.com"],
        },
        encrypted_payload="encrypted",
        db_version=1,
    )


def test_web_session_without_session_version_is_rejected():
    record = _web_session_record()
    del record.public_metadata["session_version"]

    assert _principal_from_record(record) is None


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("path", ["/ext-authz", "/ext-authz/apis/entities/v2/workspaces/default"])
def test_ext_authz_resolves_web_session_to_principal_headers(tmp_path, method: str, path: str):
    config = _web_session_config(tmp_path)
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    credential_store = AsyncMock(spec=AccountCredentialStore)
    credential_store.get_active.return_value = _web_session_record()

    with _test_client(config, credential_store=credential_store) as client:
        response = client.request(
            method,
            path,
            cookies={"nhx_session": "session-handle"},
        )

    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["X-NHX-Principal-Id"] == "user-1"
    assert response.headers["X-NHX-Actor-Account-Id"] == "account-1"
    assert response.headers["X-NHX-Principal-Email"] == "user@example.com"
    assert response.headers["X-NHX-Principal-Groups"] == "users"
    assert response.headers["X-NHX-Actor-Aliases"] == "user-1,user@example.com"
    credential_store.get_active.assert_awaited_once_with("web_session", "session-handle")


def test_ext_authz_web_session_requires_studio_source_for_mutations(tmp_path):
    config = _web_session_config(tmp_path)
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    credential_store = AsyncMock(spec=AccountCredentialStore)
    credential_store.get_active.return_value = _web_session_record()

    with _test_client(config, credential_store=credential_store) as client:
        rejected = client.post(
            "/ext-authz/apis/entities/v2/workspaces",
            cookies={"nhx_session": "session-handle"},
        )
        rejected_source = client.post(
            "/ext-authz/apis/entities/v2/workspaces",
            cookies={"nhx_session": "session-handle"},
            headers={"X-Source": "Other Client"},
        )
        accepted = client.post(
            "/ext-authz/apis/entities/v2/workspaces",
            cookies={"nhx_session": "session-handle"},
            headers={"X-Source": "NeMo Studio"},
        )

    assert rejected.status_code == 403
    assert rejected_source.status_code == 403
    assert accepted.status_code == 200


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("path", ["/ext-authz", "/ext-authz/apis/entities/v2/workspaces/default"])
def test_ext_authz_rejects_invalid_web_session(tmp_path, method: str, path: str):
    config = _web_session_config(tmp_path)
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    credential_store = AsyncMock(spec=AccountCredentialStore)
    credential_store.get_active.return_value = None

    with _test_client(config, credential_store=credential_store) as client:
        response = client.request(
            method,
            path,
            cookies={"nhx_session": "invalid-session"},
        )

    assert response.status_code == 401
    _assert_no_principal_response_headers(response)
    if method == "GET":
        assert response.json()["detail"] == "Invalid session"


def test_internal_ext_authz_mints_token_for_web_session_in_workload_mode(tmp_path):
    config = _web_session_config(tmp_path)
    config = config.model_copy(
        update={
            "oidc": config.oidc.model_copy(
                update={"workload": OIDCWorkloadConfig(client_id="nemo-helix-workload", audience="nemo-helix")}
            )
        }
    )
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    credential_store = AsyncMock(spec=AccountCredentialStore)
    credential_store.get_active.return_value = _web_session_record()

    with _test_client(config, credential_store=credential_store) as client:
        response = client.get(
            "/ext-authz/apis/entities/v2/workspaces/default",
            cookies={"nhx_session": "session-handle"},
        )

    assert response.status_code == 200
    _assert_no_principal_response_headers(response)
    authorization = response.headers["Authorization"]
    assert authorization.startswith("Bearer ")
    claims = jwt.decode(authorization.removeprefix("Bearer "), options={"verify_signature": False})
    assert claims["sub"] == "user-1"
    assert claims["aud"] == "nemo-helix"
    assert claims["nhx_actor_account_id"] == "account-1"
    assert claims["nhx_actor_aliases"] == ["user-1", "user@example.com"]
    assert claims["exp"] - claims["iat"] == 60


@pytest.mark.parametrize("workload_mode", [False, True])
@pytest.mark.parametrize("header", ["Sec-Fetch-Site", "Sec-Fetch-Mode", "sec-fetch-dest"])
@pytest.mark.parametrize("url", ["/ext-authz", "/ext-authz/apis/entities/v2/workspaces/default"])
def test_ext_authz_refuses_browser_requests_with_a_web_session(tmp_path, workload_mode: bool, header: str, url: str):
    # A same-origin script could otherwise read the minted bearer token from the response.
    config = _web_session_config(tmp_path)
    if workload_mode:
        config = config.model_copy(
            update={
                "oidc": config.oidc.model_copy(
                    update={"workload": OIDCWorkloadConfig(client_id="nemo-helix-workload", audience="nemo-helix")}
                )
            }
        )
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    credential_store = AsyncMock(spec=AccountCredentialStore)
    credential_store.get_active.return_value = _web_session_record()

    with _test_client(config, credential_store=credential_store) as client:
        response = client.get(
            url,
            cookies={"nhx_session": "session-handle"},
            headers={header: "same-origin"},
        )

    assert response.status_code == 403
    assert response.json()["detail"] == "ext-authz is a gateway callout"
    assert "Authorization" not in response.headers
    _assert_no_principal_response_headers(response)
    credential_store.get_active.assert_not_awaited()


def test_ext_authz_fetch_metadata_check_only_applies_to_cookie_only_requests(tmp_path):
    config = _web_session_config(tmp_path)
    credential_store = AsyncMock(spec=AccountCredentialStore)
    credential_store.get_active.return_value = _web_session_record()

    with _test_client(config, credential_store=credential_store) as client:
        response = client.get(
            "/ext-authz",
            cookies={"nhx_session": "session-handle"},
            headers={"Authorization": "Bearer not-a-token", "Sec-Fetch-Site": "same-origin"},
        )

    # An invalid bearer is rejected as a bearer, not by the callout-only check.
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid bearer token"


@pytest.mark.parametrize("source", ["id_token", "access_token"])
@pytest.mark.parametrize("shared_audience", [False, True])
def test_direct_public_credentials_preserve_the_configured_authorization_mode(
    source: Literal["id_token", "access_token"], shared_audience: bool
) -> None:
    issuer = "https://sso.example.com"
    client_id = "helix-public"
    audience = client_id if shared_audience else "helix-api"
    jwks_uri = f"{issuer}/jwks"
    config = AuthConfig(
        enabled=True,
        oidc=OIDCConfig(
            enabled=True,
            issuer=issuer,
            audience=audience,
            jwks_uri=jwks_uri,
            groups_claim="roles",
            public_client=OIDCPublicClientConfig(client_id=client_id, bearer_token_source=source),
        ),
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    jwk["kid"] = "provider"
    now = datetime.now(UTC)
    claims = {"iss": issuer, "sub": "alice", "iat": now, "exp": now + timedelta(minutes=5), "roles": ["helix-editor"]}
    id_token = jwt.encode({**claims, "aud": client_id}, key, algorithm="RS256", headers={"kid": "provider"})
    api_audience_id_token = jwt.encode({**claims, "aud": audience}, key, algorithm="RS256", headers={"kid": "provider"})
    access_token = jwt.encode(
        {**claims, "aud": audience, "scope": "platform:read"},
        key,
        algorithm="RS256",
        headers={"kid": "provider", "typ": "at+jwt"},
    )

    with respx.mock() as provider, _test_client(config) as client:
        provider.get(jwks_uri).mock(return_value=httpx.Response(200, json={"keys": [jwk]}))
        id_response = client.get("/authenticate", headers={"Authorization": f"Bearer {id_token}"})
        access_response = client.get("/authenticate", headers={"Authorization": f"Bearer {access_token}"})
        login_callout = client.get("/ext-authz", headers={"Authorization": f"Bearer {id_token}"})
        if source == "access_token":
            for endpoint in ("/authenticate", "/ext-authz"):
                response = client.get(endpoint, headers={"Authorization": f"Bearer {api_audience_id_token}"})
                assert response.status_code == 401

    if source == "id_token":
        assert id_response.status_code == 200
        assert id_response.json()["token_kind"] == "oidc_id_token"
        assert id_response.json()["scopes"] == []
        assert login_callout.status_code == 200
        assert access_response.status_code == (200 if shared_audience else 401)
        if shared_audience:
            assert access_response.json()["scopes"] == []
        authenticated = id_response.json()
    else:
        assert access_response.status_code == 200
        assert access_response.json()["scopes"] == ["platform:read"]
        assert id_response.status_code == 401
        assert login_callout.status_code == 401
        authenticated = access_response.json()

    assert authenticated["groups"] == ["helix-editor"]
    assets = Path(__file__).parent.parent / "src/nhx/core/auth/assets"
    data = yaml.safe_load((assets / "static-authz.yaml").read_text())
    data["authz"]["principals"] = {"helix-editor": {"workspaces": {"research": ["Editor"]}}}
    data["authz"]["workspaces"] = {"research": {}}
    policy = OPAPolicy(str(assets / "policy.wasm"))
    policy.set_data(with_scope_families(data))
    request = {
        "principal_id": authenticated["principal"],
        "principal_groups": authenticated["groups"],
        "scopes": authenticated["scopes"],
        "path": "/apis/secrets/v2/workspaces/research/secrets",
    }
    with patch("nhx.core.auth.app.embedded_pdp.engine.get_policy", return_value=policy):
        assert evaluate("allow", {**request, "method": "GET"})["allowed"] is True
        assert evaluate("allow", {**request, "method": "POST"})["allowed"] is (source == "id_token")


@pytest.mark.parametrize("source", ["id_token", "access_token"])
def test_introspection_distinguishes_generic_jwt_access_grants_from_id_tokens(
    monkeypatch: pytest.MonkeyPatch, source: Literal["id_token", "access_token"]
) -> None:
    issuer = "https://idp.example.test/setup"
    public_issuer = "https://idp.example.test/public"
    jwks_uri = f"{issuer}/jwks"
    introspection_endpoint = "https://idp.example.test/introspect"
    monkeypatch.setenv("TEST_SETUP_INTROSPECTION_SECRET", "test-secret")
    config = AuthConfig(
        enabled=True,
        oidc=OIDCConfig(
            enabled=True,
            issuer=issuer,
            additional_issuers=[public_issuer],
            audience="setup-client",
            jwks_uri=jwks_uri,
            introspect_jwt_access_tokens=True,
            introspection_endpoint=introspection_endpoint,
            introspection_client_id="setup-client" if source == "id_token" else "api-client",
            introspection_client_secret_env_var="TEST_SETUP_INTROSPECTION_SECRET",
            public_client=OIDCPublicClientConfig(client_id="login-client", bearer_token_source=source),
        ),
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    jwk["kid"] = "provider"
    now = datetime.now(UTC)
    setup = {"iss": issuer, "sub": "alice", "aud": "setup-client", "iat": now, "exp": now + timedelta(minutes=5)}
    headers = {"kid": "provider"}
    login = jwt.encode({**setup, "iss": public_issuer, "aud": "login-client"}, key, algorithm="RS256", headers=headers)
    access = jwt.encode({**setup, "scope": "platform:read"}, key, algorithm="RS256", headers=headers)
    setup_id = jwt.encode(setup, key, algorithm="RS256", headers=headers)
    typed_access = jwt.encode(
        {**setup, "scope": "platform:read"}, key, algorithm="RS256", headers={**headers, "typ": "application/at+jwt"}
    )
    opaque_refresh = "test-opaque-refresh-handle"

    with respx.mock() as provider, _test_client(config) as client:
        provider.get(jwks_uri).mock(return_value=httpx.Response(200, json={"keys": [jwk]}))
        introspection = provider.post(introspection_endpoint).mock(
            side_effect=[
                httpx.Response(200, json={**setup, "iat": 0, "exp": 0, "active": True, "scope": "platform:read"}),
                httpx.Response(200, json={**setup, "iat": 0, "exp": 0, "active": True, "scope": ""}),
                httpx.Response(200, json={"active": False}),
            ]
        )
        login_response = client.get("/authenticate", headers={"Authorization": f"Bearer {login}"})
        if source == "id_token":
            assert login_response.status_code == 200
            assert login_response.json()["token_kind"] == "oidc_id_token"
        else:
            assert login_response.status_code == 401

        typed_response = client.get("/authenticate", headers={"Authorization": f"Bearer {typed_access}"})
        assert typed_response.status_code == 200
        assert typed_response.json()["scopes"] == ["platform:read"]
        assert introspection.call_count == 0

        access_response = client.get("/authenticate", headers={"Authorization": f"Bearer {access}"})
        assert access_response.status_code == 200
        assert access_response.json()["token_kind"] == "oidc_access_token"
        assert access_response.json()["scopes"] == ["platform:read"]

        for token in (access, setup_id, opaque_refresh):
            assert client.get("/authenticate", headers={"Authorization": f"Bearer {token}"}).status_code == 401
        assert introspection.call_count == 3
        assert introspection.calls[0].request.headers["Authorization"].startswith("Basic ")


def test_authenticate_oidc_access_token_with_actor_returns_direct_principal_json(tmp_path):
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            public_client=OIDCPublicClientConfig(client_id="nemo-helix-cli"),
        ),
    )
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    claims = TokenClaims(
        subject="user:alice",
        email="alice@example.test",
        groups=["researchers"],
        scopes=["models.read"],
        raw_claims={
            "sub": "user:alice",
            "email": "alice@example.test",
            "groups": "researchers",
            "act": {"sub": "service:jobs", "groups": "system:serviceaccounts"},
        },
        actor=ActorClaims(subject="service:jobs", groups=["system:serviceaccounts"]),
    )
    resolved = ResolvedBearerToken(claims=claims, token_kind="oidc_access_token")

    with (
        _test_client(config) as client,
        patch(
            "nhx.core.auth.api.v2.authenticate.resolve_bearer_token",
            new=AsyncMock(return_value=resolved),
        ),
    ):
        response = client.get("/authenticate", headers={"Authorization": "Bearer oidc.token"})

    assert response.status_code == 200
    assert response.json() == {
        "principal": "user:alice",
        "email": "alice@example.test",
        "groups": ["researchers"],
        "scopes": ["models.read"],
        "jti": None,
        "token_kind": "oidc_access_token",
        "on_behalf_of": None,
        "on_behalf_of_email": None,
        "on_behalf_of_groups": [],
    }
    _assert_no_principal_response_headers(response)


def test_authenticate_rejects_unresolved_bearer_token(tmp_path):
    config = AuthConfig(enabled=True, token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")))
    (tmp_path / "private.pem").write_bytes(_private_key_pem())

    with (
        _test_client(config) as client,
        patch("nhx.core.auth.api.v2.authenticate.resolve_bearer_token", new=AsyncMock(return_value=None)),
    ):
        response = client.get("/authenticate", headers={"Authorization": "Bearer invalid.token"})

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid bearer token"


def test_authenticate_workload_access_token_returns_principal_json(tmp_path):
    private_key_file = tmp_path / "private.pem"
    private_key_file.write_bytes(_private_key_pem())
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            issuer="http://testserver/apis/auth",
            key_id="test-workload",
            private_key_file=str(private_key_file),
        ),
        oidc=OIDCConfig(workload=OIDCWorkloadConfig(client_id="nemo-helix-workload", audience="nemo-helix")),
    )
    signing_key = WorkloadTokenExchangeService().workload_signing_key(config)
    now = datetime.now(tz=UTC)
    token = jwt.encode(
        {
            "iss": "http://testserver/apis/auth",
            "sub": "system:serviceaccount:nemo:job",
            "aud": "nemo-helix",
            "iat": now,
            "nbf": now,
            "exp": now + timedelta(minutes=5),
            "scope": "openid email groups",
            "groups": "team-ml,team-ai",
        },
        signing_key.private_key,
        algorithm="RS256",
        headers={"kid": signing_key.kid},
    )
    with _test_client(config) as client:
        response = client.get(
            "/authenticate",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    assert response.json() == {
        "principal": "system:serviceaccount:nemo:job",
        "email": None,
        "groups": ["team-ml", "team-ai"],
        "scopes": ["openid", "email", "groups"],
        "jti": None,
        "token_kind": "workload_access_token",
        "on_behalf_of": None,
        "on_behalf_of_email": None,
        "on_behalf_of_groups": [],
    }
    _assert_no_principal_response_headers(response)


def test_authenticate_delegated_workload_access_token_returns_resolved_principal_json(tmp_path):
    private_key_file = tmp_path / "private.pem"
    private_key_file.write_bytes(_private_key_pem())
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            issuer="http://testserver/apis/auth",
            key_id="test-workload",
            private_key_file=str(private_key_file),
        ),
        oidc=OIDCConfig(workload=OIDCWorkloadConfig(client_id="nemo-helix-workload", audience="nemo-helix")),
    )
    signing_key = WorkloadTokenExchangeService().workload_signing_key(config)
    now = datetime.now(tz=UTC)
    token = jwt.encode(
        {
            "iss": "http://testserver/apis/auth",
            "sub": "submitter@example.com",
            "email": "submitter@example.com",
            "aud": "nemo-helix",
            "iat": now,
            "nbf": now,
            "exp": now + timedelta(minutes=5),
            "scope": "openid email groups",
            "groups": "workspace-editors",
            "act": {
                "sub": "system:serviceaccount:nemo:job",
                "groups": ["system:serviceaccounts", "nemo-jobs"],
            },
        },
        signing_key.private_key,
        algorithm="RS256",
        headers={"kid": signing_key.kid},
    )
    with _test_client(config) as client:
        response = client.get(
            "/authenticate",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    assert response.json()["token_kind"] == "workload_access_token"
    assert response.json() == {
        "principal": "system:serviceaccount:nemo:job",
        "email": None,
        "groups": ["system:serviceaccounts", "nemo-jobs"],
        "scopes": ["openid", "email", "groups"],
        "jti": None,
        "token_kind": "workload_access_token",
        "on_behalf_of": "submitter@example.com",
        "on_behalf_of_email": "submitter@example.com",
        "on_behalf_of_groups": ["workspace-editors"],
    }
    _assert_no_principal_response_headers(response)


def test_ext_authz_delegated_workload_access_token_returns_no_trusted_headers_in_token_exchange_mode(tmp_path):
    private_key_file = tmp_path / "private.pem"
    private_key_file.write_bytes(_private_key_pem())
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            issuer="http://testserver/apis/auth",
            key_id="test-workload",
            private_key_file=str(private_key_file),
        ),
        oidc=OIDCConfig(workload=OIDCWorkloadConfig(client_id="nemo-helix-workload", audience="nemo-helix")),
    )
    signing_key = WorkloadTokenExchangeService().workload_signing_key(config)
    now = datetime.now(tz=UTC)
    token = jwt.encode(
        {
            "iss": "http://testserver/apis/auth",
            "sub": "submitter@example.com",
            "email": "submitter@example.com",
            "aud": "nemo-helix",
            "iat": now,
            "nbf": now,
            "exp": now + timedelta(minutes=5),
            "scope": "openid email groups",
            "groups": "workspace-editors",
            "act": {
                "sub": "system:serviceaccount:nemo:job",
                "groups": ["system:serviceaccounts", "nemo-jobs"],
            },
        },
        signing_key.private_key,
        algorithm="RS256",
        headers={"kid": signing_key.kid},
    )
    with _test_client(config) as client:
        response = client.get(
            "/ext-authz/apis/entities/v2/workspaces/default",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    assert response.content == b""
    _assert_no_principal_response_headers(response)


def test_authenticate_workload_subject_token_uses_resolver_callback(tmp_path):
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")),
        oidc=OIDCConfig(
            issuer="https://sso.example.com/application/o/nemo-cli/",
            public_client=OIDCPublicClientConfig(client_id="nemo-helix-cli"),
            workload=OIDCWorkloadConfig(
                client_id="nemo-helix-workload",
                subject_jwks_uri="https://sso.example.com/application/o/nemo-workload/jwks/",
                subject_issuers=["https://sso.example.com/application/o/nemo-workload/"],
            ),
        ),
    )
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    subject_claims = {
        "sub": "svc-nemo",
        "email": "svc-nemo@example.com",
        "groups": "nemo-workloads",
        "scope": "openid email groups",
    }
    exchange_service = WorkloadTokenExchangeService()

    async def resolve_via_subject_callback(config_arg, token_arg, **kwargs):
        assert config_arg == config
        assert token_arg == "workload.subject.token"
        extra_resolvers = kwargs["extra_resolvers"]
        assert len(extra_resolvers) == 2
        return await extra_resolvers[1](token_arg)

    with (
        _test_client(config, workload_token_exchange_service=exchange_service) as client,
        patch(
            "nhx.core.auth.api.v2.authenticate.resolve_bearer_token",
            new=AsyncMock(side_effect=resolve_via_subject_callback),
        ),
        patch.object(exchange_service, "decode_jwt_subject_token", new=AsyncMock(return_value=subject_claims)),
    ):
        response = client.get("/authenticate", headers={"Authorization": "Bearer workload.subject.token"})

    assert response.status_code == 200
    assert response.json()["principal"] == "svc-nemo"
    assert response.json()["token_kind"] == "workload_subject_token"
    assert response.json()["on_behalf_of"] is None
    assert response.json()["on_behalf_of_email"] is None
    assert response.json()["on_behalf_of_groups"] == []
    _assert_no_principal_response_headers(response)


def test_authenticate_invalid_workload_access_token_returns_401(tmp_path):
    private_key_file = tmp_path / "private.pem"
    private_key_file.write_bytes(_private_key_pem())
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            issuer="http://testserver/apis/auth",
            key_id="test-workload",
            private_key_file=str(private_key_file),
        ),
        oidc=OIDCConfig(workload=OIDCWorkloadConfig(client_id="nemo-helix-workload", audience="nemo-helix")),
    )
    with _test_client(config) as client:
        response = client.get(
            "/authenticate",
            headers={"Authorization": "Bearer not-a-jwt"},
        )

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid bearer token"


def test_authenticate_workload_access_token_surfaces_signing_key_misconfiguration(caplog, tmp_path):
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "missing-private.pem")),
        oidc=OIDCConfig(workload=OIDCWorkloadConfig(client_id="nemo-helix-workload", audience="nemo-helix")),
    )
    with _test_client(config) as client, caplog.at_level(logging.ERROR, logger="nhx.core.auth.api.v2.authenticate"):
        response = client.get(
            "/authenticate",
            headers={"Authorization": "Bearer signed.jwt.token"},
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "Workload token authentication is misconfigured"
    assert "Failed to load workload access token signing key" in caplog.text


def test_authenticate_fails_closed_when_oidc_issuer_matches_workload_token_issuer(tmp_path):
    config = _auth_config_with_workload_exchange(
        tmp_path,
        oidc_issuer="http://testserver/apis/auth",
        token_issuer="http://testserver/apis/auth",
    )

    with _test_client(config) as client:
        response = client.get("/authenticate", headers={"Authorization": "Bearer token"})

    assert response.status_code == 500
    assert response.json()["detail"] == "Authentication token issuers are misconfigured"


def test_authenticate_fails_closed_when_additional_oidc_issuer_matches_workload_token_issuer(tmp_path):
    config = _auth_config_with_workload_exchange(
        tmp_path,
        additional_issuers=["http://testserver/apis/auth"],
        token_issuer="http://testserver/apis/auth",
    )

    with _test_client(config) as client:
        response = client.get("/authenticate", headers={"Authorization": "Bearer token"})

    assert response.status_code == 500
    assert response.json()["detail"] == "Authentication token issuers are misconfigured"


def test_authenticate_fails_closed_when_oidc_jwks_uri_matches_workload_jwks_uri(tmp_path):
    config = _auth_config_with_workload_exchange(
        tmp_path,
        oidc_jwks_uri="http://testserver/apis/auth/jwks",
    )

    with _test_client(config) as client:
        response = client.get("/authenticate", headers={"Authorization": "Bearer token"})

    assert response.status_code == 500
    assert response.json()["detail"] == "Authentication token issuers are misconfigured"


def test_authenticate_fails_closed_when_discovered_oidc_jwks_uri_matches_workload_jwks_uri(tmp_path):
    config = _auth_config_with_workload_exchange(
        tmp_path,
        oidc_jwks_uri=None,
    )

    with (
        _test_client(config) as client,
        patch.object(
            JWTValidator,
            "_discover_oidc_config",
            new=AsyncMock(return_value={"jwks_uri": "http://testserver/apis/auth/jwks"}),
        ),
    ):
        response = client.get("/authenticate", headers={"Authorization": "Bearer token"})

    assert response.status_code == 500
    assert response.json()["detail"] == "Authentication token issuers are misconfigured"


def test_authenticate_fails_closed_when_oidc_jwks_contains_workload_public_key_material(tmp_path):
    config = _auth_config_with_workload_exchange(tmp_path)
    service = WorkloadTokenExchangeService()
    mirrored_jwk = {**service.public_jwk(config), "kid": "idp-key"}

    with (
        _test_client(config, workload_token_exchange_service=service) as client,
        patch.object(JWTValidator, "jwks", new=AsyncMock(return_value={"keys": [mirrored_jwk]})),
    ):
        response = client.get("/authenticate", headers={"Authorization": "Bearer token"})

    assert response.status_code == 500
    assert response.json()["detail"] == "Authentication token issuers are misconfigured"


def test_authenticate_allows_same_kid_when_oidc_jwks_key_material_differs(tmp_path):
    config = _auth_config_with_workload_exchange(tmp_path)
    other_private_key_file = tmp_path / "other-private.pem"
    other_private_key_file.write_bytes(_private_key_pem())
    other_config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            issuer="https://other.example.test",
            key_id="test-workload",
            private_key_file=str(other_private_key_file),
        ),
    )
    service = WorkloadTokenExchangeService()
    idp_jwk = service.public_jwk(other_config)
    claims = TokenClaims(
        subject="user:alice",
        email="alice@example.test",
        groups=["researchers"],
        scopes=[],
        raw_claims={},
    )
    resolved = ResolvedBearerToken(claims=claims, token_kind="oidc_access_token")

    with (
        _test_client(config, workload_token_exchange_service=service) as client,
        patch.object(JWTValidator, "jwks", new=AsyncMock(return_value={"keys": [idp_jwk]})),
        patch(
            "nhx.core.auth.api.v2.authenticate.resolve_bearer_token",
            new=AsyncMock(return_value=resolved),
        ),
    ):
        response = client.get("/authenticate", headers={"Authorization": "Bearer token"})

    assert response.status_code == 200
    assert response.json()["principal"] == "user:alice"
    assert response.json()["on_behalf_of"] is None
    _assert_no_principal_response_headers(response)


def test_authenticate_openapi_hides_ext_authz_and_documents_obo_fields(tmp_path):
    config = AuthConfig(enabled=True, token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")))
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    with _test_client(config) as client:
        if not isinstance(client.app, FastAPI):
            raise AssertionError("test client app is not a FastAPI app")
        openapi = client.app.openapi()

    assert "/ext-authz" not in openapi["paths"]
    assert "/ext-authz/{original_path}" not in openapi["paths"]
    for method in ("get", "post"):
        responses = openapi["paths"]["/authenticate"][method]["responses"]
        assert responses["200"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/AuthenticateResponse"
        }
        assert responses["401"]["description"] == "Missing or invalid bearer token"
        assert responses["401"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/AuthenticateErrorResponse"
        }
        assert responses["500"]["description"] == "Bearer token authentication is misconfigured"
        assert responses["500"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/AuthenticateErrorResponse"
        }

    authenticate_schema = openapi["components"]["schemas"]["AuthenticateResponse"]
    assert authenticate_schema["properties"]["email"]["nullable"] is True
    assert authenticate_schema["properties"]["jti"]["nullable"] is True
    assert authenticate_schema["properties"]["on_behalf_of"]["nullable"] is True
    assert authenticate_schema["properties"]["on_behalf_of_email"]["nullable"] is True
    assert authenticate_schema["properties"]["on_behalf_of_groups"]["items"]["type"] == "string"
    assert authenticate_schema["properties"]["token_kind"]["enum"] == [
        "access_key",
        "oidc_access_token",
        "oidc_id_token",
        "workload_access_token",
        "workload_subject_token",
    ]


def test_authenticate_rejects_missing_bearer_token(tmp_path):
    config = AuthConfig(enabled=True, token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")))
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    with _test_client(config) as client:
        response = client.post("/authenticate")

    assert response.status_code == 401
    assert response.json()["detail"] == "Missing bearer token"


def test_authenticate_rejects_malformed_bearer_token(tmp_path):
    config = AuthConfig(enabled=True, token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")))
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    with _test_client(config) as client:
        response = client.post("/authenticate", headers={"Authorization": "Bearer token extra"})

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid bearer token"


def test_authenticate_prefixed_callout_route_is_removed(tmp_path):
    config = AuthConfig(enabled=True, token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")))
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    with _test_client(config) as client:
        response = client.get(
            "/authenticate/apis/entities/v2/workspaces/default",
            headers={"Authorization": "Bearer token"},
        )

    assert response.status_code == 404


def test_authenticate_non_json_callout_methods_are_removed(tmp_path):
    config = AuthConfig(enabled=True, token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")))
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    with _test_client(config) as client:
        response = client.put("/authenticate", headers={"Authorization": "Bearer token"})

    assert response.status_code == 405


def test_access_key_specific_authenticate_route_is_removed(tmp_path):
    config = AuthConfig(enabled=True, token_signing=TokenSigningConfig(private_key_file=str(tmp_path / "private.pem")))
    (tmp_path / "private.pem").write_bytes(_private_key_pem())
    with _test_client(config) as client:
        response = client.post("/v2/access-keys/authenticate")

    assert response.status_code == 404


def _workload_access_token(config: AuthConfig) -> str:
    signing_key = WorkloadTokenExchangeService().workload_signing_key(config)
    now = datetime.now(tz=UTC)
    return jwt.encode(
        {
            "iss": "http://testserver/apis/auth",
            "sub": "system:serviceaccount:nemo:job",
            "aud": "nemo-helix",
            "iat": now,
            "nbf": now,
            "exp": now + timedelta(minutes=5),
            "scope": "openid",
        },
        signing_key.private_key,
        algorithm="RS256",
        headers={"kid": signing_key.kid},
    )


def test_ext_authz_reuses_idp_discovery_and_jwks_across_requests(tmp_path):
    """Every gateway request runs this callout under Envoy's 5s timeout, so it must not refetch
    the IdP's discovery document and JWKS each time; a slow IdP turned that into 503s."""
    config = _auth_config_with_workload_exchange(tmp_path, oidc_jwks_uri=None)
    token = _workload_access_token(config)

    with respx.mock(assert_all_called=False) as idp:
        discovery = idp.get("https://sso.example.com/.well-known/openid-configuration").mock(
            return_value=httpx.Response(200, json={"jwks_uri": "https://sso.example.com/jwks"})
        )
        idp_jwks = idp.get("https://sso.example.com/jwks").mock(return_value=httpx.Response(200, json={"keys": []}))
        with _test_client(config, workload_token_exchange_service=WorkloadTokenExchangeService()) as client:
            for _ in range(3):
                response = client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"})
                assert response.status_code == 200, response.text

    assert discovery.call_count == 1
    assert idp_jwks.call_count == 1


def test_ext_authz_does_not_wait_on_an_unreachable_idp_for_every_request(tmp_path):
    """The issuer check is skipped when the IdP cannot be read, as before, but retried only after a
    pause, so an unavailable IdP costs one request its timeout instead of every request."""
    config = _auth_config_with_workload_exchange(tmp_path, oidc_jwks_uri=None)
    token = _workload_access_token(config)

    with respx.mock(assert_all_called=False) as idp:
        discovery = idp.get("https://sso.example.com/.well-known/openid-configuration").mock(
            side_effect=httpx.ConnectTimeout("IdP is not answering")
        )
        with _test_client(config, workload_token_exchange_service=WorkloadTokenExchangeService()) as client:
            for _ in range(3):
                response = client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"})
                assert response.status_code == 200, response.text

    assert discovery.call_count == 1


def test_authenticate_keeps_failing_closed_while_a_misconfiguration_is_cached(tmp_path):
    config = _auth_config_with_workload_exchange(tmp_path)
    service = WorkloadTokenExchangeService()
    mirrored_jwk = {**service.public_jwk(config), "kid": "idp-key"}
    idp_jwks = AsyncMock(return_value={"keys": [mirrored_jwk]})

    with (
        _test_client(config, workload_token_exchange_service=service) as client,
        patch.object(JWTValidator, "jwks", new=idp_jwks),
    ):
        responses = [client.get("/authenticate", headers={"Authorization": "Bearer token"}) for _ in range(2)]

    assert [response.status_code for response in responses] == [500, 500]
    assert idp_jwks.await_count == 1


def test_ext_authz_keeps_idp_caches_per_app(tmp_path):
    config = _auth_config_with_workload_exchange(tmp_path, oidc_jwks_uri=None)
    token = _workload_access_token(config)

    with respx.mock(assert_all_called=False) as idp:
        discovery = idp.get("https://sso.example.com/.well-known/openid-configuration").mock(
            return_value=httpx.Response(200, json={"jwks_uri": "https://sso.example.com/jwks"})
        )
        idp.get("https://sso.example.com/jwks").mock(return_value=httpx.Response(200, json={"keys": []}))
        for _ in range(2):
            with _test_client(config, workload_token_exchange_service=WorkloadTokenExchangeService()) as client:
                response = client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"})
                assert response.status_code == 200, response.text

    assert discovery.call_count == 2


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def verdict_clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    """Drive the issuer-boundary reuse windows without touching the event loop's clock."""
    clock = _FakeClock()
    monkeypatch.setattr(authenticate_module, "time", clock)
    return clock


def _finish_issuer_boundary_recheck(client: TestClient) -> None:
    """Wait, on the app's event loop, for a background issuer-boundary recheck to complete."""
    app, portal = client.app, client.portal
    assert isinstance(app, FastAPI) and portal is not None

    async def finish() -> None:
        recheck = app.state.issuer_boundary._recheck_task
        if recheck is not None:
            await recheck

    portal.call(finish)


def test_ext_authz_fails_closed_once_a_recovered_idp_shows_a_misconfiguration(tmp_path, verdict_clock):
    """An unverified verdict must not outlive its window: when the IdP answers again and its JWKS
    holds NeMo's signing key, authentication fails closed as soon as the recheck finishes."""
    config = _auth_config_with_workload_exchange(tmp_path)
    service = WorkloadTokenExchangeService()
    mirrored_jwk = {**service.public_jwk(config), "kid": "idp-key"}
    token = _workload_access_token(config)

    with respx.mock(assert_all_called=False) as idp:
        idp_jwks = idp.get("https://sso.example.com/jwks").mock(side_effect=httpx.ConnectTimeout("IdP is down"))
        with _test_client(config, workload_token_exchange_service=service) as client:
            assert client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"}).status_code == 200

            idp_jwks.mock(side_effect=None, return_value=httpx.Response(200, json={"keys": [mirrored_jwk]}))
            verdict_clock.now += 10
            assert client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"}).status_code == 200

            # The expired verdict still answers while the recheck runs in the background.
            verdict_clock.now += 21
            assert client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"}).status_code == 200
            _finish_issuer_boundary_recheck(client)
            response = client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 500
    assert response.json()["detail"] == "Authentication token issuers are misconfigured"


def test_authenticate_recovers_once_the_idp_misconfiguration_is_fixed(tmp_path, verdict_clock):
    """A misconfigured verdict is rechecked against the IdP as it is now, not a cached JWKS, so a
    fix on the IdP side is picked up without restarting the service."""
    config = _auth_config_with_workload_exchange(tmp_path)
    service = WorkloadTokenExchangeService()
    mirrored_jwk = {**service.public_jwk(config), "kid": "idp-key"}
    token = _workload_access_token(config)

    with respx.mock(assert_all_called=False) as idp:
        idp_jwks = idp.get("https://sso.example.com/jwks").mock(
            return_value=httpx.Response(200, json={"keys": [mirrored_jwk]})
        )
        with _test_client(config, workload_token_exchange_service=service) as client:
            assert client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"}).status_code == 500

            idp_jwks.mock(return_value=httpx.Response(200, json={"keys": []}))
            verdict_clock.now += 10
            assert client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"}).status_code == 500

            # A misconfiguration keeps failing closed until the recheck clears it.
            verdict_clock.now += 21
            assert client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"}).status_code == 500
            _finish_issuer_boundary_recheck(client)
            response = client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_concurrent_ext_authz_calls_share_one_idp_fetch(tmp_path):
    """A burst of gateway requests while the IdP is slow waits on one boundary check, rather than
    each request fetching discovery and JWKS itself."""
    config = _auth_config_with_workload_exchange(tmp_path, oidc_jwks_uri=None)
    token = await asyncio.to_thread(_workload_access_token, config)

    async def slow_discovery(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.2)
        return httpx.Response(200, json={"jwks_uri": "https://sso.example.com/jwks"})

    with respx.mock(assert_all_called=False) as idp:
        discovery = idp.get("https://sso.example.com/.well-known/openid-configuration").mock(side_effect=slow_discovery)
        idp_jwks = idp.get("https://sso.example.com/jwks").mock(return_value=httpx.Response(200, json={"keys": []}))
        with _test_client(config, workload_token_exchange_service=WorkloadTokenExchangeService()) as client:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app), base_url="http://testserver"
            ) as async_client:
                responses = await asyncio.gather(
                    *(async_client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"}) for _ in range(5))
                )

    assert [response.status_code for response in responses] == [200] * 5
    assert discovery.call_count == 1
    assert idp_jwks.call_count == 1


def test_issuer_boundary_starts_afresh_when_the_auth_config_changes(tmp_path):
    """A verdict belongs to the config it was checked against; a new config on the same app must
    not inherit it."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    config_a = _auth_config_with_workload_exchange(tmp_path / "a")
    config_b = _auth_config_with_workload_exchange(tmp_path / "b")
    service = WorkloadTokenExchangeService()
    jwks_with_key_a = {"keys": [{**service.public_jwk(config_a), "kid": "idp-key"}]}
    token_b = _workload_access_token(config_b)

    with respx.mock(assert_all_called=False) as idp:
        idp.get("https://sso.example.com/jwks").mock(return_value=httpx.Response(200, json=jwks_with_key_a))
        with _test_client(config_a, workload_token_exchange_service=service) as client:
            assert client.get("/authenticate", headers={"Authorization": "Bearer token"}).status_code == 500

            with patch("nhx.core.auth.api.v2.authenticate.get_auth_config", return_value=config_b):
                response = client.get("/ext-authz", headers={"Authorization": f"Bearer {token_b}"})

    assert response.status_code == 200, response.text


def test_ext_authz_answers_from_the_expired_verdict_while_a_slow_recheck_runs(tmp_path, verdict_clock):
    """Rechecking an expired verdict must not hold up requests: they answer from the current
    verdict while one background task waits on the IdP."""
    config = _auth_config_with_workload_exchange(tmp_path)
    token = _workload_access_token(config)
    idp_answers = asyncio.Event()

    async def slow_jwks(request: httpx.Request) -> httpx.Response:
        # Bounded so a recheck that blocks requests fails this test instead of hanging it.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(idp_answers.wait(), timeout=5)
        return httpx.Response(200, json={"keys": []})

    with respx.mock(assert_all_called=False) as idp:
        idp_jwks = idp.get("https://sso.example.com/jwks").mock(return_value=httpx.Response(200, json={"keys": []}))
        with _test_client(config, workload_token_exchange_service=WorkloadTokenExchangeService()) as client:
            assert client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"}).status_code == 200

            idp_jwks.mock(side_effect=slow_jwks)
            verdict_clock.now += 3601
            for _ in range(3):
                response = client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"})
                assert response.status_code == 200, response.text

            app, portal = client.app, client.portal
            assert isinstance(app, FastAPI) and portal is not None
            recheck = app.state.issuer_boundary._recheck_task
            assert recheck is not None and not recheck.done()
            portal.call(idp_answers.set)
            _finish_issuer_boundary_recheck(client)

    assert idp_jwks.call_count == 2


def test_issuer_boundary_raises_a_new_error_for_each_failed_request(tmp_path, monkeypatch):
    """Re-raising one stored exception would grow its traceback, and keep every failed request's
    frames alive, for as long as the misconfigured verdict is reused."""
    boundary = authenticate_module._IssuerBoundary(_auth_config_with_workload_exchange(tmp_path))

    async def overlapping_issuers(*args: object) -> bool:
        raise TokenIssuerBoundaryMisconfigurationError("OIDC issuer must not match NeMo workload token issuer")

    monkeypatch.setattr(authenticate_module, "_validate_token_issuer_boundary", overlapping_issuers)

    async def failed_checks() -> list[TokenIssuerBoundaryMisconfigurationError]:
        errors = []
        for _ in range(3):
            with pytest.raises(TokenIssuerBoundaryMisconfigurationError) as raised:
                await boundary.check(WorkloadTokenExchangeService())
            errors.append(raised.value)
        return errors

    errors = asyncio.run(failed_checks())

    assert len({id(error) for error in errors}) == 3
    assert len({len(traceback.extract_tb(error.__traceback__)) for error in errors}) == 1


def test_issuer_boundary_is_built_on_the_event_loop_thread(tmp_path, monkeypatch):
    """A sync dependency runs in a worker thread, where concurrent first requests could each build
    their own state; the dependency must run on the event loop."""
    config = _auth_config_with_workload_exchange(tmp_path)
    token = _workload_access_token(config)
    built_on: list[threading.Thread] = []
    build = authenticate_module._IssuerBoundary.__init__

    def recording_build(self: authenticate_module._IssuerBoundary, config: AuthConfig) -> None:
        built_on.append(threading.current_thread())
        build(self, config)

    monkeypatch.setattr(authenticate_module._IssuerBoundary, "__init__", recording_build)
    with respx.mock(assert_all_called=False) as idp:
        idp.get("https://sso.example.com/jwks").mock(return_value=httpx.Response(200, json={"keys": []}))
        with _test_client(config, workload_token_exchange_service=WorkloadTokenExchangeService()) as client:
            assert client.get("/ext-authz", headers={"Authorization": f"Bearer {token}"}).status_code == 200
            portal = client.portal
            assert portal is not None
            event_loop_thread = portal.call(threading.current_thread)

    assert built_on == [event_loop_thread]
