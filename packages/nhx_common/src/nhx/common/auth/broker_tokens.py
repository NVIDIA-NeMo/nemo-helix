# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Helix API credentials issued for OIDC sign-in and external token exchange."""

import logging
import time

import httpx
import jwt
from nhx.common.config import AuthConfig, get_platform_config
from nhx.common.config.base import OIDCPublicClientProfile, OIDCTokenSource

from .access_keys import get_platform_signing_key, platform_signing_key_from_jwks, platform_token_issuer
from .models import Principal
from .token_claims import TokenClaims, scopes_from_claim

BROKER_ACCESS_TOKEN_TTL_SECONDS = 300
EXCHANGED_TOKEN_SOURCE_CLAIM = "nhx_exchange_source"
_EXCHANGED_CLIENT_ID_CLAIM = "nhx_exchange_client_id"
_EXCHANGED_ISSUER_CLAIM = "nhx_exchange_issuer"
_CLIENT_PROFILE_ID_CLAIM = "nhx_client_profile_id"
_TOKEN_TYPE = "nhx-oidc-broker+jwt"
_EXCHANGED_TOKEN_TYPE = "nhx-oidc-exchange+jwt"

logger = logging.getLogger(__name__)


def _issuer(config: AuthConfig) -> str:
    return f"{platform_token_issuer(config)}/oidc-broker"


def _audience() -> str:
    return get_platform_config().effective_advertised_base_url.rstrip("/")


def is_broker_access_token_candidate(token: str) -> bool:
    try:
        return jwt.get_unverified_header(token).get("typ") in (_TOKEN_TYPE, _EXCHANGED_TOKEN_TYPE)
    except jwt.PyJWTError:
        return False


async def mint_broker_access_token(
    config: AuthConfig,
    principal: Principal,
    expires_at: int,
    scopes: list[str],
    *,
    exchange_source: OIDCTokenSource | None = None,
    exchange_client_id: str | None = None,
    exchange_issuer: str | None = None,
) -> str:
    key = await get_platform_signing_key(config)
    now = int(time.time())
    return jwt.encode(
        {
            **({EXCHANGED_TOKEN_SOURCE_CLAIM: exchange_source} if exchange_source is not None else {}),
            **({_EXCHANGED_CLIENT_ID_CLAIM: exchange_client_id} if exchange_client_id is not None else {}),
            **({_EXCHANGED_ISSUER_CLAIM: exchange_issuer} if exchange_issuer is not None else {}),
            **(
                {_CLIENT_PROFILE_ID_CLAIM: principal.client_profile_id}
                if principal.client_profile_id is not None
                else {}
            ),
            "iss": _issuer(config),
            "aud": _audience(),
            "sub": principal.id,
            "iat": now,
            "exp": expires_at,
            "email": principal.email,
            "groups": principal.groups,
            "scope": scopes,
            "nhx_actor_account_id": principal.account_id,
            "nhx_actor_aliases": principal.authz_aliases,
        },
        key.private_key,
        algorithm="RS256",
        headers={"kid": key.kid, "typ": _EXCHANGED_TOKEN_TYPE if exchange_source is not None else _TOKEN_TYPE},
    )


async def validate_broker_access_token(config: AuthConfig, token: str) -> TokenClaims | None:
    if not config.oidc.user_token_signing_enabled:
        return None
    try:
        header = jwt.get_unverified_header(token)
        if header.get("kid") != config.token_signing.key_id:
            return None
        token_type = header.get("typ")
        if token_type == _EXCHANGED_TOKEN_TYPE:
            if config.oidc.token_exchange_client_id is None:
                return None
        elif token_type != _TOKEN_TYPE or not config.oidc.brokered_login_enabled:
            return None
        if config.token_signing.private_key_file:
            platform_key = await get_platform_signing_key(config)
            signing_key = platform_key.private_key.public_key()
        else:
            signing_key = await platform_signing_key_from_jwks(config, token)
        required_claims = ["sub", "iat", "exp", "nhx_actor_aliases", "groups", "nhx_actor_account_id"]
        if token_type == _EXCHANGED_TOKEN_TYPE:
            required_claims.append(EXCHANGED_TOKEN_SOURCE_CLAIM)
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=["RS256"],
            issuer=_issuer(config),
            audience=_audience(),
            options={"require": required_claims},
        )
    except (jwt.PyJWTError, httpx.HTTPError, RuntimeError, ValueError) as exc:
        logger.warning("Helix broker access token validation failed (%s)", type(exc).__name__)
        return None
    account_id = claims["nhx_actor_account_id"]
    if not isinstance(account_id, str) or not account_id.strip():
        return None
    profile_id = claims.get(_CLIENT_PROFILE_ID_CLAIM)
    if token_type == _EXCHANGED_TOKEN_TYPE:
        public = config.oidc.public_client
        # Tokens issued before exchange binding recorded only the public profile's token source.
        default_client_id = public.client_id if public is not None else None
        client_id = claims.get(_EXCHANGED_CLIENT_ID_CLAIM, default_client_id)
        if not isinstance(client_id, str):
            return None
        issuer = claims.get(_EXCHANGED_ISSUER_CLAIM)
        if isinstance(issuer, str):
            client = config.oidc.exchange_clients.get((issuer, client_id))
        elif issuer is None and public is not None and public.client_id == client_id and public.token_exchange:
            client = public
        else:
            return None
        if client is None or claims[EXCHANGED_TOKEN_SOURCE_CLAIM] != client.bearer_token_source:
            return None
        profile_id = client.id if isinstance(client, OIDCPublicClientProfile) else None
    return TokenClaims(
        subject=claims["sub"],
        email=claims.get("email"),
        groups=claims["groups"],
        scopes=scopes_from_claim(claims.get("scope")),
        raw_claims=claims,
        client_profile_id=profile_id if isinstance(profile_id, str) and profile_id else None,
    )
