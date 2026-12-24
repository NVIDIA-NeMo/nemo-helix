# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Gateway-only signing authority; Auth receives only its public PEM."""

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Literal
from uuid import uuid4

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from jwt.algorithms import RSAAlgorithm
from nemo_helix_plugin.deployable_plugins.token_contract import PLUGIN_TOKEN_TTL, PLUGIN_TOKEN_TYPE, plugin_audience
from nhx.common.auth.access_keys import get_platform_signing_key, platform_token_issuer
from nhx.common.auth.signing_keys import RSASigningKey, RSASigningKeyCache
from nhx.common.config import AuthConfig

_KEYS = RSASigningKeyCache()


def _reserved_kids(config: AuthConfig) -> set[str | None]:
    workload = config.oidc.workload
    return {config.token_signing.key_id, workload.token_key_id if workload else None}


async def get_plugin_signing_key(config: AuthConfig) -> RSASigningKey:
    if not config.enabled:
        if os.environ.get("NEMO_PLUGINS_LOCAL_ADMIN") != "true":
            raise ValueError("Auth-disabled plugin signing requires explicit local demo mode")
        return await get_platform_signing_key(config)
    signer = config.plugin_request_signing
    workload = config.oidc.workload
    if signer.key_id in _reserved_kids(config) or (
        signer.private_key_file
        and signer.private_key_file
        in {config.token_signing.private_key_file, workload.token_private_key_file if workload else None}
    ):
        raise ValueError("Use a dedicated plugin request key and key ID")
    return await _KEYS.get_from_file_async(
        kid=signer.key_id,
        private_key_file=signer.private_key_file,
        missing_private_key_message="Configure auth.plugin_request_signing.private_key_file on the gateway",
        invalid_private_key_message="Invalid plugin request signing key",
    )


async def public_plugin_jwks(config: AuthConfig) -> list[dict]:
    signer = config.plugin_request_signing
    if not config.enabled or not signer.public_key_file:
        return []
    try:
        if signer.key_id in _reserved_kids(config):
            raise ValueError("Duplicate key ID")
        key = serialization.load_pem_public_key(await asyncio.to_thread(Path(signer.public_key_file).read_bytes))
        if not isinstance(key, RSAPublicKey) or key.key_size < 2048:
            raise ValueError("Invalid public key")
        jwk = RSAAlgorithm.to_jwk(key, as_dict=True) | {"kid": signer.key_id, "alg": "RS256", "use": "sig"}
        return [jwk]
    except (ValueError, TypeError, OSError, UnsupportedAlgorithm):
        # Bad optional plugin configuration must not take healthy workload keys out of service.
        logging.getLogger(__name__).warning(
            "Plugin verification key unavailable or not distinct; omitting it from JWKS"
        )
        return []


async def mint_plugin_token(
    config: AuthConfig, *, name: str, subject: str, workspace: str | None, access: Literal["read", "write"]
) -> str:
    if not subject:
        raise ValueError("A plugin request must have a subject")
    key = await get_plugin_signing_key(config)
    now = int(time.time())
    return jwt.encode(
        {
            "iss": platform_token_issuer(config),
            "aud": plugin_audience(name),
            "sub": subject,
            "workspace": workspace,
            "access": access,
            "iat": now,
            "exp": now + PLUGIN_TOKEN_TTL,
            "jti": str(uuid4()),
        },
        key.private_key,
        algorithm="RS256",
        headers={"kid": key.kid, "typ": PLUGIN_TOKEN_TYPE},
    )
