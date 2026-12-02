# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from nemo_agents_plugin.service import AgentsService
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import create_test_client


@pytest.mark.integration
def test_only_one_redeploy_can_hold_the_agent_lock() -> None:
    with create_test_client(lambda: NemoServiceAdapter(AgentsService()), client_type=TestClient) as client:
        workspace = "/apis/agents/v2/workspaces/default"
        assert client.get(f"{workspace}/deployment-modes").json()["supports_redeploy_locks"] is True
        paths = [f"{workspace}/agents/calc/redeploy-locks/{uuid4()}" for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            winner, loser = sorted(pool.map(client.put, paths), key=lambda response: response.status_code)
        assert (winner.status_code, loser.status_code) == (204, 409)
        assert client.put(winner.request.url).status_code == 204
        assert client.put(f"{workspace}/agents/other/redeploy-locks/{uuid4()}").status_code == 204
        assert client.delete(winner.request.url).status_code == 204
        assert client.put(loser.request.url).status_code == 204
        assert client.delete(winner.request.url).status_code == 409
