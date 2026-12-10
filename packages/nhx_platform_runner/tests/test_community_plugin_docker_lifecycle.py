# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in against a disposable local Helix with entities, plugins and the Docker deployments controller."""

import asyncio
import json
import os
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

import httpx
import pytest
from nemo_helix_plugin.auth.workload_delegations import SYSTEM_WORKSPACE
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.community_plugins.client import AsyncCommunityPluginsClient
from nemo_helix_plugin.community_plugins.types import (
    EnableRequest,
    InstalledImagePlugin,
    InstallRequest,
    ManifestSource,
)
from nemo_helix_plugin.deployments.client import AsyncDeploymentsClient


@pytest.mark.skipif(
    not os.environ.get("NHX_TEST_CHRISTMAS_IMAGE"), reason="requires a local Helix and the Christmas image by digest"
)
async def test_recreated_workload_keeps_consent_and_config(tmp_path: Path) -> None:
    name = f"calendar-{uuid4().hex[:12]}"
    config_name = f"plugin-{name}-api"
    path = "/v2/workspaces/{workspace}/is-it-christmas"
    doc = {
        "schema_version": 2,
        "plugin": {
            "name": name,
            "title": "Christmas",
            "components": {
                "api": {"source": {"image": os.environ["NHX_TEST_CHRISTMAS_IMAGE"]}, "port": 6010, "health": "/health"}
            },
            "endpoints": [
                {
                    "method": "GET",
                    "path": path,
                    "access": "read",
                    "upstream": {"component": "api", "path": "/v1/workspaces/{workspace}/is-it-christmas"},
                }
            ],
        },
    }
    (tmp_path / "plugin.json").write_text(json.dumps(doc))
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=tmp_path)) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            source = ManifestSource(url=f"http://127.0.0.1:{server.server_port}/plugin.json")
            base_url = "http://127.0.0.1:8080"
            async with (
                AsyncNemoClient(base_url=base_url) as client,
                httpx.AsyncClient(base_url=base_url, trust_env=False) as browser,
            ):
                plugins_client = AsyncCommunityPluginsClient.from_client(client)
                deployments_client = AsyncDeploymentsClient.from_client(client)
                digest = (await plugins_client.preview_plugin(body=source)).data().manifest_sha256
                gw = f"/apis/plugins/{name}" + path.format(workspace="default") + "?date=2026-12-25"

                async def wait_for(status: str) -> None:
                    async with asyncio.timeout(180):
                        while True:
                            entries = (await plugins_client.list_installed_plugins()).data().plugins
                            row = next((r for r in entries if r.name == name), None)
                            assert isinstance(row, InstalledImagePlugin) and row.manifest_sha256 == digest
                            assert row.status != "failed"
                            if row.status == status:
                                return
                            await asyncio.sleep(1)

                await plugins_client.install_plugin(
                    body=InstallRequest(url=source.url, manifest_sha256=digest, consent=True)
                )
                try:
                    await wait_for("ready")
                    config = (
                        await deployments_client.get_deployment_config(name=config_name, workspace=SYSTEM_WORKSPACE)
                    ).data()
                    first = (
                        await deployments_client.get_deployment(name=config_name, workspace=SYSTEM_WORKSPACE)
                    ).data()
                    direct = first.endpoints[0].url + "/v1/workspaces/default/is-it-christmas"
                    assert (await browser.get(direct)).status_code == 401
                    assert (await browser.get(gw)).raise_for_status().json()["is_christmas"]
                    await plugins_client.set_plugin_enabled(name=name, body=EnableRequest(enabled=False))
                    assert (await browser.get(gw)).status_code == 404
                    await wait_for("disabled")
                    with pytest.raises(NotFoundError):
                        await deployments_client.get_deployment(name=config_name, workspace=SYSTEM_WORKSPACE)
                    await plugins_client.set_plugin_enabled(name=name, body=EnableRequest(enabled=True))
                    await wait_for("ready")
                    second = (
                        await deployments_client.get_deployment(name=config_name, workspace=SYSTEM_WORKSPACE)
                    ).data()
                    assert first.id and second.id and second.id != first.id
                    assert (
                        await deployments_client.get_deployment_config(name=config_name, workspace=SYSTEM_WORKSPACE)
                    ).data().id == config.id
                    assert (await browser.get(gw)).raise_for_status().json()["is_christmas"]
                finally:
                    await plugins_client.uninstall_plugin(name=name)
                    assert (await browser.get(gw)).status_code == 404
                    async with asyncio.timeout(180):
                        while True:
                            try:
                                await deployments_client.get_deployment_config(
                                    name=config_name, workspace=SYSTEM_WORKSPACE
                                )
                            except NotFoundError:
                                break
                            await asyncio.sleep(1)
        finally:
            server.shutdown()
            thread.join(timeout=5)
