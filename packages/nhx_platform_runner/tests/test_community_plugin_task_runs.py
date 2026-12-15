# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from nemo_helix_plugin.community_plugins.callback_identity import TASK_KIND
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest, EnvSetting, review_manifest
from nemo_helix_plugin.community_plugins.types import PluginTaskRunRequest
from nhx.common.config import AuthConfig
from nhx.platform_runner.community_plugins import registration, runtime
from nhx.platform_runner.community_plugins.image_lifecycle import ComponentObservation, ComponentResources


@pytest.fixture
def record() -> registration.PluginInstallation:
    image = {"image": "example/phoenix@sha256:" + "a" * 64}
    snapshot = DeploymentManifest[EnvSetting].model_validate(
        {
            "schema_version": 2,
            "plugin": {
                "name": "phoenix",
                "title": "Phoenix",
                "components": {
                    "api": {"source": image, "port": 6007, "health": "/health"},
                    "tasks": [
                        {"name": name, "source": image, "command": ["/bin/echo", "one argument"]}
                        for name in ("check", "other")
                    ],
                },
            },
        }
    )
    return registration.PluginInstallation(
        name="phoenix",
        workspace="system",
        snapshot=snapshot,
        consent_sha256=review_manifest(snapshot)[1],
        approved_by="admin",
        authenticated_workload=True,
        invocation_callbacks=True,
        phase="ready",
    )


async def test_run_slot_tracks_intent_and_never_replays(
    record: registration.PluginInstallation, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = AsyncMock()
    client.get.return_value = record

    @asynccontextmanager
    async def clients():
        yield client, AsyncMock()

    monkeypatch.setattr(runtime, "registry_clients", clients)
    monkeypatch.setattr(runtime, "get_auth_config", lambda: AuthConfig(enabled=True))
    monkeypatch.setattr(runtime, "check_executor", lambda: None)
    service = runtime.CommunityRuntime(AsyncMock(), AsyncMock())
    api_ready = ComponentObservation(resources=record.resources, phase="ready")
    reconcile = AsyncMock(return_value=api_ready)
    monkeypatch.setattr(registration, "reconcile_image_api", reconcile)
    await registration.reconcile_registration(client, AsyncMock(), "phoenix")
    assert reconcile.await_count == 1 and not record.task_runs  # no Deployment for a registered task

    body = PluginTaskRunRequest(task="check", run_id=uuid4(), manifest_sha256=record.consent_sha256)
    result = await service.run_task("phoenix", body, "admin")
    assert await service.run_task("phoenix", body, "admin") == result
    with pytest.raises(HTTPException) as conflict:
        await service.run_task("phoenix", body.model_copy(update={"task": "other"}), "admin")
    assert conflict.value.status_code == 409
    with pytest.raises(HTTPException) as missing:
        await service.run_task("phoenix", body.model_copy(update={"task": "unknown"}), "admin")
    assert missing.value.status_code == 404
    assert list(record.task_runs) == [body.run_id]
    assert record.task_runs[body.run_id].requested_by == "admin"
    resources = ComponentResources(
        installation_id=record.resources.installation_id, config_id="config", deployment_id="run"
    )
    reconcile.side_effect = [api_ready, ComponentObservation(resources=resources, phase="deploying")]
    await registration.reconcile_registration(client, AsyncMock(), "phoenix")
    assert record.task_runs[body.run_id].resources == resources
    assert reconcile.await_args is not None
    plan = reconcile.await_args.args[1]
    assert plan.config.name == result.deployment and plan.config.restart_policy == "Never"
    task = plan.config.containers[0]
    assert task.command == ["/bin/echo"] and task.args == ["one argument"] and not task.env and not task.ports
    assert plan.config.workload_identity.workload_kind == TASK_KIND and not plan.config.workload_identity.enabled
    reconcile.reset_mock(side_effect=True)
    await registration.reconcile_registration(client, AsyncMock(), "phoenix")
    assert reconcile.await_count == 1  # even if Docker later loses the task container
    await registration.set_desired_state(client, "phoenix", "disabled")
    await registration.set_desired_state(client, "phoenix", "enabled")
    reconcile.side_effect = [api_ready, ComponentObservation(resources=resources, phase="removed")]
    await registration.reconcile_registration(client, AsyncMock(), "phoenix")
    assert reconcile.await_args is not None and reconcile.await_args.args[2] == "removed" and not record.task_runs
