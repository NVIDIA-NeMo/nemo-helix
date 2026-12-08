# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Behavior checks for managed deployment auth independent of an IdP vendor."""

import json
import os
import re
import ssl
import subprocess
from fnmatch import fnmatchcase
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_deployments_plugin.auth_proxy import build_auth_proxy_container
from nemo_deployments_plugin.entities import ConfigFile, Container, DeploymentConfig, EnvVar, WorkloadIdentitySpec
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.client.auth import AuthError
from nemo_helix_plugin.config import NemoHelixConfig
from nhx.common.auth.workload_proxy.main import _build_server
from pytest_httpserver import HTTPServer

from tests.auth_idp.authentik_live import _ensure_gateway_tls_certificate
from tests.auth_idp.deployment_probe import run as run_probe


@pytest.mark.parametrize(
    "source",
    [
        "plugins/nemo-deployments/src/nemo_deployments_plugin/auth_proxy.py",
        "services/core/auth/src/nhx/core/auth/api/v2/workload_token_exchange.py",
        "packages/nhx_common/src/nhx/common/auth/workload_proxy/main.py",
        "packages/nhx_common/src/nhx/common/config/base.py",
        "packages/nemo_helix_plugin/src/nemo_helix_plugin/auth/workload_identity.py",
        "packages/nemo_helix_plugin/src/nemo_helix_plugin/client/auth_proxy.py",
        "packages/nemo_helix_plugin/src/nemo_helix_plugin/config.py",
        "packages/nemo_helix_ext/src/nemo_helix_ext/auth/workload_exchange.py",
    ],
)
def test_production_auth_changes_select_premerge_regressions(source: str) -> None:
    action = yaml.safe_load(Path(".github/actions/changes/action.yaml").read_text(encoding="utf-8"))
    filter_step = next(step for step in action["runs"]["steps"] if step.get("id") == "filter")
    patterns = yaml.safe_load(filter_step["with"]["filters"])["auth-idp"]
    assert any(fnmatchcase(source, pattern) for pattern in patterns)


@pytest.mark.parametrize("registry,tag", [("registry.example.test/team", "release-123"), ("localhost:5001", "dev")])
def test_compose_sidecar_uses_selected_platform_image(registry: str, tag: str, monkeypatch: pytest.MonkeyPatch) -> None:
    compose_file = Path("contrib/auth/authentik/compose/docker-compose.yml")
    required_envvars = re.findall(r"\$\{(\w+):\?", compose_file.read_text(encoding="utf-8"))
    env = {**os.environ, **dict.fromkeys(required_envvars, "test-placeholder")}
    env.update(IMAGE_REGISTRY=registry, BAKE_TAG=tag)
    rendered = subprocess.run(
        ["docker", "compose", "-f", str(compose_file), "config", "--format", "json"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    platform = json.loads(rendered.stdout)["services"]["nemo"]
    for name, value in platform["environment"].items():
        if name in {"NHX_IMAGE_REGISTRY", "NHX_IMAGE_TAG"}:
            monkeypatch.setenv(name, value)
    platform_config = NemoHelixConfig()
    monkeypatch.setattr("nemo_helix_plugin.jobs.image.get_platform_config", lambda: platform_config)
    monkeypatch.setattr("nemo_deployments_plugin.auth_proxy.platform_auth_enabled", lambda: True)
    sidecar = build_auth_proxy_container(
        DeploymentConfig(name="test", workspace="default"), auth_context=AuthContext(principal_id="user")
    )
    assert sidecar is not None
    assert sidecar.image == platform["image"] == f"{registry}/nhx-api:{tag}"


def test_managed_proxy_discovers_exchanges_and_forwards_through_private_ca(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_gateway_tls_certificate(tmp_path)
    certificate = tmp_path / "tls.crt"
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, tmp_path / "tls.key")
    subject_file = tmp_path / "subject-token"
    subject_file.write_text("workload-proof", encoding="utf-8")
    with HTTPServer(host="127.0.0.1", ssl_context=tls) as upstream:
        base_url = upstream.url_for("").rstrip("/")
        upstream.expect_request("/apis/auth/discovery").respond_with_json(
            {
                "auth_enabled": True,
                "oidc": {
                    "issuer": base_url,
                    "clients": [
                        {
                            "name": "public",
                            "client_id": "custom-cli",
                            "client_authentication": "public",
                            "default": True,
                            "default_scopes": "openid",
                            "bearer_token_source": "access_token",
                            "device_authorization_requires_device_id": False,
                            "device_token_request_includes_scope": True,
                        }
                    ],
                    "workload_token_exchange_enabled": True,
                    "workload_client_id": "custom-workload-client",
                    "workload_token_endpoint": f"{base_url}/exchange",
                },
            }
        )
        upstream.expect_request("/exchange", method="POST").respond_with_json(
            {"access_token": "exchanged-access-token", "token_type": "Bearer", "expires_in": 300}
        )
        upstream.expect_request(
            "/workspace", headers={"Authorization": "Bearer exchanged-access-token"}
        ).respond_with_json({"name": "research"})
        monkeypatch.setattr("nemo_deployments_plugin.auth_proxy.platform_auth_enabled", lambda: True)
        monkeypatch.setattr("nemo_deployments_plugin.auth_proxy._upstream_base_url", lambda **kwargs: base_url)
        config = DeploymentConfig(
            name="test",
            workspace="default",
            workload_identity=WorkloadIdentitySpec(enabled=True),
            containers=[
                Container(
                    name="client",
                    image="client:test",
                    env=[EnvVar(name="NHX_CLIENT_SSL_CERT_FILE", value=str(certificate))],
                )
            ],
            config_files=[ConfigFile(path=str(certificate), content=certificate.read_text(encoding="utf-8"))],
        )
        sidecar = build_auth_proxy_container(config, auth_context=AuthContext(principal_id="creator"))
        assert sidecar is not None
        for name in ("NHX_CLIENT_SSL_CERT_FILE", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
            monkeypatch.delenv(name, raising=False)
        for item in sidecar.env:
            assert item.value is not None
            if item.name != "NHX_CLIENT_SSL_CERT_FILE":
                monkeypatch.setenv(item.name, item.value)
        monkeypatch.delenv("NEMO_BASE_URL", raising=False)
        monkeypatch.setenv("NHX_WORKLOAD_IDENTITY_TOKEN_FILE", str(subject_file))
        # Reproduce the startup failure when the sidecar lacks workload CA trust.
        with pytest.raises(AuthError, match="not enabled by auth discovery"):
            _build_server()
        ca_path = next(item.value for item in sidecar.env if item.name == "NHX_CLIENT_SSL_CERT_FILE")
        assert ca_path is not None
        monkeypatch.setenv("NHX_CLIENT_SSL_CERT_FILE", ca_path)
        *_, server = _build_server()
        assert isinstance(server.config.app, FastAPI)
        with TestClient(server.config.app) as client:
            assert client.get("/healthz").status_code == 200
            response = client.get("/workspace", headers={"Authorization": "Bearer spoofed"})
        assert response.status_code == 200
        assert response.json() == {"name": "research"}
        upstream.check_assertions()


@pytest.mark.parametrize("denied_status", [200, 401, 403])
def test_deployment_probe_requires_creator_scoped_rbac(httpserver: HTTPServer, denied_status: int) -> None:
    secret_name = "probe-secret"
    secret_value = "test-secret-value"
    secret_digest = sha256(secret_value.encode()).hexdigest()
    proxy_url = httpserver.url_for("").rstrip("/")

    httpserver.expect_request("/healthz").respond_with_json({"status": "ok"})
    httpserver.expect_request("/apis/auth/authenticate").respond_with_json(
        {"principal": "service:workload", "on_behalf_of": "creator", "token_kind": "workload_access_token"}
    )
    httpserver.expect_request("/apis/entities/v2/workspaces/allowed").respond_with_json({"name": "allowed"})
    httpserver.expect_request("/apis/entities/v2/workspaces/denied").respond_with_data(status=denied_status)
    if denied_status == 403:
        httpserver.expect_request(
            f"/apis/secrets/v2/workspaces/allowed/secrets/{secret_name}/access"
        ).respond_with_json({"value": secret_value})
        httpserver.expect_request(f"/apis/secrets/v2/workspaces/denied/secrets/{secret_name}/access").respond_with_data(
            status=403
        )
        run_probe(proxy_url, "allowed", "denied", "creator", secret_name, secret_digest)
    else:
        message = "Unbound workspace access succeeded" if denied_status == 200 else "Expected RBAC denial"
        with pytest.raises(AssertionError, match=message):
            run_probe(proxy_url, "allowed", "denied", "creator", secret_name, secret_digest)
    httpserver.check_assertions()
