# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Callable

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from nemo_helix_plugin.auth import SERVICE_ATTRIBUTES_CLAIM
from nemo_helix_plugin.auth.access_keys.issuer import (
    AccessKeyFeatureDisabledError,
    AccessKeyIssuer,
    AccessKeyOperationNotImplementedError,
)
from nemo_helix_plugin.auth.access_keys.types import (
    ACCESS_KEY_JTI_PATTERN,
    AccessKeyCreateRequest,
    AccessKeyCreateResponse,
    AccessKeyEntityType,
    AccessKeyListResponse,
    AccessKeyRevokeResponse,
    AccessKeyRotateResponse,
    AccessKeyStatus,
    AccessKeyStatusChangeResponse,
)
from nhx.common.config import AuthConfig, get_platform_config

from .jwks import DEFAULT_JWKS_CACHE_LIFESPAN, AsyncJWKSClient, signing_jwk_from_jwks
from .models import Principal
from .principal_identifier import (
    SERVICE_ACCOUNT_PRINCIPAL_PREFIX,
    InvalidPrincipalIdentifier,
    parse_principal_identifier,
)
from .signing_keys import RSASigningKey, RSASigningKeyCache
from .token_claims import TokenClaims, groups_from_claim, scopes_from_claim

ACCESS_KEY_TOKEN_TYPE = "access_key"
ACCESS_KEY_TOKEN_TYPE_CLAIM = "nhx_token_type"
ACCESS_KEY_METADATA_CLAIM = "nhx_access_key"
ACCESS_KEY_EMAIL_VERIFIED_CLAIM = "nhx_email_verified"
ACCESS_KEY_SERVICE_ATTRIBUTES_CLAIM = SERVICE_ATTRIBUTES_CLAIM
# Keys travel in an Authorization header; 7 KiB leaves room under the 8 KiB header line many proxies allow by default.
ACCESS_KEY_TOKEN_MAX_BYTES = 7 * 1024
ACCESS_KEY_JWKS_PATH = "/apis/auth/jwks"
ACCESS_KEY_METADATA_VERSION = 2
LEGACY_ACCESS_KEY_METADATA_VERSION = 1
_ACCESS_KEY_JTI_RE = re.compile(ACCESS_KEY_JTI_PATTERN)
_NEWLY_CREATED_STATUS: AccessKeyStatus = "ACTIVE"

logger = logging.getLogger(__name__)


def platform_token_issuer(config: AuthConfig) -> str:
    if config.token_signing.issuer:
        return config.token_signing.issuer.rstrip("/")
    return f"{get_platform_config().base_url.rstrip('/')}/apis/auth"


def access_key_issuer(config: AuthConfig) -> str:
    return platform_token_issuer(config)


def access_key_jwks_uri(config: AuthConfig) -> str:
    return f"{get_platform_config().base_url.rstrip('/')}{ACCESS_KEY_JWKS_PATH}"


_ACCESS_KEY_SIGNING_KEY_CACHE = RSASigningKeyCache()
_ACCESS_KEY_MISSING_PRIVATE_KEY_MESSAGE = (
    "auth.token_signing.private_key_file must be configured to create Scoped Access Keys"
)
_ACCESS_KEY_INVALID_PRIVATE_KEY_MESSAGE = "auth.token_signing.private_key_file must contain an RSA private key"
_ACCESS_KEY_JWKS_CLIENTS: dict[str, AsyncJWKSClient] = {}
_EXPIRES_IN_SECONDS_FIELD = "expires_in_seconds"


class AccessKeyValidationError(ValueError):
    """Raised when a Scoped Access Key request conflicts with platform policy."""


class AccessKeyServiceAttributesForbiddenError(PermissionError):
    """Raised when a caller that isn't a platform service sets service_attributes."""


@dataclass(frozen=True)
class _AccessKeyTokenPayload:
    claims: dict[str, Any]
    jti: str
    name: str | None
    description: str | None
    principal: str
    entity_type: AccessKeyEntityType
    issuer: str
    audiences: list[str]
    created_at: datetime
    expires_at: datetime | None
    scope: list[str] = field(default_factory=list)


# The UUID version nibble distinguishes a key that needs protected
# resource metadata while preserving the public ak_<32 hex> grammar.
_RESOURCE_KEY_UUID_VERSION = "8"


def is_resource_restricted_jti(jti: object) -> bool:
    return (
        isinstance(jti, str) and _ACCESS_KEY_JTI_RE.fullmatch(jti) is not None and jti[15] == _RESOURCE_KEY_UUID_VERSION
    )


type AccessKeyResources = dict[str, list[str]]


def validate_access_key_resources(value: object) -> AccessKeyResources:
    """Validate the resource restrictions understood by this issuer and verifier."""
    if not isinstance(value, dict) or value.keys() != {"workspace"}:
        raise AccessKeyValidationError("Access key resources must specify supported entity types")
    ids = value["workspace"]
    if (
        not isinstance(ids, list)
        or not ids
        or any(
            not isinstance(item, str) or re.fullmatch(r"workspace-[1-9A-HJ-NP-Za-km-z]{1,22}", item) is None
            for item in ids
        )
    ):
        raise AccessKeyValidationError("Access key resources must contain immutable workspace IDs")
    if len(set(ids)) != len(ids):
        raise AccessKeyValidationError("Access key resources must not contain duplicate IDs")
    return {"workspace": list(ids)}


def clear_access_key_signing_key_cache() -> None:
    _ACCESS_KEY_SIGNING_KEY_CACHE.clear()
    _ACCESS_KEY_JWKS_CLIENTS.clear()


def _groups_claim_for_gateway_header(groups: list[str]) -> str | None:
    groups_claim = ",".join(group.strip() for group in groups if group.strip())
    return groups_claim or None


def is_access_key_token_candidate(token: str) -> bool:
    """Return True when an untrusted token claims to be a Scoped Access Key."""
    try:
        unverified = jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_exp": False,
                "verify_iat": False,
                "verify_nbf": False,
                "verify_aud": False,
            },
        )
    except jwt.PyJWTError:
        return False
    if unverified.get(ACCESS_KEY_TOKEN_TYPE_CLAIM) != ACCESS_KEY_TOKEN_TYPE:
        return False
    jti = unverified.get("jti", "")
    return isinstance(jti, str) and bool(_ACCESS_KEY_JTI_RE.match(jti))


def _access_key_signing_key(config: AuthConfig) -> RSASigningKey:
    return _ACCESS_KEY_SIGNING_KEY_CACHE.get_from_file(
        kid=config.token_signing.key_id,
        private_key_file=config.token_signing.private_key_file,
        missing_private_key_message=_ACCESS_KEY_MISSING_PRIVATE_KEY_MESSAGE,
        invalid_private_key_message=_ACCESS_KEY_INVALID_PRIVATE_KEY_MESSAGE,
    )


async def get_platform_signing_key(config: AuthConfig) -> RSASigningKey:
    return await _ACCESS_KEY_SIGNING_KEY_CACHE.get_from_file_async(
        kid=config.token_signing.key_id,
        private_key_file=config.token_signing.private_key_file,
        missing_private_key_message=_ACCESS_KEY_MISSING_PRIVATE_KEY_MESSAGE,
        invalid_private_key_message=_ACCESS_KEY_INVALID_PRIVATE_KEY_MESSAGE,
    )


def _private_key(config: AuthConfig) -> rsa.RSAPrivateKey:
    return _access_key_signing_key(config).private_key


def public_jwk_from_private_key_pem(config: AuthConfig) -> dict[str, Any]:
    return dict(_access_key_signing_key(config).public_jwk)


async def public_jwk_from_private_key_pem_async(config: AuthConfig) -> dict[str, Any]:
    signing_key = await get_platform_signing_key(config)
    return dict(signing_key.public_jwk)


def _access_key_jwks_client(config: AuthConfig) -> AsyncJWKSClient:
    jwks_uri = access_key_jwks_uri(config)
    client = _ACCESS_KEY_JWKS_CLIENTS.get(jwks_uri)
    if client is None:
        client = AsyncJWKSClient(jwks_uri, lifespan=DEFAULT_JWKS_CACHE_LIFESPAN)
        _ACCESS_KEY_JWKS_CLIENTS[jwks_uri] = client
    return client


async def platform_signing_key_from_jwks(config: AuthConfig, token: str) -> Any:
    return (await _access_key_jwks_client(config).get_signing_key_from_jwt(token)).key


def _resolve_expires_in_seconds(config: AuthConfig, request: AccessKeyCreateRequest) -> int | None:
    max_expires_in_seconds = config.access_keys.max_expires_in_seconds
    expires_in_seconds_was_set = _EXPIRES_IN_SECONDS_FIELD in request.model_fields_set
    if expires_in_seconds_was_set:
        expires_in_seconds = request.expires_in_seconds
    else:
        expires_in_seconds = config.access_keys.default_expires_in_seconds

    if expires_in_seconds is None:
        if max_expires_in_seconds is not None:
            if expires_in_seconds_was_set:
                raise AccessKeyValidationError(
                    "expires_in_seconds=null requires auth.access_keys.max_expires_in_seconds to be disabled"
                )
            raise AccessKeyValidationError(
                "expires_in_seconds is required when auth.access_keys.default_expires_in_seconds is null "
                "and auth.access_keys.max_expires_in_seconds is finite"
            )
        return None

    if max_expires_in_seconds is not None and expires_in_seconds > max_expires_in_seconds:
        raise AccessKeyValidationError(
            "expires_in_seconds must be less than or equal to "
            f"auth.access_keys.max_expires_in_seconds ({max_expires_in_seconds})"
        )
    return expires_in_seconds


class AccessKeyIssuerService(AccessKeyIssuer):
    """AccessKeyIssuer implementation that signs Scoped Access Key JWTs in the auth service."""

    def __init__(
        self,
        *,
        config: AuthConfig,
        principal: Principal,
        now: Callable[[], int] | None = None,
        acting_service: str | None = None,
    ) -> None:
        self._config = config
        self._principal = principal
        self._now = now or (lambda: int(time.time()))
        self._acting_service = acting_service

    def _ensure_enabled(self) -> None:
        if not self._config.access_keys.enabled:
            raise AccessKeyFeatureDisabledError("Scoped Access Keys are not enabled")

    def create(
        self,
        request: AccessKeyCreateRequest,
        *,
        allow_service_account: bool = False,
        inherited_service_attributes: dict[str, dict[str, Any]] | None = None,
        resources: AccessKeyResources | None = None,
    ) -> AccessKeyCreateResponse:
        self._ensure_enabled()
        if request.allowed_workspaces is not None and resources is None:
            raise AccessKeyValidationError("Workspace limits must be resolved by the access-key service")
        service_attributes = self._service_attributes(request, inherited_service_attributes)
        expires_in_seconds = _resolve_expires_in_seconds(self._config, request)
        principal, entity_type = self._target_principal(request, allow_service_account=allow_service_account)
        return _create_access_key_token(
            self._config,
            principal=principal,
            entity_type=entity_type,
            name=request.name,
            description=request.description,
            scope=request.scope,
            service_attributes=service_attributes,
            resources=resources,
            expires_in_seconds=expires_in_seconds,
            now=self._now(),
        )

    async def create_async(
        self,
        request: AccessKeyCreateRequest,
        *,
        allow_service_account: bool = False,
        inherited_service_attributes: dict[str, dict[str, Any]] | None = None,
        resources: AccessKeyResources | None = None,
    ) -> AccessKeyCreateResponse:
        self._ensure_enabled()
        if request.allowed_workspaces is not None and resources is None:
            raise AccessKeyValidationError("Workspace limits must be resolved by the access-key service")
        service_attributes = self._service_attributes(request, inherited_service_attributes)
        expires_in_seconds = _resolve_expires_in_seconds(self._config, request)
        principal, entity_type = self._target_principal(request, allow_service_account=allow_service_account)
        return await _create_access_key_token_async(
            self._config,
            principal=principal,
            entity_type=entity_type,
            name=request.name,
            description=request.description,
            scope=request.scope,
            service_attributes=service_attributes,
            resources=resources,
            expires_in_seconds=expires_in_seconds,
            now=self._now(),
        )

    def _service_attributes(
        self,
        request: AccessKeyCreateRequest,
        inherited: dict[str, dict[str, Any]] | None,
    ) -> dict[str, dict[str, Any]]:
        """The key's attributes by service: the acting service's from the request, or those a predecessor carried.

        ``inherited`` is set, possibly empty, only when the key replaces a predecessor.

        Raises:
            AccessKeyServiceAttributesForbiddenError: The request sets attributes and no service is acting.
            AccessKeyValidationError: The request sets attributes on a key that inherits them.
        """
        if request.service_attributes is None:
            return dict(inherited or {})
        if self._acting_service is None:
            raise AccessKeyServiceAttributesForbiddenError("Only a platform service can set service_attributes")
        if inherited is not None:
            raise AccessKeyValidationError(
                "A replacement Scoped Access Key keeps its predecessor's service_attributes; omit service_attributes"
            )
        return {self._acting_service: dict(request.service_attributes)}

    def _target_principal(
        self, request: AccessKeyCreateRequest, *, allow_service_account: bool
    ) -> tuple[Principal, AccessKeyEntityType]:
        # A service-account caller can never mint Scoped Access Keys, for itself or for any
        # other service account: that would let a compromised or over-delegated service
        # credential renew its own (or another service's) access indefinitely. Only human
        # HelixAdmins may create service-bound keys.
        if self._principal.is_service_identity():
            if self._principal.is_privileged():
                raise AccessKeyValidationError("Scoped Access Keys cannot be created for service principals")
            raise AccessKeyValidationError("Scoped Access Keys cannot be created by service-account principals")
        if request.service_account_id is None:
            return self._principal, "USER"
        if not allow_service_account:
            raise AccessKeyValidationError("Service-bound Scoped Access Keys require HelixAdmin")
        return Principal(id=f"{SERVICE_ACCOUNT_PRINCIPAL_PREFIX}{request.service_account_id}"), "SERVICE_ACCOUNT"

    def list(self, *, page: int = 1, page_size: int = 100) -> AccessKeyListResponse:  # noqa: ARG002
        self._ensure_enabled()
        raise AccessKeyOperationNotImplementedError("Scoped Access Key listing is not implemented.")

    def revoke(self, jti: str) -> AccessKeyRevokeResponse:
        self._ensure_enabled()
        raise AccessKeyOperationNotImplementedError(f"Scoped Access Key revocation for {jti} is not implemented.")

    def suspend(self, jti: str) -> AccessKeyStatusChangeResponse:
        self._ensure_enabled()
        raise AccessKeyOperationNotImplementedError(f"Scoped Access Key suspension for {jti} is not implemented.")

    def unsuspend(self, jti: str) -> AccessKeyStatusChangeResponse:
        self._ensure_enabled()
        raise AccessKeyOperationNotImplementedError(f"Scoped Access Key unsuspension for {jti} is not implemented.")

    def rotate(self, jti: str, *, grace_period_seconds: int | None = None) -> AccessKeyRotateResponse:  # noqa: ARG002
        self._ensure_enabled()
        raise AccessKeyOperationNotImplementedError(f"Scoped Access Key rotation for {jti} is not implemented.")


def _create_access_key_token(
    config: AuthConfig,
    *,
    principal: Principal,
    entity_type: AccessKeyEntityType = "USER",
    name: str | None = None,
    description: str | None = None,
    scope: list[str] | None = None,
    service_attributes: dict[str, dict[str, Any]] | None = None,
    resources: AccessKeyResources | None = None,
    expires_in_seconds: int | None = None,
    now: int,
) -> AccessKeyCreateResponse:
    payload = _build_access_key_token_payload(
        config,
        principal=principal,
        entity_type=entity_type,
        name=name,
        description=description,
        scope=scope,
        service_attributes=service_attributes,
        resources=resources,
        expires_in_seconds=expires_in_seconds,
        now=now,
    )
    return _access_key_response_from_payload(payload, _access_key_signing_key(config))


async def _create_access_key_token_async(
    config: AuthConfig,
    *,
    principal: Principal,
    entity_type: AccessKeyEntityType = "USER",
    name: str | None = None,
    description: str | None = None,
    scope: list[str] | None = None,
    service_attributes: dict[str, dict[str, Any]] | None = None,
    resources: AccessKeyResources | None = None,
    expires_in_seconds: int | None = None,
    now: int,
) -> AccessKeyCreateResponse:
    payload = _build_access_key_token_payload(
        config,
        principal=principal,
        entity_type=entity_type,
        name=name,
        description=description,
        scope=scope,
        service_attributes=service_attributes,
        resources=resources,
        expires_in_seconds=expires_in_seconds,
        now=now,
    )
    signing_key = await get_platform_signing_key(config)
    return _access_key_response_from_payload(payload, signing_key)


def _build_access_key_token_payload(
    config: AuthConfig,
    *,
    principal: Principal,
    entity_type: AccessKeyEntityType = "USER",
    name: str | None,
    description: str | None,
    scope: list[str] | None = None,
    service_attributes: dict[str, dict[str, Any]] | None = None,
    resources: AccessKeyResources | None = None,
    expires_in_seconds: int | None,
    now: int,
) -> _AccessKeyTokenPayload:
    if not config.access_keys.enabled:
        raise AccessKeyFeatureDisabledError("Scoped Access Keys are not enabled")
    if principal.is_privileged():
        raise AccessKeyValidationError("Scoped Access Keys cannot be created for service principals")

    issued_at = now
    identifier = uuid.uuid4().hex
    if resources is not None:
        identifier = f"{identifier[:12]}{_RESOURCE_KEY_UUID_VERSION}{identifier[13:]}"
    jti = f"ak_{identifier}"
    access_key_metadata: dict[str, Any] = {"version": ACCESS_KEY_METADATA_VERSION}
    if entity_type == "SERVICE_ACCOUNT":
        access_key_metadata["entity_type"] = entity_type
    if resources is not None:
        access_key_metadata["resources"] = validate_access_key_resources(resources)
    if name is not None:
        access_key_metadata["name"] = name
    issuer = access_key_issuer(config)
    audiences = [config.access_keys.audience]
    claims: dict[str, Any] = {
        "iss": issuer,
        "aud": config.access_keys.audience,
        "sub": principal.id,
        "iat": issued_at,
        "nbf": issued_at,
        "jti": jti,
        ACCESS_KEY_TOKEN_TYPE_CLAIM: ACCESS_KEY_TOKEN_TYPE,
        ACCESS_KEY_METADATA_CLAIM: access_key_metadata,
        # Marks keys issued after the verified-email check; the principal's email, if any, was verified.
        ACCESS_KEY_EMAIL_VERIFIED_CLAIM: True,
    }
    resolved_scope = list(dict.fromkeys(service.strip() for service in (scope or []) if service.strip()))
    if resolved_scope:
        claims["scope"] = " ".join(f"{service}:{verb}" for service in resolved_scope for verb in ("read", "write"))
    if service_attributes:
        claims[ACCESS_KEY_SERVICE_ATTRIBUTES_CLAIM] = service_attributes
    if principal.email:
        claims["email"] = principal.email
    if principal.groups:
        groups_claim = _groups_claim_for_gateway_header(principal.groups)
        if groups_claim:
            claims["groups"] = groups_claim
    expires_at = None
    if expires_in_seconds is not None:
        expires_at_timestamp = issued_at + expires_in_seconds
        claims["exp"] = expires_at_timestamp
        expires_at = datetime.fromtimestamp(expires_at_timestamp, tz=UTC)

    return _AccessKeyTokenPayload(
        claims=claims,
        jti=jti,
        name=name,
        description=description,
        principal=principal.id,
        entity_type=entity_type,
        issuer=issuer,
        audiences=audiences,
        scope=resolved_scope,
        created_at=datetime.fromtimestamp(issued_at, tz=UTC),
        expires_at=expires_at,
    )


def _access_key_response_from_payload(
    payload: _AccessKeyTokenPayload,
    signing_key: RSASigningKey,
) -> AccessKeyCreateResponse:
    token = jwt.encode(
        payload.claims,
        signing_key.private_key,
        algorithm="RS256",
        headers={"kid": signing_key.kid},
    )
    if len(token) > ACCESS_KEY_TOKEN_MAX_BYTES:
        raise AccessKeyValidationError(
            f"The Scoped Access Key token would be {len(token)} bytes, over the {ACCESS_KEY_TOKEN_MAX_BYTES}-byte "
            "limit; shorten its name, description, scope or service_attributes"
        )
    return AccessKeyCreateResponse(
        jti=payload.jti,
        name=payload.name,
        description=payload.description,
        token=token,
        token_type="Bearer",
        principal=payload.principal,
        entity_type=payload.entity_type,
        status=_NEWLY_CREATED_STATUS,
        issuer=payload.issuer,
        audiences=payload.audiences,
        scope=payload.scope,
        service_attributes=payload.claims.get(ACCESS_KEY_SERVICE_ATTRIBUTES_CLAIM, {}),
        created_at=payload.created_at,
        expires_at=payload.expires_at,
    )


async def validate_access_key_token(
    config: AuthConfig,
    token: str,
    *,
    jwks_override: dict[str, Any] | None = None,
    now: int | None = None,
) -> TokenClaims | None:
    if not config.access_keys.enabled:
        return None
    if "jwt" not in config.access_keys.accepted_formats:
        return None

    try:
        unverified = jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_exp": False,
                "verify_iat": False,
                "verify_nbf": False,
                "verify_aud": False,
            },
        )
        if unverified.get(ACCESS_KEY_TOKEN_TYPE_CLAIM) != ACCESS_KEY_TOKEN_TYPE:
            return None

        if jwks_override is None:
            signing_key = await platform_signing_key_from_jwks(config, token)
        else:
            signing_key = signing_jwk_from_jwks(token, jwks_override).key

        options: dict[str, Any] = {"require": ["sub", "iat", "nbf", "jti"]}
        decode_kwargs: dict[str, Any] = {
            "algorithms": ["RS256"],
            "audience": config.access_keys.audience,
            "issuer": access_key_issuer(config),
            "options": options,
            "leeway": 30,
        }
        if now is not None:
            decode_kwargs["current_time"] = now
        claims = jwt.decode(token, signing_key, **decode_kwargs)

        subject = claims.get("sub")
        metadata = claims.get(ACCESS_KEY_METADATA_CLAIM)
        if not isinstance(subject, str) or not subject:
            return None
        try:
            parsed_subject = parse_principal_identifier(subject)
        except InvalidPrincipalIdentifier:
            return None
        if parsed_subject.is_service_principal():
            return None
        if not isinstance(metadata, dict):
            return None
        entity_type = metadata.get("entity_type", "USER")
        is_service_account = parsed_subject.is_service_account()
        if is_service_account and subject == SERVICE_ACCOUNT_PRINCIPAL_PREFIX:
            return None
        if (entity_type == "SERVICE_ACCOUNT") != is_service_account:
            return None
        if entity_type not in {"USER", "SERVICE_ACCOUNT"}:
            return None

        if ("resources" in metadata) != is_resource_restricted_jti(claims.get("jti")):
            return None
        if "resources" in metadata:
            if metadata.get("version") != ACCESS_KEY_METADATA_VERSION:
                return None
            validate_access_key_resources(metadata["resources"])

        groups = groups_from_claim(claims.get("groups", []))
        scope_claim = claims.get("scope") or claims.get("scp")
        email_claim = claims.get("email")
        email = email_claim if isinstance(email_claim, str) else None
        if claims.get(ACCESS_KEY_EMAIL_VERIFIED_CLAIM) is not True:
            # Keys issued before email verification was enforced carry no marker. Their email is not
            # trusted, and a key whose principal ID is an email must be reissued.
            if "@" in subject or subject == email:
                logger.warning("Access key principal is an unverified email; reissue the key")
                return None
            email = None
        return TokenClaims(
            subject=subject,
            email=email,
            groups=groups,
            scopes=scopes_from_claim(scope_claim),
            raw_claims=claims,
        )
    except httpx.HTTPError:
        raise
    except Exception as exc:
        logger.warning("Access key token validation failed: %s", exc, exc_info=True)
        return None
