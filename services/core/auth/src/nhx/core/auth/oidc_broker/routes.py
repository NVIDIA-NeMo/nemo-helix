# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Server-side OIDC login broker for browser and CLI user authentication.

The auth service completes brokered public and confidential OAuth flows. The
browser receives an HTTP-only session cookie. The CLI receives Helix
credentials. Provider tokens and confidential-client secrets stay in the auth
service.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from nemo_helix_plugin.client.oidc import build_effective_scope, strip_scope_prefix
from nhx.common.api.common import ErrorResponse
from nhx.common.auth.broker_tokens import BROKER_ACCESS_TOKEN_TTL_SECONDS, mint_broker_access_token
from nhx.common.auth.jwt import JWTValidator
from nhx.common.auth.token_claims import TokenClaims, scopes_from_claim
from nhx.common.config import get_auth_config, get_platform_config
from nhx.common.config.base import (
    OIDCConfidentialClientProfile,
    OIDCPublicClientConfig,
    OIDCPublicClientProfile,
    OIDCServerSessionsConfig,
    OIDCTokenSource,
)
from nhx.common.http_clients import shared_async_http_client
from nhx.core.auth.app.account_resolution import get_account_session_maker
from nhx.core.auth.app.bundle import build_authorization_data
from nhx.core.auth.app.scope_families import scope_family
from nhx.core.auth.oidc_broker.crypto import (
    client_secret_basic_header,
    decrypt_secret,
    encrypt_secret,
    pkce_challenge,
    read_env,
)
from nhx.core.auth.oidc_broker.store import OidcLoginStore
from nhx.core.auth.oidc_broker.web_session import (
    WEB_SESSION_COOKIE,
    WEB_SESSION_CSRF_HEADER,
    WEB_SESSION_CSRF_VALUE,
    WEB_SESSION_VERSION,
    WebSessionAuthentication,
    principal_from_record,
    require_web_session_write_origin,
)
from nhx.core.entities.app.repository import (
    AccountCredentialConflictError,
    AccountCredentialRecord,
    AccountCredentialStore,
    AccountIdentityStore,
)
from nhx.core.entities.app.repository.account_identity import AccountIdentityRecord
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import URL

router = APIRouter(tags=["Authentication"])

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_LOGIN_TTL_SECONDS = 600
_LOGIN_STATE_COOKIE = "__Host-nhx_oidc_login"
_TOKEN_AUTHORIZATION_CODE_TTL_SECONDS = 120
_PROVIDER_REFRESH_CLAIM_SECONDS = 30
# Leave time for authorization before the bundled gateways' five-second deadline.
_WEB_SESSION_REFRESH_WAIT_SECONDS = 2
_WEB_SESSION_REFRESH_POLL_SECONDS = 0.1


class TokenAuthorizationStart(BaseModel):
    redirect_uri: str
    code_challenge: str = Field(min_length=43, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    state: str = Field(min_length=16, max_length=512)


class AuthorizationCodeBrokerTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grant_type: Literal["authorization_code"]
    code: str
    code_verifier: str = Field(min_length=43, max_length=128, pattern=r"^[A-Za-z0-9._~-]+$")


class RefreshTokenBrokerTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grant_type: Literal["refresh_token"]
    refresh_token: str


BrokerTokenRequest = Annotated[
    AuthorizationCodeBrokerTokenRequest | RefreshTokenBrokerTokenRequest,
    Field(discriminator="grant_type"),
]


class WebSessionResponse(BaseModel):
    id: str
    email: str | None = None
    groups: list[str]
    account_id: str
    authz_aliases: list[str]


async def get_login_store() -> OidcLoginStore:
    key = _session_encryption_key()
    try:
        session_maker = await get_account_session_maker()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="OIDC server-side login is not available") from exc
    return OidcLoginStore(session_maker, key)


async def get_credential_store() -> AccountCredentialStore:
    try:
        return AccountCredentialStore(await get_account_session_maker())
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="OIDC server-side login is not available") from exc


async def get_identity_store() -> AccountIdentityStore:
    try:
        return AccountIdentityStore(await get_account_session_maker())
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="OIDC server-side login is not available") from exc


LoginStore = Annotated[OidcLoginStore, Depends(get_login_store)]
CredentialStore = Annotated[AccountCredentialStore, Depends(get_credential_store)]
IdentityStore = Annotated[AccountIdentityStore, Depends(get_identity_store)]
BrokerClientName = Literal["public", "confidential"]


@dataclass(frozen=True)
class BrokerClient:
    client_alias: str | None
    client_id: str
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    redirect_uri: str
    authorization_scopes: str
    bearer_token_source: OIDCTokenSource
    client_secret_env_var: str | None = None
    refresh_token_includes_scope: bool = False
    client_profile_id: str | None = None


def _broker_client(client_alias: str, *, client_id: str | None = None, issuer: str | None = None) -> BrokerClient:
    oidc = get_auth_config().oidc
    aliases = oidc.client_aliases
    selected_alias = None
    if client_id is None:
        if issuer is not None:
            raise HTTPException(status_code=400, detail="OIDC issuer selection requires client_id")
        client = aliases.get(client_alias)
        selected_alias = client_alias
        issuer = oidc.issuer
    else:
        pairs = oidc.clients_by_issuer
        matches = [(iss, profile) for (iss, cid), profile in pairs.items() if cid == client_id]
        if issuer is None and len(matches) > 1:
            raise HTTPException(status_code=400, detail="OIDC client_id matches multiple issuers; specify issuer")
        if issuer is None and matches:
            issuer = matches[0][0]
        issuer = oidc.issuer if issuer is None else issuer
        client = pairs.get((issuer, client_id))
        if client is None and issuer == oidc.issuer:
            for alias, profile in aliases.items():
                if profile.client_id == client_id:
                    selected_alias, client = alias, profile
                    break
    if client is None or (isinstance(client, OIDCPublicClientConfig) and not client.server_side_sessions):
        raise HTTPException(status_code=404, detail="OIDC server-side login is not configured for this client")
    if not client.token_endpoint or not client.authorization_endpoint:
        raise HTTPException(status_code=503, detail="OIDC server-side login is not available")
    if isinstance(client, OIDCPublicClientConfig):
        advertised_base_url = get_platform_config().effective_advertised_base_url.rstrip("/")
        redirect_uri = f"{advertised_base_url}/apis/auth/v2/login/callback"
        secret_env_var = None
    else:
        redirect_uri = client.login_redirect_uri
        secret_env_var = client.client_secret_env_var
    return BrokerClient(
        client_alias=selected_alias,
        client_id=client.client_id,
        issuer=issuer,
        authorization_endpoint=client.authorization_endpoint,
        token_endpoint=client.token_endpoint,
        redirect_uri=redirect_uri,
        authorization_scopes=build_effective_scope(client.default_scopes, client.scope_prefix),
        bearer_token_source=client.bearer_token_source,
        client_secret_env_var=secret_env_var,
        refresh_token_includes_scope=client.refresh_token_includes_scope,
        client_profile_id=client.id
        if isinstance(client, (OIDCPublicClientProfile, OIDCConfidentialClientProfile))
        else None,
    )


def _required_env(name: str | None) -> str:
    if not name:
        raise HTTPException(status_code=503, detail="OIDC server-side login is not available")
    try:
        return read_env(name)
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="OIDC server-side login is not available") from exc


def _server_sessions_config() -> OIDCServerSessionsConfig:
    sessions = get_auth_config().oidc.server_sessions
    if sessions is None:
        raise HTTPException(status_code=503, detail="OIDC server-side login is not available")
    return sessions


def _session_encryption_key() -> str:
    return _required_env(_server_sessions_config().encryption_key_env_var)


def _encrypted_tokens(tokens: dict[str, object]) -> str:
    serializable = {key: value for key, value in tokens.items() if isinstance(value, (str, int, float, bool))}
    return encrypt_secret(json.dumps(serializable), _session_encryption_key())


def _decrypted_tokens(record: AccountCredentialRecord) -> dict[str, object]:
    if record.encrypted_payload is None:
        raise HTTPException(status_code=401, detail="Credential payload is unavailable")
    try:
        payload = json.loads(decrypt_secret(record.encrypted_payload, _session_encryption_key()))
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=401, detail="Credential payload is unavailable") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=401, detail="Credential payload is unavailable")
    return payload


async def _login_claims(client: BrokerClient, tokens: dict[str, object], nonce: str | None) -> TokenClaims:
    source = client.bearer_token_source
    token = tokens.get(source)
    if not isinstance(token, str) or not token:
        raise HTTPException(status_code=502, detail="Identity provider token response was incomplete")

    config = get_auth_config()
    validator = JWTValidator(config)
    if source == "id_token":
        if not nonce:
            raise HTTPException(status_code=400, detail="Login transaction is missing its nonce")
        if client.client_alias is None:
            claims = await validator.validate_login_id_token(
                token, client_id=client.client_id, nonce=nonce, issuer=client.issuer
            )
        else:
            claims = await validator.validate_login_id_token(token, client_id=client.client_id, nonce=nonce)
    elif client.client_alias is None:
        claims = await validator.validate_token(token, allow_introspection=False, require_signature=True)
        if claims is not None and claims.raw_claims.get("iss") != client.issuer:
            claims = None
    else:
        claims = await validator.validate_token(token) if config.oidc.enabled or config.allow_unsigned_jwt else None
    if claims is None:
        raise HTTPException(status_code=401, detail=f"Identity provider returned an invalid {source}")

    return claims


async def _resolve_identity(
    client: BrokerClient,
    tokens: dict[str, object],
    identity_store: AccountIdentityStore,
    nonce: str | None,
) -> tuple[AccountIdentityRecord, dict[str, Any], TokenClaims]:
    claims = await _login_claims(client, tokens, nonce)
    raw_claims = dict(claims.raw_claims)
    raw_claims.pop("nonce", None)
    display_name = raw_claims.get("name")
    identity = await identity_store.resolve_or_materialize(
        issuer=client.issuer,
        subject=claims.subject,
        subject_claim=get_auth_config().oidc.subject_claim,
        account_type="user",
        display_name=display_name if isinstance(display_name, str) else claims.email or claims.subject,
        primary_email=claims.email,
        claims_snapshot=raw_claims,
        linked_via="oidc_broker_login",
    )
    return identity, _sign_in_metadata(claims), claims


def _sign_in_metadata(claims: TokenClaims) -> dict[str, Any]:
    aliases = [claims.subject]
    if claims.email and claims.email not in aliases:
        aliases.append(claims.email)
    return {
        "principal_id": claims.subject,
        "email": claims.email,
        "session_version": WEB_SESSION_VERSION,
        "groups": list(claims.groups),
        "authz_aliases": aliases,
    }


async def _provider_grant_metadata(
    claims: TokenClaims, tokens: dict[str, object], requested_at: int
) -> dict[str, object]:
    now = int(datetime.now(timezone.utc).timestamp())
    expires_at = claims.raw_claims.get("exp")
    expires_in = tokens.get("expires_in")
    deadlines = [expires_at] if type(expires_at) is int else []
    if type(expires_in) is int:
        deadlines.append(requested_at + expires_in)
    if not deadlines:
        raise HTTPException(status_code=502, detail="Identity provider access token did not specify an expiry")
    expiry = min(deadlines)
    if expiry <= now:
        raise HTTPException(status_code=401, detail="Identity provider access token has expired")
    scopes = claims.scopes
    provider_scopes: list[str] = []
    if "scope" in tokens:
        provider_scopes = scopes_from_claim(tokens.get("scope"))
        reported = _provider_response_scopes(tokens)
        if scopes or {"scope", "scp"}.intersection(claims.raw_claims):
            reported_set = set(reported)
            reconciled = [scope for scope in scopes if scope in reported_set]
            if ((scopes or reported) and not reconciled) or await _dropped_api_scope_restriction(
                [*scopes, *reported], reconciled
            ):
                raise HTTPException(
                    status_code=401, detail="Identity provider returned conflicting access token scopes"
                )
            scopes = reconciled
        else:
            scopes = reported
    metadata: dict[str, object] = {"provider_grant_expires_at": expiry, "scopes": scopes}
    if provider_scopes:
        metadata["provider_scopes"] = provider_scopes
    return metadata


def _provider_response_scopes(tokens: dict[str, object]) -> list[str]:
    prefix = get_auth_config().oidc.effective_scope_prefix
    return [strip_scope_prefix(scope, prefix) for scope in scopes_from_claim(tokens.get("scope"))]


async def _redeem_sign_in(
    payload: dict[str, str], code: str, identity_store: AccountIdentityStore
) -> tuple[AccountIdentityRecord, dict[str, Any], str | None]:
    client = _bound_broker_client(payload)
    requested_scope = _transaction_authorization_scope(payload)
    tokens, requested_at = await _exchange_code(client, code, payload["verifier"])
    identity, metadata, claims = await _resolve_identity(client, tokens, identity_store, payload.get("nonce"))
    metadata.update(_broker_client_metadata(client))
    encrypted_refresh = None
    if client.bearer_token_source == "access_token":
        grant = await _provider_grant_metadata(claims, tokens, requested_at)
        prefix = get_auth_config().oidc.effective_scope_prefix
        requested_scopes = [strip_scope_prefix(scope, prefix) for scope in requested_scope.split()]
        if await _dropped_api_scope_restriction(requested_scopes, scopes_from_claim(grant["scopes"])):
            raise HTTPException(status_code=401, detail="Identity provider did not grant the requested API scopes")
        metadata.update(grant)
        provider_refresh = tokens.get("refresh_token")
        if isinstance(provider_refresh, str) and provider_refresh:
            encrypted_refresh = _encrypted_tokens({"refresh_token": provider_refresh})
    return identity, metadata, encrypted_refresh


async def _finish_token_authorization(
    payload: dict[str, str],
    code: str,
    credential_store: AccountCredentialStore,
    identity_store: AccountIdentityStore,
) -> RedirectResponse:
    identity, metadata, encrypted_refresh = await _redeem_sign_in(payload, code, identity_store)
    one_time = secrets.token_urlsafe(32)
    await credential_store.create(
        credential_type="token_authorization_code",
        handle=one_time,
        owner_account_id=identity.account_id,
        account_identity_id=identity.identity_id,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=_TOKEN_AUTHORIZATION_CODE_TTL_SECONDS),
        public_metadata={
            **metadata,
            "code_challenge": payload["cli_code_challenge"],
        },
        encrypted_payload=encrypted_refresh,
    )
    redirect_url = URL(payload["redirect_uri"]).include_query_params(code=one_time, state=payload["cli_state"])
    return RedirectResponse(str(redirect_url), status_code=302)


def _finish_token_authorization_error(
    payload: dict[str, str],
    *,
    error: str,
    error_description: str | None,
) -> RedirectResponse:
    params = {"error": error, "state": payload["cli_state"]}
    if error_description:
        params["error_description"] = error_description
    redirect_url = URL(payload["redirect_uri"]).include_query_params(**params)
    return RedirectResponse(str(redirect_url), status_code=302)


def _authorization_redirect_url(*, client: BrokerClient, state: str, verifier: str, nonce: str | None) -> str:
    url = URL(client.authorization_endpoint).include_query_params(
        response_type="code",
        client_id=client.client_id,
        redirect_uri=client.redirect_uri,
        state=state,
        code_challenge=pkce_challenge(verifier),
        code_challenge_method="S256",
        scope=client.authorization_scopes,
    )
    if client.bearer_token_source == "id_token":
        if not nonce:
            raise HTTPException(status_code=400, detail="Login transaction is missing its nonce")
        url = url.include_query_params(nonce=nonce)
    return str(url)


async def _exchange_code(client: BrokerClient, code: str, verifier: str) -> tuple[dict[str, object], int]:
    return await _post_token(
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": client.redirect_uri,
            "code_verifier": verifier,
        },
    )


class _RetryableProviderTokenRequest(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=502, detail="Identity provider token request failed")


async def _post_token(client_config: BrokerClient, form: dict[str, str]) -> tuple[dict[str, object], int]:
    return await _send_token_request(*_prepare_token_request(client_config, form))


def _prepare_token_request(
    client_config: BrokerClient, form: dict[str, str]
) -> tuple[httpx.AsyncClient, httpx.Request]:
    headers: dict[str, str] = {}
    if client_config.client_secret_env_var is None:
        form = {**form, "client_id": client_config.client_id}
    else:
        secret = _required_env(client_config.client_secret_env_var)
        headers["Authorization"] = client_secret_basic_header(client_config.client_id, secret)
    client = shared_async_http_client(stateless=True)
    request = client.build_request("POST", client_config.token_endpoint, data=form, headers=headers, timeout=5.0)
    return client, request


def _is_temporary_provider_refusal(response: httpx.Response) -> bool:
    if response.status_code not in (
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_429_TOO_MANY_REQUESTS,
        status.HTTP_503_SERVICE_UNAVAILABLE,
    ):
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("error") == "temporarily_unavailable"


async def _send_token_request(client: httpx.AsyncClient, request: httpx.Request) -> tuple[dict[str, object], int]:
    # The request start is a conservative bound on when the provider issued the grant.
    requested_at = int(datetime.now(timezone.utc).timestamp())
    try:
        response = await client.send(request, follow_redirects=False)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        raise _RetryableProviderTokenRequest() from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Identity provider token request failed") from exc
    if not response.is_success:
        if _is_temporary_provider_refusal(response):
            raise _RetryableProviderTokenRequest()
        raise HTTPException(status_code=502, detail="Identity provider token request failed")
    try:
        payload = response.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Identity provider token response was invalid") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=502, detail="Identity provider token response was invalid")
    return payload, requested_at


def _loopback_redirect(redirect_uri: str) -> None:
    parsed = urlparse(redirect_uri)
    try:
        port = parsed.port
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="redirect_uri must be an http loopback address") from exc
    if (
        parsed.scheme != "http"
        or parsed.hostname not in _LOOPBACK_HOSTS
        or port is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise HTTPException(status_code=400, detail="redirect_uri must be an http loopback address")


def _return_path(value: str) -> str:
    parsed = urlparse(value)
    if not value.startswith("/") or value.startswith("//") or "\\" in value or parsed.scheme or parsed.netloc:
        raise HTTPException(status_code=400, detail="return_to must be a relative path")
    return value


def _provider_binding(issuer: str, token_endpoint: str) -> str:
    return hashlib.sha256(json.dumps([issuer, token_endpoint]).encode()).hexdigest()


def _broker_client_metadata(client: BrokerClient) -> dict[str, str]:
    return {
        "oidc_client": client.client_alias or "client_id",
        "client_id": client.client_id,
        **({"oidc_issuer": client.issuer} if client.client_alias is None else {}),
        "login_token_source": client.bearer_token_source,
        "provider_binding": _provider_binding(client.issuer, client.token_endpoint),
    }


def _bound_broker_client(metadata: Mapping[str, object]) -> BrokerClient:
    alias = metadata.get("oidc_client")
    if alias == "client_id":
        client_id = metadata.get("client_id")
        if not isinstance(client_id, str):
            raise HTTPException(status_code=400, detail="OIDC broker client was not found")
        issuer = metadata.get("oidc_issuer")
        if not isinstance(issuer, str):
            raise HTTPException(status_code=400, detail="OIDC login configuration changed; sign in again")
        client = _broker_client("confidential", client_id=client_id, issuer=issuer)
    elif isinstance(alias, str) and alias in {"public", "confidential"}:
        client = _broker_client(alias)
    else:
        raise HTTPException(status_code=400, detail="OIDC broker client was not found")
    if any(metadata.get(key) != value for key, value in _broker_client_metadata(client).items()):
        raise HTTPException(status_code=400, detail="OIDC login configuration changed; sign in again")
    return client


def _transaction_authorization_scope(payload: dict[str, str]) -> str:
    scope = payload.get("authorization_scopes")
    prefix = get_auth_config().oidc.effective_scope_prefix
    if scope is None or payload.get("authorization_scope_prefix") != (prefix or ""):
        raise HTTPException(status_code=400, detail="Login scope configuration changed; sign in again")
    return scope


_REDIRECT_RESPONSES: dict[int | str, dict[str, Any]] = {
    302: {
        "description": "Redirect to the identity provider or the CLI loopback callback",
        "headers": {"Location": {"description": "Redirect target", "schema": {"type": "string"}}},
    }
}


@router.get(
    "/v2/login",
    status_code=302,
    response_class=RedirectResponse,
    responses={
        **_REDIRECT_RESPONSES,
        503: {
            "model": ErrorResponse,
            "description": "OIDC server-side login is not configured or is unavailable",
            "content": {"application/json": {}},
        },
    },
)
async def start_web_session_login(
    store: LoginStore,
    return_to: str = "/",
    client: BrokerClientName = "confidential",
    client_id: str | None = None,
    issuer: str | None = None,
) -> RedirectResponse:
    selected_client = _broker_client(client, client_id=client_id, issuer=issuer)
    verifier = secrets.token_urlsafe(48)
    nonce = secrets.token_urlsafe(32)
    state = secrets.token_urlsafe(24)
    browser_binding = secrets.token_urlsafe(32)
    await store.put(
        "web_session_txn",
        state,
        {
            "verifier": verifier,
            "return_to": _return_path(return_to),
            "browser_binding": browser_binding,
            **_broker_client_metadata(selected_client),
            "authorization_scopes": selected_client.authorization_scopes,
            "authorization_scope_prefix": get_auth_config().oidc.effective_scope_prefix or "",
            "nonce": nonce,
        },
        ttl_seconds=_LOGIN_TTL_SECONDS,
    )
    return _browser_authorization_redirect(
        client=selected_client, state=state, verifier=verifier, nonce=nonce, browser_binding=browser_binding
    )


def _login_cookie_name(state: str) -> str:
    return f"{_LOGIN_STATE_COOKIE}-{hashlib.sha256(state.encode()).hexdigest()[:32]}"


def _browser_authorization_redirect(
    *, client: BrokerClient, state: str, verifier: str, nonce: str | None, browser_binding: str
) -> RedirectResponse:
    response = RedirectResponse(
        _authorization_redirect_url(client=client, state=state, verifier=verifier, nonce=nonce),
        status_code=302,
    )
    response.set_cookie(
        _login_cookie_name(state),
        browser_binding,
        max_age=_LOGIN_TTL_SECONDS,
        httponly=True,
        secure=True,
        samesite="lax",
    )
    return response


@router.get(
    "/v2/login/callback",
    status_code=302,
    response_class=RedirectResponse,
    responses=_REDIRECT_RESPONSES,
)
async def token_authorization_callback(
    request: Request,
    state: str,
    store: LoginStore,
    credential_store: CredentialStore,
    identity_store: IdentityStore,
    code: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
) -> RedirectResponse:
    cookie_name = _login_cookie_name(state)
    browser_binding = request.cookies.get(cookie_name)
    if not browser_binding:
        raise HTTPException(status_code=400, detail="Login transaction does not match this browser")

    pending = await store.get("token_authorization_txn", state) or await store.get("web_session_txn", state)
    if pending is None:
        raise HTTPException(status_code=400, detail="Login transaction was not found")
    if not secrets.compare_digest(browser_binding.encode(), pending.payload.get("browser_binding", "").encode()):
        raise HTTPException(status_code=400, detail="Login transaction does not match this browser")

    record = await store.pop(pending.kind, state)
    if record is None:
        raise HTTPException(status_code=400, detail="Login transaction was not found")

    if record.kind == "token_authorization_txn":
        if error is not None:
            response = _finish_token_authorization_error(
                record.payload,
                error=error,
                error_description=error_description,
            )
        elif code is None:
            raise HTTPException(status_code=400, detail="Login callback did not include an authorization code")
        else:
            response = await _finish_token_authorization(record.payload, code, credential_store, identity_store)
        response.delete_cookie(cookie_name, httponly=True, secure=True, samesite="lax")
        return response

    if error is not None:
        raise HTTPException(status_code=400, detail="Login callback returned an error")
    if code is None:
        raise HTTPException(status_code=400, detail="Login callback did not include an authorization code")
    identity, metadata, encrypted_refresh = await _redeem_sign_in(record.payload, code, identity_store)
    session_id = secrets.token_urlsafe(32)
    session_ttl = _server_sessions_config().web_session_ttl_seconds
    await credential_store.create(
        credential_type="web_session",
        handle=session_id,
        owner_account_id=identity.account_id,
        account_identity_id=identity.identity_id,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=session_ttl),
        public_metadata=metadata,
        encrypted_payload=encrypted_refresh,
    )
    response = RedirectResponse(record.payload["return_to"], status_code=302)
    response.delete_cookie(cookie_name, httponly=True, secure=True, samesite="lax")
    response.set_cookie(
        WEB_SESSION_COOKIE,
        session_id,
        max_age=session_ttl,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )
    return response


@router.post(
    "/v2/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    openapi_extra={
        "x-codeSamples": [
            {
                "lang": "Python",
                "source": "import requests\n\nresponse = requests.post(\n"
                '    "http://localhost:8080/apis/auth/v2/logout",\n'
                '    headers={"X-Source": "NeMo Studio", "Origin": "http://localhost:8080"},\n'
                '    cookies={"nhx_session": "YOUR_SESSION_COOKIE"},\n'
                ")\nresponse.raise_for_status()\nprint(response.status_code)  # 204: no response body\n",
            },
            {
                "lang": "JavaScript",
                "source": 'const response = await fetch("http://localhost:8080/apis/auth/v2/logout", {\n'
                '  method: "POST",\n'
                '  headers: {"X-Source": "NeMo Studio"},\n'
                '  credentials: "include",\n'
                "});\nif (!response.ok) throw new Error(`Logout failed: ${response.status}`);\n"
                "console.log(response.status); // 204: no response body\n",
            },
        ]
    },
)
async def logout(request: Request, credential_store: CredentialStore) -> Response:
    session_id = request.cookies.get(WEB_SESSION_COOKIE)
    if session_id:
        require_web_session_write_origin(request, get_auth_config())
        await credential_store.revoke("web_session", session_id)
    elif request.headers.get(WEB_SESSION_CSRF_HEADER) != WEB_SESSION_CSRF_VALUE:
        raise HTTPException(status_code=403, detail="Missing or invalid X-Source")
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.delete_cookie(WEB_SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return response


class WebSessionErrorResponse(ErrorResponse):
    code: Literal["session_refresh_outcome_unknown"] | None = Field(
        default=None,
        description="The session error code when Helix requires an explicit sign-in after refresh.",
    )


@router.get(
    "/v2/session",
    response_model=WebSessionResponse,
    responses={401: {"model": WebSessionErrorResponse, "description": "Missing or invalid web session"}},
)
async def web_session(
    request: Request, response: Response, credential_store: CredentialStore
) -> WebSessionResponse | JSONResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        session = await resolve_web_session(request, credential_store)
    except _ProviderRefreshOutcomeUnknown as exc:
        error = WebSessionErrorResponse(detail=exc.detail, code="session_refresh_outcome_unknown")
        return JSONResponse(error.model_dump(), status_code=exc.status_code, headers={"Cache-Control": "no-store"})
    if session is None or session.principal.account_id is None:
        raise HTTPException(status_code=401, detail="Missing session", headers={"Cache-Control": "no-store"})
    return WebSessionResponse(
        id=session.principal.id,
        email=session.principal.email,
        groups=session.principal.groups,
        account_id=session.principal.account_id,
        authz_aliases=session.principal.authz_aliases,
    )


@router.post("/v2/authorize")
async def start_token_authorization(
    body: TokenAuthorizationStart,
    store: LoginStore,
    client: BrokerClientName = "confidential",
    client_id: str | None = None,
    issuer: str | None = None,
) -> dict[str, str]:
    selected_client = _broker_client(client, client_id=client_id, issuer=issuer)
    _loopback_redirect(body.redirect_uri)
    verifier = secrets.token_urlsafe(48)
    nonce = secrets.token_urlsafe(32)
    transaction_id = secrets.token_urlsafe(24)
    await store.put(
        "token_authorization_txn",
        transaction_id,
        {
            "verifier": verifier,
            "redirect_uri": body.redirect_uri,
            "cli_code_challenge": body.code_challenge,
            "cli_state": body.state,
            "browser_binding": secrets.token_urlsafe(32),
            **_broker_client_metadata(selected_client),
            "authorization_scopes": selected_client.authorization_scopes,
            "authorization_scope_prefix": get_auth_config().oidc.effective_scope_prefix or "",
            "nonce": nonce,
        },
        ttl_seconds=_LOGIN_TTL_SECONDS,
    )
    advertised_base_url = get_platform_config().effective_advertised_base_url.rstrip("/")
    authorization_url = f"{advertised_base_url}/apis/auth/v2/authorize/{transaction_id}"
    return {"authorization_url": authorization_url, "transaction_id": transaction_id}


@router.get(
    "/v2/authorize/{transaction_id}",
    status_code=302,
    response_class=RedirectResponse,
    responses=_REDIRECT_RESPONSES,
)
async def continue_token_authorization(transaction_id: str, store: LoginStore) -> RedirectResponse:
    record = await store.get("token_authorization_txn", transaction_id)
    if record is None or "browser_binding" not in record.payload:
        raise HTTPException(status_code=400, detail="Login transaction was not found")
    client = _bound_broker_client(record.payload)
    return _browser_authorization_redirect(
        client=replace(client, authorization_scopes=_transaction_authorization_scope(record.payload)),
        state=transaction_id,
        verifier=record.payload["verifier"],
        nonce=record.payload.get("nonce"),
        browser_binding=record.payload["browser_binding"],
    )


@router.post("/v2/token")
async def broker_token(
    body: Annotated[
        BrokerTokenRequest,
        Body(
            discriminator="grant_type",
            openapi_examples={
                "authorization_code": {
                    "summary": "Exchange an authorization code using PKCE",
                    "value": {
                        "grant_type": "authorization_code",
                        "code": "YOUR_AUTHORIZATION_CODE",
                        "code_verifier": "YOUR_PKCE_CODE_VERIFIER_AT_LEAST_43_CHARACTERS_LONG",
                    },
                },
                "refresh_token": {
                    "summary": "Refresh an access token",
                    "value": {"grant_type": "refresh_token", "refresh_token": "YOUR_REFRESH_TOKEN"},
                },
            },
        ),
    ],
    credential_store: CredentialStore,
) -> dict[str, str | int]:
    if body.grant_type == "authorization_code":
        pending_record = await credential_store.get_active("token_authorization_code", body.code)
        if pending_record is None:
            raise HTTPException(status_code=400, detail="Login code was not found")
        code_challenge = pending_record.public_metadata.get("code_challenge")
        if not isinstance(code_challenge, str) or not secrets.compare_digest(
            pkce_challenge(body.code_verifier), code_challenge
        ):
            raise HTTPException(status_code=400, detail="Code verifier did not match")
        client = _bound_broker_client(pending_record.public_metadata)
        return await _helix_token_response(client, pending_record, credential_store)

    record = await credential_store.get_active("broker_refresh", body.refresh_token)
    if record is None:
        raise HTTPException(status_code=400, detail="Refresh token was not found")
    client = _bound_broker_client(record.public_metadata)
    if client.bearer_token_source == "access_token" and "provider_grant_expires_at" not in record.public_metadata:
        raise HTTPException(status_code=401, detail="Sign-in authorization is unavailable; sign in again")
    if client.bearer_token_source == "access_token" and record.encrypted_payload is not None:
        return await _refresh_with_provider(client, record, credential_store)
    return await _helix_token_response(client, record, credential_store)


class _ProviderRefreshConflict(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=409, detail="Refresh already in progress")


class _ProviderRefreshOutcomeUnknown(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=401, detail="Sign-in refresh outcome is unknown; sign in again")


async def _claim_provider_refresh(
    record: AccountCredentialRecord, credential_store: AccountCredentialStore
) -> AccountCredentialRecord:
    now = int(datetime.now(timezone.utc).timestamp())
    if record.status == "ROTATING":
        deadline = record.public_metadata.get("provider_refresh_claim_until")
        if type(deadline) is int and deadline > now:
            raise _ProviderRefreshConflict()
        if record.public_metadata.get("provider_refresh_sent") is not False:
            raise _ProviderRefreshOutcomeUnknown()
    return await _update_provider_refresh(
        credential_store,
        replace(
            record,
            status="ROTATING",
            public_metadata={
                **record.public_metadata,
                "provider_refresh_claim_until": now + _PROVIDER_REFRESH_CLAIM_SECONDS,
                "provider_refresh_sent": False,
            },
        ),
    )


async def _update_provider_refresh(
    credential_store: AccountCredentialStore, record: AccountCredentialRecord
) -> AccountCredentialRecord:
    try:
        return await credential_store.update(record)
    except AccountCredentialConflictError as exc:
        raise _ProviderRefreshConflict() from exc


def _finish_provider_refresh(record: AccountCredentialRecord) -> AccountCredentialRecord:
    metadata = dict(record.public_metadata)
    metadata.pop("provider_refresh_claim_until", None)
    metadata.pop("provider_refresh_sent", None)
    return replace(record, status="ACTIVE", public_metadata=metadata)


async def _wait_for_web_session_refresh(
    handle: str, record_id: str, credential_store: AccountCredentialStore
) -> AccountCredentialRecord | None:
    try:
        async with asyncio.timeout(_WEB_SESSION_REFRESH_WAIT_SECONDS):
            while True:
                record = await credential_store.get_active("web_session", handle)
                if record is None or record.id != record_id:
                    return None
                if record.status == "ACTIVE":
                    grant_expiry = record.public_metadata.get("provider_grant_expires_at")
                    if type(grant_expiry) is int and grant_expiry > int(datetime.now(timezone.utc).timestamp()):
                        return record
                    raise _ProviderRefreshConflict()
                await asyncio.sleep(_WEB_SESSION_REFRESH_POLL_SECONDS)
    except TimeoutError as exc:
        raise _ProviderRefreshConflict() from exc


async def resolve_web_session(
    request: Request, credential_store: AccountCredentialStore
) -> WebSessionAuthentication | None:
    handle = request.cookies.get(WEB_SESSION_COOKIE)
    if not handle:
        return None
    record = await credential_store.get_active("web_session", handle)
    if record is None or record.expires_at is None:
        return None
    try:
        client = _bound_broker_client(record.public_metadata)
    except HTTPException:
        return None
    expiry = int(record.expires_at.timestamp())
    scopes: list[str] = []
    if client.bearer_token_source == "access_token":
        grant_expiry = record.public_metadata.get("provider_grant_expires_at")
        if type(grant_expiry) is not int:
            return None
        if grant_expiry <= int(datetime.now(timezone.utc).timestamp()):
            if record.encrypted_payload is None:
                return None
            try:
                record = await _renew_provider_grant(client, record, credential_store)
            except _ProviderRefreshConflict:
                renewed = await _wait_for_web_session_refresh(handle, record.id, credential_store)
                if renewed is None or renewed.expires_at is None:
                    return None
                record = renewed
                expiry = min(expiry, int(renewed.expires_at.timestamp()))
            grant_expiry = record.public_metadata["provider_grant_expires_at"]
        expiry = min(expiry, grant_expiry)
        scopes = scopes_from_claim(record.public_metadata.get("scopes"))
    principal = principal_from_record(record, client_profile_id=client.client_profile_id)
    if principal is None or expiry <= int(datetime.now(timezone.utc).timestamp()):
        return None
    return WebSessionAuthentication(principal=principal, scopes=scopes, expires_at=expiry)


async def _refresh_with_provider(
    client: BrokerClient, record: AccountCredentialRecord, credential_store: AccountCredentialStore
) -> dict[str, str | int]:
    grant_expiry = record.public_metadata.get("provider_grant_expires_at")
    usable_pending_grant = (
        record.status == "ACTIVE"
        and record.public_metadata.get("provider_grant_pending") is True
        and type(grant_expiry) is int
        and grant_expiry > int(datetime.now(timezone.utc).timestamp())
    )
    if not usable_pending_grant:
        record = await _renew_provider_grant(client, record, credential_store)
    return await _helix_token_response(client, record, credential_store)


async def _dropped_api_scope_restriction(previous_scopes: list[str], renewed_scopes: list[str]) -> bool:
    previous_families = {family for scope in previous_scopes if (family := scope_family(scope)) is not None}
    renewed_families = {family for scope in renewed_scopes if (family := scope_family(scope)) is not None}
    if previous_families <= renewed_families:
        return False

    policy_data = await build_authorization_data()
    configured_families = policy_data["authz"]["scope_families"]
    return not renewed_families.intersection(configured_families) and bool(
        previous_families.intersection(configured_families)
    )


_ALWAYS_PRESERVED_REFRESH_SCOPES = frozenset({"openid", "offline_access"})
_OIDC_IDENTITY_REFRESH_SCOPES = frozenset({"profile", "email"})
_OIDC_PROTOCOL_REPORT_SCOPES = _OIDC_IDENTITY_REFRESH_SCOPES | {"openid"}


def _refresh_scope_name(scope: str, prefix: str | None) -> str:
    """Return the unqualified scope name used for ``area:action`` matching."""
    short = strip_scope_prefix(scope, prefix)
    if "://" in short:
        return urlparse(short).path.rsplit("/", 1)[-1]
    return short


def _refresh_request_scope(client: BrokerClient, record: AccountCredentialRecord) -> str:
    """Build the OAuth scope parameter for a provider refresh_token grant.

    Multi-resource v2.0 providers such as Microsoft Entra ID require ``scope`` on
    refresh requests to target the configured API audience and rotate refresh
    tokens (``offline_access``). Preserve ``openid``, ``offline_access``, and
    ``.default`` resource selectors from ``client.authorization_scopes``, filter
    ``area:action`` API scopes to those already authorized on the session, filter
    ``profile``/``email`` against provider-reported scopes when the provider
    reports OIDC protocol scopes, and filter other non-standard scopes against
    provider-reported scopes when available.
    """
    configured_scopes = client.authorization_scopes.split()
    if not configured_scopes:
        return ""
    granted_scopes = set(scopes_from_claim(record.public_metadata.get("scopes")))
    raw_provider_scopes = scopes_from_claim(record.public_metadata.get("provider_scopes"))
    provider_scopes = set(raw_provider_scopes)
    provider_reports_oidc_scopes = bool(provider_scopes.intersection(_OIDC_PROTOCOL_REPORT_SCOPES))
    prefix = get_auth_config().oidc.effective_scope_prefix
    provider_stripped = {strip_scope_prefix(scope, prefix) for scope in raw_provider_scopes}
    requested: list[str] = []
    for scope in configured_scopes:
        short = _refresh_scope_name(scope, prefix)
        if scope_family(short) is not None:
            if granted_scopes and scope not in granted_scopes and short not in granted_scopes:
                continue
            requested.append(scope)
            continue
        if scope in _ALWAYS_PRESERVED_REFRESH_SCOPES or short == ".default":
            requested.append(scope)
            continue
        if scope in _OIDC_IDENTITY_REFRESH_SCOPES:
            if provider_reports_oidc_scopes and scope not in provider_scopes:
                continue
            requested.append(scope)
            continue
        if provider_scopes and (
            scope not in provider_scopes
            and short not in provider_scopes
            and strip_scope_prefix(scope, prefix) not in provider_stripped
        ):
            continue
        requested.append(scope)
    return " ".join(requested)


async def _renew_provider_grant(
    client: BrokerClient, record: AccountCredentialRecord, credential_store: AccountCredentialStore
) -> AccountCredentialRecord:
    provider_refresh = _decrypted_tokens(record).get("refresh_token")
    if not isinstance(provider_refresh, str) or not provider_refresh:
        raise HTTPException(status_code=401, detail="Sign-in authorization is unavailable")
    form: dict[str, str] = {"grant_type": "refresh_token", "refresh_token": provider_refresh}
    if client.refresh_token_includes_scope:
        refresh_scope = _refresh_request_scope(client, record)
        if refresh_scope:
            form["scope"] = refresh_scope
    provider_request = _prepare_token_request(client, form)
    record = await _claim_provider_refresh(record, credential_store)
    # The version check fences off workers whose claim expired before they sent a request.
    record = await _update_provider_refresh(
        credential_store,
        replace(record, public_metadata={**record.public_metadata, "provider_refresh_sent": True}),
    )
    try:
        tokens, requested_at = await _send_token_request(*provider_request)
    except _RetryableProviderTokenRequest:
        await _update_provider_refresh(credential_store, _finish_provider_refresh(record))
        raise
    replacement_refresh = tokens.get("refresh_token")
    if not isinstance(replacement_refresh, str) or not replacement_refresh:
        replacement_refresh = provider_refresh
    try:
        claims = await _login_claims(client, tokens, nonce=None)
        if claims.subject != record.public_metadata.get("principal_id"):
            raise HTTPException(status_code=401, detail="Identity provider refresh changed the sign-in subject")
        grant = await _provider_grant_metadata(claims, tokens, requested_at)
        previous_scopes = scopes_from_claim(record.public_metadata.get("scopes"))
        renewed_scopes = scopes_from_claim(grant["scopes"])
        if not renewed_scopes and "scope" not in tokens and {"scope", "scp"}.isdisjoint(claims.raw_claims):
            grant["scopes"] = previous_scopes
        elif (
            (previous_scopes and not renewed_scopes)
            or not set(renewed_scopes).issubset(previous_scopes)
            or await _dropped_api_scope_restriction(previous_scopes, renewed_scopes)
        ):
            raise HTTPException(
                status_code=401, detail="Identity provider refresh did not preserve the authorized scopes"
            )
    except HTTPException:
        if replacement_refresh == provider_refresh:
            await _update_provider_refresh(credential_store, _finish_provider_refresh(record))
        raise

    renewed = _finish_provider_refresh(
        replace(
            record,
            public_metadata={
                **record.public_metadata,
                **_sign_in_metadata(claims),
                **grant,
                "provider_grant_pending": record.credential_type == "broker_refresh",
            },
            encrypted_payload=_encrypted_tokens({"refresh_token": replacement_refresh}),
        )
    )
    try:
        return await _update_provider_refresh(credential_store, renewed)
    except SQLAlchemyError:
        # Retry the write with the same version and token. Leave the old grant claimed if it fails.
        try:
            return await _update_provider_refresh(credential_store, renewed)
        except SQLAlchemyError as exc:
            raise HTTPException(status_code=503, detail="Sign-in refresh could not be saved") from exc


async def _helix_token_response(
    client: BrokerClient, record: AccountCredentialRecord, credential_store: AccountCredentialStore
) -> dict[str, str | int]:
    principal = principal_from_record(record, client_profile_id=client.client_profile_id)
    if principal is None:
        raise HTTPException(status_code=401, detail="Sign-in identity is unavailable")
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=_server_sessions_config().broker_refresh_ttl_seconds)
    token_expiry = min(int(now.timestamp()) + BROKER_ACCESS_TOKEN_TTL_SECONDS, int(expires_at.timestamp()))
    scopes: list[str] = []
    if record.public_metadata.get("login_token_source", "access_token") == "access_token":
        grant_expiry = record.public_metadata.get("provider_grant_expires_at")
        if type(grant_expiry) is not int:
            raise HTTPException(status_code=401, detail="Sign-in authorization is unavailable; sign in again")
        token_expiry = min(token_expiry, grant_expiry)
        scopes = scopes_from_claim(record.public_metadata.get("scopes"))
    if token_expiry <= int(now.timestamp()):
        raise HTTPException(status_code=401, detail="Sign-in has expired")
    try:
        token = await mint_broker_access_token(get_auth_config(), principal, token_expiry, scopes)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="Helix token signing is unavailable") from exc

    valid_until = datetime.fromtimestamp(token_expiry, timezone.utc)
    if valid_until <= datetime.now(timezone.utc):
        raise HTTPException(status_code=401, detail="Sign-in has expired")

    refresh_handle = secrets.token_urlsafe(32)
    metadata = dict(record.public_metadata)
    metadata.pop("provider_grant_pending", None)
    rotated = await credential_store.rotate_active(
        record,
        new_credential_type="broker_refresh",
        new_handle=refresh_handle,
        expires_at=expires_at,
        valid_until=valid_until,
        public_metadata=metadata,
    )
    remaining = token_expiry - int(datetime.now(timezone.utc).timestamp())
    if remaining <= 0:
        if rotated is not None:
            await credential_store.revoke("broker_refresh", refresh_handle)
        raise HTTPException(status_code=401, detail="Sign-in has expired")
    if rotated is None:
        detail = (
            "Login code was not found"
            if record.credential_type == "token_authorization_code"
            else "Refresh token was not found"
        )
        raise HTTPException(status_code=400, detail=detail)
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": remaining,
        "refresh_token": refresh_handle,
    }
