# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from urllib.parse import parse_qs

import httpx
import pytest
from nemo_helix_plugin.auth.client import AsyncAuthenticationClient, AuthenticationClient
from nemo_helix_plugin.auth.types import WorkloadExchangeSettings
from nemo_helix_plugin.client.auth import StaticToken
from nemo_helix_plugin.client.constants import JWT_WORKLOAD_SUBJECT_TOKEN_TYPE
from nemo_helix_plugin.client.errors import AuthenticationError
from nemo_helix_plugin.client.oidc import WorkloadTokenExchangeError

BASE = "http://127.0.0.1:8000"
AUTH_RESPONSE = {
    "principal": "alice@example.com",
    "email": "alice@example.com",
    "groups": ["engineering"],
    "scopes": ["read"],
    "jti": "token-id",
    "token_kind": "oidc_access_token",
    "on_behalf_of": None,
    "on_behalf_of_email": None,
    "on_behalf_of_groups": [],
}


def test_sync_authentication_client_dispatches_get_with_auth_header() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=AUTH_RESPONSE, request=request)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = AuthenticationClient(base_url=BASE, auth="tok", http_client=http_client)

    result = client.authenticate_bearer_token_get().data()

    assert result.principal == "alice@example.com"
    assert result.token_kind == "oidc_access_token"
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/apis/auth/authenticate"
    assert seen[0].headers["Authorization"] == "Bearer tok"


@pytest.mark.asyncio
async def test_async_authentication_client_dispatches_post_with_auth_header() -> None:
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=AUTH_RESPONSE, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = AsyncAuthenticationClient(base_url=BASE, auth=StaticToken("tok"), http_client=http_client)

        response = await client.authenticate_bearer_token_post()

    result = response.data()
    assert result.principal == "alice@example.com"
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/apis/auth/authenticate"
    assert seen[0].headers["Authorization"] == "Bearer tok"


def test_authentication_client_raises_status_specific_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Invalid bearer token"}, request=request)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = AuthenticationClient(base_url=BASE, auth="tok", http_client=http_client)

    with pytest.raises(AuthenticationError, match="Invalid bearer token"):
        client.authenticate_bearer_token_get()


@pytest.mark.asyncio
async def test_workload_discovery_does_not_send_caller_credentials() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert str(request.url) == f"{BASE}/apis/auth/discovery"
        assert not {"authorization", "cookie", "x-nhx-principal-id"}.intersection(request.headers)
        return httpx.Response(
            200,
            json={
                "oidc": {
                    "workload_token_exchange_enabled": True,
                    "workload_client_id": "workload",
                    "workload_token_endpoint": "https://advertised.example/custom/token",
                }
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), auth=("user", "pass"), cookies={"session": "cookie"}
    ) as http_client:
        client = AsyncAuthenticationClient(
            base_url=BASE,
            http_client=http_client,
            auth=StaticToken("tok"),
            default_headers={"x-nhx-principal-id": "user"},
        )
        settings = await client.discover_workload_exchange()

    assert settings is not None
    assert settings.client_id == "workload"
    assert settings.token_path == "/custom/token"


@pytest.mark.asyncio
async def test_exchange_sends_only_the_form_to_the_configured_origin() -> None:
    settings = WorkloadExchangeSettings.model_validate(
        {"workload_client_id": "workload", "workload_token_endpoint": "https://other.example/custom/token?unused=1"}
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == f"{BASE}/custom/token"
        assert not {"authorization", "x-nhx-principal-id", "cookie"}.intersection(request.headers)
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        form = parse_qs(request.content.decode())
        assert form["subject_token"] == ["a+b&c"]
        assert form["subject_token_type"] == [JWT_WORKLOAD_SUBJECT_TOKEN_TYPE]
        assert request.extensions["timeout"]["read"] == 15
        return httpx.Response(200, json={"access_token": "issued-token", "expires_in": 300})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        auth=("user", "pass"),
        headers={"Authorization": "Bearer other", "x-nhx-principal-id": "user"},
        cookies={"session": "cookie"},
    ) as http_client:
        client = AsyncAuthenticationClient(base_url=BASE, auth=StaticToken("tok"), http_client=http_client, timeout=15)
        token = await client.exchange_token(
            settings, subject_token="a+b&c", subject_token_type=JWT_WORKLOAD_SUBJECT_TOKEN_TYPE
        )

    assert token.access_token == "issued-token"
    assert token.expires_in == 300
    assert "issued-token" not in repr(token)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin", "destination"),
    [("https://helix.example", "https://other.example"), ("http://helix.example", "http://helix.example")],
)
async def test_exchange_refuses_routing_proofs_off_origin_or_to_remote_http(origin: str, destination: str) -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("The transport must not receive this proof")

    settings = WorkloadExchangeSettings.model_validate(
        {"workload_client_id": "workload", "workload_token_endpoint": "/apis/auth/token"}
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as http_client:
        client = AsyncAuthenticationClient(
            base_url=origin, http_client=http_client, url_resolver=lambda url: url.replace(origin, destination)
        )
        with pytest.raises(WorkloadTokenExchangeError):
            await client.exchange_token(
                settings, subject_token="proof", subject_token_type=JWT_WORKLOAD_SUBJECT_TOKEN_TYPE
            )
