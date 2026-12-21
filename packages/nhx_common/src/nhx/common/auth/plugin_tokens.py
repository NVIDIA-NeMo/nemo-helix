# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Mint plugin API request assertions using the existing platform RSA signing key."""

import time
from typing import Literal
from uuid import uuid4

import jwt
from nemo_helix_plugin.deployable_plugins.token_contract import PLUGIN_TOKEN_TTL, PLUGIN_TOKEN_TYPE, plugin_audience
from nhx.common.auth.access_keys import get_platform_signing_key, platform_token_issuer
from nhx.common.config import AuthConfig


async def mint_plugin_token(
    config: AuthConfig, *, name: str, subject: str, workspace: str | None, access: Literal["read", "write"]
) -> str:
    if not subject:
        raise ValueError("A plugin request must have a subject")
    key = await get_platform_signing_key(config)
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
