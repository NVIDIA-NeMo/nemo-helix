# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the Docker E2E backend."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from nhx.testing.e2e import docker as docker_backend


class FakeDockerContainer:
    instances: list["FakeDockerContainer"] = []
    start_order: list[str] = []

    def __init__(self, image: str, **kwargs: Any):
        self.image = image
        self.kwargs = kwargs
        self.name: str | None = None
        self.network: object | None = None
        self.aliases: list[str] = []
        self.exposed_ports: list[int] = []
        self.env: dict[str, str] = {}
        self.volume_mappings: list[tuple[str, str, str]] = []
        self.container_kwargs: dict[str, Any] = {}
        self.stopped = False
        FakeDockerContainer.instances.append(self)

    def with_kwargs(self, **kwargs: Any) -> "FakeDockerContainer":
        self.container_kwargs.update(kwargs)
        return self

    def with_name(self, name: str) -> "FakeDockerContainer":
        self.name = name
        return self

    def with_network(self, network: object) -> "FakeDockerContainer":
        self.network = network
        return self

    def with_network_aliases(self, *aliases: str) -> "FakeDockerContainer":
        self.aliases.extend(aliases)
        return self

    def with_exposed_ports(self, *ports: int) -> "FakeDockerContainer":
        self.exposed_ports.extend(ports)
        return self

    def with_volume_mapping(self, source: str, target: str, mode: str) -> "FakeDockerContainer":
        self.volume_mappings.append((source, target, mode))
        return self

    def with_env(self, key: str, value: str) -> "FakeDockerContainer":
        self.env[key] = value
        return self

    def start(self) -> None:
        assert self.name is not None
        FakeDockerContainer.start_order.append(self.name)

    def stop(self) -> None:
        self.stopped = True

    def get_wrapped_container(self) -> object:
        return SimpleNamespace(
            status="running",
            short_id=self.name,
            reload=lambda: None,
            remove=lambda **_kwargs: None,
        )

    def get_exposed_port(self, _port: int) -> str:
        return "32768"

    def get_container_host_ip(self) -> str:
        return "localhost"


class FakeNetwork:
    def __init__(self):
        self.name = "nhx-e2e-test-network"
        self.created = False
        self.removed = False

    def create(self) -> None:
        self.created = True

    def remove(self) -> None:
        self.removed = True


def test_docker_backend_starts_clickhouse_sidecar_on_api_network(
    monkeypatch,
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("platform: {}\n")
    FakeDockerContainer.instances = []
    FakeDockerContainer.start_order = []

    monkeypatch.setattr(docker_backend, "DockerContainer", FakeDockerContainer)
    reap = Mock()
    monkeypatch.setattr(docker_backend, "_reap_job_resources", reap)
    monkeypatch.setattr(docker_backend, "Network", FakeNetwork)
    monkeypatch.setattr(docker_backend.Docker, "_wait_for_clickhouse_healthy", lambda _self: None)
    monkeypatch.setattr(docker_backend.Docker, "_wait_for_healthy", lambda _self, _container: None)
    monkeypatch.setattr(docker_backend.Docker, "_collect_logs", lambda _self: None)

    backend = docker_backend.Docker(config_path, registry="registry.example/nhx", tag="test-tag")

    try:
        backend.start()

        clickhouse_container, api_container = FakeDockerContainer.instances
        assert clickhouse_container.image == docker_backend.DEFAULT_E2E_CLICKHOUSE_IMAGE
        assert clickhouse_container.network is backend.network
        assert clickhouse_container.aliases == [docker_backend.NHX_CLICKHOUSE_NETWORK_ALIAS]
        assert clickhouse_container.env["CLICKHOUSE_SKIP_USER_SETUP"] == "1"

        assert api_container.name is not None and api_container.name.startswith(
            docker_backend.NHX_API_CONTAINER_NAME_PREFIX
        )
        assert api_container.env["NHX_JOBS_DOCKER_OWNER_ID"] == api_container.name
        defaults = json.loads(api_container.env["NHX_JOBS_EXECUTOR_DEFAULTS"])["docker"]
        assert defaults["resource_labels"] == {docker_backend.E2E_DOCKER_JOB_PARENT_LABEL: api_container.name}
        assert defaults["storage"]["volume_name"] == f"{api_container.name}-jobs"
        assert defaults["storage"]["volume_labels"] == defaults["resource_labels"]
        reap.assert_called_once_with()
        assert api_container.network is backend.network
        assert api_container.container_kwargs["user"] == "0:0"
        assert api_container.env["NHX_INTAKE_CLICKHOUSE_URL"] == docker_backend._clickhouse_api_url()
        assert api_container.env["NEMO_JOBS_DEFAULT_DOCKER_NETWORK"] == "nhx-e2e-test-network"
        assert api_container.env["NEMO_DEPLOYMENTS_DOCKER_NETWORK"] == "nhx-e2e-test-network"
        assert api_container.env["NEMO_DEPLOYMENTS_DOCKER_ENDPOINT_MODE"] == "network"
        assert api_container.env["NHX_IMAGE_REGISTRY"] == "registry.example/nhx"
        assert api_container.env["NHX_IMAGE_TAG"] == "test-tag"

        assert FakeDockerContainer.start_order == [
            clickhouse_container.name,
            api_container.name,
        ]
    finally:
        backend.stop()
    reap.assert_called_with(api_container.name)


@pytest.mark.parametrize("volume_name", [None, "nemo-jobs-storage", "external-volume"])
def test_job_resource_overrides_preserve_explicit_volumes(tmp_path, volume_name):
    config = tmp_path / "config.yaml"
    storage = {} if volume_name is None else {"volume_name": volume_name}
    original = {
        "jobs": {
            "executors": [
                {"provider": "cpu", "profile": "gpu", "backend": "docker", "config": {"storage": storage}},
                {"provider": "gpu", "profile": "gpu", "backend": "docker", "config": {"storage": storage}},
                {"provider": "subprocess", "profile": "default", "backend": "subprocess", "config": {}},
            ]
        }
    }
    config.write_text(json.dumps(original))
    env = docker_backend._job_resource_overrides(config, "nhx-api-test-owner")
    cpu, gpu, subprocess = json.loads(env["NHX_JOBS_EXECUTORS"])
    for executor in (cpu, gpu):
        actual = executor["config"]
        assert actual["resource_labels"] == {docker_backend.E2E_DOCKER_JOB_PARENT_LABEL: "nhx-api-test-owner"}
        assert actual["storage"]["volume_name"] == (volume_name or "nhx-api-test-owner-jobs")
        if volume_name:
            assert "volume_labels" not in actual["storage"]
        else:
            assert actual["storage"]["volume_labels"] == actual["resource_labels"]
    assert subprocess == original["jobs"]["executors"][2]
    assert json.loads(config.read_text()) == original


def test_job_resource_overrides_preserve_an_inherited_explicit_volume(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(
        json.dumps(
            {
                "jobs": {
                    "executor_defaults": {
                        "docker": {
                            "storage": {
                                "volume_name": "nemo-jobs-storage",
                                "volume_labels": {"owner": "operator"},
                            }
                        }
                    },
                    "executors": [{"provider": "gpu", "profile": "gpu", "backend": "docker", "config": {}}],
                }
            }
        )
    )
    env = docker_backend._job_resource_overrides(config, "nhx-api-test-owner")
    defaults = json.loads(env["NHX_JOBS_EXECUTOR_DEFAULTS"])["docker"]
    [gpu] = json.loads(env["NHX_JOBS_EXECUTORS"])
    assert (
        defaults["storage"]
        == gpu["config"]["storage"]
        == {
            "volume_name": "nemo-jobs-storage",
            "volume_labels": {"owner": "operator"},
        }
    )


def test_reap_interrupted_platform_skips_live_peers_and_unowned_storage(monkeypatch):
    client = Mock()
    monkeypatch.setattr(docker_backend, "docker_from_env", lambda: client)
    label = docker_backend.E2E_DOCKER_JOB_PARENT_LABEL
    live, gone, stopped = "nhx-api-test-live", "nhx-api-test-gone", "nhx-api-test-stopped"

    def _missing_if_gone(name):
        if name == gone:
            raise docker_backend.NotFound("removed")
        return Mock(status="exited" if name == stopped else "running")

    client.containers.get.side_effect = _missing_if_gone
    job, peer = Mock(labels={label: gone}), Mock(labels={label: live})
    scratch, shared = Mock(attrs={"Labels": {label: gone}}), Mock(attrs={"Labels": {}})
    interrupted = Mock(labels={label: stopped})
    client.containers.list.return_value = [job, peer, interrupted]
    client.volumes.list.return_value = [scratch, shared]
    docker_backend._reap_job_resources()

    client.containers.list.assert_called_once_with(all=True, filters={"label": label})
    client.volumes.list.assert_called_once_with(filters={"label": label})
    job.remove.assert_called_once_with(force=True, v=True)
    scratch.remove.assert_called_once_with()
    interrupted.remove.assert_called_once_with(force=True, v=True)
    peer.remove.assert_not_called()
    shared.remove.assert_not_called()


@pytest.mark.parametrize("error", [docker_backend.DockerException("busy"), docker_backend.RequestException("timeout")])
def test_reap_continues_after_a_resource_removal_fails(monkeypatch, error):
    client = Mock()
    monkeypatch.setattr(docker_backend, "docker_from_env", lambda: client)
    client.containers.get.side_effect = docker_backend.NotFound("removed")
    label = docker_backend.E2E_DOCKER_JOB_PARENT_LABEL
    broken, healthy = Mock(labels={label: "nhx-api-test-gone"}), Mock(labels={label: "nhx-api-test-gone"})
    broken.remove.side_effect = error
    volume = Mock(attrs={"Labels": {label: "nhx-api-test-gone"}})
    client.containers.list.return_value = [broken, healthy]
    client.volumes.list.return_value = [volume]
    docker_backend._reap_job_resources()
    healthy.remove.assert_called_once_with(force=True, v=True)
    volume.remove.assert_called_once_with()
    client.close.assert_called_once_with()


def test_reap_closes_client_after_transport_failure(monkeypatch):
    client = Mock()
    monkeypatch.setattr(docker_backend, "docker_from_env", lambda: client)
    client.containers.list.side_effect = docker_backend.RequestException("timeout")
    docker_backend._reap_job_resources()
    client.close.assert_called_once_with()


def test_clickhouse_image_can_be_overridden(monkeypatch) -> None:
    monkeypatch.setenv("NHX_E2E_CLICKHOUSE_IMAGE", "example/clickhouse:test")

    assert docker_backend._clickhouse_image() == "example/clickhouse:test"


def _health_check_backend(monkeypatch, tmp_path: Path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("platform: {}\n")
    backend = docker_backend.Docker(config_path, registry="registry.example/nhx", tag="test-tag")
    container = Mock()
    container.get_container_host_ip.return_value = "localhost"
    container.get_logs.return_value = (b"", b"")
    backend.container = container
    backend._host_port = 32768
    elapsed = [0.0]

    def advance(seconds: float) -> None:
        elapsed[0] += seconds

    monkeypatch.setattr(docker_backend, "time", SimpleNamespace(monotonic=lambda: elapsed[0], sleep=advance))
    return backend, container, elapsed


@pytest.mark.parametrize("failure", ["unready", "connection"])
def test_api_health_wait_allows_cold_start_over_one_minute(monkeypatch, tmp_path: Path, failure: str) -> None:
    backend, container, elapsed = _health_check_backend(monkeypatch, tmp_path)

    def health_response(*_args, **_kwargs):
        if elapsed[0] >= 75:
            return httpx.Response(200)
        if failure == "connection":
            raise httpx.ConnectError("API has not started yet")
        return httpx.Response(503, json={"status": "not_ready"})

    request = Mock(side_effect=health_response)
    monkeypatch.setattr(docker_backend, "httpx", SimpleNamespace(get=request, RequestError=httpx.RequestError))

    backend._wait_for_healthy(container)

    assert elapsed[0] == 75
    request.assert_called_with("http://localhost:32768/health/ready", timeout=5.0)


def test_api_health_timeout_includes_last_readiness_response(monkeypatch, tmp_path: Path) -> None:
    backend, container, elapsed = _health_check_backend(monkeypatch, tmp_path)
    monkeypatch.setattr(
        docker_backend,
        "httpx",
        SimpleNamespace(
            get=Mock(return_value=httpx.Response(503, text='{"not_ready": ["builder-queue"]}')),
            RequestError=httpx.RequestError,
        ),
    )

    with pytest.raises(RuntimeError, match="Health check returned status 503.*builder-queue"):
        backend._wait_for_healthy(container)

    assert elapsed[0] == docker_backend.STARTUP_TIMEOUT_SECONDS
