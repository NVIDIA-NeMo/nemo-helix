# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting, review_manifest
from nemo_helix_plugin.community_plugins.invocation import INVOCATION_KIND
from nemo_helix_plugin.iam.client import AsyncIAMClient
from nhx.platform_runner.community_plugins import registration
from nhx.platform_runner.community_plugins.callback_bindings import sync_callback_bindings
from nhx.platform_runner.community_plugins.image_deployment import plan_image_api
from nhx.platform_runner.community_plugins.image_lifecycle import ComponentObservation
from nhx.platform_runner.community_plugins.registration import PluginInstallation


@pytest.fixture
def record() -> PluginInstallation:
    snapshot = DeploymentManifest[EnvSetting].model_validate(
        {
            "schema_version": 2,
            "plugin": {
                "name": "phoenix",
                "title": "Phoenix",
                "permissions": ["workspaces.read", "intake.spans.list"],
                "callback_workspaces": ["default"],
                "components": {
                    "api": {
                        "port": 6007,
                        "health": "/health",
                        "source": {"image": "example/phoenix@sha256:" + "a" * 64},
                    }
                },
            },
        }
    )
    return PluginInstallation(
        name="phoenix",
        workspace="system",
        snapshot=snapshot,
        consent_sha256=review_manifest(snapshot)[1],
        approved_by="admin",
        authenticated_workload=True,
        invocation_callbacks=True,
    )


async def test_new_image_has_no_workload_credentials_or_grant_pass(
    record: PluginInstallation, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(record.snapshot, DeploymentManifest)
    config = plan_image_api(record.snapshot, installation_id=record.resources.installation_id).config
    identity = config.workload_identity
    assert identity and identity.workload_kind == INVOCATION_KIND and not identity.enabled
    entities = AsyncMock()
    entities.get.return_value = record
    monkeypatch.setattr(
        registration,
        "reconcile_image_api",
        AsyncMock(return_value=ComponentObservation(resources=record.resources, phase="deploying")),
    )
    callback = AsyncMock()
    await registration.reconcile_registration(entities, AsyncMock(), record.name, sync_bindings=callback)
    callback.assert_not_awaited()


async def test_legacy_cleanup_can_only_revoke(record: PluginInstallation) -> None:
    record.invocation_callbacks = False
    mutations = []

    def iam(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            name = request.url.path.split("/")[-1]
            return httpx.Response(
                200,
                json={
                    "name": name,
                    "id": name,
                    "principal": "service:plugin-phoenix",
                    "workspace": "default",
                    "role": f"PluginCallback:service:plugin-phoenix:{record.resources.installation_id}:default",
                    "granted_at": datetime.now(timezone.utc).isoformat(),
                    "granted_by": "service:plugins",
                    "revoked_at": None,
                },
            )
        mutations.append(request.method)
        return httpx.Response(200, json={"id": "old"})

    async with AsyncNemoClient(
        base_url="http://platform",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(iam)),
        owns_http_client=True,
    ) as client:
        iam_client = AsyncIAMClient.from_client(client)
        with pytest.raises(ValueError, match="revoke-only"):
            await sync_callback_bindings(iam_client, record)
        record.desired = "removed"
        await sync_callback_bindings(iam_client, record)
    assert mutations == ["DELETE"]
