# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from uuid import uuid4

import httpx
import pytest
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting
from nemo_helix_plugin.deployments.client import AsyncDeploymentsClient
from nhx.platform_runner.community_plugins.image_deployment import plan_image_api
from nhx.platform_runner.community_plugins.image_lifecycle import (
    ComponentResources,
    ResourceCollision,
    reconcile_image_api,
)


def plan():
    return plan_image_api(
        DeploymentManifest[EnvSetting].model_validate(
            {
                "schema_version": 2,
                "plugin": {
                    "name": "calendar",
                    "title": "Calendar",
                    "components": {
                        "api": {
                            "source": {"image": "example/calendar@sha256:" + "a" * 64},
                            "port": 6010,
                            "health": "/health",
                        }
                    },
                },
            }
        )
    )


class DeploymentService:
    def __init__(self) -> None:
        self.objects: dict[str, dict] = {}
        self.mutations: list[str] = []

    def respond(self, request: httpx.Request) -> httpx.Response:
        prefix = "/apis/deployments/v2/workspaces/system/"
        assert request.url.path.startswith(prefix)
        path = request.url.path.removeprefix(prefix)
        collection = path.split("/")[0]
        if request.method == "GET":
            return httpx.Response(200, json=self.objects[path]) if path in self.objects else httpx.Response(404)
        self.mutations.append(f"{request.method} {collection}")
        if request.method == "POST":
            obj = json.loads(request.content) | {"workspace": "system", "id": str(uuid4())}
            key = f"{collection}/{obj['name']}"
            if key in self.objects:
                return httpx.Response(409)
            self.objects[key] = obj
            return httpx.Response(201, json=obj)
        assert request.method == "DELETE"
        if collection == "deployments":
            self.objects[path]["status"] = "DELETING"
        else:
            del self.objects[path]
        return httpx.Response(204)


async def test_disable_reenable_and_uninstall_across_reconcile_passes() -> None:
    api = plan()
    config_key = f"deployment-configs/{api.config.name}"
    deployment_key = f"deployments/{api.deployment.name}"
    service = DeploymentService()
    async with AsyncNemoClient(
        base_url="http://helix",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(service.respond)),
        owns_http_client=True,
    ) as client:
        deployments_client = AsyncDeploymentsClient.from_client(client)
        state = ComponentResources(installation_id=uuid4())
        created = await reconcile_image_api(deployments_client, api, "enabled", state)
        assert created.resources.config_id and not created.resources.deployment_id
        # Replay with the original state, as if a worker crashed after creating the config.
        deploying = await reconcile_image_api(deployments_client, api, "enabled", state)
        assert deploying.resources.config_id == created.resources.config_id
        assert deploying.resources.deployment_id
        service.objects[deployment_key].update(
            status="READY", endpoints=[{"name": "port-6010", "url": "http://localhost:32001"}]
        )
        ready = await reconcile_image_api(deployments_client, api, "enabled", deploying.resources)
        assert ready.phase == "ready" and ready.endpoint == "http://localhost:32001"
        stopping = await reconcile_image_api(deployments_client, api, "disabled", ready.resources)
        assert stopping.phase == "stopping" and stopping.endpoint is None
        waiting = await reconcile_image_api(deployments_client, api, "enabled", stopping.resources)
        assert waiting.phase == "stopping" and waiting.endpoint is None
        del service.objects[deployment_key]
        disabled = await reconcile_image_api(deployments_client, api, "disabled", waiting.resources)
        assert disabled.phase == "disabled" and disabled.resources.deployment_id is None
        assert disabled.resources.config_id == ready.resources.config_id
        enabled = await reconcile_image_api(deployments_client, api, "enabled", disabled.resources)
        assert enabled.resources.deployment_id and enabled.resources.deployment_id != ready.resources.deployment_id
        assert enabled.endpoint is None
        service.objects[deployment_key].update(
            status="READY", endpoints=[{"name": "port-6010", "url": "http://localhost:32002"}]
        )
        current = await reconcile_image_api(deployments_client, api, "enabled", enabled.resources)
        assert current.endpoint == "http://localhost:32002"
        assert (await reconcile_image_api(deployments_client, api, "removed", current.resources)).phase == "stopping"
        assert config_key in service.objects
        del service.objects[deployment_key]
        clearing = await reconcile_image_api(deployments_client, api, "removed", current.resources)
        assert clearing.phase == "stopping"
        assert (await reconcile_image_api(deployments_client, api, "removed", clearing.resources)).phase == "removed"
        assert not service.objects
        assert service.mutations == [
            "POST deployment-configs",
            "POST deployments",
            "DELETE deployments",
            "POST deployments",
            "DELETE deployments",
            "DELETE deployment-configs",
        ]


@pytest.mark.parametrize("other", ["config-label", "config-id", "deployment-id", "deployment-config"])
async def test_never_delete_or_adopt_same_named_foreign_resources(other: str) -> None:
    api = plan()
    resources = ComponentResources(installation_id=uuid4(), config_id="cfg", deployment_id="dep")
    service = DeploymentService()
    cfg = {
        "id": "cfg",
        "workspace": "system",
        "labels": {**api.config.labels, "nhx.nvidia.com/plugin-installation": str(resources.installation_id)},
    }
    dep = {"id": "dep", "workspace": "system", "deployment_config": api.config.name}
    if other == "config-label":
        cfg["labels"] = {}
    elif other == "config-id":
        cfg["id"] = "foreign"
    elif other == "deployment-id":
        dep["id"] = "foreign"
    else:
        dep["deployment_config"] = "unrelated"
    service.objects = {f"deployment-configs/{api.config.name}": cfg, f"deployments/{api.deployment.name}": dep}
    async with AsyncNemoClient(
        base_url="http://helix",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(service.respond)),
        owns_http_client=True,
    ) as client:
        with pytest.raises(ResourceCollision):
            await reconcile_image_api(AsyncDeploymentsClient.from_client(client), api, "removed", resources)
    assert not service.mutations
