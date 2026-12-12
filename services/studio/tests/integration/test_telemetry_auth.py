# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import httpx
import pytest
from fastapi.testclient import TestClient
from nhx.studio.config import StudioConfig
from nhx.studio.service import StudioService
from nhx.testing.client import create_test_client


def test_telemetry_requires_a_principal_even_for_allowed_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[httpx.Request] = []

    def collect(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    origin = "https://studio.example"
    config = StudioConfig(
        telemetry_enabled=True, otel={"collector_url": "http://collector", "allowed_origins": [origin]}
    )
    collector = httpx.AsyncClient(transport=httpx.MockTransport(collect))
    monkeypatch.setattr("nhx.studio.service.shared_async_http_client", lambda: collector)
    with create_test_client(
        StudioService, client_type=TestClient, auth_enabled=True, service_configs={StudioService: config}
    ) as client:
        url = "/apis/studio/v2/telemetry/v1/logs"
        assert client.post(url, headers={"Origin": origin}).status_code == 401
        assert not requests
        assert client.post(url, headers={"Origin": origin, "X-NHX-Principal-Id": "user@example.com"}).status_code == 200
        assert [str(request.url) for request in requests] == ["http://collector/v1/logs"]
