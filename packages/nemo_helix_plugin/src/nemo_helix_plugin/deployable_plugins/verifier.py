# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""FastAPI dependency for API routes hosted by a managed plugin."""

import os
import ssl
from typing import Any, Self
from urllib.parse import urlsplit

import jwt
from fastapi import HTTPException, Request
from nemo_helix_plugin.client.tls import client_certificate_authority_from_env
from nemo_helix_plugin.deployable_plugins.token_contract import (
    PLUGIN_AUDIENCE_ENV,
    PLUGIN_ISSUER_ENV,
    PLUGIN_JWKS_ENV,
    PLUGIN_KEY_ID_ENV,
    PLUGIN_TOKEN_TTL,
    PLUGIN_TOKEN_TYPE,
)


class PluginTokenVerifier:
    def __init__(self, *, issuer: str, audience: str, jwks_url: str, key_id: str) -> None:
        if (
            not issuer
            or not key_id
            or not audience.startswith("nhx-plugin:")
            or not audience.removeprefix("nhx-plugin:")
            or not jwks_url
        ):
            raise ValueError("Plugin JWT verification requires an issuer, plugin audience and JWKS URL")
        parsed = urlsplit(jwks_url)
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or parsed.query
            or not (
                parsed.scheme == "https"
                or (
                    parsed.scheme == "http"
                    and parsed.hostname in {"localhost", "127.0.0.1", "::1", "host.docker.internal"}
                )
            )
        ):
            raise ValueError("Plugin JWKS must use HTTPS or the local development host")
        self.key_id = key_id
        self.issuer = issuer
        self.audience = audience
        self.keys = jwt.PyJWKClient(
            jwks_url,
            timeout=3,
            lifespan=PLUGIN_TOKEN_TTL,
            ssl_context=ssl.create_default_context(cafile=client_certificate_authority_from_env()),
        )

    @classmethod
    def from_environment(cls) -> Self:
        return cls(
            issuer=os.environ[PLUGIN_ISSUER_ENV],
            key_id=os.environ[PLUGIN_KEY_ID_ENV],
            audience=os.environ[PLUGIN_AUDIENCE_ENV],
            jwks_url=os.environ[PLUGIN_JWKS_ENV],
        )

    def __call__(self, request: Request) -> dict[str, Any]:
        """Use Depends(verifier); synchronous JWKS cache misses run in FastAPI's thread pool."""
        headers = request.headers.getlist("authorization")
        scheme, _, token = headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
        try:
            if scheme.lower() != "bearer" or not token or len(token) > 16384:
                raise jwt.InvalidTokenError()
            header = jwt.get_unverified_header(token)
            if (
                header.get("typ") != PLUGIN_TOKEN_TYPE
                or header.get("alg") != "RS256"
                or header.get("kid") != self.key_id
            ):
                raise jwt.InvalidTokenError()
            key = self.keys.get_signing_key_from_jwt(token)
            if key.key_type != "RSA" or key.algorithm_name != "RS256" or key.public_key_use not in ("sig", None):
                raise jwt.InvalidTokenError()
            claims = jwt.decode(
                token,
                key=key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer,
                options={"strict_aud": True, "require": ["exp", "iat", "jti", "sub", "access", "iss", "aud"]},
            )
            if (
                not claims["sub"]
                or not claims["jti"]
                or "workspace" not in claims
                or type(claims["iat"]) is not int
                or type(claims["exp"]) is not int
                or not 0 < claims["exp"] - claims["iat"] <= PLUGIN_TOKEN_TTL
            ):
                raise jwt.InvalidTokenError()
        except jwt.PyJWKClientConnectionError as exc:
            raise HTTPException(503, "Plugin verification keys unavailable") from exc
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError) as exc:
            raise HTTPException(401, "Valid gateway token required", headers={"WWW-Authenticate": "Bearer"}) from exc
        access = "read" if request.method in {"GET", "HEAD"} else "write"
        if claims["workspace"] != request.path_params.get("workspace") or claims["access"] != access:
            raise HTTPException(403, "Gateway token does not authorize this workspace or access level")
        return claims
