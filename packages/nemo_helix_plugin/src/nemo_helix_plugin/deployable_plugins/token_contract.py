# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wire contract for gateway-to-component credentials (not Helix API credentials)."""

PLUGIN_TOKEN_TYPE = "nhx-plugin-request+jwt"
PLUGIN_TOKEN_TTL = 60
PLUGIN_KEY_ID_ENV = "NHX_PLUGIN_KEY_ID"
PLUGIN_JWKS_PATH = "/apis/auth/plugin-jwks"
PLUGIN_AUDIENCE_ENV = "NHX_PLUGIN_AUDIENCE"
PLUGIN_ISSUER_ENV = "NHX_PLUGIN_ISSUER"
PLUGIN_JWKS_ENV = "NHX_PLUGIN_JWKS_URL"


def plugin_audience(name: str) -> str:
    return f"nhx-plugin:{name}"
