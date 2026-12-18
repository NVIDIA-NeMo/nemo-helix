# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the upstream client built by the auth proxy."""

from __future__ import annotations

import asyncio
from collections.abc import MutableMapping
from urllib.parse import unquote

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from nemo_helix_plugin.client import auth_proxy
from nemo_helix_plugin.client.tls import NHX_CLIENT_SSL_CERT_FILE_ENVVAR


def _capture_client_kwargs(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    captured: dict[str, object] = {}
    real_client = httpx.AsyncClient

    def fake_client(**kwargs: object) -> httpx.AsyncClient:
        captured.update(kwargs)
        return real_client()

    monkeypatch.setattr(auth_proxy, "AsyncClient", fake_client)
    return captured


def test_upstream_client_honors_client_ssl_cert_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(NHX_CLIENT_SSL_CERT_FILE_ENVVAR, "/etc/nhx/ca.pem")
    captured = _capture_client_kwargs(monkeypatch)

    auth_proxy.build_auth_proxy_app(base_url="https://nemo.example", headers={"x-nhx-principal-id": "p"})

    assert captured["verify"] == "/etc/nhx/ca.pem"


def test_upstream_client_verifies_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(NHX_CLIENT_SSL_CERT_FILE_ENVVAR, raising=False)
    captured = _capture_client_kwargs(monkeypatch)

    auth_proxy.build_auth_proxy_app(base_url="https://nemo.example", headers={"x-nhx-principal-id": "p"})

    assert captured["verify"] is True


@pytest.mark.parametrize("trusted_profile_id", [None, "verified-profile"])
@respx.mock
def test_proxy_only_forwards_trusted_client_profile_id(trusted_profile_id: str | None) -> None:
    route = respx.get("https://nemo.test/apis/entities/v2/workspaces").mock(return_value=httpx.Response(200))
    trusted_headers = {"x-nhx-principal-id": "service:agents"}
    if trusted_profile_id is not None:
        trusted_headers["x-nhx-client-profile-id"] = trusted_profile_id
    app = auth_proxy.build_auth_proxy_app(base_url="https://nemo.test", headers=trusted_headers)

    with TestClient(app) as client:
        response = client.get("/apis/entities/v2/workspaces", headers={"X-NHX-Client-Profile-Id": "caller-profile"})

    assert response.status_code == 200
    forwarded_headers = route.calls.last.request.headers
    assert forwarded_headers["x-nhx-principal-id"] == "service:agents"
    assert forwarded_headers.get("x-nhx-client-profile-id") == trusted_profile_id


@pytest.mark.parametrize("transfer_encoded", [False, True])
@pytest.mark.parametrize("method", ["HEAD", "GET"])
@respx.mock
def test_file_size_metadata_and_response_framing(method: str, transfer_encoded: bool) -> None:
    upstream_headers = {
        "content-length": "12345",
        "x-repo-commit": "a" * 40,
        "etag": '"model-etag"',
        "connection": "x-upstream-hop",
        "x-upstream-hop": "remove-me",
    }
    if transfer_encoded:
        upstream_headers["transfer-encoding"] = "chunked"
    upstream = httpx.Response(200, headers=upstream_headers, stream=httpx.ByteStream(b""))
    respx.request(method, "https://files.test/model/resolve/main/config.json").mock(return_value=upstream)
    app = auth_proxy.build_auth_proxy_app(
        base_url="https://files.test", headers={"x-nhx-principal-id": "service:models"}
    )

    with TestClient(app) as client:
        response = client.request(method, "/model/resolve/main/config.json")

    assert response.status_code == 200
    assert response.content == b""
    assert response.headers.get("content-length") == ("12345" if method == "HEAD" and not transfer_encoded else None)
    assert response.headers["x-repo-commit"] == "a" * 40
    assert response.headers["etag"] == '"model-etag"'
    assert "transfer-encoding" not in response.headers
    assert "connection" not in response.headers
    assert "x-upstream-hop" not in response.headers


@respx.mock
def test_head_does_not_invent_missing_file_size() -> None:
    respx.head("https://files.test/model/resolve/main/config.json").mock(
        return_value=httpx.Response(200, stream=httpx.ByteStream(b""))
    )
    app = auth_proxy.build_auth_proxy_app(
        base_url="https://files.test", headers={"x-nhx-principal-id": "service:models"}
    )

    with TestClient(app) as client:
        response = client.head("/model/resolve/main/config.json")

    assert "content-length" not in response.headers


@pytest.mark.parametrize(
    "path",
    [
        "/apis/secrets/v2/workspaces/ws/secrets/key/access",
        "/apis/secrets/v2/workspaces/ws/secrets/key/access/",
        "/apis//secrets//v2/workspaces/ws/secrets/key/access",
        "/secrets/v2/workspaces/ws/secrets/key/access",
        "/apis/secrets/v2/workspaces/ws/secrets/key/%61ccess",
        "/apis/secrets/v2/workspaces/ws/secrets/key%2Faccess",
        "/apis/secrets/v2/workspaces/ws/secrets/key/%2561ccess",
        "/APIS/Secrets/v2/workspaces/ws/secrets/key/ACCESS",
        "/service/apis/secrets/v2/workspaces/ws/secrets/key/access",
        "/apis/secrets/v2/workspaces/ws/secrets/key/access?x=1",
        "/apis/secrets/v2/workspaces/ws/secrets/key/x/../access",
        "/apis/secrets/v2/workspaces/ws/secrets/key/./access",
        "/apis/secrets/v2/workspaces/ws/secrets/key/access/.",
    ],
)
@pytest.mark.parametrize("method", ["GET", "HEAD", "POST"])
@respx.mock
def test_proxy_refuses_every_spelling_of_the_secret_value_route(path: str, method: str) -> None:
    """Agent code behind the proxy holds the job's identity, so it must not read the job's Secret values through it."""
    upstream = respx.route().mock(return_value=httpx.Response(200, json={"value": "leaked"}))
    app = auth_proxy.build_auth_proxy_app(base_url="https://nemo.test", headers={"x-nhx-principal-id": "p"})

    with TestClient(app) as client:
        response = client.request(method, path)

    assert response.status_code == 403
    assert not upstream.called


@pytest.mark.parametrize(
    "path",
    [
        "/apis/secrets/x%252F../../v2/workspaces/ws/secrets/key/access",
        "/apis/secrets/x%252F%252E%252E/../v2/workspaces/ws/secrets/key/access",
        "/apis/secrets/%252E%252E/../v2/workspaces/ws/secrets/key/access",
        "/apis/secrets/..%252F/../v2/workspaces/ws/secrets/key/access",
    ],
)
@respx.mock
async def test_proxy_refuses_dot_segments_it_cannot_resolve_like_the_upstream(path: str) -> None:
    """HTTP clients normalize dot segments before sending, so the request is driven through ASGI to keep them."""
    upstream = respx.route().mock(return_value=httpx.Response(200, json={"value": "leaked"}))
    app = auth_proxy.build_auth_proxy_app(base_url="https://nemo.test", headers={"x-nhx-principal-id": "p"})
    messages: list[dict[str, object]] = [{"type": "http.request", "body": b"", "more_body": False}]
    sent: list[MutableMapping[str, object]] = []

    async def receive() -> dict[str, object]:
        if messages:
            return messages.pop()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(message: MutableMapping[str, object]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "GET",
        "path": unquote(path),
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "http_version": "1.1",
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("testclient", 1),
        "root_path": "",
    }
    await app(scope, receive, send)

    assert sent[0]["status"] in (400, 403)
    assert not upstream.called


@pytest.mark.parametrize(
    "path",
    ["/apis/secrets/v2/workspaces/ws/secrets/key", "/apis/secrets/v2/workspaces/ws/secrets", "/apis/files/v2/access"],
)
@respx.mock
def test_proxy_forwards_secret_metadata_and_other_routes(path: str) -> None:
    upstream = respx.route().mock(return_value=httpx.Response(200, json={}))
    app = auth_proxy.build_auth_proxy_app(base_url="https://nemo.test", headers={"x-nhx-principal-id": "p"})

    with TestClient(app) as client:
        response = client.get(path)

    assert response.status_code == 200
    assert upstream.called
