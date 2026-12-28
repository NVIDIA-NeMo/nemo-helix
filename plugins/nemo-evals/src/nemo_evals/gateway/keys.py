# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Inference Gateway keys carrying an evals trial's claims, issued for one Harbor trial or one Gym job.

With platform auth on, the key is a Scoped Access Key minted on the submitter's behalf, scoped to inference, with the
claims signed in as the ``evals`` service's attributes, so the gateway's access check holds every call to the claims'
model policy. With auth off, it is an unsigned trial token carrying the same claims.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from nemo_evals.gateway.tokens import TOKEN_LIFETIME_SEC, TrialClaims, unsigned_token
from nemo_helix_plugin.auth.access_keys.client import AsyncAccessKeysClient
from nemo_helix_plugin.auth.access_keys.types import AccessKeyCreateRequest
from nemo_helix_plugin.client.client import AsyncNemoClient

ACCESS_KEY_SCOPE = "inference"
ACCESS_KEY_NAME_MAX_LENGTH = 128
REQUEST_TIMEOUT_SEC = 10.0


@dataclass(frozen=True)
class IssuedKey:
    """A gateway credential, and the ``jti`` to revoke it by; ``None`` for an unsigned token, which has nothing to revoke."""

    token: str
    jti: str | None


async def issue_gateway_key(
    client: AsyncNemoClient,
    claims: TrialClaims,
    *,
    name: str,
    description: str,
    auth_enabled: bool,
) -> IssuedKey:
    """Issue a gateway credential carrying ``claims``, minting a Scoped Access Key when platform auth is on."""
    if not auth_enabled:
        return IssuedKey(token=unsigned_token(claims), jti=None)
    created = (
        await AsyncAccessKeysClient.from_client(client).create_access_key(
            body=AccessKeyCreateRequest(
                name=name[:ACCESS_KEY_NAME_MAX_LENGTH],
                description=description,
                expires_in_seconds=TOKEN_LIFETIME_SEC,
                scope=[ACCESS_KEY_SCOPE],
                service_attributes=claims.service_attributes(),
            )
        )
    ).data()
    return IssuedKey(token=created.token, jti=created.jti)


async def revoke_gateway_key(client: AsyncNemoClient, jti: str) -> None:
    """Revoke the Scoped Access Key ``jti``."""
    async with asyncio.timeout(REQUEST_TIMEOUT_SEC):
        await AsyncAccessKeysClient.from_client(client).revoke_access_key(jti=jti)
