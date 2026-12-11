# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting, review_manifest
from nemo_helix_plugin.iam.client import AsyncIAMClient
from nemo_helix_plugin.iam.naming import role_binding_name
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
                "permissions": ["intake.spans.read"],
                "callback_workspaces": ["default", "demo"],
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
        approved_by="test-admin",
        authenticated_workload=True,
    )


async def test_iam_binding_reconcile_is_idempotent_and_generation_scoped(record: PluginInstallation) -> None:
    rows = {}
    writes = []
    now = datetime.now(timezone.utc).isoformat()

    def iam(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        if request.method == "GET":
            return httpx.Response(200, json=rows[name]) if name in rows else httpx.Response(404)
        assert request.url.params["wait_role_propagation"] == "false"
        writes.append(request.method)
        if request.method == "POST":
            body = json.loads(request.content)
            workspace = body["workspace"]
            assert (
                body["role"] == f"PluginCallback:service:plugin-phoenix:{record.resources.installation_id}:{workspace}"
            )
            assert body["principal"] == "service:plugin-phoenix"
            name = role_binding_name(body["principal"], workspace, body["role"])
            rows[name] = body | {
                "name": name,
                "id": name,
                "granted_at": now,
                "granted_by": "service:plugins",
                "revoked_at": None,
            }
            return httpx.Response(200, json=rows[name])
        assert request.method == "DELETE"
        rows[name]["revoked_at"] = now
        return httpx.Response(200, json={"id": name})

    async with AsyncNemoClient(
        base_url="http://platform",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(iam)),
        owns_http_client=True,
    ) as client:
        iam_client = AsyncIAMClient.from_client(client)
        await sync_callback_bindings(iam_client, record)
        await sync_callback_bindings(iam_client, record)
        assert {r["workspace"] for r in rows.values()} == {"default", "demo"}
        record.desired = "disabled"
        await sync_callback_bindings(iam_client, record)
        record.desired = "enabled"
        await sync_callback_bindings(iam_client, record)
        record.desired = "removed"
        await sync_callback_bindings(iam_client, record)
        await sync_callback_bindings(iam_client, record)
        assert writes == ["POST", "POST", "DELETE", "DELETE"] * 2
        next(iter(rows.values()))["role"] = "Editor"
        with pytest.raises(ValueError, match="foreign"):
            await sync_callback_bindings(iam_client, record)


async def test_provision_once_per_enable_not_on_probe_or_restart(
    record: PluginInstallation, monkeypatch: pytest.MonkeyPatch
) -> None:
    entities = AsyncMock()
    entities.get.return_value = record
    callback = AsyncMock()
    monkeypatch.setattr(
        registration,
        "reconcile_image_api",
        AsyncMock(return_value=ComponentObservation(resources=record.resources, phase="deploying")),
    )
    await registration.reconcile_registration(entities, AsyncMock(), record.name, sync_bindings=callback)
    assert record.callback_bindings_provisioned
    await registration.reconcile_registration(entities, AsyncMock(), record.name, sync_bindings=callback)
    assert callback.await_count == 1
    await registration.set_desired_state(entities, record.name, "disabled")
    await registration.reconcile_registration(entities, AsyncMock(), record.name, sync_bindings=callback)
    assert not record.callback_bindings_provisioned
    await registration.set_desired_state(entities, record.name, "enabled")
    await registration.reconcile_registration(entities, AsyncMock(), record.name, sync_bindings=callback)
    assert callback.await_count == 3


def test_compiled_identity_uses_registry_installation(record: PluginInstallation) -> None:
    assert isinstance(record.snapshot, DeploymentManifest)
    plan = plan_image_api(record.snapshot, installation_id=record.resources.installation_id)
    identity = plan.config.workload_identity
    assert (
        identity
        and identity.enabled
        and identity.workload_kind == "community-plugin"
        and identity.workload_id == str(record.resources.installation_id)
    )
    with pytest.raises(ValueError, match="authenticated"):
        plan_image_api(record.snapshot)
