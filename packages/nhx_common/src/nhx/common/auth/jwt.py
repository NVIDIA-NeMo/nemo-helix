# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""JWT validation for native OIDC authentication."""

import logging
import os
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

    async def _introspect_token(
        self, token: str, *, client_id: str | None, client_secret_env_var: str | None
    ) -> JsonObject | None:
        """Resolve an active token to claims via RFC 7662 introspection."""
        introspection_endpoint = await self._introspection_endpoint()
        if introspection_endpoint is None:
            logger.warning("Cannot introspect opaque token: no introspection_endpoint configured or discoverable")
            return None

        client_secret = None
        if client_secret_env_var:
            client_secret = os.environ.get(client_secret_env_var)
            if not client_secret:
                logger.warning(
                    "Cannot introspect opaque token: configured introspection client secret env var is not set or empty"
                )
                return None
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
        if not any(self._audience_matches(claims.get("aud"), audience) for audience in audiences):
            logger.warning(f"Introspected token audience does not include any of {audiences!r}")
            return None

        return claims

    def _accepted_audiences(self) -> list[str]:
        oidc = self.config.oidc
        return [audience for audience in [oidc.audience, *oidc.additional_audiences] if audience]

    @staticmethod
    def _audience_matches(claim_audience: object, expected: str) -> bool:
        """Check whether the audience claim contains the expected value."""
        if isinstance(claim_audience, str):
            return claim_audience == expected
        if isinstance(claim_audience, list):
            return expected in claim_audience
        return False

    async def _resolve_opaque_token(self, token: str) -> token_claims.TokenClaims | None:
        if self.config.oidc.introspect_opaque_tokens:
            oidc = self.config.oidc
            client = oidc.confidential_client or oidc.public_client
            client_id = oidc.introspection_client_id
            if client_id is None and client is not None:
                client_id = client.client_id
            claims = await self._introspect_token(
                token,
                client_id=client_id,
                client_secret_env_var=oidc.introspection_client_secret_env_var,
            )
            if claims is None or not isinstance(claims.get("scope"), str):
                return None
            claims.pop("scp", None)
            return self._claims_extractor.extract(claims)
        return None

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

    async def validate_direct_id_token(self, token: str, *, client_id: str) -> token_claims.TokenClaims | None:
        try:
            jwks = await self._get_jwks_client()
            signing_key = await jwks.get_signing_key_from_jwt(token)
            claims = decode(
                token,
                signing_key.key,
                algorithms=["RS256", "ES256"],
                audience=client_id,
                options={"require": ["iss", "aud", "exp", "iat", "sub"]},
                leeway=self.config.oidc.clock_skew_leeway_seconds,
            )
        except (jwt.PyJWTError, httpx.HTTPError, TypeError, ValueError) as exc:
            logger.warning("Direct OIDC ID token validation failed (%s)", type(exc).__name__)
            return None

        if claims["iss"] not in (self.config.oidc.issuer, *self.config.oidc.additional_issuers):
            return None
        if not claims["sub"] or ("azp" in claims and claims["azp"] != client_id):
            return None
        audiences = claims["aud"]
        if isinstance(audiences, list) and any(
            audience not in (client_id, self.config.oidc.audience) for audience in audiences
        ):
            return None

        # Login assertions authorize through role bindings.
        claims.pop("scope", None)
        claims.pop("scp", None)
        return self._claims_extractor.extract(claims)

    async def _validate_introspected_jwt_access_token(
        self, token: str, claims: JsonObject
    ) -> token_claims.TokenClaims | None:
        oidc = self.config.oidc
        client_id = oidc.introspection_client_id
        secret_env = oidc.introspection_client_secret_env_var
        if client_id is None and oidc.confidential_client is not None:
            client_id = oidc.confidential_client.client_id
            secret_env = oidc.confidential_client.client_secret_env_var
        if not client_id or not secret_env:
            return None

        active = await self._introspect_token(token, client_id=client_id, client_secret_env_var=secret_env)
        if (
            active is None
            or active.get("sub") != claims["sub"]
            or active.get("iss") != claims["iss"]
            or not any(
                self._audience_matches(claims.get("aud"), audience)
                and self._audience_matches(active.get("aud"), audience)
                for audience in self._accepted_audiences()
            )
        ):
            return None
        scope = active.get("scope")
        if not isinstance(scope, str):
            return None
        signed_scopes = token_claims.scopes_from_claim(claims.get("scope") or claims.get("scp"))
        if signed_scopes and set(scope.split()) != set(signed_scopes):
            return None
        return self._claims_extractor.extract({**claims, "scope": scope, "scp": None})

    async def validate_token(self, token: str) -> token_claims.TokenClaims | None:
        """Validate a JWT token and extract claims.

        Args:
            token: The JWT token string to validate.

        Returns:
            TokenClaims if valid, None if invalid or validation fails.
        """
        try:
            try:
                token_header = get_unverified_header(token)
            except jwt.PyJWTError:
                return await self._resolve_opaque_token(token)

            if str(token_header.get("alg", "")).lower() == "none":
                if self.config.oidc.introspect_jwt_access_tokens:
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
                logger.warning(f"JWT validation failed: {e}")
                return None
            except httpx.HTTPError as e:
                logger.error(f"Failed to fetch JWKS: {e}")
                return None
            header_type = token_header.get("typ")
            if isinstance(header_type, str) and header_type.lower() in {"at+jwt", "application/at+jwt"}:
                return self._claims_extractor.extract(claims)
            if self.config.oidc.introspect_jwt_access_tokens:
                return await self._validate_introspected_jwt_access_token(token, claims)
            return None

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
