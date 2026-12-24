# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from uuid import uuid4

import httpx
import pytest
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.deployable_plugins.manifest import parse_manifest
from nemo_helix_plugin.deployable_plugins.workload import REGISTRY_PRINCIPAL, api_name
from nemo_helix_plugin.deployments.client import AsyncDeploymentsClient
from nemo_helix_plugin.deployments.types import Deployment
from nhx.platform_runner.deployable_plugins import docker_api
from nhx.platform_runner.deployable_plugins.docker_api import Rollout, ready_origin, reconcile
from nhx.platform_runner.deployable_plugins.gateway import match_target

MANIFEST = parse_manifest(
    json.dumps(
        {
            "schema_version": 3,
            "plugin": {
                "name": "phoenix",
                "title": "Phoenix",
                "components": {
                    "api": {
                        "source": {"image": "example/phoenix@sha256:" + "a" * 64},
                        "health": "/health",
                        "port": 6007,
                    }
                },
                "endpoints": [
                    {
                        "path": "/v2/workspaces/{workspace}/status/{item}",
                        "method": "GET",
                        "access": "read",
                        "upstream": {"component": "api", "path": "/v1/{workspace}/{item}"},
                    }
                ],
            },
        }
    ).encode()
)


def state() -> Rollout:
    return Rollout(
        executor="local", issuer="issuer", key_id="plugin", jwks_url="https://helix.test/apis/auth/plugin-jwks"
    )


@pytest.mark.parametrize("value", ["..", "%2F", "a/b", "{other}", "a?x", ""])
def test_target_only_substitutes_declared_safe_segments(value: str) -> None:
    route = MANIFEST.plugin.endpoints[0]
    assert match_target(route, "/v2/workspaces/default/status/test") == "/v1/default/test"
    assert match_target(route, "/v2/workspaces/default/status/" + value) is None


async def test_owned_rollout_and_resource_collisions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_api, "local_executor", lambda _: (49152, 49251))
    s = state()
    name = api_name(s.installation_id)
    objects = {}
    mutations = []

    def respond(r: httpx.Request) -> httpx.Response:
        path = r.url.path.split("/system/")[1]
        coll = path.split("/")[0]
        if r.method == "GET":
            return httpx.Response(200, json=objects[path]) if path in objects else httpx.Response(404)
        mutations.append(r.method)
        if r.method == "POST":
            obj = json.loads(r.content) | {"workspace": "system", "id": str(uuid4())}
            key = coll + "/" + obj["name"]
            assert key not in objects
            if coll == "deployments":
                obj.update(
                    auth_context={"principal_id": REGISTRY_PRINCIPAL},
                    status="READY",
                    endpoints=[{"name": "http", "protocol": "http", "url": "http://localhost:49153"}],
                )
            objects[key] = obj
            return httpx.Response(201, json=obj)
        assert r.method == "DELETE"
        del objects[path]
        return httpx.Response(204)

    async with AsyncNemoClient(
        base_url="http://test",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        owns_http_client=True,
    ) as c:
        deployments = AsyncDeploymentsClient.from_client(c)

        async def step(s, enabled=True, removing=False):
            return await reconcile(deployments, MANIFEST, s, enabled=enabled, removing=removing)

        s = await step(s)
        assert s.config_id and not s.deployment_id
        cfg = objects["deployment-configs/" + name]
        assert not cfg["containers"][0].get("command") and not cfg["containers"][0].get("args")
        assert not cfg["workload_identity"]["enabled"]
        s = await step(s)
        s = await step(s)
        assert s.phase == "ready"
        old = s.deployment_id
        dep = objects["deployments/" + name]
        assert ready_origin(Deployment.model_validate(dep), s) == "http://127.0.0.1:49153"
        for fields in (
            {"executor": "other"},
            {"id": "other"},
            {"endpoints": [{"name": "http", "url": "http://other:49153"}]},
            {"endpoints": [{"name": "http", "url": "http://localhost:8080"}]},
        ):
            with pytest.raises(ValueError):
                ready_origin(Deployment.model_validate(dep | fields), s)
        for obj, key, value in [
            (cfg, "id", "other"),
            (dep, "id", "other"),
            (cfg, "labels", {}),
            (dep, "auth_context", {"principal_id": "someone"}),
        ]:
            saved = obj[key]
            obj[key] = value
            before = list(mutations)
            with pytest.raises(ValueError, match="Foreign"):
                await step(s, False, True)
            assert mutations == before
            obj[key] = saved
        s = await step(s, False)
        s = await step(s, False)
        assert s.phase == "disabled" and s.config_id and not s.deployment_id
        s = await step(s)
        assert old != s.deployment_id
        s = await step(s)
        assert s.phase == "ready"
        for _ in range(3):
            s = await step(s, False, True)
        assert s.phase == "removed" and not objects
