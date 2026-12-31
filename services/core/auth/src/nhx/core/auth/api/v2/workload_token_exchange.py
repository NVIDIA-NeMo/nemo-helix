# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""OIDC and workload identity token exchange endpoints."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import ssl
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
import jwt
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import AsyncClient
from nemo_helix_plugin.auth import SERVICE_ATTRIBUTES_CLAIM
from nemo_helix_plugin.auth.workload_identity import docker_job_workload_group
from nhx.common.auth.access_keys import public_jwk_from_private_key_pem_async
from nhx.common.auth.broker_tokens import BROKER_ACCESS_TOKEN_TTL_SECONDS, mint_broker_access_token
from nhx.common.auth.jwt import JWTValidator
from nhx.common.auth.principal_identifier import is_service_principal
from nhx.common.auth.signing_keys import RSASigningKey, RSASigningKeyCache
from nhx.common.auth.token_claims import (
    SUBJECT_ALIASES_CLAIM,
    groups_from_claim,
    is_unverified_email_subject,
    service_attributes_claim,
    trusted_email_from_claims,
)
from nhx.common.auth.token_resolver import ResolvedBearerToken, ResolvedTokenKind
from nhx.common.auth.workload_delegations import (
    DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE,
    KUBERNETES_POD_UID_REFERENCE_NAME,
    InvalidWorkloadProofTokenError,
    WorkloadDelegationEntity,
    WorkloadDelegationStore,
    parse_opaque_docker_proof_token,
    reference_delegation_name,
    verify_opaque_docker_proof_token_hash,
)
from nhx.common.auth.workload_tokens import has_kubernetes_service_account_subject
from nhx.common.config import AuthConfig, get_auth_config, get_platform_config
from nhx.common.config.base import OIDCPublicClientConfig, OIDCPublicClientProfile, OIDCWorkloadConfig
from nhx.common.entities import EntityClient
from nhx.common.service.dependencies import get_entity_client
from nhx.core.auth.app.account_resolution import get_account_session_maker
from nhx.core.auth.app.bundle import build_authorization_data
from nhx.core.auth.app.scope_families import scope_family
from nhx.core.entities.app.repository import (
    AccountIdentityConflictError,
    AccountIdentityStore,
    AccountIdentityUnavailableError,
)
from opentelemetry import metrics
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)
meter = metrics.get_meter(__name__)

TOKEN_EXCHANGE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
ID_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:id_token"

WORKLOAD_TOKEN_PATH = "/apis/auth/token"
WORKLOAD_JWKS_PATH = "/apis/auth/jwks"
DEFAULT_WORKLOAD_AUDIENCE = "nemo-helix"
DEFAULT_WORKLOAD_SCOPE = "openid email groups"

_SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
_ISSUER_DISCOVERY_PATH = "/.well-known/openid-configuration"
_KUBERNETES_JWKS_PATH = "/openid/v1/jwks"
_PLAIN_URL_PATH = re.compile(rb"(?:/[A-Za-z0-9._~-]+)+/?")
_EXTERNAL_JWT_ALGORITHMS = ("RS256", "ES256")
_KUBERNETES_JWT_ALGORITHMS = (*_EXTERNAL_JWT_ALGORITHMS, "ES384", "ES512")
_KUBERNETES_DISCOVERY_RETRY_SECONDS = 5.0
_JWKS_REFRESH_INTERVAL_SECONDS = 5.0
_POD_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")

_delegation_lookup_retry_exhausted_total = meter.create_counter(
    name="nhx.auth.workload_delegation.lookup_retry_exhausted.total",
    description="Number of workload delegation lookups that exhausted their retry budget",
)

_TOKEN_EXCHANGE_FORM_REQUEST_BODY: dict[str, Any] = {
    "required": True,
    "content": {
        "application/x-www-form-urlencoded": {
            "schema": {
                "type": "object",
                "required": ["grant_type", "client_id", "subject_token", "subject_token_type"],
                "properties": {
                    "grant_type": {
                        "type": "string",
                        "description": "OAuth 2.0 token exchange grant type.",
                        "enum": [TOKEN_EXCHANGE_GRANT_TYPE],
                    },
                    "client_id": {
                        "type": "string",
                        "description": "OAuth client ID selecting the workload or external OIDC exchange profile.",
                    },
                    "subject_token": {
                        "type": "string",
                        "description": "Workload proof, OIDC access token, or OIDC ID token to exchange.",
                    },
                    "subject_token_type": {
                        "type": "string",
                        "description": "Token type identifier for the subject token.",
                        "enum": [
                            JWT_TOKEN_TYPE,
                            DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE,
                            ACCESS_TOKEN_TYPE,
                            ID_TOKEN_TYPE,
                        ],
                    },
                    "requested_token_type": {
                        "type": "string",
                        "description": "Requested token type identifier for the issued token.",
                        "default": ACCESS_TOKEN_TYPE,
                        "enum": [ACCESS_TOKEN_TYPE],
                    },
                    "audience": {
                        "type": "string",
                        "description": "Requested audience for the issued access token.",
                    },
                    "resource": {
                        "type": "string",
                        "description": "Unsupported for the jobs workload token exchange profile.",
                        "not": {},
                    },
                    "actor_token": {
                        "type": "string",
                        "description": "Unsupported for the jobs workload token exchange profile.",
                        "not": {},
                    },
                    "actor_token_type": {
                        "type": "string",
                        "description": "Unsupported for the jobs workload token exchange profile.",
                        "not": {},
                    },
                    "scope": {
                        "type": "string",
                        "description": "Space-separated scopes requested for the issued access token.",
                    },
                },
            }
        }
    },
}

router = APIRouter(tags=["Workload Identity"])


@dataclass(frozen=True)
class _SubjectJWKSCacheEntry:
    jwks: dict[str, Any]
    fetched_at: float


@dataclass(frozen=True)
class VerifiedWorkloadReference:
    name: str
    value: str


@dataclass(frozen=True)
class DecodedSubjectToken:
    claims: dict[str, Any]
    bound_reference: VerifiedWorkloadReference | None = None


@dataclass(frozen=True)
class _KubernetesPodBinding:
    namespace: str
    name: str
    uid: str
    service_account: str


_JWKSFetchMode = Literal["kubernetes_service_account", "kubernetes_issuer", "none"]


@dataclass(frozen=True)
class _KubernetesSubjectIssuer:
    jwks_uri: str
    issuer: str
    jwks_fetch_mode: _JWKSFetchMode


@dataclass(frozen=True)
class VerifiedSubjectToken:
    subject: str
    groups: list[str]
    email: str | None = None
    delegation_name: str | None = None
    bound_reference: VerifiedWorkloadReference | None = None
    is_docker_proof: bool = False
    is_opaque_docker_proof: bool = False
    opaque_secret: bytes | None = None


@dataclass(frozen=True)
class _SigningKeyLoadRequest:
    kid: str
    private_key_file: str | None
    missing_private_key_message: str
    invalid_private_key_message: str


class _InvalidGrantError(Exception):
    """Raised when a validated subject token is not authorized for delegation."""


class WorkloadTokenExchangeResponse(BaseModel):
    """RFC 8693 token exchange response for workload identity access tokens."""

    access_token: str = Field(description="JWT access token minted for the workload identity.")
    issued_token_type: str = Field(description="Token type identifier for the issued token.")
    token_type: str = Field(description="OAuth token type used in Authorization headers.")
    expires_in: int = Field(description="Lifetime of the access token in seconds.")
    scope: str | None = Field(default=None, description="Space-separated scopes granted to the access token.")


class WorkloadTokenExchangeErrorResponse(BaseModel):
    """RFC 8693 token exchange error response."""

    error: str = Field(
        description=(
            "OAuth 2.0 or RFC 8693 token exchange error code, such as invalid_client, "
            "invalid_request, invalid_scope, or invalid_target."
        ),
    )
    error_description: str | None = Field(
        default=None,
        description="Human-readable ASCII text providing additional information about the error.",
    )
    error_uri: str | None = Field(
        default=None,
        description="URI identifying a human-readable web page with information about the error.",
    )


class JsonWebKey(BaseModel):
    """JSON Web Key object."""

    model_config = ConfigDict(extra="allow")


class JsonWebKeySetResponse(BaseModel):
    """JSON Web Key Set document."""

    keys: list[JsonWebKey] = Field(description="Public signing keys in the JWKS document.")


class ValidationError(BaseModel):
    """FastAPI validation error item."""

    loc: list[str | int] = Field(description="Location of the validation error.")
    msg: str = Field(description="Validation error message.")
    type: str = Field(description="Validation error type.")


class HTTPValidationError(BaseModel):
    """FastAPI request validation error response."""

    detail: list[ValidationError] | None = Field(default=None, description="Validation error details.")


_WORKLOAD_TOKEN_EXCHANGE_SERVICE_STATE_KEY = "workload_token_exchange_service"
_MISSING_WORKLOAD_TOKEN_KEY_ID_MESSAGE = (
    "auth.oidc.workload.token_key_id or auth.token_signing.key_id must be configured for workload token exchange"
)


def _platform_base_url() -> str:
    return get_platform_config().effective_advertised_base_url.rstrip("/")


def workload_token_endpoint_url() -> str:
    """Return the externally reachable workload token exchange endpoint URL."""
    return f"{_platform_base_url()}{WORKLOAD_TOKEN_PATH}"


def workload_jwks_url() -> str:
    """Return the externally reachable workload exchange JWKS URL."""
    return f"{_platform_base_url()}{WORKLOAD_JWKS_PATH}"


def workload_token_issuer(config: AuthConfig) -> str:
    workload = config.oidc.workload
    return (
        (workload.token_issuer if workload is not None else None)
        or config.token_signing.issuer
        or f"{_platform_base_url()}/apis/auth"
    )


def _workload_token_key_id(config: AuthConfig) -> str:
    workload = config.oidc.workload
    return (workload.token_key_id if workload is not None else None) or config.token_signing.key_id


def _workload_private_key_file(config: AuthConfig) -> str | None:
    workload = config.oidc.workload
    return (workload.token_private_key_file if workload is not None else None) or config.token_signing.private_key_file


def _workload_signing_key_load_request(config: AuthConfig) -> _SigningKeyLoadRequest:
    kid = _workload_token_key_id(config)
    if not kid:
        raise RuntimeError(_MISSING_WORKLOAD_TOKEN_KEY_ID_MESSAGE)

    return _SigningKeyLoadRequest(
        kid=kid,
        private_key_file=_workload_private_key_file(config),
        missing_private_key_message="auth.token_signing.private_key_file must be configured for workload token exchange",
        invalid_private_key_message="workload token private key must be an RSA private key",
    )


def _subject_token_key_id(subject_token: str) -> str:
    key_id = jwt.get_unverified_header(subject_token).get("kid")
    if not key_id:
        raise jwt.InvalidTokenError("subject token did not include a signing key id")
    return str(key_id)


def _find_subject_signing_key(key_id: str, jwks: dict[str, Any]) -> Any | None:
    jwk_set = jwt.PyJWKSet.from_dict(jwks)
    signing_keys = [jwk for jwk in jwk_set.keys if jwk.public_key_use in ("sig", None) and jwk.key_id]
    for jwk in signing_keys:
        if jwk.key_id == key_id:
            return jwk.key
    return None


def _validate_subject_jwks(jwks: dict[str, Any]) -> None:
    try:
        jwt.PyJWKSet.from_dict(jwks)
    except (jwt.PyJWTError, TypeError, ValueError, KeyError) as exc:
        raise jwt.InvalidTokenError("Subject token JWKS response was not a valid JWKS") from exc


class WorkloadTokenExchangeService:
    """Stateful helpers for workload token exchange endpoints."""

    def __init__(
        self,
        signing_key_cache: RSASigningKeyCache | None = None,
        *,
        delegation_lookup_retry_timeout_seconds: float = 5.0,
        delegation_lookup_retry_interval_seconds: float = 0.1,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._signing_key_cache = signing_key_cache or RSASigningKeyCache()
        self._subject_jwks_cache: dict[tuple[str, str], _SubjectJWKSCacheEntry] = {}
        self._subject_jwks_refresh_attempts: dict[tuple[str, str], float] = {}
        self._subject_jwks_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._kubernetes_subject_issuer: _KubernetesSubjectIssuer | None = None
        self._kubernetes_discovery_lock = asyncio.Lock()
        self._next_kubernetes_discovery_attempt = -math.inf
        self._delegation_lookup_retry_timeout_seconds = delegation_lookup_retry_timeout_seconds
        self._delegation_lookup_retry_interval_seconds = delegation_lookup_retry_interval_seconds
        self._sleep = sleep

    def workload_signing_key(self, config: AuthConfig) -> RSASigningKey:
        load_request = _workload_signing_key_load_request(config)
        return self._signing_key_cache.get_from_file(
            kid=load_request.kid,
            private_key_file=load_request.private_key_file,
            missing_private_key_message=load_request.missing_private_key_message,
            invalid_private_key_message=load_request.invalid_private_key_message,
        )

    async def workload_signing_key_async(self, config: AuthConfig) -> RSASigningKey:
        load_request = _workload_signing_key_load_request(config)
        return await self._signing_key_cache.get_from_file_async(
            kid=load_request.kid,
            private_key_file=load_request.private_key_file,
            missing_private_key_message=load_request.missing_private_key_message,
            invalid_private_key_message=load_request.invalid_private_key_message,
        )

    def public_jwk(self, config: AuthConfig) -> dict[str, Any]:
        load_request = _workload_signing_key_load_request(config)
        return self._signing_key_cache.public_jwk_from_file(
            kid=load_request.kid,
            private_key_file=load_request.private_key_file,
            missing_private_key_message=load_request.missing_private_key_message,
            invalid_private_key_message=load_request.invalid_private_key_message,
        )

    async def public_jwk_async(self, config: AuthConfig) -> dict[str, Any]:
        load_request = _workload_signing_key_load_request(config)
        return await self._signing_key_cache.public_jwk_from_file_async(
            kid=load_request.kid,
            private_key_file=load_request.private_key_file,
            missing_private_key_message=load_request.missing_private_key_message,
            invalid_private_key_message=load_request.invalid_private_key_message,
        )

    async def initialize_kubernetes_subject_issuer(self, config: AuthConfig) -> None:
        workload = config.oidc.workload
        if workload is None or not os.environ.get("KUBERNETES_SERVICE_HOST"):
            return

        async with self._kubernetes_discovery_lock:
            if self._kubernetes_subject_issuer is not None:
                return
            if time.monotonic() < self._next_kubernetes_discovery_attempt:
                raise jwt.InvalidTokenError("Kubernetes workload issuer discovery is temporarily unavailable")

            api_url = _kubernetes_api_url()
            try:
                discovery = await _get_kubernetes_json(api_url + _ISSUER_DISCOVERY_PATH)
                issuer = _required_string(discovery, "issuer")
                keys = _kubernetes_key_source(api_url, issuer, workload.kubernetes_subject_jwks_uri)
                await self._fetch_subject_jwks(
                    keys.jwks_uri, keys.jwks_fetch_mode, workload.subject_jwks_cache_ttl_seconds
                )
            except jwt.InvalidTokenError:
                self._next_kubernetes_discovery_attempt = time.monotonic() + _KUBERNETES_DISCOVERY_RETRY_SECONDS
                raise
            self._kubernetes_subject_issuer = keys
            logger.info("Discovered Kubernetes workload issuer=%s JWKS URI=%s", issuer, keys.jwks_uri)

    async def fetch_subject_jwks(self, config: AuthConfig, *, refresh: bool = False) -> dict[str, Any]:
        workload = config.oidc.workload
        if workload is None or not workload.subject_jwks_uri:
            raise jwt.InvalidTokenError("JWT subject token validation is disabled")
        return await self._fetch_subject_jwks(
            workload.subject_jwks_uri, "none", workload.subject_jwks_cache_ttl_seconds, refresh=refresh
        )

    async def _fetch_subject_jwks(
        self, jwks_uri: str, fetch_mode: _JWKSFetchMode, cache_ttl: int, *, refresh: bool = False
    ) -> dict[str, Any]:
        cache_key = (jwks_uri, fetch_mode)
        async with self._subject_jwks_locks.setdefault(cache_key, asyncio.Lock()):
            now = time.monotonic()
            cached = self._subject_jwks_cache.get(cache_key)
            fresh = cached is not None and now - cached.fetched_at < cache_ttl
            last_refresh = self._subject_jwks_refresh_attempts.get(cache_key, -math.inf)
            refresh_throttled = refresh and now - last_refresh < _JWKS_REFRESH_INTERVAL_SECONDS
            if cached is not None and fresh and (not refresh or refresh_throttled):
                return cached.jwks
            if refresh_throttled:
                raise jwt.InvalidTokenError("Subject token JWKS was recently refreshed")
            if refresh:
                self._subject_jwks_refresh_attempts[cache_key] = now
            try:
                if fetch_mode == "kubernetes_service_account":
                    jwks = await _get_kubernetes_json(jwks_uri)
                else:
                    # Don't inherit proxy or CA environment overrides for the discovered cluster issuer.
                    jwks_client = (
                        AsyncClient(timeout=30.0, trust_env=False, follow_redirects=False)
                        if fetch_mode == "kubernetes_issuer"
                        else AsyncClient(timeout=30.0)
                    )
                    async with jwks_client as client:
                        response = await client.get(jwks_uri)
                    response.raise_for_status()
                    jwks = _json_object(response)
                _validate_subject_jwks(jwks)
            except (httpx.HTTPError, httpx.InvalidURL, jwt.InvalidTokenError) as exc:
                if cached is not None and time.monotonic() - cached.fetched_at < cache_ttl:
                    logger.warning("Workload JWKS refresh failed, using cached keys: %s", exc)
                    return cached.jwks
                raise jwt.InvalidTokenError(f"Subject token JWKS request failed: {exc}") from exc

            if cache_ttl > 0:
                self._subject_jwks_cache[cache_key] = _SubjectJWKSCacheEntry(jwks=jwks, fetched_at=time.monotonic())
            return jwks

    async def get_subject_signing_key(self, config: AuthConfig, subject_token: str) -> Any:
        async def fetch(refresh: bool) -> dict[str, Any]:
            return await self.fetch_subject_jwks(config, refresh=refresh)

        return await _get_subject_signing_key(subject_token, fetch)

    async def decode_jwt_subject_token(self, config: AuthConfig, subject_token: str) -> dict[str, Any]:
        signing_key = await self.get_subject_signing_key(config, subject_token)
        claims = _decode_subject_jwt(
            subject_token,
            signing_key,
            _workload_subject_audience(config),
            _allowed_subject_issuers(config),
            algorithms=_EXTERNAL_JWT_ALGORITHMS,
        )
        if has_kubernetes_service_account_subject(claims):
            raise jwt.InvalidTokenError("Kubernetes subject tokens require the Kubernetes workload profile")
        return claims

    async def _decode_kubernetes_jwt(
        self, workload: OIDCWorkloadConfig, subject_token: str, audience: str
    ) -> DecodedSubjectToken:
        issuer = self._kubernetes_subject_issuer
        if issuer is None:
            raise jwt.InvalidTokenError("Kubernetes workload issuer is not initialized")

        async def fetch(refresh: bool) -> dict[str, Any]:
            return await self._fetch_subject_jwks(
                issuer.jwks_uri, issuer.jwks_fetch_mode, workload.subject_jwks_cache_ttl_seconds, refresh=refresh
            )

        signing_key = await _get_subject_signing_key(subject_token, fetch)
        claims = _decode_subject_jwt(
            subject_token, signing_key, audience, {issuer.issuer}, algorithms=_KUBERNETES_JWT_ALGORITHMS
        )
        return await _bind_kubernetes_subject_token(claims)

    async def decode_subject_token(self, config: AuthConfig, subject_token: str, audience: str) -> DecodedSubjectToken:
        workload = config.oidc.workload
        if workload is not None and os.environ.get("KUBERNETES_SERVICE_HOST"):
            # Route to one verifier. Only its signature-checked claims may authorize the exchange.
            hint = jwt.decode(subject_token, options={"verify_signature": False})
            issuer = self._kubernetes_subject_issuer
            if issuer is None and has_kubernetes_service_account_subject(hint):
                await self.initialize_kubernetes_subject_issuer(config)
                issuer = self._kubernetes_subject_issuer
            if issuer is not None and hint.get("iss") == issuer.issuer:
                return await self._decode_kubernetes_jwt(workload, subject_token, audience)
        return DecodedSubjectToken(claims=await self.decode_jwt_subject_token(config, subject_token))

    async def get_delegation_with_retry(
        self,
        store: WorkloadDelegationStore,
        name: str,
        *,
        retry: bool,
    ) -> WorkloadDelegationEntity | None:
        """Fetch a delegation row by name with a bounded retry for Kubernetes startup races."""
        if not retry:
            return await store.get(name)

        retry_attempts = (
            max(
                0,
                math.ceil(
                    self._delegation_lookup_retry_timeout_seconds / self._delegation_lookup_retry_interval_seconds
                ),
            )
            if self._delegation_lookup_retry_timeout_seconds > 0 and self._delegation_lookup_retry_interval_seconds > 0
            else 0
        )
        while True:
            entity = await store.get(name)
            if entity is not None:
                return entity
            if retry_attempts <= 0:
                _delegation_lookup_retry_exhausted_total.add(1)
                return None
            retry_attempts -= 1
            await self._sleep(self._delegation_lookup_retry_interval_seconds)


def set_workload_token_exchange_for_app(app: FastAPI, service: WorkloadTokenExchangeService) -> None:
    setattr(app.state, _WORKLOAD_TOKEN_EXCHANGE_SERVICE_STATE_KEY, service)


def get_workload_token_exchange_service(request: Request) -> WorkloadTokenExchangeService:
    service = getattr(request.app.state, _WORKLOAD_TOKEN_EXCHANGE_SERVICE_STATE_KEY, None)
    if isinstance(service, WorkloadTokenExchangeService):
        return service

    service = WorkloadTokenExchangeService()
    set_workload_token_exchange_for_app(request.app, service)
    return service


def _dedupe_public_jwks(keys: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key in keys:
        identity = json.dumps(key, sort_keys=True)
        if identity in seen:
            continue
        seen.add(identity)
        deduped.append(key)
    return deduped


async def auth_jwks_response(
    config: AuthConfig,
    workload_token_exchange_service: WorkloadTokenExchangeService,
) -> JsonWebKeySetResponse:
    if not config.enabled:
        return JsonWebKeySetResponse(keys=[])
    keys: list[dict[str, Any]] = []
    if config.oidc.workload is not None:
        keys.append(await workload_token_exchange_service.public_jwk_async(config))
    if config.access_keys.enabled or (config.oidc.user_token_signing_enabled and config.token_signing.private_key_file):
        keys.append(await public_jwk_from_private_key_pem_async(config))
    return JsonWebKeySetResponse(keys=[JsonWebKey(**key) for key in _dedupe_public_jwks(keys)])


def _oauth_error(status_code: int, error: str, description: str) -> JSONResponse:
    # Keep descriptions passed to clients fixed and non-sensitive. Detailed
    # validation errors are logged at call sites instead of returned here.
    return JSONResponse(
        status_code=status_code,
        content={
            "error": error,
            "error_description": description,
        },
    )


def _workload_client_id(config: AuthConfig) -> str:
    workload = config.oidc.workload
    if workload is None:
        return ""
    return workload.client_id


def _workload_subject_audience(config: AuthConfig) -> str:
    return _workload_client_id(config) or DEFAULT_WORKLOAD_AUDIENCE


def _default_workload_audience(config: AuthConfig) -> str:
    workload = config.oidc.workload
    return (workload.audience if workload is not None else None) or config.oidc.audience or DEFAULT_WORKLOAD_AUDIENCE


def allowed_audiences(config: AuthConfig) -> set[str]:
    workload = config.oidc.workload
    return {_default_workload_audience(config), *(workload.allowed_audiences if workload is not None else [])}


def _validated_audience(config: AuthConfig, requested_audience: Any) -> str:
    audience = str(requested_audience or _default_workload_audience(config))
    if audience not in allowed_audiences(config):
        raise jwt.InvalidAudienceError(f"unexpected requested audience: {audience!r}")
    return audience


def _epoch_seconds(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp())


def _split_scope(scope: Any) -> list[str]:
    if not isinstance(scope, str):
        return []
    return [part for part in scope.split() if part]


def _granted_workload_scope(config: AuthConfig, requested_scope: Any) -> str | None:
    workload = config.oidc.workload
    allowed_scopes = _split_scope((workload.scope if workload is not None else None) or DEFAULT_WORKLOAD_SCOPE)
    requested_scopes = _split_scope(requested_scope) or allowed_scopes
    allowed = set(allowed_scopes)
    granted = [scope for scope in requested_scopes if scope in allowed]
    return " ".join(granted) or None


def _groups_claim_for_gateway_header(groups: Any) -> str | None:
    if isinstance(groups, str):
        return groups
    if isinstance(groups, list):
        return ",".join(str(group).strip() for group in groups if str(group).strip())
    return None


def _allowed_subject_issuers(config: AuthConfig) -> set[str]:
    workload = config.oidc.workload
    return {issuer for issuer in (workload.subject_issuers if workload is not None else []) if issuer}


async def _get_subject_signing_key(subject_token: str, fetch: Callable[[bool], Awaitable[dict[str, Any]]]) -> Any:
    key_id = _subject_token_key_id(subject_token)
    key = _find_subject_signing_key(key_id, await fetch(False))
    if key is None:
        key = _find_subject_signing_key(key_id, await fetch(True))
    if key is None:
        raise jwt.InvalidTokenError("Unable to find a signing key for the subject token")
    return key


def _decode_subject_jwt(
    subject_token: str, signing_key: Any, audience: str, issuers: set[str], *, algorithms: tuple[str, ...]
) -> dict[str, Any]:
    claims = jwt.decode(
        subject_token,
        signing_key,
        algorithms=algorithms,
        audience=audience,
        leeway=30,
        options={"require": ["exp"]},
    )
    issuer = claims.get("iss")
    if not isinstance(issuer, str) or issuer not in issuers:
        raise jwt.InvalidIssuerError("Unexpected subject token issuer")
    return claims


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise jwt.InvalidTokenError("Workload identity response was not valid JSON") from exc
    if not isinstance(payload, dict):
        raise jwt.InvalidTokenError("Workload identity response was not a JSON object")
    return payload


def _read_service_account_file(name: str) -> str:
    try:
        content = (_SERVICE_ACCOUNT_DIR / name).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise jwt.InvalidTokenError(f"Kubernetes service account {name} is unavailable") from exc
    if not content:
        raise jwt.InvalidTokenError(f"Kubernetes service account {name} is empty")
    return content


def _kubernetes_key_source(api_url: str, issuer: str, override: str | None) -> _KubernetesSubjectIssuer:
    if override is None:
        return _KubernetesSubjectIssuer(api_url + _KUBERNETES_JWKS_PATH, issuer, "kubernetes_service_account")

    # The issuer comes from authenticated API discovery, never from the incoming token.
    error = "Kubernetes workload key URL must be an HTTPS endpoint beneath the discovered issuer"
    try:
        root, keys = httpx.URL(issuer), httpx.URL(override)
    except httpx.InvalidURL as exc:
        raise jwt.InvalidTokenError(error) from exc
    if not (
        root.scheme == keys.scheme == "https"
        and root.host
        and root.netloc == keys.netloc
        and not (root.userinfo or keys.userinfo or root.query or root.fragment or keys.fragment)
        # Validate both paths as sent, before treating a slash as a segment boundary.
        and (root.raw_path == b"/" or _PLAIN_URL_PATH.fullmatch(root.raw_path))
        and _PLAIN_URL_PATH.fullmatch(keys.raw_path)
        and keys.raw_path.removesuffix(b"/").startswith(root.raw_path.removesuffix(b"/") + b"/")
    ):
        raise jwt.InvalidTokenError(error)
    return _KubernetesSubjectIssuer(str(keys), issuer, "kubernetes_issuer")


def _kubernetes_api_url() -> str:
    host = os.environ.get("KUBERNETES_SERVICE_HOST")
    if not host:
        raise jwt.InvalidTokenError("Kubernetes service environment is unavailable")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"https://{host}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}"


def _kubernetes_credentials() -> tuple[str, ssl.SSLContext]:
    token = _read_service_account_file("token")
    try:
        tls = ssl.create_default_context(cafile=str(_SERVICE_ACCOUNT_DIR / "ca.crt"))
    except OSError as exc:
        raise jwt.InvalidTokenError("Kubernetes service account CA is unavailable or invalid") from exc
    return token, tls


async def _get_kubernetes_json(url: str) -> dict[str, Any]:
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise jwt.InvalidTokenError("Kubernetes identity endpoint is not a valid URL") from exc
    if parts.scheme != "https" or not parts.hostname or parts.username is not None:
        raise jwt.InvalidTokenError("Kubernetes identity endpoint must use HTTPS without URL credentials")

    token, tls = await asyncio.to_thread(_kubernetes_credentials)
    try:
        async with AsyncClient(timeout=10.0, verify=tls, trust_env=False, follow_redirects=False) as client:
            response = await client.get(url, headers={"Authorization": f"Bearer {token}"})
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise jwt.InvalidTokenError(f"Kubernetes identity endpoint returned HTTP {exc.response.status_code}") from exc
    except (httpx.RequestError, httpx.InvalidURL) as exc:
        raise jwt.InvalidTokenError("Kubernetes identity request failed") from exc
    return _json_object(response)


def _required_object(payload: dict[str, Any], name: str) -> dict[str, Any]:
    value = payload.get(name)
    if not isinstance(value, dict):
        raise jwt.InvalidTokenError(f"Missing or invalid Kubernetes identity object: {name}")
    return value


def _required_string(payload: dict[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise jwt.InvalidTokenError(f"Missing or invalid Kubernetes identity field: {name}")
    return value


async def _bind_kubernetes_subject_token(claims: dict[str, Any]) -> DecodedSubjectToken:
    binding = _required_object(claims, "kubernetes.io")
    token_pod = _required_object(binding, "pod")
    service_account = _required_object(binding, "serviceaccount")
    pod = _KubernetesPodBinding(
        namespace=_required_string(binding, "namespace"),
        name=_required_string(token_pod, "name"),
        uid=_required_string(token_pod, "uid"),
        service_account=_required_string(service_account, "name"),
    )
    subject = f"system:serviceaccount:{pod.namespace}:{pod.service_account}"
    if claims.get("sub") != subject:
        raise jwt.InvalidTokenError("Kubernetes subject does not match the bound service account")
    if not _POD_NAME.fullmatch(pod.namespace) or not _POD_NAME.fullmatch(pod.name):
        raise jwt.InvalidTokenError("Kubernetes token contains an invalid namespace or pod name")

    live_pod = await _get_kubernetes_json(f"{_kubernetes_api_url()}/api/v1/namespaces/{pod.namespace}/pods/{pod.name}")
    metadata = _required_object(live_pod, "metadata")
    if metadata.get("uid") != pod.uid or metadata.get("deletionTimestamp") is not None:
        raise jwt.InvalidTokenError("Kubernetes pod is deleted or does not match the token UID")
    if _required_object(live_pod, "spec").get("serviceAccountName") != pod.service_account:
        raise jwt.InvalidTokenError("Kubernetes pod service account does not match the token")

    # These are the groups Kubernetes assigns to every authenticated service account.
    groups = ["system:serviceaccounts", f"system:serviceaccounts:{pod.namespace}", "system:authenticated"]
    return DecodedSubjectToken(
        claims={"sub": subject, "groups": groups},
        bound_reference=VerifiedWorkloadReference(KUBERNETES_POD_UID_REFERENCE_NAME, pod.uid),
    )


def _subject_groups_from_claims(claims: dict[str, Any]) -> list[str]:
    return groups_from_claim(claims.get("groups", []))


async def _normalize_verified_subject_token(
    config: AuthConfig,
    workload_token_exchange_service: WorkloadTokenExchangeService,
    *,
    subject_token: str,
    subject_token_type: str,
) -> VerifiedSubjectToken:
    if subject_token_type == DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE:
        try:
            parsed = parse_opaque_docker_proof_token(subject_token)
        except InvalidWorkloadProofTokenError as exc:
            raise _InvalidGrantError("Docker opaque workload proof token is malformed") from exc
        return VerifiedSubjectToken(
            subject=parsed.delegation_name,
            groups=[],
            delegation_name=parsed.delegation_name,
            is_docker_proof=True,
            is_opaque_docker_proof=True,
            opaque_secret=parsed.secret,
        )

    decoded = await workload_token_exchange_service.decode_subject_token(
        config,
        subject_token,
        _workload_subject_audience(config),
    )
    claims = decoded.claims
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject:
        raise jwt.InvalidTokenError("Subject token did not include a subject")
    if is_unverified_email_subject(config, "sub", claims):
        raise jwt.InvalidTokenError("Subject token subject is an unverified email")

    return VerifiedSubjectToken(
        subject=subject,
        groups=_subject_groups_from_claims(claims),
        email=trusted_email_from_claims(config, claims),
        bound_reference=decoded.bound_reference,
    )


def _delegation_lookup_name(verified_subject: VerifiedSubjectToken, audience: str) -> str | None:
    if verified_subject.is_docker_proof:
        return verified_subject.delegation_name
    if verified_subject.bound_reference is None:
        return None
    return reference_delegation_name(
        workload_audience=audience,
        workload_subject=verified_subject.subject,
        bound_reference_name=verified_subject.bound_reference.name,
        bound_reference_value=verified_subject.bound_reference.value,
    )


def _validate_delegation_for_exchange(
    delegation: WorkloadDelegationEntity,
    verified_subject: VerifiedSubjectToken,
    *,
    audience: str,
) -> None:
    if not delegation.is_active(now=datetime.now(timezone.utc)):
        raise _InvalidGrantError("Workload delegation is expired or revoked")
    if delegation.workload_audience != audience:
        raise _InvalidGrantError("Workload delegation audience does not match")
    if delegation.workload_subject != verified_subject.subject:
        raise _InvalidGrantError("Workload delegation subject does not match")

    stored_reference = None
    if delegation.bound_reference_name or delegation.bound_reference_value:
        if not delegation.bound_reference_name or not delegation.bound_reference_value:
            raise _InvalidGrantError("Workload delegation bound reference is incomplete")
        stored_reference = VerifiedWorkloadReference(
            name=delegation.bound_reference_name,
            value=delegation.bound_reference_value,
        )

    if stored_reference != verified_subject.bound_reference:
        raise _InvalidGrantError("Workload delegation bound reference does not match")
    if verified_subject.is_docker_proof and stored_reference is not None:
        raise _InvalidGrantError("Docker workload delegation cannot use a bound reference")

    if verified_subject.is_opaque_docker_proof:
        if verified_subject.opaque_secret is None or not delegation.opaque_subject_token_hash:
            raise _InvalidGrantError("Docker opaque workload delegation is missing proof-token state")
        if not verify_opaque_docker_proof_token_hash(
            verified_subject.opaque_secret,
            delegation.opaque_subject_token_hash,
        ):
            raise _InvalidGrantError("Docker opaque workload proof-token hash does not match")
    elif delegation.opaque_subject_token_hash:
        raise _InvalidGrantError("Workload delegation requires an opaque proof token")


def _build_workload_only_claims(verified_subject: VerifiedSubjectToken) -> dict[str, Any]:
    claims: dict[str, Any] = {"sub": verified_subject.subject}
    if verified_subject.email:
        claims["email"] = verified_subject.email
    if verified_subject.groups:
        claims["groups"] = ",".join(verified_subject.groups)
    return claims


def _job_attempt_claims(delegation: WorkloadDelegationEntity) -> dict[str, str]:
    """The Job's immutable ID and the attempt the workload runs for, so a route can refuse another Job's token or an
    earlier attempt's unexpired one."""
    claims: dict[str, str] = {}
    if delegation.job_uid:
        claims["nhx_workload_job_id"] = delegation.job_uid
    if delegation.attempt_id:
        claims["nhx_workload_attempt_id"] = delegation.attempt_id
    return claims


def _build_delegated_claims(
    delegation: WorkloadDelegationEntity,
    verified_subject: VerifiedSubjectToken,
) -> dict[str, Any]:
    delegated_principal = delegation.auth_context.to_principal().effective_principal
    claims: dict[str, Any] = {"sub": delegated_principal.id}
    if delegated_principal.email:
        claims["email"] = delegated_principal.email
    if delegated_principal.groups:
        claims["groups"] = ",".join(delegated_principal.groups)
    if delegated_principal.account_id:
        claims["nhx_subject_account_id"] = delegated_principal.account_id
    if delegated_principal.authz_aliases:
        claims[SUBJECT_ALIASES_CLAIM] = list(delegated_principal.authz_aliases)
    job_workspace = None
    if delegation.job_id and (verified_subject.bound_reference is not None or verified_subject.is_opaque_docker_proof):
        claims.update(_job_attempt_claims(delegation))
        if verified_subject.bound_reference is not None:
            claims["nhx_workload_job"] = delegation.job_id
            claims["nhx_workload_workspace"] = delegation.workload_workspace
        if delegation.attempt_id:
            job_workspace = delegation.workload_workspace

    actor_claims: dict[str, Any] = {"sub": verified_subject.subject}
    if verified_subject.groups:
        actor_claims["groups"] = ",".join(verified_subject.groups)
    claims["act"] = actor_claims
    # Only a Job carries a grant. job_id, not workload_kind: only the Jobs controllers set job_id,
    # while a Deployment's config chooses its own workload_kind.
    grant = delegation.auth_context.service_attributes if delegation.job_id is not None else {}
    claims[SERVICE_ATTRIBUTES_CLAIM] = service_attributes_claim(
        grant, delegation_id=delegation.id, verified_job_workspace=job_workspace
    )
    return claims


@router.get(
    "/jwks",
    summary="Workload identity token exchange JWKS",
    description="Return the public signing key for workload identity access tokens minted by the NeMo auth service.",
    response_model=JsonWebKeySetResponse,
)
async def jwks(
    workload_token_exchange_service: WorkloadTokenExchangeService = Depends(get_workload_token_exchange_service),
) -> JsonWebKeySetResponse:
    """Return workload identity exchange signing keys."""
    return await auth_jwks_response(get_auth_config(), workload_token_exchange_service)


async def _exchange_oidc_token(
    config: AuthConfig,
    public_client: OIDCPublicClientConfig,
    issuer: str,
    validator: JWTValidator,
    subject_token: str,
    subject_token_type: str,
    requested_audience: str | None,
    requested_scope: object,
) -> WorkloadTokenExchangeResponse | JSONResponse:
    audience = _platform_base_url()
    if requested_audience is not None and requested_audience != audience:
        return _oauth_error(400, "invalid_target", "Requested audience is not allowed")

    source = public_client.bearer_token_source
    expected_type = ID_TOKEN_TYPE if source == "id_token" else ACCESS_TOKEN_TYPE
    if subject_token_type != expected_type:
        return _oauth_error(400, "invalid_request", f"subject_token_type must match the OIDC {source} mode")
    if source == "id_token" and requested_scope is not None:
        return _oauth_error(400, "invalid_scope", "OIDC ID token exchange does not accept a scope")

    try:
        if jwt.get_unverified_header(subject_token).get("alg") not in _EXTERNAL_JWT_ALGORITHMS:
            raise jwt.InvalidTokenError("Expected a signed OIDC token")
        if source == "id_token":
            claims = await validator.validate_direct_id_token(
                subject_token, client_id=public_client.client_id, issuer=issuer
            )
        else:
            if isinstance(public_client, OIDCPublicClientProfile):
                claims = await validator.validate_token(
                    subject_token, allow_introspection=False, require_signature=True
                )
                if claims is not None and not validator.matches_configured_access_client(
                    claims, public_client.client_id, issuer
                ):
                    claims = None
            else:
                claims = await validator.validate_token(subject_token, allow_introspection=False)
                if (
                    claims is not None
                    and config.oidc.clients
                    and validator.has_configured_client_claim(claims.raw_claims)
                ):
                    claims = None
    except jwt.InvalidTokenError:
        claims = None
    if claims is None or claims.raw_claims.get("iss") != issuer or {"cnf", "act"}.intersection(claims.raw_claims):
        return _oauth_error(400, "invalid_request", "Expected a signed OIDC bearer token")
    if source == "access_token":
        token_use = claims.raw_claims.get("token_use")
        token_type = claims.raw_claims.get("typ")
        if token_use == "id" or token_type == "ID":
            return _oauth_error(400, "invalid_request", "Expected an OIDC access token")
        if "nonce" in claims.raw_claims and not (
            claims.verified_access_token_header or token_use == "access" or token_type == "Bearer"
        ):
            return _oauth_error(400, "invalid_request", "Expected an OIDC access token")

    provider_exp = claims.raw_claims.get("exp")
    now = int(time.time())
    if type(provider_exp) is not int or provider_exp <= now:
        return _oauth_error(400, "invalid_request", "Subject token is expired")

    scopes: list[str] = []
    if source == "access_token":
        scopes = claims.scopes if requested_scope is None else _split_scope(requested_scope)
        if not set(scopes).issubset(claims.scopes):
            return _oauth_error(400, "invalid_scope", "Requested scope exceeds the subject token grant")
        policy_data = await build_authorization_data()
        families = policy_data["authz"]["scope_families"]
        if not any(scope_family(scope) in families for scope in scopes):
            return _oauth_error(400, "invalid_scope", "A granted Helix API scope is required for access token exchange")

    expires_at = min(provider_exp, now + BROKER_ACCESS_TOKEN_TTL_SECONDS)
    principal = ResolvedBearerToken(claims, ResolvedTokenKind.OIDC_ACCESS_TOKEN).principal
    if is_service_principal(principal.id):
        return _oauth_error(400, "invalid_grant", "Expected a provider user identity")

    try:
        identity_store = AccountIdentityStore(await get_account_session_maker())
        identity = await identity_store.resolve_or_materialize(
            issuer=issuer,
            subject=principal.id,
            subject_claim=config.oidc.subject_claim,
            account_type="user",
            display_name=principal.email or principal.id,
            primary_email=principal.email,
            linked_via="oidc_token_exchange",
            use_cache=False,
        )
    except (AccountIdentityConflictError, AccountIdentityUnavailableError):
        return _oauth_error(400, "invalid_grant", "Provider account cannot be used for exchange")
    except RuntimeError:
        logger.exception("Could not resolve the account for OIDC token exchange")
        return _oauth_error(503, "temporarily_unavailable", "Provider account resolution is unavailable")

    principal = principal.model_copy(update={"account_id": identity.account_id})
    access_token = await mint_broker_access_token(
        config,
        principal,
        expires_at,
        scopes,
        exchange_source=source,
        exchange_client_id=public_client.client_id,
        exchange_issuer=issuer,
    )
    return WorkloadTokenExchangeResponse(
        access_token=access_token,
        issued_token_type=ACCESS_TOKEN_TYPE,
        token_type="Bearer",
        expires_in=expires_at - now,
        scope=" ".join(scopes) if scopes else None,
    )


@router.post(
    "/token",
    summary="Exchange a workload or OIDC subject token",
    description="Exchange a configured workload proof or OIDC token for a NeMo Helix access token.",
    response_model=WorkloadTokenExchangeResponse,
    responses={
        400: {
            "description": "RFC 8693 token exchange error",
            "model": WorkloadTokenExchangeErrorResponse,
        },
        401: {
            "description": "OAuth 2.0 invalid_client error",
            "model": WorkloadTokenExchangeErrorResponse,
        },
        503: {
            "description": "OIDC exchange is temporarily unavailable",
            "model": WorkloadTokenExchangeErrorResponse,
        },
    },
    openapi_extra={"requestBody": _TOKEN_EXCHANGE_FORM_REQUEST_BODY},
)
async def token_exchange(
    request: Request,
    workload_token_exchange_service: WorkloadTokenExchangeService = Depends(get_workload_token_exchange_service),
    entity_client: EntityClient | None = Depends(get_entity_client),
) -> WorkloadTokenExchangeResponse | JSONResponse:
    """Exchange an RFC 8693 subject token using the selected client profile."""
    config = get_auth_config()
    workload = config.oidc.workload if config.enabled else None
    exchange_clients = config.oidc.exchange_clients if config.enabled else {}
    if workload is None and not exchange_clients:
        return _oauth_error(400, "invalid_request", "Token exchange is not enabled")

    form = await request.form()
    client_id = form.get("client_id")
    is_oidc_exchange = isinstance(client_id, str) and any(cid == client_id for _, cid in exchange_clients)

    if form.get("grant_type") != TOKEN_EXCHANGE_GRANT_TYPE:
        return _oauth_error(400, "unsupported_grant_type", "Only RFC 8693 token exchange is supported")
    if not is_oidc_exchange and (workload is None or client_id != workload.client_id):
        return _oauth_error(401, "invalid_client", "Unknown token exchange client")
    subject_token_type = str(form.get("subject_token_type") or "")
    if not is_oidc_exchange and subject_token_type not in {JWT_TOKEN_TYPE, DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE}:
        return _oauth_error(400, "invalid_request", "subject_token_type must be a supported workload token type")
    if form.get("requested_token_type", ACCESS_TOKEN_TYPE) != ACCESS_TOKEN_TYPE:
        return _oauth_error(400, "invalid_request", "requested_token_type must be access_token")
    if "actor_token" in form or "actor_token_type" in form:
        return _oauth_error(
            400,
            "invalid_request",
            "actor_token is not supported for this workload token exchange profile",
        )

    if "resource" in form:
        return _oauth_error(400, "invalid_target", "resource is not supported for workload token exchange")

    audience_values = [value for value in form.getlist("audience") if str(value or "").strip()]
    if len(audience_values) > 1:
        return _oauth_error(400, "invalid_target", "Only one audience is supported for workload token exchange")
    requested_audience = str(audience_values[0]) if audience_values else None

    subject_token = form.get("subject_token")
    if not subject_token:
        return _oauth_error(400, "invalid_request", "subject_token is required")

    if is_oidc_exchange and isinstance(client_id, str):
        issuer = JWTValidator.unverified_issuer(str(subject_token))
        exchange_client = exchange_clients.get((issuer, client_id)) if issuer is not None else None
        if issuer is None or exchange_client is None:
            return _oauth_error(400, "invalid_request", "Expected a token for the requested OIDC client and issuer")
        if len(form.getlist("scope")) > 1:
            return _oauth_error(400, "invalid_scope", "Only one scope parameter is supported")
        # The authenticate router also depends on this module for workload verification.
        from nhx.core.auth.api.v2.authenticate import (
            TokenIssuerBoundaryMisconfigurationError,
            get_issuer_boundary,
        )

        boundary = await get_issuer_boundary(request)
        try:
            verified = await boundary.check(workload_token_exchange_service)
        except TokenIssuerBoundaryMisconfigurationError:
            logger.exception("OIDC exchange issuer boundary is misconfigured")
            return _oauth_error(503, "temporarily_unavailable", "OIDC token exchange is unavailable")
        if not verified:
            return _oauth_error(503, "temporarily_unavailable", "OIDC token exchange is unavailable")
        return await _exchange_oidc_token(
            config,
            exchange_client,
            issuer,
            boundary.jwt_validator,
            str(subject_token),
            subject_token_type,
            requested_audience,
            form.get("scope"),
        )

    assert workload is not None
    try:
        audience = _validated_audience(config, requested_audience)
    except jwt.InvalidAudienceError as exc:
        logger.info("Requested token audience validation failed: %s", exc)
        return _oauth_error(400, "invalid_target", "Requested audience is not allowed")

    try:
        verified_subject = await _normalize_verified_subject_token(
            config,
            workload_token_exchange_service,
            subject_token=str(subject_token),
            subject_token_type=subject_token_type,
        )
    except jwt.InvalidTokenError as exc:
        logger.info("Subject token validation failed: %s", exc)
        # RFC 8693 clients only need a stable invalid_request response. Avoid
        # returning decoder details that may include infrastructure internals.
        return _oauth_error(400, "invalid_request", "Could not validate subject token")
    except _InvalidGrantError as exc:
        logger.info("Subject token was not eligible for workload delegation: %s", exc)
        return _oauth_error(400, "invalid_request", "Subject token is not authorized for workload delegation")

    try:
        lookup_name = _delegation_lookup_name(verified_subject, audience)
        delegation = None
        if lookup_name is not None:
            if entity_client is None:
                raise _InvalidGrantError("Entity client is unavailable for workload delegation lookup")
            delegation_store = WorkloadDelegationStore(entity_client)
            delegation = await workload_token_exchange_service.get_delegation_with_retry(
                delegation_store,
                lookup_name,
                retry=verified_subject.bound_reference is not None,
            )
            if delegation is None:
                raise _InvalidGrantError("Workload delegation is not ready")
            _validate_delegation_for_exchange(delegation, verified_subject, audience=audience)
            if (
                verified_subject.is_opaque_docker_proof
                and delegation.job_id
                and delegation.workload_kind in (None, "job")
            ):
                # Only a verified, live delegation may assert this actor group. It
                # carries no permissions unless an admin grants it a workspace role;
                # never borrow the on-behalf-of submitter's groups for the actor.
                verified_subject = replace(
                    verified_subject, groups=[docker_job_workload_group(delegation.workload_workspace)]
                )
    except _InvalidGrantError as exc:
        logger.info("Workload delegation lookup failed: %s", exc)
        return _oauth_error(400, "invalid_request", "Subject token is not authorized for workload delegation")

    now = int(time.time())
    scope = _granted_workload_scope(config, form.get("scope"))
    subject_claims = (
        _build_delegated_claims(delegation, verified_subject)
        if delegation is not None
        else _build_workload_only_claims(verified_subject)
    )
    configured_exp = now + workload.token_ttl_seconds
    token_exp = min(configured_exp, _epoch_seconds(delegation.expires_at)) if delegation is not None else configured_exp
    expires_in = max(0, token_exp - now)
    exchanged_claims: dict[str, Any] = {
        "iss": workload_token_issuer(config),
        **subject_claims,
        "aud": audience,
        "iat": now,
        "nbf": now,
        "exp": token_exp,
    }
    if scope:
        exchanged_claims["scope"] = scope

    signing_key = await workload_token_exchange_service.workload_signing_key_async(config)
    access_token = jwt.encode(
        exchanged_claims,
        signing_key.private_key,
        algorithm="RS256",
        headers={"kid": signing_key.kid},
    )
    return WorkloadTokenExchangeResponse(
        access_token=access_token,
        issued_token_type=ACCESS_TOKEN_TYPE,
        token_type="Bearer",
        expires_in=expires_in,
        scope=scope,
    )
