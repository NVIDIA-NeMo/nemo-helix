# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_helix_plugin.deployable_plugins.manifest import parse_manifest
from nhx.common.auth.models import Principal
from nhx.common.auth.token_resolver import ResolvedTokenKind
from nhx.platform_runner.deployable_plugins import gateway

DOC = b"""schema_version: 3
plugin:
  name: phoenix
  title: Phoenix
  components:
    api:
      source: {image: 'repo/phoenix@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'}
      port: 6007
      health: /health
  endpoints:
    - {method: GET, access: read, path: '/v2/workspaces/{workspace}/status', upstream: {component: api, path: '/v1/{workspace}/status'}}
"""


@pytest.mark.parametrize(
    "status,ctype,result",
    [
        (200, "application/json", 200),
        (307, "application/json", 502),
        (200, "text/html", 502),
        (403, "application/json", 403),
    ],
)
def test_only_gateway_identity_and_safe_responses(
    monkeypatch: pytest.MonkeyPatch, status: int, ctype: str, result: int
) -> None:
    obj = SimpleNamespace(
        auth_enabled=True,
        config=SimpleNamespace(allow_unsigned_jwt=False),
        resolved_bearer_token=SimpleNamespace(token_kind=ResolvedTokenKind.OIDC_ACCESS_TOKEN),
        principal=Principal(id="reader"),
    )
    monkeypatch.setattr(gateway, "get_auth_client", lambda _: obj)
    mint = AsyncMock(return_value="gateway-only")
    monkeypatch.setattr(gateway, "mint_plugin_token", mint)
    registry = AsyncMock()
    registry.route.return_value = (parse_manifest(DOC), "http://127.0.0.1:49153")
    app = FastAPI()
    app.include_router(gateway.invocation_router(lambda: registry), prefix="/apis/plugins/v2")
    path = "/apis/plugins/v2/workspaces/default/calls/phoenix/status"
    with TestClient(app) as browser, respx.mock() as mock:
        endpoint = mock.get("http://127.0.0.1:49153/v1/default/status?x=1").mock(
            return_value=httpx.Response(
                status,
                headers={"content-type": ctype, "location": "https://other.test", "set-cookie": "other=x"},
                stream=httpx.ByteStream(b'{"ok":true}'),
            )
        )
        assert browser.get(path + "/undeclared").status_code == 404 and not mock.calls
        response = browser.get(
            path + "?x=1",
            headers={"authorization": "Bearer caller", "cookie": "session=x", "x-nhx-principal-id": "other"},
        )
        assert (
            response.status_code == result
            and "location" not in response.headers
            and "set-cookie" not in response.headers
        )
        assert len(mock.calls) == 1
        sent = endpoint.calls.last.request.headers
        assert (
            sent["authorization"] == "Bearer gateway-only" and "cookie" not in sent and "x-nhx-principal-id" not in sent
        )
        mint.assert_awaited_once_with(obj.config, name="phoenix", subject="reader", workspace="default", access="read")
