# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import httpx
import pytest
from nemo_helix_plugin.client.errors import NemoTransportError
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.deployable_plugins.client import AsyncDeployablePluginsClient, DeployablePluginsClient
from nemo_helix_plugin.deployable_plugins.management import EnableRequest, InstallationPrecondition, InstallRequest


@pytest.mark.parametrize("operation", ["install", "disable", "uninstall"])
def test_ambiguous_write_never_retried_by_sync_client(operation: str) -> None:
    calls = []

    def lost_response(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        raise httpx.ReadTimeout("response lost after dispatch", request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(lost_response)) as http_client,
        DeployablePluginsClient(
            base_url="http://test", http_client=http_client, retry=RetryPolicy(max_retries=3)
        ) as client,
    ):
        with pytest.raises(NemoTransportError):
            if operation == "install":
                client.install_plugin(
                    body=InstallRequest(url="https://publisher.test/plugin", manifest_sha256="a" * 64, consent=True)
                )
            elif operation == "disable":
                client.set_plugin_enabled(name="phoenix", body=EnableRequest(enabled=False, if_revision="reviewed"))
            else:
                client.uninstall_plugin(name="phoenix", query_params=InstallationPrecondition(if_revision="reviewed"))
    assert len(calls) == 1


async def test_async_client_obeys_same_veto() -> None:
    calls = []

    def lost_response(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        raise httpx.ReadTimeout("response lost after dispatch", request=request)

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(lost_response)) as http_client,
        AsyncDeployablePluginsClient(
            base_url="http://test", http_client=http_client, retry=RetryPolicy(max_retries=3)
        ) as client,
    ):
        with pytest.raises(NemoTransportError):
            await client.uninstall_plugin(name="phoenix", query_params=InstallationPrecondition(if_revision="reviewed"))
    assert calls == ["DELETE"]
