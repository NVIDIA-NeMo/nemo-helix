# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import hashlib
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.community_plugins.assets import AssetStore
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting, review_manifest
from nemo_helix_plugin.community_plugins.registry import RegistryStore
from nemo_helix_plugin.deployments.client import AsyncDeploymentsClient
from nhx.platform_runner.community_plugins import registration, runtime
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
    monkeypatch.setattr(runtime, "check_executor", lambda executor: None)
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
