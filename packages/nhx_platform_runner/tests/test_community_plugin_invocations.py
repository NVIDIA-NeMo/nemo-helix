# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting, review_manifest
from nemo_helix_plugin.community_plugins.invocation import is_invocation_callback
from nemo_helix_plugin.config import PluginCallbackRouting
from nhx.common.platform_endpoint import HelixEndpoint, parse_platform_endpoint
from nhx.platform_runner.community_plugins import callback_relay, invocations
from nhx.platform_runner.community_plugins.callback_relay import CallbackRelay
from nhx.platform_runner.community_plugins.invocations import Invocation, InvocationBroker, callback_router
from nhx.platform_runner.community_plugins.registration import PluginInstallation

BASE = "/apis/plugins/-/callbacks/phoenix/apis/intake/v2/workspaces/default"


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch):
    snapshot = DeploymentManifest[EnvSetting].model_validate(
        {
            "schema_version": 2,
            "plugin": {
                "name": "phoenix",
                "title": "Phoenix",
                "components": {
                    "api": {"port": 6007, "health": "/health", "source": {"image": "repo/phoenix@sha256:" + "b" * 64}}
                },
                "callback_workspaces": ["default"],
                "permissions": ["intake.spans.list", "workspaces.read"],
            },
        }
    )
    record = PluginInstallation(
        name="phoenix",
        workspace="system",
        snapshot=snapshot,
        approved_by="operator",
        consent_sha256=review_manifest(snapshot)[1],
        authenticated_workload=True,
        invocation_callbacks=True,
        phase="ready",
    )
    user = Invocation(
        "phoenix",
        record.resources.installation_id,
        record.consent_sha256,
        "default",
        "user",
        "read",
        "original-user-token",
    )
    seen = []

    def downstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.host == "helix.example" and request.url.path == "/apis/intake/v2/workspaces/default/spans"
        assert request.headers["authorization"] == "Bearer original-user-token"
        assert not {"cookie", "x-nhx-principal-id", "x-nhx-plugin-callback"}.intersection(request.headers)
        return httpx.Response(403, json={"detail": "private downstream detail"})

    monkeypatch.setattr(
        invocations, "resolve_platform_endpoint", lambda: parse_platform_endpoint("https://helix.example")
    )
    monkeypatch.setattr(
        HelixEndpoint,
        "async_sdk_http_client",
        lambda self, **kw: httpx.AsyncClient(transport=httpx.MockTransport(downstream)),
    )
    broker = InvocationBroker()
    runtime = AsyncMock()
    runtime.lookup.return_value = (record, "http://localhost:12345")
    app = FastAPI()
    app.include_router(callback_router(broker, runtime), prefix="/apis/plugins")
    with TestClient(app) as client:
        yield broker, user, record, runtime, client, seen


def test_callback_cannot_widen_the_caller_or_plugin_grant(harness) -> None:
    broker, user, record, runtime, client, seen = harness
    with broker.open(user) as ticket:
        headers = {"authorization": f"Bearer {ticket}", "cookie": "untrusted=x", "x-nhx-principal-id": "other"}
        response = client.get(BASE + "/spans", headers=headers)
        assert response.status_code == 403 and "private downstream detail" not in response.text
        assert len(seen) == 1  # plugin approved this operation, Intake denied the original user
        assert client.get(BASE + "/spans/groups", headers=headers).status_code == 403
        assert client.get(BASE.replace("/default", "/other") + "/spans", headers=headers).status_code == 403
        assert client.get(BASE.replace("/phoenix/", "/another/") + "/spans", headers=headers).status_code == 403
        assert client.post(BASE + "/ingest/spans", headers=headers).status_code == 403
        record.resources = record.resources.model_copy(update={"installation_id": uuid4()})
        assert client.get(BASE + "/spans", headers=headers).status_code == 403
        runtime.lookup.side_effect = HTTPException(404, "disabled")
        assert client.get(BASE + "/spans", headers=headers).status_code == 404
        assert len(seen) == 1
    assert client.get(BASE + "/spans", headers=headers).status_code == 401
    assert client.get(BASE + "/spans", headers={"authorization": "Bearer original-user-token"}).status_code == 401


def test_ticket_expiry_and_request_quota(harness, monkeypatch: pytest.MonkeyPatch) -> None:
    broker, user, _, _, client, seen = harness
    monkeypatch.setattr(invocations, "monotonic", lambda: 100)
    with broker.open(user) as ticket:
        headers = {"authorization": f"Bearer {ticket}"}
        for _ in range(32):
            assert client.get(BASE + "/spans", headers=headers).status_code == 403
        assert client.get(BASE + "/spans", headers=headers).status_code == 429
        assert len(seen) == 32
        monkeypatch.setattr(invocations, "monotonic", lambda: 160)
        assert client.get(BASE + "/spans", headers=headers).status_code == 401


async def test_peer_only_relays_live_owner_bound_capabilities(
    harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, user, _, runtime, owner_client, downstream = harness
    key = tmp_path / "relay.key"
    key.write_bytes(b"x" * 32)
    peers = {"a": "https://peer-a.test", "b": "https://peer-b.test"}
    now = 1800000000
    monkeypatch.setattr(callback_relay, "time", lambda: now)
    sent = []
    broken = False

    def hop(outgoing: httpx.Request) -> httpx.Response:
        assert outgoing.url.host == "peer-a.test"
        assert outgoing.headers["x-nhx-plugin-relayed"] == "1"
        assert not {"cookie", "x-nhx-principal-id", "x-forwarded-host"}.intersection(outgoing.headers)
        assert user.bearer not in str(outgoing.headers.raw)
        sent.append(outgoing.url.path)
        if broken:
            raise httpx.ConnectError("peer down")
        response = owner_client.request(
            outgoing.method, outgoing.url.raw_path.decode(), headers=dict(outgoing.headers), content=outgoing.content
        )
        return httpx.Response(response.status_code, content=response.content)

    async with httpx.AsyncClient(transport=httpx.MockTransport(hop)) as transport:
        owner.relay = CallbackRelay(PluginCallbackRouting(worker_id="a", peers=peers, key_file=key), transport)
        peer = InvocationBroker(
            CallbackRelay(PluginCallbackRouting(worker_id="b", peers=peers, key_file=key), transport)
        )
        app = FastAPI()
        app.include_router(callback_router(peer, runtime), prefix="/apis/plugins")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://peer-b.test") as client:
            with owner.open(user) as ticket:
                h = {
                    "authorization": "Bearer " + ticket,
                    "x-forwarded-host": "elsewhere.invalid",
                    "x-nhx-principal-id": "spoof",
                    "cookie": "untrusted=x",
                }
                assert (
                    await client.get(
                        BASE + "/spans", headers={"authorization": "Bearer " + ticket.replace(".a.", ".b.")}
                    )
                ).status_code == 401
                assert (await client.get(BASE.replace("/default", "/other") + "/spans", headers=h)).status_code == 401
                assert (await client.post(BASE + "/ingest/spans", headers=h)).status_code == 403
                assert (await client.get(BASE + "/spans", headers=h | {"x-nhx-plugin-relayed": "1"})).status_code == 503
                assert not sent
                broken = True
                assert (await client.get(BASE + "/spans", headers=h)).status_code == 503
                broken = False
                for _ in range(32):
                    # Intake's denial for the original user is not replaced with the relay's identity.
                    response = await client.get(BASE + "/spans?page=1", headers=h)
                    assert response.status_code == 403 and "private downstream detail" not in response.text
                assert len(downstream) == 32
                assert (await client.get(BASE + "/spans", headers=h)).status_code == 429
            # The tag is still authentic but the owner dropped the invocation at response headers.
            assert (await client.get(BASE + "/spans", headers=h)).status_code == 401
            before = len(sent)
            now += 61
            assert (await client.get(BASE + "/spans", headers=h)).status_code == 401
            assert len(sent) == before


@pytest.mark.parametrize(
    "other",
    ["http://peer-b.test", "https://operator@peer-b.test", "https://peer-b.test/path", "https://peer-a.test:443"],
)
def test_invalid_or_ambiguous_peer_origins_rejected(other: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        PluginCallbackRouting(
            worker_id="a", peers={"a": "https://peer-a.test", "b": other}, key_file=tmp_path / "routing.key"
        )


@pytest.mark.parametrize(
    "method,path,exempt",
    [
        ("GET", BASE + "/spans", True),
        ("GET", BASE + "/spans/groups", True),
        ("POST", BASE + "/ingest/spans", True),
        ("POST", BASE + "/spans", False),
        ("GET", BASE + "/spans/extra", False),
        ("GET", BASE.replace("/default", "/-") + "/spans", False),
        ("GET", "/apis/plugins/-/installed", False),
        ("GET", BASE.replace("intake", "entities") + "/spans", False),
    ],
)
def test_only_broker_routes_authenticate_themselves(method: str, path: str, exempt: bool) -> None:
    assert is_invocation_callback(method, path) == exempt
