# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""One platform app, two server-owned local sockets, different auth policies."""

import asyncio
import ipaddress
import json
import logging
import socket
import ssl
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import httpx
import jwt
import pytest
import respx
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Request
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from nhx.common.auth.workload_tokens import issue_service_workload_access_token_async
from nhx.common.config import AuthConfig, Configuration
from nhx.core.auth.config import AuthServiceConfig
from nhx.core.auth.service import AuthService
from nhx.platform_runner import server as runner
from nhx.platform_runner.server import create_app
from pydantic import ValidationError


def profile(http: int = 8080, https: int = 8443) -> dict:
    return {
        "enabled": True,
        "listener_ports": {"http": http, "https": https},
        "oidc": {"enabled": True, "audience": "helix"},
        "policy_decision_point_base_url": "https://pdp.example",
    }


@pytest.fixture(autouse=True)
def clear_overrides():
    yield
    Configuration.clear_overrides()


def configure(settings: dict) -> AuthConfig:
    auth = AuthConfig.model_validate(settings)
    Configuration.set_override(auth)
    Configuration.set_override(AuthServiceConfig.model_validate(settings))
    return auth


@pytest.mark.parametrize(
    "override",
    [
        {"listener_ports": {"http": 8080, "https": 8080}},
        {"listener_ports": {"http": 0, "https": 8443}},
        {"enabled": False},
        {"allow_unsigned_jwt": True},
        {"oidc": {}},
    ],
)
def test_refuse_ambiguous_or_unsigned_split_profile(override):
    with pytest.raises(ValidationError):
        configure(profile() | override)


def pdp(req: httpx.Request) -> httpx.Response:
    principal = json.loads(req.content)["input"]["principal_id"]
    return httpx.Response(200, json={"result": {"allowed": principal in {"test-user", "service:models"}}})


def app_with_route(policy):
    app = create_app([AuthService()], http_client=policy)

    @app.get("/apis/example")
    def example(request: Request):
        return {"cookie": request.headers.get("cookie"), "internal": request.headers.get("x-nhx-internal")}

    return app


def test_legacy_http_policy_is_not_enabled_on_other_sockets():
    configure(profile())
    app = app_with_route(httpx.AsyncClient(transport=httpx.MockTransport(pdp)))
    legacy = TestClient(app, base_url="http://localhost:8080")
    assert legacy.get("/apis/example", headers={"X-NHX-Principal-Id": "test-user"}).status_code == 200
    unknown = TestClient(app, base_url="http://localhost:8081")
    assert unknown.get("/health/live").status_code == 403


def test_tls_route_surface_and_credentials():
    configure(profile())
    client = TestClient(create_app([AuthService()]), base_url="https://localhost:8443")
    assert client.get("/health/live").status_code == 200
    assert client.get("/apis/auth/discovery").status_code == 200
    for endpoint in ["/apis/auth/ext-authz", "/apis/auth/ext-authz/original", "/apis/auth/v2/session", "/studio"]:
        assert client.get(endpoint).status_code == 404
    for headers in [
        {},
        {"Cookie": "nhx_session=test"},
        {"X-Api-Key": "example"},
        {"Authorization": "Basic test"},
        [("Authorization", "Bearer one"), ("Authorization", "Bearer two")],
    ]:
        assert client.get("/apis/example", headers=headers).status_code == 401
    for name in ["X-NHX-Actor-Account-Id", "X-NHX-Future-Identity", "X_NHX_Subject_Id"]:
        assert client.get("/health/live", headers={name: "test"}).status_code == 400


def test_runner_logs_internal_port_as_external_even_on_rejection(monkeypatch, caplog):
    configure(profile())
    serve = Mock()
    monkeypatch.setattr(runner, "uvicorn_run", serve)
    monkeypatch.setattr(runner, "docker_listener_host", lambda host: None)
    monkeypatch.setattr(runner, "preflight_embedded_auth_policy_wasm", lambda config: None)
    runner.run_server([AuthService()])
    app = serve.call_args.args[0]
    path = "/apis/auth/discovery"
    client = TestClient(app, base_url="https://localhost:8443")
    with caplog.at_level(logging.INFO, logger="nhx.request"):
        assert client.get(path, headers={"X-NHX-Internal": "true"}).status_code == 200
        assert client.get(path, headers={"X-NHX-Internal": "true", "X-NHX-Actor-Aliases": "test"}).status_code == 400
    logged = [
        record for record in caplog.records if record.name == "nhx.request" and getattr(record, "path", None) == path
    ]
    assert [(getattr(record, "status_code"), getattr(record, "internal", False)) for record in logged] == [
        (200, False),
        (400, False),
    ]


def test_internal_api_accepts_only_configured_idp_audience():
    settings = profile()
    issuer = "https://idp.example"
    jwks = f"{issuer}/keys"
    settings["oidc"].update(issuer=issuer, jwks_uri=jwks)
    configure(settings)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True) | {"kid": "test", "alg": "RS256"}
    now = datetime.now(UTC)
    client = TestClient(
        app_with_route(httpx.AsyncClient(transport=httpx.MockTransport(pdp))), base_url="https://localhost:8443"
    )
    with respx.mock(assert_all_mocked=False) as provider:
        provider.get(jwks).respond(200, json={"keys": [public]})
        for audience, expected in [("helix", 200), ("other-client", 401)]:
            token = jwt.encode(
                {"sub": "test-user", "iss": issuer, "aud": audience, "iat": now, "exp": now + timedelta(minutes=1)},
                key,
                algorithm="RS256",
                headers={"kid": "test", "typ": "at+jwt"},
            )
            response = client.get("/apis/example", headers={"Authorization": f"Bearer {token}"})
            assert response.status_code == expected, response.text


def cert_files(tmp: Path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    pem = tmp / "tls.crt"
    private = tmp / "tls.key"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return pem, private


@asynccontextmanager
async def listen(app, sock, **tls):
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error", **tls))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    await task
                await asyncio.sleep(0.01)
        yield
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)


@pytest.mark.asyncio
async def test_real_tls_socket_validates_bearer_and_pdp_independent_of_forwarding_metadata(tmp_path):
    cert, key = cert_files(tmp_path)
    signing_key = tmp_path / "signing.pem"
    signing_key.write_bytes(
        rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    with socket.socket() as http_sock, socket.socket() as tls_sock:
        for s in (http_sock, tls_sock):
            s.bind(("127.0.0.1", 0))
            s.listen()
        http_port = http_sock.getsockname()[1]
        tls_port = tls_sock.getsockname()[1]
        settings = profile(http_port, tls_port)
        settings["token_signing"] = {"issuer": "https://helix.example/apis/auth", "private_key_file": str(signing_key)}
        settings["oidc"]["workload"] = {"client_id": "workload"}
        auth = configure(settings)
        async with httpx.AsyncClient(transport=httpx.MockTransport(pdp)) as policy:
            app = app_with_route(policy)
            async with (
                listen(app, http_sock),
                listen(app, tls_sock, ssl_certfile=str(cert), ssl_keyfile=str(key)),
                httpx.AsyncClient(verify=ssl.create_default_context(cafile=str(cert)), trust_env=False) as client,
            ):
                # The trusted proxy's scheme rewrite need not agree with the socket's protocol.
                metadata = {"X-Forwarded-Proto": "http", "Host": f"localhost:{http_port}"}
                uri = f"https://127.0.0.1:{tls_port}/apis/example"
                assert (await client.get(uri, headers=metadata)).status_code == 401
                assert (
                    await client.get(
                        f"http://127.0.0.1:{http_port}/health/live",
                        headers={"X-NHX-Principal-Id": "test", "X-Forwarded-Proto": "https"},
                    )
                ).status_code == 200
                assert (await client.get(uri, headers={"Authorization": "Bearer invalid"})).status_code == 401
                for service, expected in [("jobs", 403), ("models", 200)]:
                    token = await issue_service_workload_access_token_async(auth, service_name=service)
                    r = await client.get(
                        uri,
                        headers={
                            **metadata,
                            "Authorization": f"Bearer {token}",
                            "Cookie": "nhx_session=unused",
                            "X-NHX-Internal": "true",
                        },
                    )
                    assert r.status_code == expected, r.text
                    if expected == 200:
                        assert r.json() == {"cookie": None, "internal": None}
