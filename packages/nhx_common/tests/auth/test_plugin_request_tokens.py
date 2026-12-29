# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from nemo_helix_plugin.deployable_plugins.token_contract import PLUGIN_TOKEN_TYPE
from nhx.common.auth.plugin_tokens import mint_plugin_token
from nhx.common.auth.token_resolver import resolve_bearer_token
from nhx.common.config import AuthConfig
from nhx.common.config.base import PluginRequestSigningConfig, TokenSigningConfig


async def test_minted_assertion_is_plugin_specific_not_platform_auth(tmp_path: Path) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = tmp_path / "platform.pem"
    pem.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(issuer="https://helix.test/auth", key_id="platform"),
        plugin_request_signing=PluginRequestSigningConfig(private_key_file=str(pem)),
    )

    async def mint() -> str:
        return await mint_plugin_token(config, name="phoenix", subject="reader", workspace="default", access="read")

    token = await mint()
    claims = jwt.decode(
        token, key.public_key(), algorithms=["RS256"], issuer="https://helix.test/auth", audience="nhx-plugin:phoenix"
    )
    assert jwt.get_unverified_header(token)["typ"] == PLUGIN_TOKEN_TYPE
    assert (claims["sub"], claims["workspace"], claims["access"]) == ("reader", "default", "read")
    assert claims["exp"] - claims["iat"] == 60 and claims["jti"]
    assert token != await mint()
    assert await resolve_bearer_token(config, token) is None


async def test_no_signer_no_assertion() -> None:
    with pytest.raises((RuntimeError, ValueError)):
        await mint_plugin_token(AuthConfig(), name="phoenix", subject="reader", workspace="default", access="read")
