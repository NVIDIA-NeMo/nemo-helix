# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, Mock, call
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import jwt.algorithms
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from httpx2 import Response as Httpx2Response
from nemo_helix_plugin.config import Runtime
from nhx.common.auth.access_keys import access_key_jwks_uri, get_platform_signing_key, platform_token_issuer
from nhx.common.auth.broker_tokens import validate_broker_access_token
from nhx.common.auth.dependencies import get_auth_client
from nhx.common.auth.jwt import JWTValidator
from nhx.common.auth.token_claims import TokenClaims, TokenClaimsExtractor
from nhx.common.auth.token_resolver import ResolvedTokenKind, resolve_bearer_token
from nhx.common.config import Configuration, HelixConfig, get_auth_config
from nhx.common.config.base import (
    AuthConfig,
    OIDCConfidentialClientConfig,
    OIDCConfig,
    OIDCPublicClientConfig,
    OIDCServerSessionsConfig,
    OIDCTokenSource,
)
from nhx.common.http_clients import close_shared_http_clients, shared_async_http_client
from nhx.core.auth.api.v2.authenticate import (
    AuthenticateDependencies,
    callout_router,
    get_authenticate_dependencies,
)
from nhx.core.auth.app.bundle import build_authorization_data
from nhx.core.auth.app.embedded_pdp import evaluate, set_policy_data
from nhx.core.auth.config import AuthServiceConfig
from nhx.core.auth.oidc_broker import routes
from nhx.core.auth.oidc_broker.crypto import client_secret_basic_header, pkce_challenge
from nhx.core.auth.oidc_broker.routes import get_credential_store, get_identity_store, get_login_store
from nhx.core.auth.oidc_broker.store import DBAuthLoginTransaction, LoginRecord, OidcLoginStore
from nhx.core.auth.service import AuthService
from nhx.core.entities.app.repository import (
    AccountCredentialConflictError,
    AccountCredentialRecord,
    AccountCredentialType,
)
from nhx.core.entities.app.repository.account_identity import AccountIdentityRecord
from nhx.core.entities.app.repository.sqlalchemy.base import Base
from nhx.platform_runner.server import create_app
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

_CLI_CODE_VERIFIER = "v" * 48
_CLI_CODE_CHALLENGE = pkce_challenge(_CLI_CODE_VERIFIER)
_CLI_STATE = "cli-state-1234567890"
_VALIDATE_PROVIDER_TOKEN = JWTValidator.validate_token


class MemoryLoginStore:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[str, dict[str, str]]] = {}

    async def put(self, kind: str, record_id: str, payload: dict[str, str], ttl_seconds: int) -> None:
        self.rows[record_id] = (kind, dict(payload))

    async def get(self, kind: str, record_id: str) -> LoginRecord | None:
        row = self.rows.get(record_id)
        if row is None or row[0] != kind:
            return None
        return LoginRecord(kind=kind, payload=row[1], expires_at=datetime.now(timezone.utc))

    async def pop(self, kind: str, record_id: str) -> LoginRecord | None:
        record = await self.get(kind, record_id)
        if record is not None:
            del self.rows[record_id]
        return record


class MemoryCredentialStore:
    def __init__(self) -> None:
        self.rows: dict[tuple[AccountCredentialType, str], AccountCredentialRecord] = {}

    async def create(self, **kwargs) -> AccountCredentialRecord:
        handle = kwargs.pop("handle")
        credential_type = kwargs.pop("credential_type")
        subject_account_id = kwargs.pop("subject_account_id", None) or kwargs["owner_account_id"]
        record = AccountCredentialRecord(
            id=f"credential-{credential_type}-{handle}",
            credential_type=credential_type,
            lookup_hash=f"hash:{handle}",
            subject_account_id=subject_account_id,
            status=kwargs.pop("status", "ACTIVE"),
            issued_at=kwargs.pop("issued_at", None) or datetime.now(timezone.utc),
            last_used_at=None,
            revoked_at=None,
            revoked_by=None,
            db_version=1,
            encrypted_payload=kwargs.pop("encrypted_payload", None),
            **kwargs,
        )
        self.rows[(credential_type, handle)] = record
        return record

    async def get_active(self, credential_type: AccountCredentialType, handle: str) -> AccountCredentialRecord | None:
        record = self.rows.get((credential_type, handle))
        if record is None or record.status not in ("ACTIVE", "ROTATING"):
            return None
        return record

    async def consume_active(
        self, credential_type: AccountCredentialType, handle: str
    ) -> AccountCredentialRecord | None:
        record = await self.get_active(credential_type, handle)
        if record is not None:
            del self.rows[(credential_type, handle)]
        return record

    async def update(self, record: AccountCredentialRecord) -> AccountCredentialRecord:
        for key, current in self.rows.items():
            if current.id == record.id and current.db_version == record.db_version:
                updated = replace(record, db_version=record.db_version + 1)
                self.rows[key] = updated
                return updated
        raise AccountCredentialConflictError("credential changed")

    async def rotate_active(
        self,
        record: AccountCredentialRecord,
        *,
        new_credential_type: AccountCredentialType,
        new_handle: str,
        expires_at: datetime | None,
        valid_until: datetime,
        public_metadata: dict[str, object],
    ) -> AccountCredentialRecord | None:
        now = datetime.now(timezone.utc)
        if valid_until <= now:
            return None
        for key, current in list(self.rows.items()):
            if (
                current.id == record.id
                and (current.expires_at is None or current.expires_at > now)
                and current.db_version == record.db_version
                and current.status in ("ACTIVE", "ROTATING")
            ):
                del self.rows[key]
                return await self.create(
                    credential_type=new_credential_type,
                    handle=new_handle,
                    owner_account_id=record.owner_account_id,
                    subject_account_id=record.subject_account_id,
                    account_identity_id=record.account_identity_id,
                    expires_at=expires_at,
                    public_metadata=public_metadata,
                    encrypted_payload=record.encrypted_payload,
                )
        return None

    async def revoke(self, credential_type: AccountCredentialType, handle: str) -> bool:
        record = self.rows.get((credential_type, handle))
        if record is None or record.status == "REVOKED":
            return False
        self.rows[(credential_type, handle)] = replace(record, status="REVOKED", db_version=record.db_version + 1)
        return True


class MemoryIdentityStore:
    async def resolve_or_materialize(self, **kwargs) -> AccountIdentityRecord:
        return AccountIdentityRecord(
            account_id="account-1",
            account_type="user",
            identity_id="identity-1",
            issuer=kwargs["issuer"],
            subject=kwargs["subject"],
        )


def test_client_secret_basic_form_encodes_then_base64() -> None:
    import base64

    header = client_secret_basic_header("client id", "secret/value")
    encoded = header.removeprefix("Basic ")
    decoded = base64.b64decode(encoded).decode()
    assert decoded == "client+id:secret%2Fvalue"


def test_pkce_s256_is_stable() -> None:
    challenge = pkce_challenge("verifier")
    assert challenge
    assert "=" not in challenge
    assert challenge == pkce_challenge("verifier")


def _confidential_auth_config(
    *,
    authorization_endpoint: str = "https://idp.example.com/authorize",
    bearer_token_source: OIDCTokenSource = "access_token",
) -> AuthConfig:
    return AuthConfig(
        enabled=True,
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://idp.example.com",
            confidential_client=OIDCConfidentialClientConfig(
                client_id="nemo-helix-user",
                client_secret_env_var="NHX_OIDC_CLIENT_SECRET",
                login_redirect_uri="https://nemo.example.com/apis/auth/v2/login/callback",
                authorization_endpoint=authorization_endpoint,
                token_endpoint="https://idp.example.com/token",
                bearer_token_source=bearer_token_source,
            ),
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="NHX_AUTH_SESSION_ENCRYPTION_KEY"),
        ),
    )


def _public_broker_auth_config() -> AuthConfig:
    return AuthConfig(
        enabled=True,
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://idp.example.com",
            public_client=OIDCPublicClientConfig(
                client_id="nemo-helix-public",
                server_side_sessions=True,
                authorization_endpoint="https://idp.example.com/authorize",
                token_endpoint="https://idp.example.com/token",
            ),
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="NHX_AUTH_SESSION_ENCRYPTION_KEY"),
        ),
    )


@pytest.mark.asyncio
async def test_login_store_pop_is_single_use_and_kind_scoped() -> None:
    engine, _session_maker, store = await _new_login_store()
    try:
        await store.put("token_authorization_txn", "state", {"verifier": "secret"}, ttl_seconds=60)

        assert await store.pop("other_txn", "state") is None
        record = await store.pop("token_authorization_txn", "state")
        assert record is not None
        assert record.payload == {"verifier": "secret"}
        assert await store.pop("token_authorization_txn", "state") is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_login_store_pop_rejects_expired_transaction_and_deletes_row() -> None:
    engine, session_maker, store = await _new_login_store()
    try:
        await store.put("token_authorization_txn", "state", {"verifier": "secret"}, ttl_seconds=-1)

        assert await store.pop("token_authorization_txn", "state") is None
        assert await _login_transaction_kinds(session_maker) == set()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_login_store_get_rejects_expired_transaction() -> None:
    engine, _session_maker, store = await _new_login_store()
    try:
        await store.put("token_authorization_txn", "state", {"verifier": "secret"}, ttl_seconds=-1)

        assert await store.get("token_authorization_txn", "state") is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_login_store_put_purges_abandoned_expired_transactions() -> None:
    engine, session_maker, store = await _new_login_store()
    try:
        await store.put("expired_txn", "expired-state", {"verifier": "expired"}, ttl_seconds=-1)
        await store.put("valid_txn", "valid-state", {"verifier": "valid"}, ttl_seconds=60)
        await store.put("next_txn", "next-state", {"verifier": "next"}, ttl_seconds=60)

        assert await _login_transaction_kinds(session_maker) == {"valid_txn", "next_txn"}
    finally:
        await engine.dispose()


def test_login_transaction_expiry_has_index() -> None:
    assert "idx_auth_login_transactions_expires" in {index.name for index in DBAuthLoginTransaction.__table__.indexes}


async def _new_login_store() -> tuple[AsyncEngine, async_sessionmaker[AsyncSession], OidcLoginStore]:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, session_maker, OidcLoginStore(session_maker, "encryption-key")


async def _login_transaction_kinds(session_maker: async_sessionmaker[AsyncSession]) -> set[str]:
    async with session_maker() as session:
        result = await session.scalars(select(DBAuthLoginTransaction.kind))
        return set(result.all())


@pytest.fixture(scope="module")
def broker_signing_key_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    key_file = tmp_path_factory.mktemp("broker") / "signing-key.pem"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return key_file


@pytest.fixture
def broker_app(monkeypatch: pytest.MonkeyPatch, broker_signing_key_file: Path):
    transactions = MemoryLoginStore()
    credentials = MemoryCredentialStore()
    identities = MemoryIdentityStore()
    config = _confidential_auth_config()
    config.token_signing.private_key_file = str(broker_signing_key_file)
    Configuration.set_override(config)
    Configuration.set_override(
        HelixConfig(
            runtime=Runtime.NONE,
            base_url="http://nemo-api:8080",
            advertised_base_url="https://nemo.example.com",
        )
    )
    monkeypatch.setenv("NHX_OIDC_CLIENT_SECRET", "user-login-secret")
    monkeypatch.setenv("NHX_AUTH_SESSION_ENCRYPTION_KEY", "session-key")

    async def resolved_token(*args, **kwargs) -> TokenClaims:
        return TokenClaims(
            subject="user-1",
            email="user@example.com",
            groups=["nemo-users"],
            scopes=["openid"],
            raw_claims={
                "sub": "user-1",
                "email": "user@example.com",
                "name": "User One",
                "exp": int(time.time()) + 3600,
            },
        )

    monkeypatch.setattr(JWTValidator, "validate_token", resolved_token)
    app = FastAPI()
    from nhx.core.auth.oidc_broker.routes import router

    app.dependency_overrides[get_login_store] = lambda: transactions
    app.dependency_overrides[get_credential_store] = lambda: credentials
    app.dependency_overrides[get_identity_store] = lambda: identities
    app.include_router(router, prefix="/apis/auth")
    yield TestClient(app, base_url="https://nemo.example.com"), transactions, credentials
    Configuration.clear_overrides()


def _start_cli_authorization(client: TestClient, oidc_client: str = "confidential") -> tuple[str, Httpx2Response]:
    start = client.post(
        "/apis/auth/v2/authorize",
        params={"client": oidc_client},
        json={
            "redirect_uri": "http://127.0.0.1:54321/callback",
            "code_challenge": _CLI_CODE_CHALLENGE,
            "state": _CLI_STATE,
        },
    )
    transaction_id = start.json()["transaction_id"]
    redirect = client.get(start.json()["authorization_url"], follow_redirects=False)
    return transaction_id, redirect


def _start_web_session_login(
    client: TestClient,
    *,
    oidc_client: str = "confidential",
    return_to: str = "/studio/workspaces/example",
) -> tuple[str, Httpx2Response]:
    redirect = client.get(
        "/apis/auth/v2/login",
        params={"client": oidc_client, "return_to": return_to},
        follow_redirects=False,
    )
    state = parse_qs(urlparse(redirect.headers["location"]).query)["state"][0]
    return state, redirect


@pytest.mark.parametrize("client_name", ["public", "confidential"])
@pytest.mark.parametrize("flow", ["browser", "cli"])
@pytest.mark.parametrize("selected_token", ["valid", "missing", "invalid"])
def test_callback_validates_selected_client_bearer(
    broker_app,
    monkeypatch: pytest.MonkeyPatch,
    client_name: str,
    flow: str,
    selected_token: str,
) -> None:
    client, _transactions, credentials = broker_app
    config = _confidential_auth_config()
    public = _public_broker_auth_config().oidc.public_client
    assert public is not None
    assert config.oidc.confidential_client is not None
    config.oidc.public_client = public
    Configuration.set_override(config)
    validated = []

    async def resolve_selected(validator: JWTValidator, token: str) -> TokenClaims | None:
        validated.append(token)
        if token != "selected-signed-jwt":
            return None
        return TokenClaims(
            subject="user-1",
            email=None,
            groups=[],
            scopes=[],
            raw_claims={"sub": "user-1", "exp": int(time.time()) + 3600},
        )

    monkeypatch.setattr(JWTValidator, "validate_token", resolve_selected)
    tokens = {"access_token": "opaque-access-token", "id_token": "unselected-id-token"}
    tokens["access_token"] = "selected-signed-jwt"
    if selected_token == "missing":
        del tokens["access_token"]
    elif selected_token == "invalid":
        tokens["access_token"] = "invalid-jwt"
    with respx.mock:
        respx.post("https://idp.example.com/token").respond(200, json=tokens)
        if flow == "browser":
            state, _redirect = _start_web_session_login(client, oidc_client=client_name)
        else:
            state, _redirect = _start_cli_authorization(client, oidc_client=client_name)
        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "auth-code", "state": state},
            follow_redirects=False,
        )

    if selected_token == "missing":
        assert callback.status_code == 502, callback.text
        assert validated == []
        assert not credentials.rows
    elif selected_token == "invalid":
        assert callback.status_code == 401, callback.text
        assert validated == ["invalid-jwt"]
        assert not credentials.rows
    else:
        assert callback.status_code == 302, callback.text
        assert validated == ["selected-signed-jwt"]
        assert len(credentials.rows) == 1


@pytest.mark.parametrize("client_name", ["public", "confidential"])
@pytest.mark.parametrize("flow", ["browser", "cli"])
@pytest.mark.parametrize("client_claims", [(), ("azp",), ("client_id",), ("azp", "client_id")])
def test_broker_id_token_sign_in(
    broker_app,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    time_machine,
    client_name: str,
    flow: str,
    client_claims: tuple[str, ...],
) -> None:
    client, _transactions, credentials = broker_app
    config = _confidential_auth_config(bearer_token_source="id_token")
    public = _public_broker_auth_config().oidc.public_client
    assert public is not None and config.oidc.confidential_client is not None
    public.bearer_token_source = "id_token"
    config.oidc.public_client = public
    config.oidc.groups_claim = "roles"
    config.oidc.jwks_uri = "https://idp.example.com/jwks"
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_file = tmp_path / "helix-signing.pem"
    key_file.write_bytes(
        signing_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    config.token_signing.private_key_file = str(key_file)
    Configuration.set_override(config)
    monkeypatch.setattr(JWTValidator, "validate_token", _VALIDATE_PROVIDER_TOKEN)

    idp_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    idp_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(idp_key.public_key()))
    idp_jwk["kid"] = "idp"
    start = _start_web_session_login if flow == "browser" else _start_cli_authorization

    with respx.mock:
        respx.get(config.oidc.jwks_uri).respond(200, json={"keys": [idp_jwk]})
        token_route = respx.post("https://idp.example.com/token")
        if flow == "browser":
            state, redirect = start(client, oidc_client=client_name)
            assert redirect.cookies.get(routes._login_cookie_name(state)) not in (None, state)
            state_cookie = redirect.headers["set-cookie"]
            for attribute in ("Max-Age=600", "Path=/", "Secure", "HttpOnly", "SameSite=lax"):
                assert attribute in state_cookie
            assert "Domain=" not in state_cookie
            client.cookies.clear()
            wrong_browser = client.get(
                "/apis/auth/v2/login/callback",
                params={"code": "auth-code", "state": state},
                follow_redirects=False,
            )
            assert wrong_browser.status_code == 400
            assert not token_route.called

        for invalid_claims in (
            {"nonce": "wrong-nonce"},
            {"aud": "another-client"},
            {"iss": "https://other.example.com"},
            {"azp": "another-client"},
            {"client_id": "another-client"},
            {"azp": None},
            {"client_id": None},
            {"exp": 1},
            {"aud": ["nemo-helix-public", "nemo-helix-user", "evalhub"]},
            {},
        ):
            state, redirect = start(client, oidc_client=client_name)
            params = parse_qs(urlparse(redirect.headers["location"]).query)
            client_id = params["client_id"][0]
            now = int(time.time())
            id_token = jwt.encode(
                {
                    "iss": config.oidc.issuer,
                    "sub": "federated-user",
                    "aud": [client_id, config.oidc.audience],
                    **dict.fromkeys(client_claims, client_id),
                    "iat": now,
                    "exp": now + 300,
                    "nonce": params["nonce"][0],
                    "roles": {"nhx-admin": "Application administrator"},
                    **invalid_claims,
                },
                idp_key,
                algorithm="RS256",
                headers={"kid": "idp"},
            )
            token_route.respond(200, json={"id_token": id_token, "access_token": "provider-access"})
            callback = client.get(
                "/apis/auth/v2/login/callback",
                params={"code": "auth-code", "state": state},
                follow_redirects=False,
            )
            if invalid_claims:
                assert callback.json() == {"detail": "Identity provider returned an invalid id_token"}
                assert callback.status_code == 401
                assert not credentials.rows
            else:
                assert callback.status_code == 302, callback.text

        assert all(record.encrypted_payload is None for record in credentials.rows.values())
        assert asyncio.run(resolve_bearer_token(config, id_token)) is None
        api_claims = {
            "iss": config.oidc.issuer,
            "sub": "api-user",
            "aud": config.oidc.audience,
            "iat": now,
            "exp": now + 300,
        }
        direct_public = public.model_copy(update={"server_side_sessions": False, "bearer_token_source": "access_token"})
        direct_config = config.model_copy(
            update={"oidc": config.oidc.model_copy(update={"public_client": direct_public})}
        )
        for api_client_id in (None, public.client_id, config.oidc.confidential_client.client_id):
            client_claim = {"client_id": api_client_id} if api_client_id is not None else {}
            api_token = jwt.encode({**api_claims, **client_claim}, idp_key, algorithm="RS256", headers={"kid": "idp"})
            assert asyncio.run(resolve_bearer_token(config, api_token)) is None
            assert asyncio.run(resolve_bearer_token(direct_config, api_token)) is not None
        direct_public.bearer_token_source = "id_token"
        direct_id_claims = {**api_claims, "aud": public.client_id, "nonce": "browser-nonce", "azp": public.client_id}
        direct_id_token = jwt.encode(direct_id_claims, idp_key, algorithm="RS256", headers={"kid": "idp"})
        assert asyncio.run(resolve_bearer_token(direct_config, direct_id_token)) is not None
        assert asyncio.run(resolve_bearer_token(config, direct_id_token)) is None
        assert asyncio.run(resolve_bearer_token(direct_config, api_token)) is None
        confidential_only = config.model_copy(update={"oidc": config.oidc.model_copy(update={"public_client": None})})
        assert asyncio.run(resolve_bearer_token(confidential_only, api_token)) is None
        if flow == "browser":
            cleared_cookie = next(
                header
                for header in callback.headers.get_list("set-cookie")
                if header.startswith(f"{routes._login_cookie_name(state)}=")
            )
            assert "Max-Age=0" in cleared_cookie
            assert client.get("/apis/auth/v2/session").json()["groups"] == ["nhx-admin"]
            return

        code = parse_qs(urlparse(callback.headers["location"]).query)["code"][0]
        response = client.post(
            "/apis/auth/v2/token",
            json={"grant_type": "authorization_code", "code": code, "code_verifier": _CLI_CODE_VERIFIER},
        )
        assert response.status_code == 200, response.text
        issued = response.json()
        assert set(issued) == {"access_token", "token_type", "expires_in", "refresh_token"}
        access_token = issued["access_token"]
        assert access_token not in (id_token, "provider-access")
        resolved = asyncio.run(resolve_bearer_token(config, access_token))
        assert resolved is not None
        assert resolved.token_kind == ResolvedTokenKind.HELIX_USER_ACCESS_TOKEN
        assert resolved.principal.groups == ["nhx-admin"]
        assert resolved.principal.account_id == "account-1"
        refresh = issued["refresh_token"]
        initial_refresh = credentials.rows[("broker_refresh", refresh)]
        refreshed_at = initial_refresh.issued_at + timedelta(days=1)
        time_machine.move_to(refreshed_at, tick=False)
        requests_at_login = token_route.call_count
        refreshed = client.post("/apis/auth/v2/token", json={"grant_type": "refresh_token", "refresh_token": refresh})
        assert refreshed.status_code == 200, refreshed.text
        assert token_route.call_count == requests_at_login
        assert ("broker_refresh", refresh) not in credentials.rows
        rotated_refresh = credentials.rows[("broker_refresh", refreshed.json()["refresh_token"])]
        assert rotated_refresh.expires_at == refreshed_at + timedelta(days=30)


@pytest.mark.parametrize("flow", ["browser", "cli"])
def test_in_progress_broker_login_rejects_a_changed_provider(broker_app, flow: str) -> None:
    client, _transactions, credentials = broker_app
    config = get_auth_config()
    profile = config.oidc.confidential_client
    assert profile is not None
    start = _start_web_session_login if flow == "browser" else _start_cli_authorization
    state, redirect = start(client)
    assert redirect.status_code == 302
    profile.token_endpoint = "https://replacement.example.com/token"
    config.oidc.issuer = "https://replacement.example.com"

    with respx.mock:
        replacement = respx.post(profile.token_endpoint).respond(200, json={"access_token": "new-provider-access"})
        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "old-provider-code", "state": state},
            follow_redirects=False,
        )
        assert callback.status_code == 400
        assert "sign in again" in callback.json()["detail"]
        assert replacement.call_count == 0
        assert not credentials.rows


@pytest.mark.parametrize("change", ["issuer", "token_endpoint", "legacy"])
@pytest.mark.parametrize("source", ["access_token", "id_token"])
def test_broker_credentials_require_their_original_provider(
    broker_app, monkeypatch: pytest.MonkeyPatch, change: str, source: OIDCTokenSource
) -> None:
    client, _transactions, credentials = broker_app
    config = get_auth_config()
    profile = config.oidc.confidential_client
    assert profile is not None and profile.token_endpoint is not None
    profile.bearer_token_source = source
    if source == "id_token":
        monkeypatch.setattr(
            JWTValidator,
            "validate_login_id_token",
            AsyncMock(
                return_value=TokenClaims(
                    subject="user-1", email=None, groups=[], scopes=[], raw_claims={"sub": "user-1"}
                )
            ),
        )
    response = {"access_token": "provider-access", "refresh_token": "provider-refresh", "id_token": "provider-id"}

    def complete_login(state: str) -> Httpx2Response:
        callback = client.get(
            "/apis/auth/v2/login/callback", params={"code": "provider-code", "state": state}, follow_redirects=False
        )
        assert callback.status_code == 302, callback.text
        return callback

    def issue_cli_token(code: str) -> Httpx2Response:
        return client.post(
            "/apis/auth/v2/token",
            json={"grant_type": "authorization_code", "code": code, "code_verifier": _CLI_CODE_VERIFIER},
        )

    def cli_code() -> str:
        state, _redirect = _start_cli_authorization(client)
        callback = complete_login(state)
        return parse_qs(urlparse(callback.headers["location"]).query)["code"][0]

    initial_endpoint = profile.token_endpoint
    with respx.mock:
        original = respx.post(initial_endpoint).respond(200, json=response)
        web_state, _redirect = _start_web_session_login(client)
        browser_callback = complete_login(web_state)
        session_id = browser_callback.cookies["nhx_session"]
        issued = issue_cli_token(cli_code())
        assert issued.status_code == 200, issued.text
        handle = issued.json()["refresh_token"]
        pending_code = cli_code()
        assert client.get("/apis/auth/v2/session").status_code == 200

        if change == "issuer":
            config.oidc.issuer = "https://replacement.example.com"
        elif change == "token_endpoint":
            profile.token_endpoint = "https://replacement.example.com/token"
        else:
            for record in credentials.rows.values():
                del record.public_metadata["provider_binding"]

        if source == "access_token":
            credentials.rows[("web_session", session_id)].public_metadata["provider_grant_expires_at"] = int(
                time.time()
            )
        target = original
        if profile.token_endpoint != initial_endpoint:
            target = respx.post(profile.token_endpoint).respond(200, json=response)
        initial_calls = target.call_count

        assert client.get("/apis/auth/v2/session").status_code == 401
        refreshed = client.post("/apis/auth/v2/token", json={"grant_type": "refresh_token", "refresh_token": handle})
        assert refreshed.status_code == 400
        assert "sign in again" in refreshed.json()["detail"]
        assert issue_cli_token(pending_code).status_code == 400
        assert target.call_count == initial_calls

        assert issue_cli_token(cli_code()).status_code == 200
        new_web_state, _redirect = _start_web_session_login(client)
        complete_login(new_web_state)
        assert client.get("/apis/auth/v2/session").status_code == 200
        assert target.call_count == initial_calls + 2


def test_two_browser_logins_keep_separate_callback_cookies(broker_app) -> None:
    client, _transactions, _credentials = broker_app
    with respx.mock:
        provider = respx.post("https://idp.example.com/token").respond(200, json={"access_token": "provider-access"})
        first, _ = _start_web_session_login(client)
        second, _ = _start_web_session_login(client)

        for state in (first, second):
            cookie_name = routes._login_cookie_name(state)
            assert cookie_name in client.cookies
            callback = client.get(
                "/apis/auth/v2/login/callback",
                params={"code": "auth-code", "state": state},
                follow_redirects=False,
            )
            assert callback.status_code == 302
            assert cookie_name not in client.cookies

        assert provider.call_count == 2


@pytest.mark.parametrize("configured_ttl", [None, 60 * 60])
def test_web_session_login_sets_account_bound_cookie_and_supports_logout(
    broker_app, configured_ttl: int | None
) -> None:
    client, _transactions, credentials = broker_app
    sessions = get_auth_config().oidc.server_sessions
    assert sessions is not None
    sessions.broker_refresh_ttl_seconds = 60
    if configured_ttl is not None:
        sessions.web_session_ttl_seconds = configured_ttl
    expected_ttl = configured_ttl if configured_ttl is not None else 30 * 24 * 60 * 60
    with respx.mock:
        token_route = respx.post("https://idp.example.com/token").mock(
            return_value=httpx.Response(
                200,
                json={"access_token": "provider-access", "refresh_token": "provider-refresh"},
            )
        )
        state, redirect = _start_web_session_login(client)
        assert redirect.cookies.get(routes._login_cookie_name(state)) not in (None, state)
        client.cookies.clear()
        wrong_browser = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "auth-code", "state": state},
            follow_redirects=False,
        )
        assert wrong_browser.status_code == 400
        assert not token_route.called

        state, redirect = _start_web_session_login(client)
        provider_query = parse_qs(urlparse(redirect.headers["location"]).query)
        assert provider_query["client_id"] == ["nemo-helix-user"]
        assert provider_query["redirect_uri"] == ["https://nemo.example.com/apis/auth/v2/login/callback"]

        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "auth-code", "state": state},
            follow_redirects=False,
        )

    assert callback.status_code == 302
    assert callback.headers["location"] == "/studio/workspaces/example"
    assert routes._login_cookie_name(state) not in client.cookies
    assert token_route.calls[0].request.headers["authorization"] == client_secret_basic_header(
        "nemo-helix-user", "user-login-secret"
    )
    session_handle = callback.cookies["nhx_session"]
    session_cookie = next(
        header for header in callback.headers.get_list("set-cookie") if header.startswith("nhx_session=")
    )
    assert f"Max-Age={expected_ttl}" in session_cookie
    session_record = credentials.rows[("web_session", session_handle)]
    assert session_record.expires_at is not None
    remaining = session_record.expires_at - session_record.issued_at
    assert timedelta(seconds=expected_ttl - 1) <= remaining <= timedelta(seconds=expected_ttl)
    assert session_record.owner_account_id == "account-1"
    assert session_record.account_identity_id == "identity-1"
    assert session_record.public_metadata["oidc_client"] == "confidential"
    assert session_record.encrypted_payload is not None
    assert "provider-access" not in session_record.encrypted_payload
    assert "provider-refresh" not in session_record.encrypted_payload

    session = client.get("/apis/auth/v2/session")
    assert session.status_code == 200
    assert session.headers["Cache-Control"] == "no-store"
    assert session.json() == {
        "id": "user-1",
        "email": "user@example.com",
        "groups": ["nemo-users"],
        "account_id": "account-1",
        "authz_aliases": ["user-1", "user@example.com"],
    }
    assert "provider-access" not in session.text
    assert session_record.public_metadata["scopes"] == ["openid"]

    session_record.public_metadata["provider_grant_expires_at"] = int(time.time()) - 1
    with respx.mock:
        refresh = respx.post("https://idp.example.com/token").respond(
            200, json={"access_token": "renewed-access", "refresh_token": "rotated-provider-refresh", "expires_in": 60}
        )
        assert client.get("/apis/auth/v2/session").status_code == 200
        assert refresh.call_count == 1
        assert parse_qs(refresh.calls[0].request.content.decode())["refresh_token"] == ["provider-refresh"]
    renewed_record = credentials.rows[("web_session", session_handle)]
    assert renewed_record.public_metadata["provider_grant_expires_at"] > int(time.time())
    assert renewed_record.expires_at == session_record.expires_at
    assert renewed_record.encrypted_payload != session_record.encrypted_payload

    missing_csrf = client.post("/apis/auth/v2/logout")
    assert missing_csrf.status_code == 403
    assert client.get("/apis/auth/v2/session").status_code == 200

    logout = client.post(
        "/apis/auth/v2/logout", headers={"X-Source": "NeMo Studio", "Origin": "https://nemo.example.com"}
    )
    assert logout.status_code == 204
    assert credentials.rows[("web_session", session_handle)].status == "REVOKED"
    assert client.get("/apis/auth/v2/session").status_code == 401


@pytest.mark.parametrize("profile", ["public", "confidential"])
@pytest.mark.parametrize("split", [False, True])
def test_direct_login_to_protected_api_then_logout(profile, split, broker_app, broker_signing_key_file, monkeypatch):
    broker, _transactions, credentials = broker_app
    settings = (_public_broker_auth_config() if profile == "public" else _confidential_auth_config()).model_dump()
    settings.update(direct_bearer_ingress=True, policy_decision_point_base_url="https://pdp.example")
    if split:
        # TestClient models the browser frontend at port 443 and the internal socket at 8443.
        settings["listener_ports"] = {"http": 443, "https": 8443}
    settings["token_signing"]["private_key_file"] = str(broker_signing_key_file)
    settings["oidc"]["workload"] = {"client_id": "workload"}
    Configuration.set_override(AuthConfig.model_validate(settings))
    Configuration.set_override(AuthServiceConfig.model_validate(settings))
    monkeypatch.setattr(
        "nhx.core.auth.oidc_broker.session_auth.get_credential_store", AsyncMock(return_value=credentials)
    )
    monkeypatch.setattr(JWTValidator, "jwks_uri", AsyncMock(return_value="https://idp.example.com/jwks"))
    monkeypatch.setattr(JWTValidator, "jwks", AsyncMock(return_value={"keys": []}))

    def pdp(request: httpx.Request) -> httpx.Response:
        inputs = json.loads(request.content)["input"]
        return httpx.Response(200, json={"result": {"allowed": inputs["principal_id"] == "user-1"}})

    app = create_app([AuthService()], http_client=httpx.AsyncClient(transport=httpx.MockTransport(pdp)))
    app.dependency_overrides.update(broker.app.dependency_overrides)

    @app.get("/apis/example/whoami")
    async def whoami(request: Request):
        return {"id": get_auth_client(request).principal.id}

    client = TestClient(app, base_url="https://nemo.example.com")
    assert client.get("/apis/example/whoami").status_code == 401
    with respx.mock:
        respx.post("https://idp.example.com/token").respond(200, json={"access_token": "provider-access"})
        state, _ = _start_web_session_login(client, oidc_client=profile)
        callback = client.get(
            "/apis/auth/v2/login/callback", params={"code": "auth-code", "state": state}, follow_redirects=False
        )
    assert callback.status_code == 302 and callback.headers["location"] == "/studio/workspaces/example"
    assert any(
        h.startswith("nhx_session=") and "HttpOnly" in h and "Secure" in h
        for h in callback.headers.get_list("set-cookie")
    )
    handle = client.cookies["nhx_session"]
    response = client.get("/apis/example/whoami")
    assert response.json() == {"id": "user-1"} and "authorization" not in response.headers
    if split:
        # Same host and valid session cookie, but no bearer credential on the internal port.
        assert client.get("https://nemo.example.com:8443/apis/example/whoami").status_code == 401
    assert (
        client.post(
            "/apis/auth/v2/logout", headers={"Origin": "https://nemo.example.com", "X-Source": "NeMo Studio"}
        ).status_code
        == 204
    )
    client.cookies.set("nhx_session", handle)
    assert client.get("/apis/example/whoami").status_code == 401


def test_public_web_session_login_exchanges_without_client_secret(broker_app) -> None:
    client, _transactions, credentials = broker_app
    Configuration.set_override(_public_broker_auth_config())
    with respx.mock:
        token_route = respx.post("https://idp.example.com/token").mock(
            return_value=httpx.Response(200, json={"access_token": "provider-access"})
        )
        state, redirect = _start_web_session_login(client, oidc_client="public")
        provider_query = parse_qs(urlparse(redirect.headers["location"]).query)
        assert provider_query["client_id"] == ["nemo-helix-public"]

        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "auth-code", "state": state},
            follow_redirects=False,
        )

    assert callback.status_code == 302
    provider_request = token_route.calls[0].request
    assert "authorization" not in provider_request.headers
    assert parse_qs(provider_request.content.decode())["client_id"] == ["nemo-helix-public"]
    session_handle = callback.cookies["nhx_session"]
    assert credentials.rows[("web_session", session_handle)].public_metadata["oidc_client"] == "public"


@pytest.mark.parametrize(
    "return_to",
    ["https://attacker.example.com", "//attacker.example.com", r"/\\attacker.example.com"],
)
def test_web_session_login_rejects_non_relative_return_target(broker_app, return_to: str) -> None:
    client, _transactions, _credentials = broker_app

    response = client.get("/apis/auth/v2/login", params={"return_to": return_to}, follow_redirects=False)

    assert response.status_code == 400
    assert response.json() == {"detail": "return_to must be a relative path"}


@pytest.mark.parametrize("client_name", ["public", "confidential"])
@pytest.mark.parametrize("flow", ["browser", "cli"])
def test_broker_authorization_expands_only_short_custom_scopes(broker_app, client_name: str, flow: str) -> None:
    client, _transactions, _credentials = broker_app
    config = _public_broker_auth_config() if client_name == "public" else _confidential_auth_config()
    profile = config.oidc.public_client if client_name == "public" else config.oidc.confidential_client
    assert profile is not None
    profile.scope_prefix = "api://helix"
    profile.default_scopes = (
        "openid profile email offline_access platform:read api.default "
        "api://helix/platform:write https://other.example.com/.default urn:example:scope"
    )
    Configuration.set_override(config)

    start = _start_web_session_login if flow == "browser" else _start_cli_authorization
    _state, redirect = start(client, oidc_client=client_name)

    assert redirect.status_code == 302
    query = parse_qs(urlparse(redirect.headers["location"]).query)
    assert query["scope"] == [
        "openid profile email offline_access api://helix/platform:read api://helix/api.default "
        "api://helix/platform:write https://other.example.com/.default urn:example:scope"
    ]


@pytest.mark.asyncio
async def test_session_and_external_tokens_have_independent_validation(broker_app, monkeypatch) -> None:
    monkeypatch.setattr("nhx.common.auth.access_keys._ACCESS_KEY_JWKS_CLIENTS", {})
    config = get_auth_config()
    public_client = OIDCPublicClientConfig(client_id="public")
    config.oidc.public_client = public_client
    platform = await get_platform_signing_key(config)
    now = int(time.time())
    claims = {
        "iss": f"{platform_token_issuer(config)}/oidc-broker",
        "aud": "https://nemo.example.com",
        "sub": "user-1",
        "iat": now,
        "exp": now + 120,
        "groups": [],
        "nhx_actor_aliases": ["user-1"],
    }
    exchanged = jwt.encode(
        {**claims, "nhx_exchange_source": "access_token", "nhx_actor_account_id": "account-1"},
        platform.private_key,
        algorithm="RS256",
        headers={"kid": platform.kid, "typ": "nhx-oidc-exchange+jwt"},
    )
    session = jwt.encode(
        {**claims, "nhx_actor_account_id": "account-1"},
        platform.private_key,
        algorithm="RS256",
        headers={"kid": platform.kid, "typ": "nhx-oidc-broker+jwt"},
    )
    unbound_session = jwt.encode(
        claims, platform.private_key, algorithm="RS256", headers={"kid": platform.kid, "typ": "nhx-oidc-broker+jwt"}
    )

    assert await validate_broker_access_token(config, session) is not None
    assert await validate_broker_access_token(config, exchanged) is None

    public_client.token_exchange = True

    assert await validate_broker_access_token(config, exchanged) is not None
    assert await validate_broker_access_token(config, session) is not None
    assert await validate_broker_access_token(config, unbound_session) is None
    verifier = AuthConfig.model_validate(
        {
            **config.model_dump(),
            "token_signing": {"issuer": config.token_signing.issuer, "key_id": platform.kid},
        }
    )
    with respx.mock:
        respx.get(access_key_jwks_uri(verifier)).respond(200, json={"keys": [dict(platform.public_jwk)]})
        assert await validate_broker_access_token(verifier, exchanged) is not None

    public_client.bearer_token_source = "id_token"
    assert await validate_broker_access_token(config, exchanged) is None
    assert await validate_broker_access_token(config, session) is not None


@pytest.mark.asyncio
async def test_broker_jwks_verification_requires_the_platform_signing_key(broker_app) -> None:
    config = get_auth_config()
    platform = await get_platform_signing_key(config)
    workload = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    workload_jwk = dict(jwt.algorithms.RSAAlgorithm.to_jwk(workload.public_key(), as_dict=True), kid="workload-key")
    now = int(time.time())
    claims = {
        "iss": f"{platform_token_issuer(config)}/oidc-broker",
        "aud": "https://nemo.example.com",
        "sub": "user-1",
        "iat": now,
        "exp": now + 120,
        "groups": [],
        "nhx_actor_account_id": "account-1",
        "nhx_actor_aliases": ["user-1"],
    }
    platform_token = jwt.encode(
        claims, platform.private_key, algorithm="RS256", headers={"kid": platform.kid, "typ": "nhx-oidc-broker+jwt"}
    )
    workload_token = jwt.encode(
        claims, workload, algorithm="RS256", headers={"kid": "workload-key", "typ": "nhx-oidc-broker+jwt"}
    )

    assert await validate_broker_access_token(config, platform_token) is not None
    assert await validate_broker_access_token(config, workload_token) is None
    config.token_signing.private_key_file = None
    jwks_uri = access_key_jwks_uri(config)
    with respx.mock:
        jwks = respx.get(jwks_uri).respond(200, json={"keys": [dict(platform.public_jwk), workload_jwk]})
        assert await validate_broker_access_token(config, platform_token) is not None
        assert await validate_broker_access_token(config, workload_token) is None
        assert jwks.call_count == 1


@pytest.mark.parametrize("flow", ["browser", "cli"])
@pytest.mark.parametrize(
    ("prefix", "requested", "returned", "expected_scopes"),
    [
        ("api://helix", "openid platform:read", "openid api://helix/platform:read", ["openid", "platform:read"]),
        ("api://helix/", "openid platform:read", "openid api://helix/platform:read", ["openid", "platform:read"]),
        ("api://helix", "openid platform:read", "openid", None),
        ("api://helix", "openid platform:read", None, None),
        ("api://helix", "openid", None, []),
    ],
)
def test_initial_broker_grant_preserves_requested_api_scope_enforcement(
    broker_app,
    monkeypatch: pytest.MonkeyPatch,
    flow: str,
    prefix: str,
    requested: str,
    returned: str | None,
    expected_scopes: list[str] | None,
) -> None:
    client, _transactions, credentials = broker_app
    config = get_auth_config()
    profile = config.oidc.confidential_client
    assert profile is not None
    profile.default_scopes = requested
    profile.scope_prefix = prefix
    scope_fields = {"scope": returned} if returned is not None else {}

    async def validated_token(self: JWTValidator, token: str) -> TokenClaims | None:
        return TokenClaimsExtractor(config).extract({"sub": "user-1", "exp": int(time.time()) + 300, **scope_fields})

    monkeypatch.setattr(JWTValidator, "validate_token", validated_token)
    start = _start_web_session_login if flow == "browser" else _start_cli_authorization
    state, redirect = start(client)
    assert redirect.status_code == 302
    if "platform:read" in requested:
        assert parse_qs(urlparse(redirect.headers["location"]).query)["scope"] == ["openid api://helix/platform:read"]
    profile.default_scopes = "openid"
    with respx.mock:
        respx.post("https://idp.example.com/token").respond(
            200, json={"access_token": "provider-access", **scope_fields}
        )
        callback = client.get(
            "/apis/auth/v2/login/callback", params={"code": "auth-code", "state": state}, follow_redirects=False
        )

    if expected_scopes is None:
        assert callback.status_code == 401
        assert callback.json() == {"detail": "Identity provider did not grant the requested API scopes"}
        assert not credentials.rows
    else:
        assert callback.status_code == 302, callback.text
        assert len(credentials.rows) == 1
        [record] = credentials.rows.values()
        assert record.public_metadata["scopes"] == expected_scopes


def test_cli_authorization_url_preserves_provider_query_params(broker_app) -> None:
    client, _transactions, _credentials = broker_app
    Configuration.set_override(
        _confidential_auth_config(authorization_endpoint="https://idp.example.com/authorize?audience=nemo")
    )

    _transaction_id, response = _start_cli_authorization(client)

    assert response.status_code == 302
    parsed = urlparse(response.headers["location"])
    query = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "idp.example.com"
    assert parsed.path == "/authorize"
    assert query["audience"] == ["nemo"]
    assert query["client_id"] == ["nemo-helix-user"]
    assert query["redirect_uri"] == ["https://nemo.example.com/apis/auth/v2/login/callback"]


def test_invalid_provider_token_response_is_sanitized(broker_app) -> None:
    client, _transactions, _credentials = broker_app
    with respx.mock:
        respx.post("https://idp.example.com/token").mock(return_value=httpx.Response(200, content=b"not-json"))
        state, _redirect = _start_cli_authorization(client)

        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "auth-code", "state": state},
            follow_redirects=False,
        )

    assert callback.status_code == 502
    assert callback.json() == {"detail": "Identity provider token response was invalid"}


@pytest.mark.asyncio
async def test_pooled_token_requests_skip_cookies_and_redirects(broker_app, monkeypatch: pytest.MonkeyPatch) -> None:
    client = routes._broker_client("confidential")
    pool = shared_async_http_client(stateless=True)
    borrow_client = Mock(wraps=shared_async_http_client)
    monkeypatch.setattr(routes, "shared_async_http_client", borrow_client)
    try:
        with respx.mock(assert_all_called=False) as router:
            token_endpoint = router.post(client.token_endpoint).mock(
                side_effect=[
                    httpx.Response(
                        200, json={"access_token": "provider-token"}, headers={"Set-Cookie": "session=secret"}
                    ),
                    httpx.Response(307, headers={"Location": "https://idp.example.com/redirected"}),
                ]
            )
            redirected = router.post("https://idp.example.com/redirected").respond(200)

            tokens, _ = await routes._post_token(client, {"grant_type": "authorization_code", "code": "code-1"})
            assert tokens["access_token"] == "provider-token"
            with pytest.raises(HTTPException, match="Identity provider token request failed"):
                await routes._post_token(client, {"grant_type": "authorization_code", "code": "code-2"})

            assert borrow_client.call_args_list == [call(stateless=True), call(stateless=True)]
            assert shared_async_http_client(stateless=True) is pool
            assert token_endpoint.call_count == 2
            assert all("Cookie" not in call.request.headers for call in token_endpoint.calls)
            assert not redirected.called
    finally:
        await close_shared_http_clients()
    assert pool.is_closed


def test_provider_token_transport_failure_is_sanitized(broker_app) -> None:
    client, _transactions, _credentials = broker_app
    with respx.mock:
        respx.post("https://idp.example.com/token").mock(
            side_effect=httpx.ConnectError("provider details must not reach the client")
        )
        state, _redirect = _start_cli_authorization(client)

        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "auth-code", "state": state},
            follow_redirects=False,
        )

    assert callback.status_code == 502
    assert callback.json() == {"detail": "Identity provider token request failed"}
    assert "provider details" not in callback.text


def test_provider_token_error_response_is_sanitized(broker_app) -> None:
    client, _transactions, _credentials = broker_app
    with respx.mock:
        respx.post("https://idp.example.com/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant", "error_description": "provider details"})
        )
        state, _redirect = _start_cli_authorization(client)

        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "auth-code", "state": state},
            follow_redirects=False,
        )

    assert callback.status_code == 502
    assert callback.json() == {"detail": "Identity provider token request failed"}
    assert "provider details" not in callback.text


def test_provider_callback_error_redirects_to_cli_loopback(broker_app) -> None:
    client, _transactions, _credentials = broker_app
    state, _redirect = _start_cli_authorization(client)

    callback = client.get(
        "/apis/auth/v2/login/callback",
        params={"error": "access_denied", "error_description": "User cancelled", "state": state},
        follow_redirects=False,
    )

    assert callback.status_code == 302
    parsed = urlparse(callback.headers["location"])
    assert parsed.scheme == "http"
    assert parsed.netloc == "127.0.0.1:54321"
    assert parsed.path == "/callback"
    query = parse_qs(parsed.query)
    assert query["error"] == ["access_denied"]
    assert query["error_description"] == ["User cancelled"]
    assert query["state"] == [_CLI_STATE]


def test_provider_callback_without_code_or_error_is_rejected(broker_app) -> None:
    client, _transactions, _credentials = broker_app
    state, _redirect = _start_cli_authorization(client)

    callback = client.get(
        "/apis/auth/v2/login/callback",
        params={"state": state},
        follow_redirects=False,
    )

    assert callback.status_code == 400
    assert callback.json() == {"detail": "Login callback did not include an authorization code"}


@pytest.mark.parametrize(
    "redirect_uri",
    [
        "https://127.0.0.1:54321/callback",
        "http://example.com:54321/callback",
        "http://127.0.0.1/callback",
        "http://user@127.0.0.1:54321/callback",
        "http://127.0.0.1:54321/callback#fragment",
    ],
)
def test_token_authorization_rejects_invalid_loopback_redirect(broker_app, redirect_uri: str) -> None:
    client, _transactions, _credentials = broker_app

    response = client.post(
        "/apis/auth/v2/authorize",
        json={
            "redirect_uri": redirect_uri,
            "code_challenge": _CLI_CODE_CHALLENGE,
            "state": _CLI_STATE,
        },
    )

    assert response.status_code == 400


@pytest.mark.parametrize(("failed_grant_writes", "configured_ttl"), [(1, None), (1, 2 * 24 * 60 * 60), (2, None)])
def test_token_endpoint_returns_opaque_refresh_handle_and_refresh_uses_provider_token(
    broker_app, monkeypatch: pytest.MonkeyPatch, time_machine, failed_grant_writes: int, configured_ttl: int | None
) -> None:
    client, transactions, credentials = broker_app
    sessions = get_auth_config().oidc.server_sessions
    assert sessions is not None
    sessions.web_session_ttl_seconds = 60
    if configured_ttl is not None:
        sessions.broker_refresh_ttl_seconds = configured_ttl
    expected_ttl = timedelta(seconds=configured_ttl) if configured_ttl is not None else timedelta(days=30)
    signed_in_at = datetime.now(timezone.utc)
    time_machine.move_to(signed_in_at, tick=False)
    with respx.mock:
        token_route = respx.post("https://idp.example.com/token").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "access_token": "provider-access-1",
                        "refresh_token": "provider-refresh-1",
                        "expires_in": 900,
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "access_token": "provider-access-2",
                        "refresh_token": "provider-refresh-2",
                        "expires_in": 30,
                    },
                ),
            ]
        )
        start = client.post(
            "/apis/auth/v2/authorize",
            json={
                "redirect_uri": "http://127.0.0.1:54321/callback",
                "code_challenge": _CLI_CODE_CHALLENGE,
                "state": _CLI_STATE,
            },
        )
        transaction_id = start.json()["transaction_id"]
        assert transaction_id in transactions.rows
        authorization_url = start.json()["authorization_url"]
        assert authorization_url == f"https://nemo.example.com/apis/auth/v2/authorize/{transaction_id}"
        unbound = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "auth-code", "state": transaction_id},
            follow_redirects=False,
        )
        assert unbound.status_code == 400
        assert not token_route.called
        redirect = client.get(authorization_url, follow_redirects=False)
        assert redirect.cookies.get(routes._login_cookie_name(transaction_id)) not in (None, transaction_id)
        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "auth-code", "state": transaction_id},
            follow_redirects=False,
        )
        assert token_route.calls[0].request.headers["authorization"].startswith("Basic ")
        assert b"client_secret" not in token_route.calls[0].request.content
        one_time_code = parse_qs(urlparse(callback.headers["location"]).query)["code"][0]
        pending = credentials.rows[("token_authorization_code", one_time_code)]
        assert pending.encrypted_payload is not None
        assert "provider-refresh-1" not in pending.encrypted_payload
        assert parse_qs(urlparse(callback.headers["location"]).query)["state"] == [_CLI_STATE]
        redemption = {
            "grant_type": "authorization_code",
            "code": one_time_code,
            "code_verifier": _CLI_CODE_VERIFIER,
        }
        sign = routes.mint_broker_access_token

        async def unavailable(*args, **kwargs):
            raise RuntimeError("signing key temporarily unavailable")

        monkeypatch.setattr(routes, "mint_broker_access_token", unavailable)
        assert client.post("/apis/auth/v2/token", json=redemption).status_code == 503
        assert credentials.rows[("token_authorization_code", one_time_code)] == pending
        monkeypatch.setattr(routes, "mint_broker_access_token", sign)
        exchanged = client.post("/apis/auth/v2/token", json=redemption)
        assert exchanged.status_code == 200
        assert client.post("/apis/auth/v2/token", json=redemption).status_code == 400
        issued = exchanged.json()
        config = get_auth_config()
        assert issued["access_token"] != "provider-access-1"
        resolved = asyncio.run(resolve_bearer_token(config, issued["access_token"]))
        assert resolved is not None and resolved.token_kind == ResolvedTokenKind.HELIX_USER_ACCESS_TOKEN
        assert resolved.scopes == ["openid"]
        refresh_handle = issued["refresh_token"]
        assert refresh_handle != "provider-refresh-1"
        assert ("token_authorization_code", one_time_code) not in credentials.rows
        original_refresh = credentials.rows[("broker_refresh", refresh_handle)]
        assert original_refresh.expires_at == signed_in_at + expected_ttl

        refreshed_at = signed_in_at + timedelta(days=1)
        time_machine.move_to(refreshed_at, tick=False)

        validate_provider = JWTValidator.validate_token

        async def provider_without_email_or_scopes(validator: JWTValidator, token: str) -> TokenClaims | None:
            claims = await validate_provider(validator, token)
            return replace(claims, email=None, scopes=[]) if claims is not None else None

        monkeypatch.setattr(JWTValidator, "validate_token", provider_without_email_or_scopes)
        update = credentials.update
        grant_writes = 0

        async def fail_grant_write(record: AccountCredentialRecord) -> AccountCredentialRecord:
            nonlocal grant_writes
            if record.public_metadata.get("provider_grant_pending"):
                grant_writes += 1
                if grant_writes <= failed_grant_writes:
                    raise OperationalError("credential update", None, RuntimeError("temporary database failure"))
            return await update(record)

        monkeypatch.setattr(credentials, "update", fail_grant_write)
        monkeypatch.setattr(routes, "mint_broker_access_token", unavailable)
        refresh_request = {"grant_type": "refresh_token", "refresh_token": refresh_handle}
        failed = client.post("/apis/auth/v2/token", json=refresh_request)
        assert failed.status_code == 503
        assert grant_writes == 2
        assert token_route.call_count == 2
        if failed_grant_writes == 2:
            assert failed.json()["detail"] == "Sign-in refresh could not be saved"
            assert credentials.rows[("broker_refresh", refresh_handle)].status == "ROTATING"
            assert client.post("/apis/auth/v2/token", json=refresh_request).status_code == 409
            assert token_route.call_count == 2
            return
        monkeypatch.setattr(routes, "mint_broker_access_token", sign)
        refreshed = client.post("/apis/auth/v2/token", json=refresh_request)
        assert refreshed.status_code == 200, refreshed.text
        assert token_route.call_count == 2
        assert refreshed.json()["access_token"] != "provider-access-2"
        renewed = asyncio.run(resolve_bearer_token(config, refreshed.json()["access_token"]))
        assert renewed is not None and renewed.token_kind == ResolvedTokenKind.HELIX_USER_ACCESS_TOKEN
        assert renewed.scopes == ["openid"]
        assert renewed.principal.email is None
        assert renewed.principal.authz_aliases == ["user-1"]
        assert 0 < refreshed.json()["expires_in"] <= 30
        rotated_refresh_handle = refreshed.json()["refresh_token"]
        assert rotated_refresh_handle != refresh_handle
        assert ("broker_refresh", refresh_handle) not in credentials.rows
        rotated_refresh = credentials.rows[("broker_refresh", rotated_refresh_handle)]
        assert rotated_refresh.expires_at == refreshed_at + expected_ttl
        assert token_route.calls[-1].request.content == b"grant_type=refresh_token&refresh_token=provider-refresh-1"

        reused = client.post(
            "/apis/auth/v2/token",
            json={"grant_type": "refresh_token", "refresh_token": refresh_handle},
        )
        assert reused.status_code == 400
        assert reused.json() == {"detail": "Refresh token was not found"}


@pytest.mark.parametrize(
    "refresh_payload",
    [{"id_token": "provider-id"}, {"access_token": "", "id_token": "provider-id"}],
)
def test_refresh_rejects_missing_access_token_without_rotating_handle(
    broker_app, refresh_payload: dict[str, str]
) -> None:
    client, _transactions, credentials = broker_app
    with respx.mock:
        token_route = respx.post("https://idp.example.com/token").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={"access_token": "provider-access", "refresh_token": "provider-refresh"},
                ),
                httpx.Response(200, json=refresh_payload),
                httpx.Response(200, json={"access_token": "renewed-access"}),
            ]
        )
        state, _redirect = _start_cli_authorization(client)
        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "auth-code", "state": state},
            follow_redirects=False,
        )
        one_time_code = parse_qs(urlparse(callback.headers["location"]).query)["code"][0]
        exchanged = client.post(
            "/apis/auth/v2/token",
            json={
                "grant_type": "authorization_code",
                "code": one_time_code,
                "code_verifier": _CLI_CODE_VERIFIER,
            },
        )
        assert exchanged.status_code == 200
        refresh_handle = exchanged.json()["refresh_token"]
        original_record = credentials.rows[("broker_refresh", refresh_handle)]

        rejected = client.post(
            "/apis/auth/v2/token",
            json={"grant_type": "refresh_token", "refresh_token": refresh_handle},
        )
        assert rejected.status_code == 502
        assert rejected.json() == {"detail": "Identity provider token response was incomplete"}
        retained = credentials.rows[("broker_refresh", refresh_handle)]
        assert retained == replace(original_record, db_version=retained.db_version)

        retried = client.post(
            "/apis/auth/v2/token",
            json={"grant_type": "refresh_token", "refresh_token": refresh_handle},
        )
        assert retried.status_code == 200
        assert retried.json()["access_token"] != "renewed-access"
        resolved = asyncio.run(resolve_bearer_token(get_auth_config(), retried.json()["access_token"]))
        assert resolved is not None and resolved.token_kind == ResolvedTokenKind.HELIX_USER_ACCESS_TOKEN
        assert retried.json()["refresh_token"] != refresh_handle
        assert ("broker_refresh", refresh_handle) not in credentials.rows
        assert token_route.calls[-1].request.content == b"grant_type=refresh_token&refresh_token=provider-refresh"


@pytest.mark.parametrize(
    ("provider_failure", "can_retry"),
    [
        pytest.param(httpx.ConnectError("connection failed"), True, id="connect-error"),
        pytest.param(httpx.ConnectTimeout("connection timed out"), True, id="connect-timeout"),
        pytest.param(httpx.PoolTimeout("connection pool timed out"), True, id="pool-timeout"),
        pytest.param(httpx.ReadTimeout("response timed out"), False, id="read-timeout"),
        pytest.param(
            httpx.Response(503, json={"error": "temporarily_unavailable"}, headers={"Retry-After": "60"}),
            True,
            id="explicit-temporary-refusal",
        ),
        pytest.param(httpx.Response(503, text="upstream unavailable"), False, id="ambiguous-503"),
        pytest.param(httpx.Response(503, json={"error": "server_error"}), False, id="provider-server-error"),
    ],
)
@pytest.mark.parametrize("flow", ["browser", "cli"])
def test_provider_refresh_claim_after_failure(
    broker_app, provider_failure: httpx.TransportError | httpx.Response, can_retry: bool, flow: str
) -> None:
    client, _transactions, credentials = broker_app
    with respx.mock:
        provider = respx.post("https://idp.example.com/token").respond(
            200, json={"access_token": "provider-access", "refresh_token": "provider-refresh", "expires_in": 60}
        )
        start = _start_web_session_login if flow == "browser" else _start_cli_authorization
        state, _ = start(client)
        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "auth-code", "state": state},
            follow_redirects=False,
        )
        assert callback.status_code == 302
        if flow == "browser":
            key = ("web_session", callback.cookies["nhx_session"])
            credentials.rows[key].public_metadata["provider_grant_expires_at"] = int(time.time()) - 1
            method, path, args = "GET", "/apis/auth/v2/session", {}
        else:
            code = parse_qs(urlparse(callback.headers["location"]).query)["code"][0]
            path = "/apis/auth/v2/token"
            exchanged = client.post(
                path, json={"grant_type": "authorization_code", "code": code, "code_verifier": _CLI_CODE_VERIFIER}
            )
            assert exchanged.status_code == 200, exchanged.text
            handle = exchanged.json()["refresh_token"]
            key = ("broker_refresh", handle)
            method, args = "POST", {"json": {"grant_type": "refresh_token", "refresh_token": handle}}

        if isinstance(provider_failure, httpx.Response):
            provider.mock(return_value=provider_failure)
        else:
            provider.mock(side_effect=provider_failure)
        failed = client.request(method, path, **args)
        assert failed.status_code == 502
        assert failed.json() == {"detail": "Identity provider token request failed"}
        record = credentials.rows[key]
        provider.respond(200, json={"access_token": "provider-renewed", "refresh_token": "rotated", "expires_in": 60})

        if not can_retry:
            assert record.status == "ROTATING"
            assert record.public_metadata["provider_refresh_sent"] is True
            record.public_metadata["provider_refresh_claim_until"] = int(time.time()) - 1
            retry = client.request(method, path, **args)
            assert retry.status_code == 401, retry.text
            if flow == "browser":
                assert retry.json() == {
                    "detail": "Sign-in refresh outcome is unknown; sign in again",
                    "code": "session_refresh_outcome_unknown",
                }
                assert retry.headers["Cache-Control"] == "no-store"
            else:
                assert retry.json() == {"detail": "Sign-in refresh outcome is unknown; sign in again"}
            assert provider.call_count == 2
        else:
            assert record.status == "ACTIVE"
            assert "provider_refresh_claim_until" not in record.public_metadata
            assert "provider_refresh_sent" not in record.public_metadata
            retry = client.request(method, path, **args)
            assert retry.status_code == 200, retry.text
            assert provider.call_count == 3
            assert parse_qs(provider.calls[-1].request.content.decode())["refresh_token"] == ["provider-refresh"]


@pytest.mark.asyncio
async def test_abandoned_refresh_claim_can_only_be_reused_before_provider_request() -> None:
    store = MemoryCredentialStore()
    abandoned = await store.create(
        credential_type="broker_refresh",
        handle="handle",
        owner_account_id="account",
        account_identity_id=None,
        status="ROTATING",
        expires_at=None,
        public_metadata={"provider_refresh_claim_until": 1, "provider_refresh_sent": False},
    )
    recovered = await routes._claim_provider_refresh(abandoned, store)
    assert recovered.db_version > abandoned.db_version
    with pytest.raises(HTTPException) as conflict:
        await routes._update_provider_refresh(store, abandoned)
    assert conflict.value.status_code == 409

    unknown = await store.update(
        replace(
            recovered,
            public_metadata={"provider_refresh_claim_until": 1, "provider_refresh_sent": True},
        )
    )
    with pytest.raises(HTTPException) as reauthenticate:
        await routes._claim_provider_refresh(unknown, store)
    assert reauthenticate.value.status_code == 401


def test_concurrent_refresh_only_calls_provider_once(broker_app) -> None:
    client, _transactions, _credentials = broker_app
    entered = Event()
    release = Event()

    async def refresh_provider(_request: httpx.Request) -> httpx.Response:
        entered.set()
        if not await asyncio.to_thread(release.wait, 10):
            raise AssertionError("provider refresh was not released")
        return httpx.Response(200, json={"access_token": "provider-renewed"})

    with respx.mock:
        provider = respx.post("https://idp.example.com/token").respond(
            200, json={"access_token": "provider-access", "refresh_token": "provider-refresh"}
        )
        state, _redirect = _start_cli_authorization(client)
        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "provider-code", "state": state},
            follow_redirects=False,
        )
        code = parse_qs(urlparse(callback.headers["location"]).query)["code"][0]
        exchanged = client.post(
            "/apis/auth/v2/token",
            json={"grant_type": "authorization_code", "code": code, "code_verifier": _CLI_CODE_VERIFIER},
        )
        assert exchanged.status_code == 200, exchanged.text
        payload = {"grant_type": "refresh_token", "refresh_token": exchanged.json()["refresh_token"]}
        provider.mock(side_effect=refresh_provider)
        with ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(client.post, "/apis/auth/v2/token", json=payload)
            try:
                assert entered.wait(10)
                second = client.post("/apis/auth/v2/token", json=payload)
                assert second.status_code == 409
            finally:
                release.set()
            assert first.result(timeout=10).status_code == 200
        assert provider.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("outcome", "expected_status"), [("renewed", 200), ("revoked", 401), ("pending", 409)])
async def test_concurrent_browser_requests_share_provider_renewal(
    broker_app, monkeypatch: pytest.MonkeyPatch, outcome: str, expected_status: int
) -> None:
    client, _transactions, credentials = broker_app
    client.app.include_router(callout_router, prefix="/apis/auth")
    client.app.dependency_overrides[get_authenticate_dependencies] = lambda: AuthenticateDependencies(
        workload_token_exchange_service=Mock(), access_key_registry=Mock(), issuer_boundary=Mock()
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    contender_read_claim = asyncio.Event()
    original_get_active = credentials.get_active

    async def get_active(credential_type: AccountCredentialType, handle: str) -> AccountCredentialRecord | None:
        record = await original_get_active(credential_type, handle)
        if credential_type == "web_session" and record is not None and record.status == "ROTATING":
            contender_read_claim.set()
        return record

    async def refresh_provider(_request: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return httpx.Response(
            200, json={"access_token": "provider-renewed", "refresh_token": "rotated-refresh", "expires_in": 60}
        )

    monkeypatch.setattr(credentials, "get_active", get_active)
    with respx.mock:
        provider = respx.post("https://idp.example.com/token").respond(
            200, json={"access_token": "provider-access", "refresh_token": "provider-refresh"}
        )
        state, _ = _start_web_session_login(client)
        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "provider-code", "state": state},
            follow_redirects=False,
        )
        assert callback.status_code == 302
        handle = callback.cookies["nhx_session"]
        record = credentials.rows[("web_session", handle)]
        record.public_metadata["provider_grant_expires_at"] = int(time.time()) - 1
        provider.mock(side_effect=refresh_provider)

        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app),
                base_url="https://nemo.example.com",
                cookies={"nhx_session": handle},
            ) as browser,
            asyncio.timeout(10),
            asyncio.TaskGroup() as tasks,
        ):
            first = tasks.create_task(browser.get("/apis/auth/v2/session"))
            try:
                await entered.wait()
                second = tasks.create_task(
                    browser.post(
                        "/apis/auth/ext-authz/apis/entities/v2/workspaces",
                        headers={"Origin": "https://nemo.example.com", "X-Source": "NeMo Studio"},
                    )
                )
                await contender_read_claim.wait()
                if outcome == "revoked":
                    assert await credentials.revoke("web_session", handle)
                if outcome != "pending":
                    release.set()
                response = await second
            finally:
                release.set()

        assert response.status_code == expected_status, response.text
        expected_winner = 401 if outcome == "revoked" else 200
        assert first.result().status_code == expected_winner, first.result().text
        assert provider.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("credential_type", ["web_session", "broker_refresh"])
@pytest.mark.parametrize(
    ("old_scopes", "new_scopes", "reject_refresh", "allow_write"),
    [
        (["openid", "platform:read"], ["openid"], True, False),
        (["openid", "external:read"], ["openid"], False, True),
        (["openid", "platform:read", "models:read"], ["openid", "platform:read"], False, False),
    ],
)
async def test_provider_refresh_preserves_platform_scope_enforcement(
    broker_app,
    monkeypatch: pytest.MonkeyPatch,
    credential_type: AccountCredentialType,
    old_scopes: list[str],
    new_scopes: list[str],
    reject_refresh: bool,
    allow_write: bool,
) -> None:
    _client, _transactions, credentials = broker_app
    policy_data = await build_authorization_data()
    policy_data["authz"]["principals"]["user-1"] = {"workspaces": {"demo": ["Editor"]}}
    policy_data["authz"]["workspaces"]["demo"] = {}
    set_policy_data(policy_data)
    write_request = {"principal_id": "user-1", "method": "POST", "path": "/apis/models/v2/workspaces/demo/models"}
    assert evaluate("allow", {**write_request, "scopes": ["openid"]})["allowed"] is True
    assert evaluate("allow", {**write_request, "scopes": old_scopes})["allowed"] is allow_write

    now = int(time.time())
    record = await credentials.create(
        credential_type=credential_type,
        handle="original-handle",
        owner_account_id="account-1",
        account_identity_id="identity-1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        public_metadata={"principal_id": "user-1", "scopes": old_scopes},
        encrypted_payload=routes._encrypted_tokens({"refresh_token": "provider-refresh"}),
    )
    monkeypatch.setattr(
        routes,
        "_send_token_request",
        AsyncMock(return_value=({"access_token": "renewed-access", "scope": " ".join(new_scopes)}, now)),
    )
    monkeypatch.setattr(
        JWTValidator,
        "validate_token",
        AsyncMock(
            return_value=TokenClaims(
                subject="user-1",
                email=None,
                groups=[],
                scopes=new_scopes,
                raw_claims={"exp": now + 3600, "scp": " ".join(new_scopes)},
            )
        ),
    )
    config = routes._broker_client("confidential")
    if reject_refresh:
        with pytest.raises(
            HTTPException, match="Identity provider refresh did not preserve the authorized scopes"
        ) as exc:
            await routes._renew_provider_grant(config, record, credentials)
        assert exc.value.status_code == 401
    else:
        await routes._renew_provider_grant(config, record, credentials)

    persisted = credentials.rows[(credential_type, "original-handle")]
    expected_scopes = old_scopes if reject_refresh else new_scopes
    assert persisted.public_metadata["scopes"] == expected_scopes
    assert evaluate("allow", {**write_request, "scopes": persisted.public_metadata["scopes"]})["allowed"] is allow_write


@pytest.mark.parametrize(
    ("token_response_scope", "expected"),
    [
        ({}, ["openid", "platform:write"]),
        ({"scope": "openid platform:write"}, ["openid", "platform:write"]),
        ({"scope": "platform:write"}, ["platform:write"]),
        ({"scope": "openid platform:read"}, None),
        ({"scope": ""}, None),
    ],
)
@pytest.mark.asyncio
async def test_provider_grant_reconciles_response_and_validated_claim_scopes(
    broker_app, token_response_scope: dict[str, str], expected: list[str] | None
) -> None:
    now = int(time.time())
    claims = TokenClaims(
        subject="user-1",
        email=None,
        groups=[],
        scopes=["openid", "platform:write"],
        raw_claims={"scope": "openid platform:write", "exp": now + 60},
    )
    if expected is None:
        with pytest.raises(HTTPException, match="conflicting access token scopes"):
            await routes._provider_grant_metadata(claims, token_response_scope, now)
    else:
        grant = await routes._provider_grant_metadata(claims, token_response_scope, now)
        assert grant["scopes"] == expected


@pytest.mark.asyncio
async def test_local_refresh_preparation_failure_keeps_grant_retryable(
    broker_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client, _transactions, credentials = broker_app
    client = routes._broker_client("confidential")
    record = await credentials.create(
        credential_type="broker_refresh",
        handle="original-handle",
        owner_account_id="account-1",
        account_identity_id="identity-1",
        expires_at=None,
        public_metadata={"principal_id": "user-1", "scopes": ["openid"]},
        encrypted_payload=routes._encrypted_tokens({"refresh_token": "provider-refresh"}),
    )
    with monkeypatch.context() as env:
        env.delenv("NHX_OIDC_CLIENT_SECRET")
        with pytest.raises(HTTPException, match="OIDC server-side login is not available") as failure:
            await routes._renew_provider_grant(client, record, credentials)
        assert failure.value.status_code == 503
    assert await credentials.get_active("broker_refresh", "original-handle") == record

    with respx.mock:
        provider = respx.post(client.token_endpoint).respond(200, json={"access_token": "renewed-access"})
        renewed = await routes._renew_provider_grant(client, record, credentials)
    assert provider.call_count == 1
    assert renewed.status == "ACTIVE"


@pytest.mark.asyncio
async def test_exchange_rejects_grant_expiring_during_signing_before_rotation(
    broker_app, monkeypatch: pytest.MonkeyPatch, time_machine
) -> None:
    _client, _transactions, credentials = broker_app
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    time_machine.move_to(now, tick=False)
    record = await credentials.create(
        credential_type="token_authorization_code",
        handle="expiring-code",
        owner_account_id="account-1",
        account_identity_id="identity-1",
        expires_at=now + timedelta(minutes=2),
        public_metadata={
            "principal_id": "user-1",
            "groups": [],
            "authz_aliases": ["user-1"],
            "session_version": routes.WEB_SESSION_VERSION,
            "provider_grant_expires_at": int(now.timestamp()) + 5,
        },
    )

    async def sign_after_expiry(*args) -> str:
        time_machine.shift(6)
        return "helix-token"

    monkeypatch.setattr(routes, "mint_broker_access_token", sign_after_expiry)
    with pytest.raises(HTTPException, match="Sign-in has expired") as failure:
        await routes._helix_token_response(record, credentials)
    assert failure.value.status_code == 401
    assert await credentials.get_active("token_authorization_code", "expiring-code") == record


def test_access_grant_without_provider_refresh_expires_at_provider_deadline(broker_app) -> None:
    client, _transactions, credentials = broker_app
    with respx.mock:
        provider = respx.post("https://idp.example.com/token").respond(
            200, json={"access_token": "provider-access", "expires_in": 30}
        )
        state, _redirect = _start_cli_authorization(client)
        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "provider-code", "state": state},
            follow_redirects=False,
        )
        assert callback.status_code == 302, callback.text
        code = parse_qs(urlparse(callback.headers["location"]).query)["code"][0]
        exchanged = client.post(
            "/apis/auth/v2/token",
            json={"grant_type": "authorization_code", "code": code, "code_verifier": _CLI_CODE_VERIFIER},
        )
        assert exchanged.status_code == 200, exchanged.text
        assert 0 < exchanged.json()["expires_in"] <= 30
        handle = exchanged.json()["refresh_token"]
        record = credentials.rows[("broker_refresh", handle)]
        assert record.encrypted_payload is None
        record.public_metadata["provider_grant_expires_at"] = int(time.time()) - 1

        refreshed = client.post("/apis/auth/v2/token", json={"grant_type": "refresh_token", "refresh_token": handle})
        assert refreshed.status_code == 401
        assert provider.call_count == 1


def test_token_endpoint_rejects_wrong_cli_code_verifier(broker_app) -> None:
    client, _transactions, credentials = broker_app
    with respx.mock:
        respx.post("https://idp.example.com/token").mock(
            return_value=httpx.Response(
                200,
                json={"access_token": "provider-access", "refresh_token": "provider-refresh"},
            )
        )
        state, _redirect = _start_cli_authorization(client)
        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "auth-code", "state": state},
            follow_redirects=False,
        )
        one_time_code = parse_qs(urlparse(callback.headers["location"]).query)["code"][0]

    response = client.post(
        "/apis/auth/v2/token",
        json={
            "grant_type": "authorization_code",
            "code": one_time_code,
            "code_verifier": "wrong-verifier" * 4,
        },
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "Code verifier did not match"}
    assert ("token_authorization_code", one_time_code) in credentials.rows

    accepted = client.post(
        "/apis/auth/v2/token",
        json={
            "grant_type": "authorization_code",
            "code": one_time_code,
            "code_verifier": _CLI_CODE_VERIFIER,
        },
    )
    assert accepted.status_code == 200


def test_public_broker_exchanges_without_client_secret_basic(broker_app) -> None:
    client, _transactions, credentials = broker_app
    config = _public_broker_auth_config()
    config.token_signing = get_auth_config().token_signing
    Configuration.set_override(config)
    with respx.mock:
        token_route = respx.post("https://idp.example.com/token").mock(
            return_value=httpx.Response(
                200,
                json={"access_token": "provider-access", "refresh_token": "provider-refresh"},
            )
        )
        start = client.post(
            "/apis/auth/v2/authorize?client=public",
            json={
                "redirect_uri": "http://127.0.0.1:54321/callback",
                "code_challenge": _CLI_CODE_CHALLENGE,
                "state": _CLI_STATE,
            },
        )
        transaction_id = start.json()["transaction_id"]
        redirect = client.get(start.json()["authorization_url"], follow_redirects=False)
        provider_query = parse_qs(urlparse(redirect.headers["location"]).query)
        assert provider_query["client_id"] == ["nemo-helix-public"]
        assert provider_query["redirect_uri"] == ["https://nemo.example.com/apis/auth/v2/login/callback"]

        callback = client.get(
            "/apis/auth/v2/login/callback",
            params={"code": "auth-code", "state": transaction_id},
            follow_redirects=False,
        )

    provider_request = token_route.calls[0].request
    assert "authorization" not in provider_request.headers
    provider_form = parse_qs(provider_request.content.decode())
    assert provider_form["client_id"] == ["nemo-helix-public"]
    assert provider_form["code_verifier"]
    one_time_code = parse_qs(urlparse(callback.headers["location"]).query)["code"][0]
    pending = credentials.rows[("token_authorization_code", one_time_code)]
    assert pending.encrypted_payload is not None
    assert "provider-refresh" not in pending.encrypted_payload
    exchanged = client.post(
        "/apis/auth/v2/token?client=public",
        json={
            "grant_type": "authorization_code",
            "code": one_time_code,
            "code_verifier": _CLI_CODE_VERIFIER,
        },
    )
    assert exchanged.status_code == 200
    assert exchanged.json()["access_token"] != "provider-access"
    resolved = asyncio.run(resolve_bearer_token(config, exchanged.json()["access_token"]))
    assert resolved is not None and resolved.token_kind == ResolvedTokenKind.HELIX_USER_ACCESS_TOKEN
    refresh_handle = exchanged.json()["refresh_token"]

    with respx.mock:
        refresh_route = respx.post("https://idp.example.com/token").mock(
            return_value=httpx.Response(200, json={"access_token": "provider-access-2"})
        )
        refreshed = client.post(
            "/apis/auth/v2/token?client=public",
            json={"grant_type": "refresh_token", "refresh_token": refresh_handle},
        )

    assert refreshed.status_code == 200
    assert refreshed.json()["access_token"] != "provider-access-2"
    renewed = asyncio.run(resolve_bearer_token(config, refreshed.json()["access_token"]))
    assert renewed is not None and renewed.token_kind == ResolvedTokenKind.HELIX_USER_ACCESS_TOKEN
    assert "authorization" not in refresh_route.calls[0].request.headers
    assert parse_qs(refresh_route.calls[0].request.content.decode()) == {
        "grant_type": ["refresh_token"],
        "refresh_token": ["provider-refresh"],
        "client_id": ["nemo-helix-public"],
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"grant_type": "authorization_code"},
        {
            "grant_type": "authorization_code",
            "code": "code",
            "code_verifier": "not-ascii-\N{LATIN SMALL LETTER E WITH ACUTE}" * 5,
        },
        {"grant_type": "refresh_token"},
        {"grant_type": "unsupported", "code": "code", "code_verifier": _CLI_CODE_VERIFIER},
        {
            "grant_type": "authorization_code",
            "code": "code",
            "code_verifier": _CLI_CODE_VERIFIER,
            "refresh_token": "refresh",
        },
    ],
)
def test_token_endpoint_rejects_invalid_grant_shapes(broker_app, payload: dict[str, str]) -> None:
    client, _transactions, _credentials = broker_app

    response = client.post("/apis/auth/v2/token", json=payload)

    assert response.status_code == 422


def test_discovery_advertises_only_configured_clients() -> None:
    from nhx.core.auth.api.v2.discovery.endpoints import get_auth_discovery

    Configuration.set_override(_confidential_auth_config())
    Configuration.set_override(
        HelixConfig(
            runtime=Runtime.NONE,
            base_url="http://nemo-api:8080",
            advertised_base_url="https://nemo.example.com",
        )
    )
    try:
        import asyncio

        result = asyncio.run(get_auth_discovery())
    finally:
        Configuration.clear_overrides()
    assert result.oidc is not None
    dumped = result.oidc.model_dump()
    assert [client["name"] for client in dumped["clients"]] == ["confidential"]
    assert [client["client_authentication"] for client in dumped["clients"]] == ["client_secret_basic"]
    assert dumped["clients"][0]["default"] is True
    assert dumped["clients"][0]["authorization_start_endpoint"] == "https://nemo.example.com/apis/auth/v2/authorize"
    assert dumped["clients"][0]["broker_token_endpoint"] == "https://nemo.example.com/apis/auth/v2/token"
    assert "client_id" not in dumped
    assert "client_secret" not in dumped
    assert "NHX_OIDC_CLIENT_SECRET" not in str(dumped)


def test_broker_redirects_advertise_302_location_responses(broker_app) -> None:
    client, _transactions, _credentials = broker_app

    paths = client.app.openapi()["paths"]

    for path in ("/apis/auth/v2/authorize/{transaction_id}", "/apis/auth/v2/login/callback"):
        responses = paths[path]["get"]["responses"]
        assert "200" not in responses
        response = responses["302"]
        assert response["headers"]["Location"]["schema"] == {"type": "string"}


@pytest.mark.parametrize("credential_type", ["broker_refresh", "web_session"])
@pytest.mark.parametrize(
    ("scope_prefix", "default_scopes", "granted_scopes", "provider_scopes", "expected_scope"),
    [
        pytest.param(
            "api://nemo-helix",
            "platform:read platform:write openid profile email offline_access",
            ["platform:read", "platform:write"],
            ["openid", "profile", "email", "api://nemo-helix/platform:read", "api://nemo-helix/platform:write"],
            "api://nemo-helix/platform:read api://nemo-helix/platform:write openid profile email offline_access",
            id="entra-prefixed-api-scopes-keeps-offline-access",
        ),
        pytest.param(
            "api://nemo-helix",
            "platform:read platform:write openid profile email offline_access",
            ["platform:read"],
            ["openid", "profile", "email", "api://nemo-helix/platform:read"],
            "api://nemo-helix/platform:read openid profile email offline_access",
            id="narrowed-api-scope-subset",
        ),
        pytest.param(
            "api://nemo-helix",
            "platform:read platform:write openid profile email offline_access",
            [],
            None,
            "api://nemo-helix/platform:read api://nemo-helix/platform:write openid profile email offline_access",
            id="empty-granted-scopes-falls-back-to-configured",
        ),
        pytest.param(
            "api://nemo-helix",
            "platform:read platform:write openid profile email offline_access",
            ["platform:read"],
            None,
            "api://nemo-helix/platform:read openid profile email offline_access",
            id="legacy-record-without-provider-scopes",
        ),
        pytest.param(
            None,
            "api://nemo-helix/.default openid profile email offline_access",
            ["platform:read"],
            ["openid", "profile", "email", "platform:read"],
            "api://nemo-helix/.default openid profile email offline_access",
            id="qualified-default-selector-preserved-when-expanded-by-provider",
        ),
        pytest.param(
            None,
            "api://nemo-helix/platform:read api://nemo-helix/platform:write openid profile email offline_access",
            ["api://nemo-helix/platform:read"],
            ["openid", "profile", "email", "api://nemo-helix/platform:read"],
            "api://nemo-helix/platform:read openid profile email offline_access",
            id="qualified-api-scopes-without-scope-prefix-uri-grant",
        ),
        pytest.param(
            None,
            "api://nemo-helix/platform:read api://nemo-helix/platform:write openid profile email offline_access",
            ["platform:read"],
            ["openid", "profile", "email", "platform:read"],
            "api://nemo-helix/platform:read openid profile email offline_access",
            id="qualified-api-scopes-without-scope-prefix-short-grant",
        ),
        pytest.param(
            "urn:zitadel:iam:org:project:role:/",
            (
                "openid email profile offline_access groups "
                "urn:zitadel:iam:org:project:id:123:aud "
                "urn:zitadel:iam:org:project:role:/platform:read "
                "urn:zitadel:iam:org:project:role:/platform:write"
            ),
            [
                "openid",
                "email",
                "profile",
                "offline_access",
                "urn:zitadel:iam:org:project:id:123:aud",
                "platform:read",
                "platform:write",
            ],
            [
                "openid",
                "email",
                "profile",
                "offline_access",
                "urn:zitadel:iam:org:project:id:123:aud",
                "urn:zitadel:iam:org:project:role:/platform:read",
                "urn:zitadel:iam:org:project:role:/platform:write",
            ],
            (
                "openid email profile offline_access "
                "urn:zitadel:iam:org:project:id:123:aud "
                "urn:zitadel:iam:org:project:role:/platform:read "
                "urn:zitadel:iam:org:project:role:/platform:write"
            ),
            id="drops-ungranted-non-standard-scope-like-zitadel-groups",
        ),
        pytest.param(
            None,
            "api://nemo-helix/access_as_user api://nemo-helix/unused_scope openid profile email offline_access",
            ["access_as_user"],
            ["openid", "profile", "email", "access_as_user"],
            "api://nemo-helix/access_as_user openid profile email offline_access",
            id="keeps-granted-custom-scope-and-drops-ungranted-custom-scope",
        ),
        pytest.param(
            "api://nemo-helix",
            "platform:read openid profile email offline_access",
            ["platform:read"],
            ["openid", "email", "api://nemo-helix/platform:read"],
            "api://nemo-helix/platform:read openid email offline_access",
            id="drops-ungranted-profile-when-provider-reports-oidc-scopes",
        ),
        pytest.param(
            "api://nemo-helix",
            "platform:read openid profile email offline_access",
            ["platform:read"],
            ["api://nemo-helix/platform:read"],
            "api://nemo-helix/platform:read openid profile email offline_access",
            id="preserves-oidc-scopes-when-provider-report-omits-protocol-scopes",
        ),
    ],
)
@pytest.mark.asyncio
async def test_provider_refresh_includes_configured_and_granted_scopes_when_enabled(
    broker_app,
    monkeypatch: pytest.MonkeyPatch,
    credential_type: AccountCredentialType,
    scope_prefix: str | None,
    default_scopes: str,
    granted_scopes: list[str],
    provider_scopes: list[str] | None,
    expected_scope: str,
) -> None:
    _client, _transactions, credentials = broker_app
    config = get_auth_config().model_copy(deep=True)
    assert config.oidc.confidential_client is not None
    config.oidc.confidential_client.scope_prefix = scope_prefix
    config.oidc.confidential_client.default_scopes = default_scopes
    config.oidc.confidential_client.refresh_token_includes_scope = True
    Configuration.set_override(config)

    now = int(time.time())
    public_metadata: dict[str, object] = {"principal_id": "user-1", "scopes": granted_scopes}
    if provider_scopes is not None:
        public_metadata["provider_scopes"] = provider_scopes
    record = await credentials.create(
        credential_type=credential_type,
        handle="scope-handle",
        owner_account_id="account-1",
        account_identity_id="identity-1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        public_metadata=public_metadata,
        encrypted_payload=routes._encrypted_tokens({"refresh_token": "provider-refresh"}),
    )
    raw_claims: dict[str, object] = {"exp": now + 3600}
    token_json: dict[str, object] = {
        "access_token": "renewed-access",
        "refresh_token": "provider-refresh-2",
    }
    if granted_scopes:
        raw_claims["scp"] = " ".join(granted_scopes)
        token_json["scope"] = " ".join(provider_scopes or granted_scopes)
    monkeypatch.setattr(
        JWTValidator,
        "validate_token",
        AsyncMock(
            return_value=TokenClaims(
                subject="user-1",
                email="user@example.com",
                groups=[],
                scopes=granted_scopes,
                raw_claims=raw_claims,
            )
        ),
    )

    with respx.mock:
        token_route = respx.post("https://idp.example.com/token").mock(
            return_value=httpx.Response(200, json=token_json)
        )
        broker_client = routes._broker_client("confidential")
        await routes._renew_provider_grant(broker_client, record, credentials)

    assert token_route.call_count == 1
    assert parse_qs(token_route.calls[0].request.content.decode()) == {
        "grant_type": ["refresh_token"],
        "refresh_token": ["provider-refresh"],
        "scope": [expected_scope],
    }


@pytest.mark.parametrize("client_name", ["confidential", "public"])
@pytest.mark.asyncio
async def test_provider_refresh_omits_scope_by_default_and_sends_when_opted_in(
    broker_app,
    monkeypatch: pytest.MonkeyPatch,
    client_name: routes.BrokerClientName,
) -> None:
    _client, _transactions, credentials = broker_app
    config = get_auth_config().model_copy(deep=True)
    if client_name == "public":
        config.oidc.public_client = OIDCPublicClientConfig(
            client_id="nemo-helix-public",
            server_side_sessions=True,
            authorization_endpoint="https://idp.example.com/authorize",
            token_endpoint="https://idp.example.com/token",
            default_scopes="platform:read openid profile email offline_access",
            scope_prefix="api://nemo-helix/",
            refresh_token_includes_scope=False,
        )
        assert config.oidc.confidential_client is not None
        config.oidc.confidential_client.scope_prefix = "api://nemo-helix/"
    else:
        assert config.oidc.confidential_client is not None
        config.oidc.confidential_client.default_scopes = "platform:read openid profile email offline_access"
        config.oidc.confidential_client.scope_prefix = "api://nemo-helix/"
        config.oidc.confidential_client.refresh_token_includes_scope = False
    Configuration.set_override(config)

    now = int(time.time())
    monkeypatch.setattr(
        JWTValidator,
        "validate_token",
        AsyncMock(
            return_value=TokenClaims(
                subject="user-1",
                email="user@example.com",
                groups=[],
                scopes=["platform:read"],
                raw_claims={"exp": now + 3600, "scp": "platform:read"},
            )
        ),
    )

    for include_scope in (False, True):
        updated = get_auth_config().model_copy(deep=True)
        if client_name == "public":
            assert updated.oidc.public_client is not None
            updated.oidc.public_client.refresh_token_includes_scope = include_scope
        else:
            assert updated.oidc.confidential_client is not None
            updated.oidc.confidential_client.refresh_token_includes_scope = include_scope
        Configuration.set_override(updated)

        record = await credentials.create(
            credential_type="broker_refresh",
            handle=f"handle-{client_name}-{include_scope}",
            owner_account_id="account-1",
            account_identity_id="identity-1",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            public_metadata={
                "principal_id": "user-1",
                "scopes": ["platform:read"],
                "provider_scopes": ["openid", "profile", "email", "api://nemo-helix/platform:read"],
            },
            encrypted_payload=routes._encrypted_tokens({"refresh_token": "provider-refresh"}),
        )

        with respx.mock:
            token_route = respx.post("https://idp.example.com/token").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "access_token": "renewed-access",
                        "refresh_token": "provider-refresh-2",
                        "scope": "openid profile email api://nemo-helix/platform:read",
                    },
                )
            )
            broker_client = routes._broker_client(client_name)
            await routes._renew_provider_grant(broker_client, record, credentials)

        sent = parse_qs(token_route.calls[0].request.content.decode())
        if include_scope:
            assert sent["scope"] == ["api://nemo-helix/platform:read openid profile email offline_access"]
        else:
            assert "scope" not in sent


@pytest.mark.asyncio
async def test_provider_grant_metadata_records_provider_scopes_and_preserves_when_omitted_on_refresh(
    broker_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, _transactions, credentials = broker_app
    config = get_auth_config().model_copy(deep=True)
    assert config.oidc.confidential_client is not None
    config.oidc.confidential_client.scope_prefix = "api://nemo-helix/"
    config.oidc.confidential_client.default_scopes = "platform:read openid profile email offline_access groups"
    config.oidc.confidential_client.refresh_token_includes_scope = True
    Configuration.set_override(config)

    now = int(time.time())
    claims = TokenClaims(
        subject="user-1",
        email="user@example.com",
        groups=[],
        scopes=["platform:read"],
        raw_claims={"exp": now + 3600, "scp": "platform:read"},
    )
    initial_grant = await routes._provider_grant_metadata(
        claims,
        {
            "access_token": "initial-access",
            "scope": "openid profile email api://nemo-helix/platform:read",
        },
        now,
    )
    assert initial_grant["scopes"] == ["platform:read"]
    assert initial_grant["provider_scopes"] == [
        "openid",
        "profile",
        "email",
        "api://nemo-helix/platform:read",
    ]

    record = await credentials.create(
        credential_type="broker_refresh",
        handle="preserve-provider-scopes",
        owner_account_id="account-1",
        account_identity_id="identity-1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        public_metadata={"principal_id": "user-1", **initial_grant},
        encrypted_payload=routes._encrypted_tokens({"refresh_token": "provider-refresh-1"}),
    )
    monkeypatch.setattr(JWTValidator, "validate_token", AsyncMock(return_value=claims))

    with respx.mock:
        token_route = respx.post("https://idp.example.com/token").mock(
            return_value=httpx.Response(
                200,
                json={"access_token": "renewed-access", "refresh_token": "provider-refresh-2"},
            )
        )
        broker_client = routes._broker_client("confidential")
        renewed = await routes._renew_provider_grant(broker_client, record, credentials)

    assert parse_qs(token_route.calls[0].request.content.decode()) == {
        "grant_type": ["refresh_token"],
        "refresh_token": ["provider-refresh-1"],
        "scope": ["api://nemo-helix/platform:read openid profile email offline_access"],
    }
    assert renewed.public_metadata["provider_scopes"] == [
        "openid",
        "profile",
        "email",
        "api://nemo-helix/platform:read",
    ]
