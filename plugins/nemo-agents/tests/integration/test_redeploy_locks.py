# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
import time_machine
from fastapi.testclient import TestClient
from nemo_agents_plugin.api.v2.redeploy_lock import require_redeploy_lock
from nemo_agents_plugin.service import AgentsService
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import create_test_client


@pytest.mark.integration
def test_only_one_redeploy_can_hold_the_agent_lock() -> None:
    with (
        create_test_client(lambda: NemoServiceAdapter(AgentsService()), client_type=TestClient) as client,
        patch("nemo_agents_plugin.api.v2.agents.datetime", wraps=datetime) as clock,
    ):
        started = datetime.now(UTC)
        clock.now.return_value = started
        workspace = "/apis/agents/v2/workspaces/default"
        assert client.get(f"{workspace}/deployment-modes").json()["supports_redeploy_locks"] is True
        paths = [f"{workspace}/agents/calc/redeploy-locks/{uuid4()}" for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            winner, loser = sorted(pool.map(client.put, paths), key=lambda response: response.status_code)
        assert (winner.status_code, loser.status_code) == (204, 409)
        assert client.put(winner.request.url).status_code == 204
        assert client.put(f"{workspace}/agents/other/redeploy-locks/{uuid4()}").status_code == 204
        clock.now.return_value = started + timedelta(seconds=20)
        assert client.patch(winner.request.url).status_code == 204
        clock.now.return_value = started + timedelta(seconds=60)
        assert client.put(loser.request.url).status_code == 409
        clock.now.return_value = started + timedelta(seconds=80)
        assert client.patch(winner.request.url).status_code == 409
        assert client.put(loser.request.url).status_code == 204
        assert client.delete(winner.request.url).status_code == 409
        assert client.patch(winner.request.url).status_code == 409
        assert client.delete(loser.request.url).status_code == 204
        assert client.patch(loser.request.url).status_code == 409


@pytest.mark.integration
def test_delayed_redeploy_cannot_delete_replacement() -> None:
    with (
        create_test_client(lambda: NemoServiceAdapter(AgentsService()), client_type=TestClient) as client,
        time_machine.travel(datetime.now(UTC), tick=False) as clock,
    ):
        base = "/apis/agents/v2/workspaces/default"
        agent = f"{base}/agents/calc"
        deployment = f"{base}/deployments/fixed"
        first, second = str(uuid4()), str(uuid4())
        stale = {"redeploy_lock_id": first}
        owner = {"redeploy_lock_id": second}
        body = {"name": "calc", "config_format": "nat-workflow-v1", "config": {"workflow": {"_type": "react_agent"}}}

        assert client.post(f"{base}/agents", json=body).status_code == 201
        assert client.put(f"{agent}/redeploy-locks/{first}").status_code == 204
        delayed = client.build_request("DELETE", agent, params=stale)
        clock.shift(timedelta(seconds=61))
        assert client.delete(agent, params=stale).status_code == 409
        assert client.put(f"{agent}/redeploy-locks/{second}").status_code == 204
        assert client.delete(agent, params=owner).status_code == 204
        assert client.post(f"{base}/agents", json=body, params=stale).status_code == 409
        replacement = client.post(f"{base}/agents", json=body, params=owner)
        assert replacement.status_code == 201

        assert client.send(delayed).status_code == 409
        assert client.delete(agent).status_code == 409
        assert client.get(agent).json()["id"] == replacement.json()["id"]

        dep_body = {"name": "fixed", "agent": "calc", "deployment_mode": "subprocess"}
        assert client.post(f"{base}/deployments", json=dep_body, params=stale).status_code == 409
        assert client.post(f"{base}/deployments", json=dep_body, params=owner).status_code == 201
        assert client.delete(deployment, params=stale).status_code == 409
        assert client.delete(deployment).status_code == 409
        assert client.delete(f"{agent}/redeploy-locks/{second}").status_code == 204
        assert client.delete(deployment, params=stale).status_code == 409
        assert client.get(deployment).json()["status"] == "pending"
        assert client.delete(deployment).status_code == 204
        assert client.delete(agent, params=stale).status_code == 409
        assert client.delete(agent).status_code == 204


@pytest.mark.integration
def test_redeploy_starting_after_the_lock_check_rejects_the_agent_update() -> None:
    with create_test_client(lambda: NemoServiceAdapter(AgentsService()), client_type=TestClient) as client:
        base = "/apis/agents/v2/workspaces/default"
        agent = f"{base}/agents/calc"
        lock = f"{agent}/redeploy-locks/{uuid4()}"
        body = {
            "name": "calc",
            "labels": {"team": "support"},
            "config_format": "nat-workflow-v1",
            "config": {"workflow": {"_type": "react_agent"}},
        }
        assert client.post(f"{base}/agents", json=body).status_code == 201
        assert client.patch(agent, json={"labels": {"team": "platform"}}).status_code == 200

        async def check_then_start_redeploy(*args: Any) -> None:
            await require_redeploy_lock(*args)
            assert (await asyncio.to_thread(client.put, lock)).status_code == 204

        with patch("nemo_agents_plugin.api.v2.agents.require_redeploy_lock", check_then_start_redeploy):
            assert client.patch(agent, json={"labels": {"team": "late"}}).status_code == 409

        assert client.get(agent).json()["labels"] == {"team": "platform"}
        assert client.patch(agent, json={"labels": {"team": "late"}}).status_code == 409
        assert client.delete(lock).status_code == 204
        assert client.patch(agent, json={"labels": {"team": "late"}}).status_code == 200
