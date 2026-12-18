# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise the platform runner and registered auth routes with no proxy in front."""

import json
import logging
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Request
from fastapi.testclient import TestClient
from nhx.common.auth.headers import TRUSTED_IDENTITY_HEADERS
from nhx.common.auth.workload_tokens import issue_service_workload_access_token
from nhx.common.config import AuthConfig, Configuration
from nhx.common.observability.otel import INTERNAL_REQUEST_HEADER, otel_headers_context
from nhx.core.auth.config import AuthServiceConfig
from nhx.core.auth.service import AuthService
from nhx.platform_runner import server
from nhx.platform_runner.server import create_app
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect


def profile(key_file: Path) -> dict:
    return {
        "enabled": True,
        "direct_bearer_ingress": True,
        "policy_decision_point_base_url": "https://pdp.example",
        "token_signing": {"private_key_file": str(key_file), "issuer": "https://helix.example/apis/auth"},
        "oidc": {"enabled": True, "audience": "helix", "workload": {"client_id": "workload"}},
    }


@pytest.fixture
def direct_config(tmp_path: Path):
    key_file = tmp_path / "signing.pem"
    key_file.write_bytes(
        rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    settings = profile(key_file)
    config = AuthConfig.model_validate(settings)
    Configuration.set_override(config)
    Configuration.set_override(AuthServiceConfig.model_validate(settings))
    try:
        yield config
    finally:
        Configuration.clear_overrides()


@pytest.mark.parametrize(
    "change",
    [
        {"enabled": False},
        {"allow_unsigned_jwt": True},
        {"oidc": {}},
        {
            "token_signing": {"private_key_file": None},
            "oidc": {
                "enabled": True,
                "audience": "helix",
                "workload": {"client_id": "workload", "token_private_key_file": "workload-only.pem"},
                "public_client": {"client_id": "studio", "server_side_sessions": True},
                "server_sessions": {"encryption_key_env_var": "SESSION_KEY"},
            },
        },
    ],
)
def test_direct_profile_rejects_incompatible_auth(tmp_path: Path, change: dict) -> None:
    with pytest.raises(ValidationError, match="direct_bearer_ingress"):
        AuthConfig.model_validate(profile(tmp_path / "key") | change)


def test_direct_boundary_precedes_public_routes_and_never_registers_callout(direct_config):
    app = create_app([AuthService()])
    client = TestClient(app)
    for name in TRUSTED_IDENTITY_HEADERS | {"x-nhx-principal-filters", "x-nhx-principal-roles"}:
        assert client.get("/", headers={name: "test"}).status_code == 400
    for endpoint in ["/apis/auth/ext-authz", "/apis/auth/ext-authz/original/path"]:
        assert client.get(endpoint).status_code == 404
    assert client.get("/apis/auth/discovery").status_code == 200
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/socket"):
            pytest.fail("WebSockets should not reach the app")
    assert exc.value.code == 1008


def test_instrumented_direct_runner_logs_allowed_and_rejected_requests_as_external(direct_config, monkeypatch, caplog):
    serve = Mock()
    monkeypatch.setattr(server, "uvicorn_run", serve)
    monkeypatch.setattr(server, "docker_listener_host", lambda host: None)
    monkeypatch.setattr(server, "preflight_embedded_auth_policy_wasm", lambda config: None)
    server.run_server([AuthService()])
    app = serve.call_args.args[0]
    path = "/studio/log-check"

    @app.get(path)
    async def echo(request: Request):
        return [
            request.headers.get(INTERNAL_REQUEST_HEADER),
            (otel_headers_context.get() or {}).get(INTERNAL_REQUEST_HEADER),
        ]

    client = TestClient(app)
    with caplog.at_level(logging.INFO, logger="nhx.request"):
        assert client.get(path, headers={"X-NHX-Internal": "true"}).json() == [None, None]
        assert client.get(path, headers={"X-NHX-Internal": "true", "X-NHX-Principal-Id": "test"}).status_code == 400
    records = [r for r in caplog.records if r.name == "nhx.request" and getattr(r, "path", None) == path]
    assert [(getattr(r, "status_code"), getattr(r, "internal", False)) for r in records] == [(200, False), (400, False)]


def test_direct_profile_requires_embedded_auth(direct_config):
    with pytest.raises(ValueError, match="embedded auth service"):
        create_app()


@pytest.mark.parametrize("already_started", [True, False], ids=["cli", "lifespan"])
def test_controller_only_runner_keeps_direct_boundary_without_serving_auth(direct_config, already_started):
    controllers = {} if already_started else {"deployments": lambda stop: stop.wait()}
    client = TestClient(create_app(controller_run_funcs=controllers, controllers_started=already_started))
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/live", headers={"x-nhx-principal-id": "test"}).status_code == 400
    assert client.get("/apis/auth/ext-authz").status_code == 404


def test_direct_listener_checks_the_issuer_boundary(direct_config):
    direct_config.oidc.issuer = direct_config.token_signing.issuer
    client = TestClient(create_app([AuthService()]))
    token = issue_service_workload_access_token(direct_config, service_name="models")
    response = client.get("/example", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 500
    assert response.json()["detail"] == "Authentication token issuers are misconfigured"


def test_signed_bearer_still_requires_policy_allow(direct_config):
    def pdp(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/apis/auth/v2/authz/allow"
        inputs = json.loads(request.content)["input"]
        return httpx.Response(200, json={"result": {"allowed": inputs["principal_id"] == "service:models"}})

    app = create_app([AuthService()], http_client=httpx.AsyncClient(transport=httpx.MockTransport(pdp)))

    @app.get("/example")
    async def example(request: Request):
        return {"internal": request.headers.get("x-nhx-internal")}

    client = TestClient(app)
    assert client.get("/example").status_code == 401
    for service, expected in [("jobs", 403), ("models", 200)]:
        token = issue_service_workload_access_token(direct_config, service_name=service)
        response = client.get("/example", headers={"Authorization": f"Bearer {token}", "X-NHX-Internal": "true"})
        assert response.status_code == expected, response.text
        if expected == 200:
            assert response.json() == {"internal": None}
