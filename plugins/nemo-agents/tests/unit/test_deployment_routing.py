# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""How the agents plugin decides the address it dials for a deployment."""

from __future__ import annotations

import pytest
from nemo_agents_plugin.config import AgentsConfig, DeploymentsRunnerConfig
from nemo_agents_plugin.deployment_routing import get_deployment_transport
from nemo_agents_plugin.entities import AgentDeployment, DeploymentMode, Endpoint
from nemo_agents_plugin.runner.deployments_backend import docker_resource_scope
from nemo_deployments_plugin.config import DeploymentsConfig, ExecutorConfigEntry
from nemo_deployments_plugin.endpoint_transport import DIRECT


def _deployment(mode: DeploymentMode) -> AgentDeployment:
    return AgentDeployment(
        name="dep",
        workspace="default",
        agent="calc",
        status="running",
        endpoint="http://localhost:9001" if mode == "subprocess" else "",
        deployment_mode=mode,
        endpoints=[] if mode == "subprocess" else [Endpoint(name="http", url="http://x:1")],
    )


@pytest.fixture
def executors(monkeypatch: pytest.MonkeyPatch) -> None:
    deployments = DeploymentsConfig(
        executors=[
            ExecutorConfigEntry(name="local-docker", backend="docker"),
            ExecutorConfigEntry(name="local-k8s", backend="k8s"),
            ExecutorConfigEntry(
                name="openshell",
                backend="openshell",
                config={"gateway_endpoint": "https://openshell.openshell.svc:8080"},
            ),
        ],
        default_executor="local-docker",
    )
    agents = AgentsConfig(
        deployments=DeploymentsRunnerConfig(
            docker_executor="local-docker", k8s_executor="local-k8s", openshell_executor="openshell"
        )
    )
    monkeypatch.setattr(DeploymentsConfig, "get", classmethod(lambda cls: deployments))
    monkeypatch.setattr(AgentsConfig, "get", classmethod(lambda cls: agents))


def test_subprocess_deployments_are_always_direct(executors: None) -> None:
    assert get_deployment_transport(_deployment("subprocess")) is DIRECT


def test_container_mode_follows_the_executor_the_deploy_path_chose(executors: None) -> None:
    assert get_deployment_transport(_deployment("docker")) is DIRECT
    assert get_deployment_transport(_deployment("k8s")) is DIRECT
    assert get_deployment_transport(_deployment("openshell")).connect_base == "https://openshell.openshell.svc:8080"


def test_docker_resource_scope_follows_the_docker_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    deployments = DeploymentsConfig(
        executors=[ExecutorConfigEntry(name="local-docker", backend="docker", config={"resource_scope": "team-a"})],
        default_executor="local-docker",
    )
    monkeypatch.setattr(DeploymentsConfig, "get", classmethod(lambda cls: deployments))

    assert docker_resource_scope(AgentsConfig()) == "team-a"


def test_docker_resource_scope_defaults_without_a_docker_executor(executors: None) -> None:
    agents = AgentsConfig(deployments=DeploymentsRunnerConfig(docker_executor="local-k8s"))

    assert docker_resource_scope(agents) == "default"
