# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""JWT validation for native OIDC authentication."""

import logging
import os
import secrets
import time

import httpx
import jwt
from httpx import AsyncClient
from jwt import decode, get_unverified_header
from jwt.types import Options
from nhx.common import http_clients
from nhx.common.config import AuthConfig

from . import token_claims
from .json_payload import JsonObject, JsonObjectDeserializationError, JsonObjectDeserializer
from .jwks import AsyncJWKSClient

logger = logging.getLogger(__name__)

# Cache TTLs for JWTValidator internals.
# JWKS keys are refreshed after this period even for known key IDs,
# ensuring revoked keys are eventually dropped.
_JWKS_CACHE_LIFESPAN = 3600  # 1 hour

# Discovery document is re-fetched after this period so changes to the
# IdP JWKS URI or token endpoint are picked up without a restart.
_DISCOVERY_CACHE_TTL = 3600  # 1 hour

__all__ = [
    "JWTValidator",
    "UnsignedJWTRejectedError",
]


class UnsignedJWTRejectedError(Exception):
    """Raised when an unsigned JWT is rejected by configuration."""


def _is_access_token_header_type(value: object) -> bool:
    return isinstance(value, str) and value.lower() in ("at+jwt", "application/at+jwt")


class JWTValidator:
    """Validates JWT tokens against an OIDC issuer."""

    def __init__(self, config: AuthConfig):
        self.config = config
        self._claims_extractor = token_claims.TokenClaimsExtractor(config)
        self._json_deserializer = JsonObjectDeserializer()
        self._jwks_client: AsyncJWKSClient | None = None
        self._discovery_cache: JsonObject | None = None
        self._discovery_cache_time: float = 0.0

    async def _discover_oidc_config(self) -> JsonObject:
        """Fetch OIDC discovery document from issuer.

        Results are cached with a TTL. After expiry the document is
        re-fetched so that changes to the IdP JWKS URI or endpoints
        are eventually picked up without a process restart.
        """
        now = time.monotonic()
        if self._discovery_cache and (now - self._discovery_cache_time) < _DISCOVERY_CACHE_TTL:
            return self._discovery_cache

        discovery_url = f"{self.config.oidc.issuer.rstrip('/')}/.well-known/openid-configuration"
        async with AsyncClient() as client:
            response = await client.get(discovery_url, timeout=10.0)
            response.raise_for_status()
            try:
                self._discovery_cache = self._json_deserializer.deserialize(response.content)
            except JsonObjectDeserializationError as exc:
                raise jwt.InvalidTokenError("OIDC discovery was not a JSON object") from exc
            self._discovery_cache_time = now
            return self._discovery_cache

    async def jwks_uri(self) -> str:
        """Return the configured or discovered OIDC JWKS URI."""
        if self.config.oidc.jwks_uri:
            return self.config.oidc.jwks_uri
        discovery = await self._discover_oidc_config()
        jwks_uri = discovery.get("jwks_uri")
        if not isinstance(jwks_uri, str) or not jwks_uri:
            raise jwt.InvalidTokenError("OIDC discovery did not include jwks_uri")
        return jwks_uri

    async def jwks(self) -> JsonObject:
        """Return the cached-or-fetched OIDC JWKS document."""
        jwks_client = await self._get_jwks_client()
        return await jwks_client.get_jwks()

    async def _introspection_endpoint(self) -> str | None:
        """Return the configured or discovered RFC 7662 introspection endpoint, if any."""
        if self.config.oidc.introspection_endpoint:
            return self.config.oidc.introspection_endpoint
        discovery = await self._discover_oidc_config()
        endpoint = discovery.get("introspection_endpoint")
        return endpoint if isinstance(endpoint, str) and endpoint else None

    async def _introspect_token(self, token: str) -> JsonObject | None:
        """Resolve an opaque access token to claims via RFC 7662 introspection.

        Returns None when introspection is unavailable or reports the token as inactive.
        """
        introspection_endpoint = await self._introspection_endpoint()
        if introspection_endpoint is None:
            logger.warning("Cannot introspect opaque token: no introspection_endpoint configured or discoverable")
            return None

        client_secret_env_var = self.config.oidc.introspection_client_secret_env_var
        client_secret = None
        if client_secret_env_var:
            client_secret = os.environ.get(client_secret_env_var)
            if not client_secret:
                logger.warning(
                    "Cannot introspect opaque token: configured introspection client secret env var is not set or empty"
                )
                return None
        confidential_client = self.config.oidc.confidential_client
        public_client = self.config.oidc.public_client
        client_id = self.config.oidc.introspection_client_id
        if client_id is None and confidential_client is not None:
            client_id = confidential_client.client_id
        if client_id is None and public_client is not None:
            client_id = public_client.client_id
        if client_secret and client_id is None:
            logger.warning("Cannot introspect opaque token: no introspection client ID is configured")
            return None
        auth = (client_id, client_secret) if client_id is not None and client_secret is not None else None
        client = http_clients.shared_async_http_client()
        response = await client.post(
            introspection_endpoint,
            data={"token": token, "token_type_hint": "access_token"},
            auth=auth if auth is not None else httpx.USE_CLIENT_DEFAULT,
            timeout=10.0,
        )
        response.raise_for_status()
        try:
            claims = self._json_deserializer.deserialize(response.content)
        except JsonObjectDeserializationError as exc:
            raise jwt.InvalidTokenError("Introspection response was not a JSON object") from exc

        if claims.get("active") is not True:
            logger.warning("Introspection reported the token as inactive")
            return None

        audiences = self._accepted_audiences()
        if not any(self._introspected_audience_matches(claims.get("aud"), audience) for audience in audiences):
            logger.warning(f"Introspected token audience does not include any of {audiences!r}")
            return None

        return claims

    def _accepted_audiences(self) -> list[str]:
        oidc = self.config.oidc
        return [audience for audience in [oidc.audience, *oidc.additional_audiences] if audience]

    @staticmethod
    def _introspected_audience_matches(claim_audience: object, expected: str) -> bool:
        """Check an RFC 7662 aud claim (string or list) contains the expected audience."""
        if isinstance(claim_audience, str):
            return claim_audience == expected
        if isinstance(claim_audience, list):
            return expected in claim_audience
        return False

    async def _resolve_opaque_token(self, token: str) -> token_claims.TokenClaims | None:
        if self.config.oidc.introspect_opaque_tokens:
            claims = await self._introspect_token(token)
            if claims is None:
                return None
            return self._claims_extractor.extract(claims)
        return None

    def _opaque_resolution_enabled(self) -> bool:
        return self.config.oidc.introspect_opaque_tokens

    async def _get_jwks_client(self) -> AsyncJWKSClient:
        """Get or create JWKS client for token validation.

        The client is initialized with a lifespan so that cached keys
        are periodically refreshed. This ensures that keys revoked by
        the IdP are eventually dropped even if their key ID was
        previously seen.
        """
        if self._jwks_client:
            return self._jwks_client

        jwks_uri = await self.jwks_uri()
        self._jwks_client = AsyncJWKSClient(jwks_uri, lifespan=_JWKS_CACHE_LIFESPAN)
        return self._jwks_client

    async def validate_login_id_token(
        self, token: str, *, client_id: str, nonce: str, issuer: str | None = None
    ) -> token_claims.TokenClaims | None:
        """Validate an ID token against the broker's one-time authorization request."""
        claims = await self._verified_client_id_token(
            token,
            client_id=client_id,
            issuers=(issuer or self.config.oidc.issuer,),
            other_audiences=self.config.oidc.id_token_audiences(client_id, issuer) if issuer is not None else None,
        )
        if claims is None:
            return None
        token_nonce = claims.get("nonce")
        if not isinstance(token_nonce, str) or not secrets.compare_digest(token_nonce.encode(), nonce.encode()):
            return None
        return self._claims_extractor.extract(claims)

    async def validate_direct_id_token(
        self, token: str, *, client_id: str, issuer: str | None = None
    ) -> token_claims.TokenClaims | None:
        """Validate a signed ID token issued to the selected OIDC client."""
        oidc = self.config.oidc
        claims = await self._verified_client_id_token(
            token,
            client_id=client_id,
            issuers=(issuer,) if issuer is not None else oidc.trusted_issuers,
            other_audiences=oidc.id_token_audiences(client_id, issuer),
        )
        if claims is None or "scope" in claims or "scp" in claims:
            return None
        return self._claims_extractor.extract(claims)

    @staticmethod
    def token_client_id(claims: JsonObject) -> str | None:
        """Return the client ID when all present client claims agree."""
        client_ids = [claims[name] for name in ("azp", "client_id", "appid") if name in claims]
        if not client_ids:
            return None
        client_id = client_ids[0]
        return client_id if isinstance(client_id, str) and all(value == client_id for value in client_ids) else None

    def has_configured_client_claim(self, claims: JsonObject) -> bool:
        """Check whether any client identity claim names a configured list entry."""
        listed_ids = {client.client_id for client in self.config.oidc.clients}
        return any(
            isinstance(value, str) and value in listed_ids
            for value in (claims.get("azp"), claims.get("client_id"), claims.get("appid"))
        )

    @staticmethod
    def unverified_issuer(token: str) -> str | None:
        """Read the candidate issuer for profile selection."""
        try:
            value = decode(token, options={"verify_signature": False}).get("iss")
        except jwt.PyJWTError:
            return None
        return value if isinstance(value, str) else None

    def select_token_client(self, token: str) -> tuple[str, str] | None:
        """Select a profile candidate by client claim or by ID-token audience."""
        try:
            claims = decode(token, options={"verify_signature": False})
            has_access_token_header = _is_access_token_header_type(get_unverified_header(token).get("typ"))
        except jwt.PyJWTError:
            return None
        issuer = claims.get("iss")
        if not isinstance(issuer, str):
            return None
        if any(name in claims for name in ("azp", "client_id", "appid")):
            client_id = self.token_client_id(claims)
            return (issuer, client_id) if client_id is not None else None
        if has_access_token_header or claims.get("token_use") == "access" or claims.get("typ") == "Bearer":
            return None
        aud = claims.get("aud")
        audiences = aud if isinstance(aud, list) else [aud]
        oidc = self.config.oidc
        client_ids = {client.client_id for client in oidc.client_profiles if issuer in oidc.client_issuers(client)}
        matching = client_ids.intersection(value for value in audiences if isinstance(value, str))
        return (issuer, next(iter(matching))) if len(matching) == 1 else None

    def matches_configured_access_client(self, claims: token_claims.TokenClaims, client_id: str, issuer: str) -> bool:
        """Check the API audience and access grant on verified provider claims."""
        raw = claims.raw_claims
        if (
            raw.get("iss") != issuer
            or self.token_client_id(raw) != client_id
            or raw.get("token_use") == "id"
            or raw.get("typ") == "ID"
        ):
            return False
        if not self._introspected_audience_matches(raw.get("aud"), self.config.oidc.audience or ""):
            return False
        return claims.has_access_token_evidence

    async def _verified_client_id_token(
        self,
        token: str,
        *,
        client_id: str,
        issuers: tuple[str, ...],
        other_audiences: frozenset[str] | None = None,
    ) -> JsonObject | None:
        try:
            if _is_access_token_header_type(get_unverified_header(token).get("typ")):
                return None
            jwks_client = await self._get_jwks_client()
            signing_key = await jwks_client.get_signing_key_from_jwt(token)
            claims = decode(
                token,
                signing_key.key,
                algorithms=["RS256", "ES256"],
                issuer=issuers,
                audience=client_id,
                options={"require": ["exp", "iat", "sub"]},
                leeway=self.config.oidc.clock_skew_leeway_seconds,
            )
        except (jwt.PyJWTError, httpx.HTTPError, ValueError) as exc:
            logger.warning("OIDC login ID token validation failed (%s)", type(exc).__name__)
            return None

        if claims.get("token_use") == "access" or claims.get("typ") == "Bearer":
            return None
        allowed_audiences = (
            other_audiences if other_audiences is not None else frozenset({self.config.oidc.audience})
        ) | {client_id}
        audiences = claims["aud"]
        if isinstance(audiences, list) and any(audience not in allowed_audiences for audience in audiences):
            return None
        for claim in ("azp", "client_id", "appid"):
            if claim in claims and claims[claim] != client_id:
                return None
        return claims if claims["sub"] else None

    def _is_broker_login_id_token(self, token: str) -> bool:
        client_ids = self.config.oidc.broker_id_token_client_ids
        if not client_ids:
            return False
        try:
            unverified = decode(token, options={"verify_signature": False})
        except jwt.PyJWTError:
            return False
        # Identify potential broker login ID tokens before any introspection fallback.
        return "nonce" in unverified and any(
            self._introspected_audience_matches(unverified.get("aud"), client_id) for client_id in client_ids
        )

    async def validate_token(
        self, token: str, *, allow_introspection: bool = True, require_signature: bool = False
    ) -> token_claims.TokenClaims | None:
        """Validate a JWT token and extract claims.

        Args:
            token: The JWT token string to validate.
            allow_introspection: Allow fallback to provider introspection when JWT validation fails.
            require_signature: Refuse unsigned development tokens.

        Returns:
            TokenClaims if valid, None if invalid or validation fails.
        """
        possible_broker_id_token = self._is_broker_login_id_token(token)
        try:
            token_alg = ""
            has_access_token_header = False
            try:
                token_header = get_unverified_header(token)
                token_alg = str(token_header.get("alg", "")).lower()
                has_access_token_header = _is_access_token_header_type(token_header.get("typ"))
            except jwt.PyJWTError:
                if possible_broker_id_token or not allow_introspection:
                    return None
                opaque_claims = await self._resolve_opaque_token(token)
                if opaque_claims is not None:
                    return opaque_claims
                if self._opaque_resolution_enabled() or token.count(".") != 2:
                    return None

            if token_alg == "none":
                if require_signature or possible_broker_id_token:
                    return None
                if not self.config.allow_unsigned_jwt:
                    logger.warning("Unsigned JWT rejected: auth.allow_unsigned_jwt is disabled")
                    raise UnsignedJWTRejectedError(
                        "Unsigned JWTs are not accepted. Set auth.allow_unsigned_jwt=true for local development."
                    )

                claims = decode(
                    token,
                    algorithms=["none"],
                    options={
                        "verify_signature": False,
                        "verify_exp": True,
                        "verify_iat": True,
                        "verify_nbf": True,
                        "verify_aud": False,
                        "verify_iss": False,
                        "require": ["sub", "exp", "iat"],
                    },
                    leeway=self.config.oidc.clock_skew_leeway_seconds,
                )
                return self._claims_extractor.extract(claims)

            try:
                jwks_client = await self._get_jwks_client()
                signing_key = await jwks_client.get_signing_key_from_jwt(token)

                # Audience is required when OIDC is enabled; any configured audience is accepted.
                audience = self._accepted_audiences()

                # Build list of allowed issuers
                allowed_issuers = [self.config.oidc.issuer] + self.config.oidc.additional_issuers

                # Decode and validate token (validate issuer manually to support multiple)
                decode_options: Options = {"require": ["exp", "iat", "sub"]}
                claims = decode(
                    token,
                    signing_key.key,
                    algorithms=["RS256", "ES256"],
                    audience=audience,
                    options=decode_options,
                    leeway=self.config.oidc.clock_skew_leeway_seconds,
                )

                # Validate issuer manually (PyJWT only supports single issuer)
                token_issuer = claims.get("iss", "")
                if token_issuer not in allowed_issuers:
                    logger.warning(f"Invalid token issuer: {token_issuer} not in {allowed_issuers}")
                    return None
            except jwt.ExpiredSignatureError:
                logger.warning("Token has expired")
                return None
            except jwt.InvalidAudienceError:
                logger.warning("Invalid token audience")
                return None
            except jwt.InvalidIssuerError:
                logger.warning("Invalid token issuer")
                return None
            except jwt.PyJWTError as e:
                if possible_broker_id_token or not allow_introspection:
                    return None
                logger.warning(f"JWT validation failed; trying opaque token resolution if configured: {e}")
                return await self._resolve_opaque_token(token)
            except httpx.HTTPError as e:
                if possible_broker_id_token or not allow_introspection:
                    return None
                logger.error(f"Failed to fetch JWKS; trying opaque token resolution if configured: {e}")
                return await self._resolve_opaque_token(token)
            if possible_broker_id_token:
                token_use = claims.get("token_use")
                token_type = claims.get("typ")
                if token_use == "id" or token_type == "ID":
                    return None
                if not (has_access_token_header or token_use == "access" or token_type == "Bearer"):
                    return None
            extracted = self._claims_extractor.extract(claims)
            if extracted is not None:
                extracted.verified_access_token_header = has_access_token_header
            return extracted

        except jwt.ExpiredSignatureError:
            logger.warning("Token has expired")
            return None
        except UnsignedJWTRejectedError:
            raise
        except jwt.InvalidAudienceError:
            logger.warning("Invalid token audience")
            return None
        except jwt.InvalidIssuerError:
            logger.warning("Invalid token issuer")
            return None
        except jwt.PyJWTError as e:
            logger.warning(f"Token validation failed: {e}")
            return None
        except httpx.HTTPError as e:
            logger.error(f"Failed to fetch JWKS: {e}")
            return None
        except Exception as e:
            logger.error(f"Unexpected error during token validation: {e}")
            return None
