# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


"""Model routes are tied to the broker-known Pod and retired on episode close."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sandboxed_gym.model_routes import ModelRoutes, sandbox_address


@pytest.mark.parametrize(
    "bad",
    [
        "localhost:21001",
        "10.2.1.2:80",
        "127.0.0.1:21001",
        "169.254.1.2:21001",
        "http://10.2.1.2:21001/path",
        "10.2.1.2:21001/proxy",
        "example.com:21001",
    ],
)
async def test_address_rejects_proxies_and_non_pod_endpoints(bad):
    service = SimpleNamespace(get_sandbox_endpoint=AsyncMock(return_value=SimpleNamespace(endpoint=bad)))
    with pytest.raises(ValueError):
        await sandbox_address(SimpleNamespace(id="sandbox", _sandbox_service=service))


async def test_address_comes_from_direct_endpoint_for_the_same_sandbox():
    service = SimpleNamespace(get_sandbox_endpoint=AsyncMock(return_value=SimpleNamespace(endpoint="10.2.1.2:21001")))
    assert await sandbox_address(SimpleNamespace(id="trusted", _sandbox_service=service)) == "10.2.1.2"
    service.get_sandbox_endpoint.assert_awaited_once_with("trusted", 21001, False)


def test_known_sibling_or_stale_id_cannot_authorize():
    routes = ModelRoutes()
    first, second = "a" * 32, "b" * 32
    with pytest.raises(ValueError):
        routes.policy("agent")
    routes.bind_host("10.20.0.1")
    assert [r.target for r in routes.policy("agent").rules if r.action == "allow"] == ["10.20.0.1"]
    assert not any(r.action == "allow" for r in routes.policy("verifier").rules)
    with pytest.raises(ValueError):
        routes.policy(None)
    with pytest.raises(ValueError):
        routes.bind_host("10.20.0.2")
    routes.register({"image-1": first, "image-2": second})
    routes.activate("ep1", "image-1", "10.20.0.2")
    routes.activate("ep2", "image-2", "10.20.0.3")
    assert routes.allows(first, "10.20.0.2")
    for invalid in (second, "f" * 32, "", first + "-a1"):
        assert not routes.allows(invalid, "10.20.0.2")
    assert not routes.allows(first, "10.20.0.3")
    routes.retire("ep1")
    assert not routes.allows(first, "10.20.0.2")
    assert routes.allows(second, "10.20.0.3")
    with pytest.raises(ValueError):
        routes.activate("ep3", "image-1", "10.20.0.2")


async def test_broker_authorizes_only_an_active_bound_source():
    import httpx
    from sandboxed_gym.backends.memory import InMemoryEpisodeBackend
    from sandboxed_gym.config import EpisodeBrokerConfig
    from sandboxed_gym.egress import EgressPolicy
    from sandboxed_gym.http_app import build_broker_app
    from sandboxed_gym.wire import BROKER_AUTH_HEADER

    backend = InMemoryEpisodeBackend(EgressPolicy())
    routes = ModelRoutes()
    routes.bind_host("10.1.1.1")
    routes.register({"img": "a" * 32})
    routes.activate("ep", "img", "10.1.1.2")
    app = build_broker_app(backend=backend, config=EpisodeBrokerConfig(job_id="j"), token="t", model_routes=routes)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://broker") as client:
        check = {"key": "a" * 32, "source": "10.1.1.2"}
        assert (await client.post("/model/authorize", json=check)).status_code == 401
        client.headers[BROKER_AUTH_HEADER] = "t"
        assert (await client.post("/model/authorize", json=check)).status_code == 204
        assert (await client.post("/model/authorize", json=check | {"source": "10.1.1.3"})).status_code == 403
        routes.retire("ep")
        assert (await client.post("/model/authorize", json=check)).status_code == 403


async def test_model_gate_never_forwards_unknown_sibling_or_unprefixed_calls():
    from sandboxed_gym.runtime.model_gate import ModelGate

    key = "e" * 32
    upstream = AsyncMock()
    allow = AsyncMock(return_value=True)
    gate = ModelGate(upstream, authorize=allow)
    scope = {
        "type": "http",
        "method": "POST",
        "path": f"/ng-rollout/{key}/v1/responses",
        "client": ("10.2.2.2", 3456),
        "headers": [(b"x-session-id", key.encode())],
    }
    send = AsyncMock()
    await gate(scope, None, send)
    allow.assert_awaited_once_with(key, "10.2.2.2")
    assert upstream.await_count == 1
    allow.return_value = False
    for override in (
        {},
        {"path": "/v1/responses"},
        {"headers": []},
        {"headers": [(b"x-session-id", b"x" * 32)]},
        {"path": "/v1/chat/completions"},
    ):
        await gate(scope | override, None, send)
        assert send.await_args_list[-2].args[0]["status"] == 403
    assert upstream.await_count == 1


@pytest.mark.parametrize("extra", [True, False])
async def test_egress_is_per_create_and_read_back_before_grant(monkeypatch, extra):
    from sandboxed_gym.backends import opensandbox
    from sandboxed_gym.backends.base import EpisodeBackendError, SanitizedEpisodeSpec
    from sandboxed_gym.egress import EgressPolicy
    from sandboxed_gym.sandbox_types import SandboxHandle

    service = SimpleNamespace(get_sandbox_endpoint=AsyncMock(return_value=SimpleNamespace(endpoint="10.2.1.2:21001")))

    async def fake_create(spec, *, egress):
        rules = list(egress.rules)
        if extra:
            rules.append(SimpleNamespace(action="allow", target="10.0.0.10"))
        sid = spec.metadata["nemo-rl-sandbox-role"]
        raw = SimpleNamespace(
            id=sid,
            _sandbox_service=service,
            get_egress_policy=AsyncMock(return_value=SimpleNamespace(default_action="deny", egress=rules)),
        )
        return SandboxHandle(sid, "opensandbox", raw)

    driver = SimpleNamespace(create=AsyncMock(side_effect=fake_create), close=AsyncMock())
    monkeypatch.setattr(opensandbox, "OpenSandboxDriver", lambda **kwargs: driver)
    backend = opensandbox.OpenSandboxEpisodeBackend(egress=EgressPolicy())
    routes = backend.model_routes = ModelRoutes()
    routes.bind_host("10.2.1.1")
    key = "d" * 32
    routes.register({"test": key})
    for role in ("agent", "verifier"):
        spec = SanitizedEpisodeSpec(image="test", job_id="job", ttl_s=20, metadata={"nemo-rl-sandbox-role": role})
        if extra:
            with pytest.raises(EpisodeBackendError):
                await backend.create(spec)
            assert not routes.allows(key, "10.2.1.2")
        else:
            sid = await backend.create(spec)
            assert routes.allows(key, "10.2.1.2") == (role == "agent")
            await backend.close(sid)
            assert not routes.allows(key, "10.2.1.2")
    assert driver.close.await_count == 2
    assert [call.kwargs["egress"] for call in driver.create.await_args_list] == [
        routes.policy("agent"),
        routes.policy("verifier"),
    ]
