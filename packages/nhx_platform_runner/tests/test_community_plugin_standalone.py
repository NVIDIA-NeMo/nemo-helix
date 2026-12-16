# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting, review_manifest
from nhx.common.config import AuthConfig
from nhx.platform_runner.community_plugins import registration, runtime
from nhx.platform_runner.community_plugins.image_deployment import KubernetesPlacement, validate_components
from nhx.platform_runner.community_plugins.image_lifecycle import ComponentObservation

IMAGE = {"image": "example/phoenix@sha256:" + "1" * 64}
TASKS = [{"name": "checksum", "source": IMAGE, "command": ["sha256sum", "/opt/phoenix/ui/index.js"]}]


def manifest(components: dict, **fields: object) -> DeploymentManifest[EnvSetting]:
    return DeploymentManifest[EnvSetting].model_validate(
        {"schema_version": 2, "plugin": {"name": "phoenix", "title": "Phoenix", "components": components, **fields}}
    )


@pytest.mark.parametrize(
    "components",
    [{"tasks": TASKS}, {"controller": {"source": IMAGE}}, {"controller": {"source": IMAGE}, "tasks": TASKS}],
)
async def test_headless_install(components: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = manifest(components)
    entities, deployments = AsyncMock(), AsyncMock()

    @asynccontextmanager
    async def clients():
        yield entities, deployments

    monkeypatch.setattr(runtime, "registry_clients", clients)
    monkeypatch.setattr(runtime, "check_executor", lambda: None)
    monkeypatch.setattr(runtime, "get_auth_config", lambda: AuthConfig(enabled=True))
    download = AsyncMock()
    service = runtime.CommunityRuntime(AsyncMock(), download)
    await service.install(snapshot, review_manifest(snapshot)[1], "admin")
    record = entities.create.await_args.args[0]
    assert record.authenticated_workload and not record.invocation_callbacks
    entities.get.return_value = record
    reconcile = AsyncMock(return_value=ComponentObservation(resources=record.resources, phase="deploying"))
    monkeypatch.setattr(registration, "reconcile_image_api", reconcile)
    await registration.reconcile_registration(entities, deployments, record.name)
    if "controller" in components:
        assert record.phase == "deploying" and not record.allows_traffic
        assert (
            reconcile.await_args is not None and reconcile.await_args.args[1].config.name == "plugin-phoenix-controller"
        )
        reconcile.return_value = ComponentObservation(resources=record.resources, phase="ready")
        await registration.reconcile_registration(entities, deployments, record.name)
    else:
        reconcile.assert_not_awaited()
    assert record.phase == "ready" and not record.task_runs and record.resources.deployment_id is None
    with pytest.raises(HTTPException) as error:
        await service.lookup(record.name)
    assert error.value.status_code == 404
    download.assert_not_awaited()


def test_no_callback_permissions_or_kubernetes_placement() -> None:
    with pytest.raises(ValueError, match="Standalone"):
        validate_components(
            manifest({"tasks": TASKS}, permissions=["workspaces.read"], callback_workspaces=["default"]), None
        )

    with pytest.raises(ValueError, match="API-only"):
        validate_components(
            manifest({"tasks": TASKS}), uuid4(), KubernetesPlacement(namespace="plugins", executor="k8s")
        )
