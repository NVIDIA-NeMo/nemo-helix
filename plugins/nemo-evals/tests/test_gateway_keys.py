# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Harbor trials and Gym jobs get their gateway credentials from one issuer."""

from __future__ import annotations

import json

import httpx
import pytest
from nemo_evals.gateway.keys import ACCESS_KEY_SCOPE, IssuedKey, issue_gateway_key, revoke_gateway_key
from nemo_evals.gateway.policy import ModelAccess
from nemo_evals.gateway.tokens import TOKEN_LIFETIME_SEC, TrialClaims
from nemo_evals.jobs import utils
from nemo_evals.jobs.utils import loop_local_http_client
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.oidc import decode_jwt_claims

ACCESS_KEYS = "/apis/auth/v2/access-keys"
CLAIMS = TrialClaims(session="s-1", intake_workspace="ws", model_access=ModelAccess.OPEN, models=("ws/m",))


def _client(seen: list[httpx.Request]) -> AsyncNemoClient:
    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "jti": "ak_1",
                    "principal": "user@example.com",
                    "status": "ACTIVE",
                    "issuer": "nemo",
                    "audiences": ["nemo"],
                    "scope": ["inference"],
                    "created_at": "2026-10-26T12:00:00Z",
                    "token": "minted-token",
                    "token_type": "Bearer",
                },
            )
        return httpx.Response(200, json={"jti": "ak_1", "revoked": True})

    return AsyncNemoClient(
        base_url="http://platform.test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(answer))
    )


async def test_with_auth_off_the_credential_is_an_unsigned_token_with_nothing_to_revoke() -> None:
    seen: list[httpx.Request] = []

    key = await issue_gateway_key(_client(seen), CLAIMS, name="n", description="d", auth_enabled=False)

    assert key.jti is None
    assert TrialClaims.from_token_claims(decode_jwt_claims(key.token)) == CLAIMS
    assert seen == []


async def test_with_auth_on_the_credential_is_a_scoped_key_carrying_the_claims() -> None:
    seen: list[httpx.Request] = []

    key = await issue_gateway_key(_client(seen), CLAIMS, name="n" * 200, description="d", auth_enabled=True)

    assert key == IssuedKey(token="minted-token", jti="ak_1")
    body = json.loads(seen[0].content)
    assert len(body["name"]) == 128
    assert body["scope"] == [ACCESS_KEY_SCOPE]
    assert body["expires_in_seconds"] == TOKEN_LIFETIME_SEC
    assert body["service_attributes"] == CLAIMS.service_attributes()


async def test_revoking_deletes_the_key_by_its_jti() -> None:
    seen: list[httpx.Request] = []

    await revoke_gateway_key(_client(seen), "ak_1")

    assert [(r.method, r.url.path) for r in seen] == [("DELETE", f"{ACCESS_KEYS}/ak_1")]


def test_a_loop_local_client_keeps_the_clients_hooks_and_platform_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    async def hook(request: httpx.Request) -> None: ...

    built: list[dict[str, object]] = []
    monkeypatch.setattr(utils, "client_verify_from_env", lambda: "/etc/platform-ca.pem")
    monkeypatch.setattr(utils, "AsyncClient", lambda **kwargs: built.append(kwargs))
    source = AsyncNemoClient(
        base_url="http://platform.test",
        http_client=httpx.AsyncClient(timeout=30.0, event_hooks={"request": [hook]}),
    )

    loop_local_http_client(source)
    loop_local_http_client(source, timeout=10.0)

    assert built == [
        {
            "timeout": httpx.Timeout(30.0),
            "verify": "/etc/platform-ca.pem",
            "event_hooks": {"request": [hook], "response": []},
        },
        {"timeout": 10.0, "verify": "/etc/platform-ca.pem", "event_hooks": {"request": [hook], "response": []}},
    ]
