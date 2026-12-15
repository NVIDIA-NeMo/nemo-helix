# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Live test: start auth, entities, plugins, deployments, secrets and intake plus the deployments controller.

Use a signed human token for the seeded HelixAdmin (the principal ID, not just its
email claim, must match the binding) with platform:read and platform:write scopes.
For wheel boot, the publisher's HTTPS certificate must be trusted inside the runtime.
"""

import asyncio
import json
import os
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

import httpx
import pytest
from nemo_helix_plugin.client.auth import StaticToken
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.community_plugins.client import AsyncCommunityPluginsClient
from nemo_helix_plugin.community_plugins.types import (
    EnableRequest,
    InstalledImagePlugin,
    InstallRequest,
    ManifestSource,
    PluginTaskRunRequest,
)
from nemo_helix_plugin.deployments.client import AsyncDeploymentsClient

import docker


@pytest.mark.skipif(
    not (os.environ.get("NHX_TEST_PHOENIX_IMAGE") or os.environ.get("NHX_TEST_PHOENIX_WHEEL_URL")),
    reason="requires an auth-enabled local Helix, a pinned Phoenix image or wheel, and a test HelixAdmin token",
)
async def test_installed_phoenix_callbacks(tmp_path: Path) -> None:
    api_source = (
        {"boot": {"wheel": {"url": wheel, "sha256": os.environ["NHX_TEST_PHOENIX_WHEEL_SHA256"]}}}
        if (wheel := os.environ.get("NHX_TEST_PHOENIX_WHEEL_URL"))
        else {"image": os.environ["NHX_TEST_PHOENIX_IMAGE"]}
    )
    name = f"phoenix-{uuid4().hex[:12]}"
    components: dict[str, object] = {"api": {"source": api_source, "port": 6007, "health": "/health"}}
    manifest = {
        "schema_version": 2,
        "plugin": {
            "name": name,
            "title": "Callback verification",
            "components": components,
            "permissions": ["workspaces.read", "intake.spans.list", "intake.spans.read"],
            "callback_workspaces": ["default"],
            "endpoints": [
                {
                    "method": method,
                    "access": "read" if method == "GET" else "write",
                    "path": "/v2/workspaces/{workspace}/" + suffix,
                    "upstream": {"component": "api", "path": "/v1/workspaces/{workspace}/" + suffix},
                }
                for method, suffix in [("GET", "projects"), ("GET", "spans"), ("POST", "spans")]
            ],
        },
    }
    controller_name = f"plugin-{name}-controller"
    controller_image = os.environ.get("NHX_TEST_PHOENIX_CONTROLLER_IMAGE")
    if controller_image:
        components["controller"] = {"source": {"image": controller_image}}
    task_image = os.environ.get("NHX_TEST_PHOENIX_TASK_IMAGE")
    if task_image:
        components["tasks"] = [
            {
                "name": "bundle-checksum",
                "source": {"image": task_image},
                "command": ["/usr/bin/sha256sum", "/opt/phoenix/ui/index.js"],
            }
        ]
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    base = "http://127.0.0.1:8080"
    token = os.environ["NHX_ACCESS_TOKEN"]
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=tmp_path)) as publisher:
        thread = Thread(target=publisher.serve_forever, daemon=True)
        thread.start()
        try:
            source = ManifestSource(url=f"http://127.0.0.1:{publisher.server_port}/manifest.json")
            async with (
                AsyncNemoClient(base_url=base, auth=StaticToken(token)) as client,
                httpx.AsyncClient(
                    base_url=base, headers={"authorization": f"Bearer {token}"}, trust_env=False, timeout=20
                ) as caller,
            ):
                plugins_client = AsyncCommunityPluginsClient.from_client(client)
                deployments_client = AsyncDeploymentsClient.from_client(client)
                preview = (await plugins_client.preview_plugin(body=source)).data()

                async def wait(status: str) -> None:
                    async with asyncio.timeout(180):
                        while True:
                            record = next(
                                (
                                    p
                                    for p in (await plugins_client.list_installed_plugins()).data().plugins
                                    if p.name == name
                                ),
                                None,
                            )
                            assert isinstance(record, InstalledImagePlugin) and record.status != "failed"
                            if record.status == status:
                                return
                            await asyncio.sleep(1)

                await plugins_client.install_plugin(
                    body=InstallRequest(url=source.url, manifest_sha256=preview.manifest_sha256, consent=True)
                )
                prefix = f"/apis/plugins/{name}/v2/workspaces/default"
                try:
                    await wait("ready")
                    cfg = (
                        await deployments_client.get_deployment_config(workspace="system", name=f"plugin-{name}-api")
                    ).data()
                    assert not cfg.auth_proxy_sidecar and cfg.workload_identity and not cfg.workload_identity.enabled
                    if wheel:
                        container = cfg.containers[0]
                        assert container.image == os.environ["NHX_PLUGIN_WHEEL_RUNTIME_IMAGE"]
                        assert not container.command and not container.args
                        env = {item.name: item.value for item in container.env}
                        assert env["NHX_PLUGIN_WHEEL_SHA256"] == os.environ["NHX_TEST_PHOENIX_WHEEL_SHA256"]
                    task_path = f"/apis/plugins/-/installed/{name}/task-runs"
                    task_body = PluginTaskRunRequest(
                        task="bundle-checksum", run_id=uuid4(), manifest_sha256=preview.manifest_sha256
                    )
                    run_deployment = None
                    if task_image:

                        async def submit():
                            return (await plugins_client.run_plugin_task(name=name, body=task_body)).data()

                        payload = task_body.model_dump(mode="json")
                        assert (await caller.post(task_path, json=payload | {"command": ["other"]})).status_code == 422
                        assert (
                            await caller.post(task_path, json=payload | {"manifest_sha256": "0" * 64})
                        ).status_code == 409
                        run_deployment = (await submit()).deployment
                        async with asyncio.timeout(120):
                            while True:
                                try:
                                    run = (
                                        await deployments_client.get_deployment(workspace="system", name=run_deployment)
                                    ).data()
                                    assert run.status != "FAILED", run.status_message
                                    if run.status == "SUCCEEDED":
                                        break
                                except NotFoundError:
                                    pass
                                await asyncio.sleep(1)
                        assert (await submit()).deployment == run_deployment
                        assert (
                            await deployments_client.get_deployment(workspace="system", name=run_deployment)
                        ).data().id == run.id
                        with closing(docker.from_env()) as dc:
                            tasks = dc.containers.list(
                                all=True, filters={"label": f"nemo.nvidia.com/deployment-name={run_deployment}"}
                            )
                            assert len(tasks) == 1
                            attrs = tasks[0].attrs
                            assert attrs["Config"]["Image"] == task_image
                            assert attrs["HostConfig"]["RestartPolicy"]["Name"] == "no" and not attrs["Mounts"]
                            assert not any(
                                v.startswith(("NHX_PLUGIN_", "NHX_WORKLOAD_IDENTITY_TOKEN_FILE="))
                                for v in attrs["Config"]["Env"]
                            )
                            assert b"/opt/phoenix/ui/index.js" in tasks[0].logs()
                    controller_id = None
                    if controller_image:
                        worker = (
                            await deployments_client.get_deployment(workspace="system", name=controller_name)
                        ).data()
                        controller_id = worker.id
                        assert controller_id and worker.status == "READY" and not worker.endpoints
                        with closing(docker.from_env()) as dc:
                            workers = dc.containers.list(
                                filters={"label": f"nemo.nvidia.com/deployment-name={controller_name}"}
                            )
                            assert len(workers) == 1
                            attrs = workers[0].attrs
                            assert attrs["Config"]["Image"] == controller_image and not attrs["Mounts"]
                            assert not any(
                                v.startswith(("NHX_PLUGIN_", "NHX_WORKLOAD_IDENTITY_TOKEN_FILE="))
                                for v in attrs["Config"]["Env"]
                            )
                    with closing(docker.from_env()) as docker_client:
                        containers = docker_client.containers.list(
                            filters={
                                "label": [
                                    "nemo.nvidia.com/deployment-workspace=system",
                                    f"nemo.nvidia.com/deployment-name=plugin-{name}-api",
                                ]
                            }
                        )
                        assert len(containers) == 1
                        assert not any(
                            v.startswith("NHX_WORKLOAD_IDENTITY_TOKEN_FILE=")
                            for v in containers[0].attrs["Config"]["Env"]
                        )
                    assert "data" in (await caller.get(prefix + "/projects")).raise_for_status().json()
                    if limited := os.environ.get("NHX_TEST_PLUGIN_ONLY_USER_TOKEN"):
                        # This user may invoke the plugin but lacks Intake API scope.
                        denied_read = await caller.get(
                            prefix + "/projects", headers={"authorization": f"Bearer {limited}"}
                        )
                        assert denied_read.status_code == 403 and "Intake request failed" in denied_read.text
                    assert (
                        "data"
                        in (await caller.get(prefix + "/spans", params={"project": name})).raise_for_status().json()
                    )
                    span = {
                        "name": "denied callback",
                        "context": {"trace_id": uuid4().hex, "span_id": uuid4().hex[:16]},
                        "span_kind": "AGENT",
                        "start_time": datetime.now(timezone.utc).isoformat(),
                    }
                    denied = await caller.post(prefix + "/spans", params={"project": name}, json={"spans": [span]})
                    assert denied.status_code == 403 and "Intake request failed" in denied.text
                    await plugins_client.set_plugin_enabled(name=name, body=EnableRequest(enabled=False))
                    assert (await caller.get(prefix + "/projects")).status_code == 404
                    await wait("disabled")
                    if run_deployment:
                        assert (await caller.post(task_path, json=task_body.model_dump(mode="json"))).status_code == 409
                        with pytest.raises(NotFoundError):
                            await deployments_client.get_deployment_config(workspace="system", name=run_deployment)
                    if controller_image:
                        with pytest.raises(NotFoundError):
                            await deployments_client.get_deployment(workspace="system", name=controller_name)
                    await plugins_client.set_plugin_enabled(name=name, body=EnableRequest(enabled=True))
                    await wait("ready")
                    if controller_image:
                        worker = (
                            await deployments_client.get_deployment(workspace="system", name=controller_name)
                        ).data()
                        assert worker.id != controller_id and worker.status == "READY"
                    assert (await caller.get(prefix + "/projects")).status_code == 200
                finally:
                    await plugins_client.uninstall_plugin(name=name)
                    assert (await caller.get(prefix + "/projects")).status_code == 404
                    names = [f"plugin-{name}-api", controller_name] if controller_image else [f"plugin-{name}-api"]
                    async with asyncio.timeout(180):
                        for config_name in names:
                            while True:
                                try:
                                    await deployments_client.get_deployment_config(workspace="system", name=config_name)
                                except NotFoundError:
                                    break
                                await asyncio.sleep(1)
        finally:
            publisher.shutdown()
            thread.join(timeout=5)
