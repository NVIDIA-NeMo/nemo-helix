# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.community_plugins.assets import AssetStore
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting, review_manifest
from nemo_helix_plugin.community_plugins.registry import RegistryStore
from nemo_helix_plugin.dependencies import get_nemo_client
from nemo_helix_plugin.deployments.client import AsyncDeploymentsClient
from nhx.common.auth.client import AuthClient
from nhx.common.auth.models import Principal
from nhx.common.auth.token_resolver import resolve_bearer_token
from nhx.common.config import AuthConfig, HelixConfig
from nhx.common.config.base import TokenSigningConfig
from nhx.platform_runner.community_plugins import gateway, registration, runtime
from nhx.platform_runner.community_plugins.image_lifecycle import ComponentObservation
from nhx.platform_runner.community_plugins.registration import PluginInstallation


@pytest.fixture
def installed() -> PluginInstallation:
    snapshot = DeploymentManifest[EnvSetting].model_validate(
        {
            "schema_version": 2,
            "plugin": {
                "name": "demo",
                "title": "Demo",
                "endpoints": [
                    {
                        "method": "GET",
                        "access": "read",
                        "path": "/v2/workspaces/{workspace}/status",
                        "upstream": {"component": "api", "path": "/status/{workspace}"},
                    }
                ],
                "components": {
                    "api": {
                        "port": 8000,
                        "health": "/health",
                        "source": {"image": "example/demo@sha256:" + "a" * 64},
                        "env": [{"name": "MODE", "value": "private-literal"}],
                    }
                },
            },
        }
    )
    result = PluginInstallation(
        name="demo",
        workspace="system",
        snapshot=snapshot,
        consent_sha256=review_manifest(snapshot)[1],
        approved_by="admin",
        phase="ready",
    )
    result.resources = result.resources.model_copy(update={"deployment_id": "dep-id"})
    return result


@pytest.mark.parametrize("valid", [True, False])
async def test_component_bundle_is_a_readiness_gate(
    installed: PluginInstallation, valid: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = installed.snapshot.model_dump(mode="json", by_alias=True)
    script = b"export const Root = () => null;"
    doc["plugin"]["bundle"] = {
        "component": "api",
        "path": "/index.js",
        "sha256": hashlib.sha256(script).hexdigest(),
        "sidecar": {"contractVersion": "1", "specifiers": [], "builtAgainst": {}},
    }
    snapshot = DeploymentManifest[EnvSetting].model_validate(doc)
    record = PluginInstallation(
        name="demo",
        workspace="system",
        snapshot=snapshot,
        consent_sha256=review_manifest(snapshot)[1],
        approved_by="admin",
        phase="deploying",
        resources=installed.resources,
    )
    monkeypatch.setattr(runtime, "check_executor", lambda: None)
    monkeypatch.setattr(runtime, "live_base", AsyncMock(return_value="http://localhost:31000"))
    monkeypatch.setattr(
        registration,
        "reconcile_image_api",
        AsyncMock(return_value=ComponentObservation(resources=record.resources, phase="ready")),
    )
    download = AsyncMock(return_value=script if valid else b"different")
    service = runtime.CommunityRuntime(AssetStore(RegistryStore(tmp_path / "unused")), download)
    entities = AsyncMock()
    entities.get.return_value = record.model_copy(deep=True)
    await service._advance(entities, AsyncMock(), record)
    saved = entities.update.await_args.args[0]
    assert saved.phase == ("ready" if valid else "failed")
    assert saved.allows_traffic == valid
    assert bool(runtime.public_registration(saved).bundle_url) == valid
    download.assert_awaited_once_with("http://localhost:31000/index.js", runtime.MAX_BUNDLE_BYTES)


@pytest.mark.parametrize("auth_enabled", [True, False])
async def test_gateway_replaces_caller_credentials_per_component_request(
    installed: PluginInstallation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_enabled: bool
) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path = tmp_path / "private.pem"
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    auth = AuthConfig(
        enabled=auth_enabled,
        token_signing=TokenSigningConfig(issuer="test-helix", key_id="test-key", private_key_file=str(key_path)),
    )
    monkeypatch.setattr(gateway, "get_auth_client", lambda _: AuthClient(config=auth, principal=Principal(id="alice")))
    svc = gateway.ExternalPluginsService()
    assert svc.runtime is not None
    monkeypatch.setattr(svc.runtime, "lookup", AsyncMock(return_value=(installed, "http://localhost:32100")))
    tokens = []

    def upstream(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "http://localhost:32100/status/alpha"
        assert "cookie" not in req.headers and "x-nhx-principal-id" not in req.headers
        tokens.append(req.headers["authorization"].removeprefix("Bearer "))
        return httpx.Response(200, json={"ok": True})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http,
        AsyncNemoClient(base_url="http://unused") as client,
    ):
        svc.http_client = http
        app = FastAPI()
        app.dependency_overrides[get_nemo_client] = lambda: client
        app.include_router(svc.get_routers()[0].router, prefix="/apis/plugins")
        with TestClient(app) as browser:
            for _ in range(2):
                assert (
                    browser.get(
                        "/apis/plugins/demo/v2/workspaces/alpha/status",
                        headers={
                            "Authorization": "Bearer original",
                            "Cookie": "session=private",
                            "X-NHX-Principal-Id": "not-alice",
                        },
                    ).status_code
                    == 200
                )
            key_path.unlink()
            assert browser.get("/apis/plugins/demo/v2/workspaces/alpha/status").status_code == 503
    assert len(tokens) == 2
    ids = set()
    for token in tokens:
        header = jwt.get_unverified_header(token)
        assert header == {"typ": "nhx-plugin-request+jwt", "alg": "RS256", "kid": "test-key"}
        claims = jwt.decode(
            token, key.public_key(), algorithms=["RS256"], issuer="test-helix", audience="nhx-plugin:demo"
        )
        assert claims["sub"] == ("alice" if auth_enabled else "local-anonymous")
        assert (claims["workspace"], claims["access"], claims["exp"] - claims["iat"]) == ("alpha", "read", 60)
        assert await resolve_bearer_token(auth, token) is None
        ids.add(claims["jti"])
    assert len(ids) == 2


async def test_install_checks_signer_and_matching_public_jwks_before_persisting(
    installed: PluginInstallation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pem = tmp_path / "platform.pem"
    config = AuthConfig(enabled=False, token_signing=TokenSigningConfig(private_key_file=str(pem)))
    monkeypatch.setattr(runtime, "get_auth_config", lambda: config)
    monkeypatch.setattr(runtime, "check_executor", lambda: None)
    monkeypatch.setattr(
        runtime, "get_platform_config", lambda: HelixConfig(plugin_gateway_origin="https://gateway.svc")
    )
    download = AsyncMock(return_value=b'{"keys":[]}')
    service = runtime.CommunityRuntime(AssetStore(RegistryStore(tmp_path / "unused")), download)
    with pytest.raises(HTTPException, match="RSA signing key") as missing:
        await service.install(installed.snapshot, installed.consent_sha256, "admin")
    assert missing.value.status_code == 503
    download.assert_not_awaited()
    pem.write_bytes(
        rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    with pytest.raises(HTTPException, match="does not advertise"):
        await service.install(installed.snapshot, installed.consent_sha256, "admin")
    download.side_effect = HTTPException(502, "not found")
    with pytest.raises(HTTPException, match="start the Auth service"):
        await service.install(installed.snapshot, installed.consent_sha256, "admin")
    download.side_effect = None
    signer = await runtime.get_platform_signing_key(config)
    download.return_value = json.dumps({"keys": [signer.public_jwk]}).encode()
    await service._check_plugin_signer()
    download.assert_awaited_with("https://gateway.svc/apis/auth/jwks", 65536)


@pytest.mark.parametrize(
    "change",
    [
        "ok",
        "wrong-id",
        "wrong-namespace",
        "wrong-port",
        "plaintext",
        "other-host",
        "missing-executor",
        "external-cluster",
        "no-opt-in",
        "no-auth",
    ],
)
async def test_cross_pod_route_uses_only_registered_tls_service(installed, monkeypatch, change):
    from nemo_deployments_plugin.backends.labels import k8s_deployment_resource_name
    from nemo_deployments_plugin.config import DeploymentsConfig

    ns = "plugin-workloads"
    platform = HelixConfig(
        plugin_gateway_origin="https://helix-gateway.helix.svc",
        managed_plugin_namespace=None if change == "no-opt-in" else ns,
    )
    auth = AuthConfig.model_validate(
        {
            "enabled": True,
            "direct_bearer_ingress": True,
            "oidc": {"enabled": True, "audience": "helix", "workload": {"client_id": "workload"}},
            "token_signing": {"private_key_file": "mounted.pem"},
        }
    )
    monkeypatch.setattr(runtime, "get_auth_config", lambda: AuthConfig(enabled=False) if change == "no-auth" else auth)
    monkeypatch.setattr(runtime, "get_platform_config", lambda: platform)
    config = DeploymentsConfig(
        default_executor="pods",
        executors=[
            {
                "name": "pods",
                "backend": "k8s",
                "config": {
                    "default_namespace": ns,
                    "kubeconfig_path": "remote" if change == "external-cluster" else None,
                },
            }
        ],
    )
    monkeypatch.setattr(DeploymentsConfig, "get", lambda: config)
    installed.authenticated_workload = True
    installed.invocation_callbacks = True
    name = "plugin-demo-api"
    host = k8s_deployment_resource_name("system", name)
    expected = f"https://{host}.{ns}.svc.cluster.local:8000"
    endpoint = SimpleNamespace(
        name="https",
        protocol="https",
        url={
            "wrong-namespace": expected.replace(ns, "other"),
            "wrong-port": expected.replace(":8000", ":8443"),
            "plaintext": expected.replace("https:", "http:"),
            "other-host": "https://other.example:8000",
        }.get(change, expected),
    )
    dep = SimpleNamespace(
        id="other" if change == "wrong-id" else "dep-id",
        name=name,
        workspace="system",
        deployment_config=name,
        executor=None if change == "missing-executor" else "pods",
        endpoints=[endpoint],
        status="READY",
        desired_state="READY",
    )
    client = AsyncMock(spec=AsyncDeploymentsClient)
    client.get_deployment.return_value = SimpleNamespace(data=lambda: dep)
    if change == "ok":
        assert await runtime.live_base(installed, client) == expected
        with pytest.raises(HTTPException, match="installation currently requires a Docker executor"):
            runtime.check_executor("pods")
    else:
        with pytest.raises(HTTPException):
            await runtime.live_base(installed, client)


def test_management_view_does_not_expose_private_registration(installed: PluginInstallation) -> None:
    public = runtime.public_registration(installed).model_dump_json()
    assert "MODE" in public and installed.consent_sha256 in public
    for private in ("private-literal", "installation_id", "approved_by", "dep-id"):
        assert private not in public


@pytest.mark.parametrize(
    "change",
    [
        {"id": "unrelated"},
        {"desired_state": "STOPPED"},
        {"status": "STARTING"},
        {"deployment_config": "other"},
        {"endpoints": []},
        {"endpoints": [{"name": "port", "url": "http://10.0.0.1:32000"}]},
    ],
)
async def test_routing_rejects_stale_or_unexpected_endpoints(
    installed: PluginInstallation, change: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "check_executor", lambda executor, *, routing: None)
    dep = {
        "id": "dep-id",
        "workspace": "system",
        "name": "plugin-demo-api",
        "deployment_config": "plugin-demo-api",
        "desired_state": "READY",
        "status": "READY",
        "endpoints": [{"name": "port-8000", "url": "http://localhost:32000"}],
    } | change
    async with AsyncNemoClient(
        base_url="http://platform",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=dep))),
        owns_http_client=True,
    ) as client:
        with pytest.raises(HTTPException) as refused:
            await runtime.live_base(installed, AsyncDeploymentsClient.from_client(client))
        assert refused.value.status_code == 503
