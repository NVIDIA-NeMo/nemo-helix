# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in against a disposable loopback Helix with entities and the Docker deployment controller."""

import asyncio
import os
from typing import Literal
from uuid import uuid4

import httpx
import pytest
from nemo_helix_plugin.auth.workload_delegations import SYSTEM_WORKSPACE
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting, review_manifest
from nemo_helix_plugin.deployments.client import AsyncDeploymentsClient
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entity_client import NemoEntitiesClient
from nhx.platform_runner.community_plugins.registration import (
    PluginInstallation,
    reconcile_registration,
    set_desired_state,
)


@pytest.mark.skipif(
    not os.environ.get("NHX_TEST_CHRISTMAS_IMAGE"), reason="requires a local Helix and the Christmas image by digest"
)
async def test_recreated_workload_keeps_consent_and_config() -> None:
    name = f"calendar-{uuid4().hex[:12]}"
    snapshot = DeploymentManifest[EnvSetting].model_validate(
        {
            "schema_version": 2,
            "plugin": {
                "name": name,
                "title": "Christmas",
                "components": {
                    "api": {
                        "source": {"image": os.environ["NHX_TEST_CHRISTMAS_IMAGE"]},
                        "port": 6010,
                        "health": "/health",
                    }
                },
            },
        }
    )
    digest = review_manifest(snapshot)[1]
    async with AsyncNemoClient(base_url="http://127.0.0.1:8080") as client:
        entities_client = NemoEntitiesClient(AsyncEntitiesClient.from_client(client))
        deployments_client = AsyncDeploymentsClient.from_client(client)
        config_name = f"plugin-{name}-api"

        async def wait_for(phase: Literal["ready", "disabled", "removed"]) -> PluginInstallation | None:
            async with asyncio.timeout(180):
                while True:
                    record = await reconcile_registration(entities_client, deployments_client, name)
                    if record is None or record.phase == phase:
                        return record
                    assert record.phase != "failed"
                    await asyncio.sleep(1)

        async def check_endpoint() -> None:
            dep = (await deployments_client.get_deployment(workspace=SYSTEM_WORKSPACE, name=config_name)).data()
            assert dep.status == "READY"
            async with httpx.AsyncClient(base_url=dep.endpoints[0].url, trust_env=False) as http:
                response = await http.get("/v1/workspaces/default/is-it-christmas?date=2026-12-25")
                assert response.raise_for_status().json()["is_christmas"] is True

        installed = await entities_client.create(
            PluginInstallation(
                name=name,
                workspace=SYSTEM_WORKSPACE,
                snapshot=snapshot,
                consent_sha256=digest,
                approved_by="local-test",
            )
        )
        try:
            ready = await wait_for("ready")
            assert ready is not None and ready.allows_traffic
            await check_endpoint()
            disabled = await set_desired_state(entities_client, name, "disabled")
            assert not disabled.allows_traffic
            stopped = await wait_for("disabled")
            assert stopped is not None and stopped.resources.deployment_id is None
            with pytest.raises(NotFoundError):
                await deployments_client.get_deployment(workspace=SYSTEM_WORKSPACE, name=config_name)
            pending = await set_desired_state(entities_client, name, "enabled")
            assert not pending.allows_traffic
            enabled = await wait_for("ready")
            assert enabled is not None and enabled.allows_traffic
            assert enabled.id == installed.id and enabled.consent_sha256 == digest
            assert enabled.resources.config_id == ready.resources.config_id
            assert enabled.resources.deployment_id != ready.resources.deployment_id
            await check_endpoint()
        finally:
            removing = await set_desired_state(entities_client, name, "removed")
            assert not removing.allows_traffic
            assert await wait_for("removed") is None
        with pytest.raises(NotFoundError):
            await deployments_client.get_deployment_config(workspace=SYSTEM_WORKSPACE, name=config_name)
