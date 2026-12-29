# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import respx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from nemo_helix_plugin.deployable_plugins.management import ManifestSource
from nhx.common.auth.client import AuthClient
from nhx.common.auth.models import Principal
from nhx.common.auth.token_resolver import ResolvedTokenKind
from nhx.platform_runner.deployable_plugins import publisher, service
from nhx.platform_runner.deployable_plugins.registry import ConsentMismatch, InstallationRegistry

URL = "https://publisher.test/plugin.yaml"
DOCUMENT = b"""schema_version: 3
plugin:
  name: phoenix
  title: Phoenix
  components:
    api:
      source: {image: 'example/phoenix@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'}
      port: 6007
      health: /health
      env: [{name: MODE, value: private-literal}]
"""


@pytest.fixture
def management(monkeypatch: pytest.MonkeyPatch):
    auth = Mock(spec=AuthClient)
    auth.auth_enabled = True
    auth.config = SimpleNamespace(allow_unsigned_jwt=False, oidc=SimpleNamespace(workload=object()))
    auth.principal = Principal(id="admin@example.test")
    auth.resolved_bearer_token = SimpleNamespace(
        token_kind=ResolvedTokenKind.OIDC_ACCESS_TOKEN, claims=SimpleNamespace(actor=None)
    )
    auth.has_role = AsyncMock(return_value=True)
    monkeypatch.setattr(service, "get_auth_client", lambda request: auth)
    fetch = AsyncMock(return_value=DOCUMENT)
    monkeypatch.setattr(service, "fetch_manifest", fetch)
    registry = AsyncMock(spec=InstallationRegistry)
    app = FastAPI()
    app.include_router(service.router, prefix="/apis/plugins/v2")
    app.dependency_overrides[service.get_registry] = lambda: registry
    with TestClient(app) as client:
        yield client, auth, fetch, registry


@pytest.mark.parametrize(
    "case",
    ["auth-off", "trusted-header", "access-key", "service", "delegated", "unsigned", "not-admin", "cross-origin"],
)
def test_admin_gate_runs_before_fetch_or_store(management, case: str) -> None:
    client, auth, fetch, registry = management
    headers = {}
    if case == "auth-off":
        auth.auth_enabled = False
    if case == "trusted-header":
        auth.resolved_bearer_token = None
    if case == "access-key":
        auth.resolved_bearer_token = SimpleNamespace(token_kind=ResolvedTokenKind.ACCESS_KEY)
    if case == "service":
        auth.principal = Principal(id="service:plugins")
    if case == "delegated":
        auth.principal.on_behalf_of = "other"
    if case == "unsigned":
        auth.config.allow_unsigned_jwt = True
    if case == "not-admin":
        auth.has_role.return_value = False
    if case == "cross-origin":
        headers = {"origin": "https://other.test"}
    assert client.post("/apis/plugins/v2/preview", json={"url": URL}, headers=headers).status_code == 403
    assert client.delete("/apis/plugins/v2/installations/phoenix", headers=headers).status_code == 403
    fetch.assert_not_awaited()
    registry.remove.assert_not_awaited()


def test_install_refetches_and_uses_the_authenticated_approver(management) -> None:
    client, auth, fetch, registry = management
    source = {"url": URL}
    preview = client.post("/apis/plugins/v2/preview", json=source)
    assert preview.status_code == 200 and "private-literal" not in preview.text
    digest = preview.json()["manifest_sha256"]
    base = {**source, "manifest_sha256": digest}
    assert client.post("/apis/plugins/v2/installations", json=base | {"consent": False}).status_code == 422
    assert (
        client.post("/apis/plugins/v2/installations", json=base | {"consent": True, "approved_by": "other"}).status_code
        == 422
    )
    assert fetch.await_count == 1
    fetch.return_value = DOCUMENT.replace(b"private-literal", b"changed-private")
    registry.register.side_effect = ConsentMismatch("changed")
    assert client.post("/apis/plugins/v2/installations", json=base | {"consent": True}).status_code == 409
    registry.register.assert_awaited_once_with(
        fetch.return_value, approved_sha256=digest, approved_by=auth.principal.id, deploy=False
    )
    assert fetch.await_count == 2


@pytest.mark.parametrize(
    "status,headers,body,expected",
    [
        (302, {"Location": "https://other.test/x"}, b"", 502),
        (200, {"Content-Encoding": "gzip"}, b"x", 502),
        (200, {}, b"x" * (publisher.MAX_MANIFEST_BYTES + 1), 413),
    ],
)
async def test_download_is_bounded_and_does_not_follow_redirects(
    monkeypatch: pytest.MonkeyPatch, status: int, headers: dict, body: bytes, expected: int
) -> None:
    monkeypatch.setattr(
        publisher.PluginsConfig, "get", lambda: publisher.PluginsConfig(manifest_origins=["https://publisher.test"])
    )
    with respx.mock() as mock:
        route = mock.get(URL).mock(return_value=httpx.Response(status, headers=headers, stream=httpx.ByteStream(body)))
        with pytest.raises(HTTPException) as error:
            await publisher.fetch_manifest(ManifestSource(url=URL))
        assert error.value.status_code == expected and len(mock.calls) == 1
        assert not {"authorization", "cookie", "x-nhx-principal-id"}.intersection(route.calls.last.request.headers)


async def test_publisher_allowlist_matches_exact_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        publisher.PluginsConfig, "get", lambda: publisher.PluginsConfig(manifest_origins=["https://publisher.test:444"])
    )
    with respx.mock() as mock, pytest.raises(HTTPException) as denied:
        await publisher.fetch_manifest(ManifestSource(url=URL))
    assert denied.value.status_code == 403 and not mock.calls
