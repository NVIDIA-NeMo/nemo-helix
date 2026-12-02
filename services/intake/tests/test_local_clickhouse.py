# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for local ClickHouse provisioning and ownership."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest
from docker.errors import APIError, DockerException, NotFound
from nhx.intake import local_clickhouse
from nhx.intake.config import (
    DEFAULT_CLICKHOUSE_DIGEST,
    DEFAULT_CLICKHOUSE_IMAGE,
    ClickHouseConfig,
    should_provision_local_clickhouse,
)
from nhx.intake.local_clickhouse import (
    CLICKHOUSE_DATA_PATH,
    CLICKHOUSE_HTTP_PORT_KEY,
    CLICKHOUSE_NATIVE_PORT_KEY,
    CLICKHOUSE_VERSION,
    LEGACY_CONTAINER_NAME,
    DockerUnavailableError,
    LocalClickHouseProvisioningError,
    ProvisioningMode,
    _check_clickhouse_data_directory_access,
    _ensure_data_directory_identity,
    _expected_labels,
    _managed_container_name,
    _reconcile_local_clickhouse,
    _wait_until_ready,
    check_local_clickhouse_data_directory,
    main,
    remove_local_clickhouse,
    stop_local_clickhouse,
)
from nhx.intake.spans.clickhouse_client import ClickHouseSettings
from nhx.testing.e2e.docker import DEFAULT_E2E_CLICKHOUSE_IMAGE


@dataclass
class FakeExecResult:
    exit_code: int = 0
    output: bytes = b""


class FakeContainer:
    def __init__(
        self,
        *,
        name: str,
        image: str,
        labels: dict[str, str] | None = None,
        data_dir: Path | None = None,
        status: str = "running",
        host_port: int = 55123,
        user: str = "default",
        password: str = "",
        exec_results: list[FakeExecResult] | None = None,
    ) -> None:
        self.name = name
        self.status = status
        self.labels = labels or {}
        self.ports = {CLICKHOUSE_HTTP_PORT_KEY: [{"HostIp": "127.0.0.1", "HostPort": str(host_port)}]}
        self.attrs = {
            "Config": {
                "Image": image,
                "Env": [f"CLICKHOUSE_USER={user}", f"CLICKHOUSE_PASSWORD={password}"],
            },
            "Mounts": (
                [{"Source": str(data_dir), "Destination": CLICKHOUSE_DATA_PATH}] if data_dir is not None else []
            ),
        }
        self.started = False
        self.stopped = False
        self.removed = False
        self.restart_policy_updates: list[dict[str, str]] = []
        self.exec_calls: list[tuple[list[str], str | None]] = []
        self.exec_results = list(exec_results or [])

    def reload(self) -> None:
        return None

    def start(self) -> None:
        self.started = True
        self.status = "running"

    def stop(self, *, timeout: int) -> None:
        assert timeout == 30
        self.stopped = True
        self.status = "exited"

    def update(self, *, restart_policy: dict[str, str]) -> None:
        self.restart_policy_updates.append(restart_policy)

    def exec_run(self, command: list[str], *, user: str | None = None) -> FakeExecResult:
        self.exec_calls.append((command, user))
        return self.exec_results.pop(0) if self.exec_results else FakeExecResult()

    def remove(self) -> None:
        self.removed = True


class FakeContainers:
    def __init__(self, containers: dict[str, FakeContainer] | None = None) -> None:
        self._containers = containers or {}
        self.run_calls: list[dict[str, object]] = []
        self.run_errors: list[Exception] = []
        self.on_run: Callable[[], None] | None = None

    def get(self, name: str) -> FakeContainer:
        container = self._containers.get(name)
        if container is None or container.removed:
            raise NotFound("missing")
        return container

    def run(self, **kwargs: object) -> FakeContainer:
        self.run_calls.append(kwargs)
        if self.on_run is not None:
            self.on_run()
        if self.run_errors:
            raise self.run_errors.pop(0)
        name = str(kwargs["name"])
        image = str(kwargs["image"])
        labels_value = kwargs["labels"]
        environment_value = kwargs["environment"]
        volumes_value = kwargs["volumes"]
        assert isinstance(labels_value, dict)
        assert isinstance(environment_value, dict)
        assert isinstance(volumes_value, dict)
        labels = {str(key): str(value) for key, value in labels_value.items()}
        environment = cast(dict[str, object], environment_value)
        volumes = {str(key): value for key, value in volumes_value.items()}
        data_dir = Path(next(iter(volumes)))
        ports = cast(dict[str, tuple[str, int | None]], kwargs["ports"])
        http_binding = ports[CLICKHOUSE_HTTP_PORT_KEY]
        host_port = http_binding[1] or 55123
        container = FakeContainer(
            name=name,
            image=image,
            labels=labels,
            data_dir=data_dir,
            host_port=host_port,
            user=str(environment["CLICKHOUSE_USER"]),
            password=str(environment["CLICKHOUSE_PASSWORD"]),
        )
        self._containers[name] = container
        return container


class FakeDockerClient:
    def __init__(self, containers: dict[str, FakeContainer] | None = None) -> None:
        self.containers = FakeContainers(containers)
        self.images = SimpleNamespace(get=MagicMock(), pull=MagicMock())
        self.api = SimpleNamespace(timeout=None)
        self.pinged = False
        self.ping_timeout: float | None = None
        self.closed = False

    def ping(self) -> bool:
        self.pinged = True
        self.ping_timeout = self.api.timeout
        return True

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def settings() -> ClickHouseSettings:
    return ClickHouseSettings(
        url="http://localhost:8123",
        user="default",
        password="",
        database="intake",
    )


def _patch_reconciliation(monkeypatch: pytest.MonkeyPatch, client: FakeDockerClient, tmp_path: Path) -> None:
    monkeypatch.setenv("NHX_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("nhx.intake.local_clickhouse._wait_until_ready", lambda _settings: None)
    monkeypatch.setattr("nhx.intake.local_clickhouse.docker_from_env", lambda **_kwargs: client)


def test_default_unconfigured_url_is_locally_managed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NHX_INTAKE_CLICKHOUSE_URL", raising=False)

    assert should_provision_local_clickhouse(ClickHouseConfig()) is True


def test_clickhouse_data_directory_is_verified_without_changing_permissions() -> None:
    container = FakeContainer(name="clickhouse", image="clickhouse/clickhouse-server")

    _check_clickhouse_data_directory_access(container)

    assert container.exec_calls == [
        (
            [
                "sh",
                "-c",
                "mkdir -p /var/lib/clickhouse/tmp && "
                'probe=$(mktemp /var/lib/clickhouse/tmp/.nhx-write-probe.XXXXXX) && rm -f "$probe"',
            ],
            "clickhouse",
        ),
    ]


def test_clickhouse_data_directory_reports_nonwritable_directory() -> None:
    container = FakeContainer(
        name="clickhouse",
        image="clickhouse/clickhouse-server",
        exec_results=[FakeExecResult(exit_code=1, output=b"Permission denied")],
    )

    with pytest.raises(
        LocalClickHouseProvisioningError, match="not writable by the clickhouse user: Permission denied"
    ):
        _check_clickhouse_data_directory_access(container)


def test_local_clickhouse_readiness_checks_managed_data_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    name = _managed_container_name(data_dir)
    container = FakeContainer(
        name=name,
        image=DEFAULT_CLICKHOUSE_IMAGE,
        labels=_expected_labels(data_dir, data_instance_id),
        data_dir=data_dir,
    )
    client = FakeDockerClient({name: container})
    monkeypatch.setattr("nhx.intake.local_clickhouse.docker_from_env", lambda **_kwargs: client)

    asyncio.run(check_local_clickhouse_data_directory(data_dir=data_dir))

    assert len(container.exec_calls) == 1
    assert container.exec_calls[0][1] == "clickhouse"
    assert client.closed is True


def test_explicit_default_url_is_externally_managed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NHX_INTAKE_CLICKHOUSE_URL", "http://localhost:8123")

    assert should_provision_local_clickhouse(ClickHouseConfig()) is False


def test_nondefault_config_url_is_externally_managed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NHX_INTAKE_CLICKHOUSE_URL", raising=False)

    assert should_provision_local_clickhouse(ClickHouseConfig(url="https://clickhouse.example.com")) is False


def test_managed_container_config_uses_namespaced_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLICKHOUSE_IMAGE", "ignored:latest")
    monkeypatch.setenv("CLICKHOUSE_DATA_DIR", str(tmp_path / "ignored"))
    monkeypatch.setenv("NHX_INTAKE_CLICKHOUSE_IMAGE", "clickhouse/clickhouse-server:custom")
    monkeypatch.setenv("NHX_INTAKE_CLICKHOUSE_DATA_DIR", str(tmp_path / "configured"))

    config = ClickHouseConfig()

    assert config.image == "clickhouse/clickhouse-server:custom"
    assert config.data_dir == tmp_path / "configured"


def test_reconcile_creates_data_directory_owned_container_with_dynamic_loopback_port(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    client = FakeDockerClient()
    _patch_reconciliation(monkeypatch, client, tmp_path)

    url = _reconcile_local_clickhouse(settings)

    assert url == "http://127.0.0.1:55123"
    assert client.pinged is True
    assert client.closed is True
    assert len(client.containers.run_calls) == 1
    run = client.containers.run_calls[0]
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    assert run["name"] == _managed_container_name(data_dir)
    assert run["ports"] == {CLICKHOUSE_HTTP_PORT_KEY: ("127.0.0.1", 0)}
    assert run["restart_policy"] == {"Name": "no"}


def test_reconcile_reuses_matching_container(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    name = _managed_container_name(data_dir)
    image = DEFAULT_CLICKHOUSE_IMAGE
    data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    container = FakeContainer(
        name=name,
        image=image,
        labels=_expected_labels(data_dir, data_instance_id),
        data_dir=data_dir,
        host_port=55234,
    )
    client = FakeDockerClient({name: container})
    _patch_reconciliation(monkeypatch, client, tmp_path)

    url = _reconcile_local_clickhouse(settings)

    assert url == "http://127.0.0.1:55234"
    assert client.containers.run_calls == []
    assert container.restart_policy_updates == [{"Name": "no"}]


def test_reconcile_restarts_stopped_matching_container(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    name = _managed_container_name(data_dir)
    image = DEFAULT_CLICKHOUSE_IMAGE
    data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    container = FakeContainer(
        name=name,
        image=image,
        labels=_expected_labels(data_dir, data_instance_id),
        data_dir=data_dir,
        status="exited",
    )
    client = FakeDockerClient({name: container})
    _patch_reconciliation(monkeypatch, client, tmp_path)

    _reconcile_local_clickhouse(settings)

    assert container.started is True


def test_reconcile_rejects_container_identity_collision(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    name = _managed_container_name(data_dir)
    image = DEFAULT_CLICKHOUSE_IMAGE
    container = FakeContainer(name=name, image=image, labels={}, data_dir=data_dir)
    client = FakeDockerClient({name: container})
    _patch_reconciliation(monkeypatch, client, tmp_path)

    with pytest.raises(LocalClickHouseProvisioningError, match="Container name collision"):
        _reconcile_local_clickhouse(settings)

    assert client.closed is True


def test_reconcile_adopts_legacy_container(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    image = DEFAULT_CLICKHOUSE_IMAGE
    legacy = FakeContainer(name=LEGACY_CONTAINER_NAME, image=image, data_dir=data_dir, host_port=8123)
    client = FakeDockerClient({LEGACY_CONTAINER_NAME: legacy})
    _patch_reconciliation(monkeypatch, client, tmp_path)

    url = _reconcile_local_clickhouse(settings)

    assert url == "http://127.0.0.1:8123"
    assert client.containers.run_calls == []
    assert remove_local_clickhouse(data_dir=data_dir) is True
    assert legacy.stopped is True
    assert legacy.removed is True


def test_reconcile_does_not_adopt_legacy_container_without_expected_data_mount(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    image = DEFAULT_CLICKHOUSE_IMAGE
    legacy = FakeContainer(name=LEGACY_CONTAINER_NAME, image=image, host_port=8123)
    client = FakeDockerClient({LEGACY_CONTAINER_NAME: legacy})
    _patch_reconciliation(monkeypatch, client, tmp_path)

    assert _reconcile_local_clickhouse(settings) == "http://127.0.0.1:55123"
    assert len(client.containers.run_calls) == 1
    assert client.containers.run_calls[0]["name"] == _managed_container_name((tmp_path / "intake-clickhouse").resolve())
    assert legacy.removed is False


def test_legacy_compatibility_mode_preserves_container_name_and_ports(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    client = FakeDockerClient()
    _patch_reconciliation(monkeypatch, client, tmp_path)

    url = _reconcile_local_clickhouse(settings, mode=ProvisioningMode.LEGACY_COMPATIBILITY)

    assert url == "http://127.0.0.1:8123"
    run = client.containers.run_calls[0]
    assert run["name"] == LEGACY_CONTAINER_NAME
    assert run["ports"] == {
        CLICKHOUSE_HTTP_PORT_KEY: ("127.0.0.1", 8123),
        CLICKHOUSE_NATIVE_PORT_KEY: ("127.0.0.1", 9000),
    }


def test_reconcile_reports_docker_daemon_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    settings: ClickHouseSettings,
) -> None:
    docker_factory = MagicMock(side_effect=DockerException("daemon not running"))
    monkeypatch.setattr("nhx.intake.local_clickhouse.docker_from_env", docker_factory)

    with pytest.raises(DockerUnavailableError, match="Docker daemon is unavailable") as error:
        _reconcile_local_clickhouse(settings)

    assert "Start Docker Desktop on macOS/Windows or the Docker service on Linux" in str(error.value)
    assert "rerun `nemo setup` or restart `nemo services run`" in str(error.value)
    assert "NHX_INTAKE_CLICKHOUSE_URL" in str(error.value)
    docker_factory.assert_called_once_with(timeout=10)


def test_reconcile_probes_docker_fast_then_gives_container_calls_longer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    """A cold pull leaves the daemon slow to create the container; 10 s timed out in CI."""
    client = FakeDockerClient()
    _patch_reconciliation(monkeypatch, client, tmp_path)
    docker_factory = MagicMock(side_effect=lambda **kwargs: _set_api_timeout(client, kwargs["timeout"]))
    monkeypatch.setattr("nhx.intake.local_clickhouse.docker_from_env", docker_factory)
    run_timeouts: list[float | None] = []
    run = client.containers.run

    def run_recording_timeout(**kwargs: object) -> FakeContainer:
        run_timeouts.append(client.api.timeout)
        return run(**kwargs)

    monkeypatch.setattr(client.containers, "run", run_recording_timeout)

    _reconcile_local_clickhouse(settings)

    docker_factory.assert_called_once_with(timeout=10)
    assert client.ping_timeout == 10
    assert run_timeouts == [120]


def _set_api_timeout(client: FakeDockerClient, timeout: float) -> FakeDockerClient:
    client.api.timeout = timeout
    return client


def test_reconcile_closes_client_when_docker_ping_fails(
    monkeypatch: pytest.MonkeyPatch,
    settings: ClickHouseSettings,
) -> None:
    client = FakeDockerClient()
    client.ping = MagicMock(side_effect=DockerException("connection disappeared"))
    monkeypatch.setattr("nhx.intake.local_clickhouse.docker_from_env", lambda **_kwargs: client)

    with pytest.raises(DockerUnavailableError, match="Docker daemon is unavailable"):
        _reconcile_local_clickhouse(settings)

    assert client.closed is True


def test_readiness_poll_suppresses_only_transient_driver_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    settings: ClickHouseSettings,
) -> None:
    driver_logger = logging.getLogger("clickhouse_connect.driver.httpclient")
    attempts = 0

    def ping(_settings: ClickHouseSettings) -> None:
        nonlocal attempts
        attempts += 1
        driver_logger.warning("Unexpected Http Driver Exception")
        if attempts == 1:
            driver_logger.warning("Useful ClickHouse driver warning")
            raise ConnectionError("ClickHouse is still starting")

    monkeypatch.setattr("nhx.intake.local_clickhouse._ping_clickhouse", ping)
    monkeypatch.setattr("nhx.intake.local_clickhouse.sleep", lambda _seconds: None)
    caplog.set_level(logging.WARNING, logger=driver_logger.name)

    _wait_until_ready(settings)
    driver_logger.warning("Unexpected Http Driver Exception")

    assert attempts == 2
    assert [record.getMessage() for record in caplog.records if record.name == driver_logger.name] == [
        "Useful ClickHouse driver warning",
        "Unexpected Http Driver Exception",
    ]


def test_prepare_operator_data_dir_does_not_change_permissions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chmod = MagicMock()
    monkeypatch.setattr("nhx.intake.local_clickhouse._set_mode", chmod)

    data_dir = tmp_path / "operator-clickhouse"
    data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=False)

    assert data_instance_id
    assert (data_dir / ".nhx-clickhouse-identity").stat().st_mode & 0o777 == 0o600
    chmod.assert_not_called()


def test_ensure_data_directory_identity_reuses_unreadable_marker(tmp_path: Path) -> None:
    data_dir = tmp_path / "intake-clickhouse"
    data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    identity_path = data_dir / ".nhx-clickhouse-identity"
    identity_path.chmod(0)

    assert _ensure_data_directory_identity(data_dir, manage_permissions=True) == data_instance_id


def test_ensure_data_directory_identity_tolerates_rootless_bind_mount_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "intake-clickhouse"
    data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    original_set_mode = local_clickhouse._set_mode

    def reject_container_owned_paths(path: Path, mode: int) -> None:
        if path in {data_dir, data_dir / "tmp"}:
            raise PermissionError("Operation not permitted")
        original_set_mode(path, mode)

    monkeypatch.setattr(local_clickhouse, "_set_mode", reject_container_owned_paths)

    assert _ensure_data_directory_identity(data_dir, manage_permissions=True) == data_instance_id


def test_data_directory_permission_failure_is_wrapped(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    client = FakeDockerClient()
    _patch_reconciliation(monkeypatch, client, tmp_path)
    monkeypatch.setattr(
        "nhx.intake.local_clickhouse._ensure_data_directory_identity",
        MagicMock(side_effect=PermissionError("read-only directory")),
    )

    with pytest.raises(LocalClickHouseProvisioningError, match="Failed to reconcile local ClickHouse") as error:
        _reconcile_local_clickhouse(settings)

    assert isinstance(error.value.__cause__, PermissionError)
    assert client.closed is True


def test_changed_credentials_report_actionable_remediation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    name = _managed_container_name(data_dir)
    image = DEFAULT_CLICKHOUSE_IMAGE
    data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    container = FakeContainer(
        name=name,
        image=image,
        labels=_expected_labels(data_dir, data_instance_id),
        data_dir=data_dir,
        password="old-password",
    )
    client = FakeDockerClient({name: container})
    _patch_reconciliation(monkeypatch, client, tmp_path)

    with pytest.raises(LocalClickHouseProvisioningError, match="credentials changed") as error:
        _reconcile_local_clickhouse(settings)

    assert "Remove the container to re-provision" in str(error.value)
    assert "NHX_INTAKE_CLICKHOUSE_PASSWORD" in str(error.value)


def test_missing_container_credentials_report_unmanaged_container(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    name = _managed_container_name(data_dir)
    image = DEFAULT_CLICKHOUSE_IMAGE
    data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    container = FakeContainer(
        name=name,
        image=image,
        labels=_expected_labels(data_dir, data_instance_id),
        data_dir=data_dir,
    )
    container.attrs["Config"]["Env"] = []
    client = FakeDockerClient({name: container})
    _patch_reconciliation(monkeypatch, client, tmp_path)

    with pytest.raises(LocalClickHouseProvisioningError, match="not provisioned by Intake") as error:
        _reconcile_local_clickhouse(settings)

    assert "missing CLICKHOUSE_USER, CLICKHOUSE_PASSWORD" in str(error.value)
    assert "credentials changed" not in str(error.value)


def test_recreated_data_directory_replaces_stale_container(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    name = _managed_container_name(data_dir)
    image = DEFAULT_CLICKHOUSE_IMAGE
    original_data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    container = FakeContainer(
        name=name,
        image=image,
        labels=_expected_labels(data_dir, original_data_instance_id),
        data_dir=data_dir,
    )
    original_identity_stat = (data_dir / ".nhx-clickhouse-identity").stat()
    for identity_path in data_dir.glob(".nhx-clickhouse-identity*"):
        identity_path.unlink()
    new_data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    assert new_data_instance_id != original_data_instance_id

    real_stat = local_clickhouse._stat

    def stat_with_reused_identity_metadata(path: Path) -> os.stat_result:
        if path.name.startswith(".nhx-clickhouse-identity"):
            return original_identity_stat
        return real_stat(path)

    monkeypatch.setattr(local_clickhouse, "_stat", stat_with_reused_identity_metadata)
    assert _ensure_data_directory_identity(data_dir, manage_permissions=True) == new_data_instance_id

    client = FakeDockerClient({name: container})
    _patch_reconciliation(monkeypatch, client, tmp_path)

    assert _reconcile_local_clickhouse(settings) == "http://127.0.0.1:55123"
    assert container.stopped is True
    assert container.removed is True
    assert len(client.containers.run_calls) == 1


def test_remove_local_clickhouse_validates_and_removes_owned_container(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    name = _managed_container_name(data_dir)
    data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    container = FakeContainer(
        name=name,
        image=DEFAULT_CLICKHOUSE_IMAGE,
        labels=_expected_labels(data_dir, data_instance_id),
        data_dir=data_dir,
    )
    client = FakeDockerClient({name: container})
    monkeypatch.setattr("nhx.intake.local_clickhouse.docker_from_env", lambda **_kwargs: client)

    assert remove_local_clickhouse(data_dir=data_dir) is True
    assert container.stopped is True
    assert container.removed is True
    assert client.closed is True


def test_stop_local_clickhouse_preserves_container_and_data(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    name = _managed_container_name(data_dir)
    data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    container = FakeContainer(
        name=name,
        image=DEFAULT_CLICKHOUSE_IMAGE,
        labels=_expected_labels(data_dir, data_instance_id),
        data_dir=data_dir,
    )
    client = FakeDockerClient({name: container})
    monkeypatch.setattr("nhx.intake.local_clickhouse.docker_from_env", lambda **_kwargs: client)

    assert asyncio.run(stop_local_clickhouse(data_dir=data_dir)) is True
    assert container.stopped is True
    assert container.removed is False
    assert data_dir.exists()
    assert client.closed is True


def test_remove_local_clickhouse_restores_host_ownership_before_removal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    name = _managed_container_name(data_dir)
    data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    container = FakeContainer(
        name=name,
        image=DEFAULT_CLICKHOUSE_IMAGE,
        labels=_expected_labels(data_dir, data_instance_id),
        data_dir=data_dir,
    )
    client = FakeDockerClient({name: container})
    monkeypatch.setattr("nhx.intake.local_clickhouse.docker_from_env", lambda **_kwargs: client)
    monkeypatch.setattr("nhx.intake.local_clickhouse.getuid", lambda: 1234)
    monkeypatch.setattr("nhx.intake.local_clickhouse.getgid", lambda: 5678)

    assert remove_local_clickhouse(data_dir=data_dir, restore_data_ownership=True) is True
    assert container.exec_calls == [
        (["chown", "-R", "1234:5678", CLICKHOUSE_DATA_PATH], "root"),
    ]
    assert container.removed is True


@pytest.mark.parametrize("external_data_dir", [False, True])
def test_remove_command_restores_only_platform_owned_data(
    external_data_dir: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    platform_data_dir = tmp_path / "platform-data"
    monkeypatch.setenv("NHX_DATA_DIR", str(platform_data_dir))
    if external_data_dir:
        clickhouse_data_dir = tmp_path / "external-clickhouse"
        monkeypatch.setenv("NHX_INTAKE_CLICKHOUSE_DATA_DIR", str(clickhouse_data_dir))
    else:
        clickhouse_data_dir = None
        monkeypatch.delenv("NHX_INTAKE_CLICKHOUSE_DATA_DIR", raising=False)
    remove_clickhouse = MagicMock(return_value=True)
    monkeypatch.setattr("nhx.intake.local_clickhouse.remove_local_clickhouse", remove_clickhouse)
    monkeypatch.setattr("nhx.intake.local_clickhouse.sys.argv", ["local_clickhouse", "--remove"])

    assert main() == 0
    remove_clickhouse.assert_called_once_with(
        data_dir=clickhouse_data_dir,
        restore_data_ownership=not external_data_dir,
    )


def test_remove_command_accepts_explicit_data_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "script-clickhouse"
    remove_clickhouse = MagicMock(return_value=False)
    monkeypatch.setenv("NHX_DATA_DIR", str(tmp_path / "platform-data"))
    monkeypatch.setattr("nhx.intake.local_clickhouse.remove_local_clickhouse", remove_clickhouse)
    monkeypatch.setattr(
        "nhx.intake.local_clickhouse.sys.argv",
        ["local_clickhouse", "--remove", "--data-dir", str(data_dir)],
    )

    assert main() == 0
    remove_clickhouse.assert_called_once_with(data_dir=data_dir, restore_data_ownership=False)


def test_main_reconciles_managed_mode_by_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "managed-clickhouse"
    reconcile_clickhouse = MagicMock(return_value="http://127.0.0.1:55123")
    monkeypatch.setenv("NHX_INTAKE_CLICKHOUSE_DATA_DIR", str(data_dir))
    monkeypatch.setattr("nhx.intake.local_clickhouse._reconcile_local_clickhouse", reconcile_clickhouse)
    monkeypatch.setattr("nhx.intake.local_clickhouse.sys.argv", ["local_clickhouse"])

    assert main() == 0
    reconcile_clickhouse.assert_called_once()
    assert reconcile_clickhouse.call_args.kwargs["data_dir"] == data_dir
    assert reconcile_clickhouse.call_args.kwargs["mode"] is ProvisioningMode.MANAGED


def test_compatibility_script_selects_legacy_mode_and_forwards_arguments() -> None:
    script = Path(__file__).parents[1] / "scripts" / "spans" / "run_clickhouse.sh"

    assert 'python -m nhx.intake.local_clickhouse --legacy-script-mode "$@"' in script.read_text(encoding="utf-8")


def test_remove_local_clickhouse_refuses_unowned_container(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    name = _managed_container_name(data_dir)
    container = FakeContainer(
        name=name,
        image=DEFAULT_CLICKHOUSE_IMAGE,
        labels={},
        data_dir=data_dir,
    )
    client = FakeDockerClient({name: container})
    monkeypatch.setattr("nhx.intake.local_clickhouse.docker_from_env", lambda **_kwargs: client)

    with pytest.raises(LocalClickHouseProvisioningError, match="Refusing to remove"):
        remove_local_clickhouse(data_dir=data_dir)

    assert container.removed is False


def test_remove_local_clickhouse_removes_owned_legacy_container(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    container = FakeContainer(
        name=LEGACY_CONTAINER_NAME,
        image=DEFAULT_CLICKHOUSE_IMAGE,
        labels=_expected_labels(data_dir, data_instance_id),
        data_dir=data_dir,
    )
    client = FakeDockerClient({LEGACY_CONTAINER_NAME: container})
    monkeypatch.setattr("nhx.intake.local_clickhouse.docker_from_env", lambda **_kwargs: client)

    assert remove_local_clickhouse(data_dir=data_dir) is True
    assert container.stopped is True
    assert container.removed is True


def test_remove_local_clickhouse_ignores_legacy_container_for_another_data_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    legacy = FakeContainer(
        name=LEGACY_CONTAINER_NAME,
        image=DEFAULT_CLICKHOUSE_IMAGE,
        data_dir=tmp_path / "unrelated-clickhouse",
    )
    client = FakeDockerClient({LEGACY_CONTAINER_NAME: legacy})
    monkeypatch.setattr("nhx.intake.local_clickhouse.docker_from_env", lambda **_kwargs: client)

    assert remove_local_clickhouse(data_dir=data_dir) is False
    assert legacy.removed is False


def test_clickhouse_image_version_matches_service_pin() -> None:
    version_file = Path(__file__).parents[1] / ".clickhouse-version"

    assert version_file.read_text(encoding="utf-8").strip() == CLICKHOUSE_VERSION


def test_default_image_pins_patched_release_by_digest() -> None:
    # CVE-2026-116366 is fixed in 26.3.62.3; older 26.3 builds allow unauthenticated RCE.
    version = tuple(int(part) for part in CLICKHOUSE_VERSION.split("."))

    assert version[:2] == (26, 3)
    assert version >= (26, 3, 62, 3)
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", DEFAULT_CLICKHOUSE_DIGEST)
    assert DEFAULT_CLICKHOUSE_IMAGE == f"clickhouse/clickhouse-server:{CLICKHOUSE_VERSION}@{DEFAULT_CLICKHOUSE_DIGEST}"


def test_e2e_default_image_matches_intake_pin() -> None:
    assert DEFAULT_E2E_CLICKHOUSE_IMAGE == DEFAULT_CLICKHOUSE_IMAGE


def _managed_container(data_dir: Path, *, image: str, password: str = "") -> FakeContainer:
    data_instance_id = _ensure_data_directory_identity(data_dir, manage_permissions=True)
    return FakeContainer(
        name=_managed_container_name(data_dir),
        image=image,
        labels=_expected_labels(data_dir, data_instance_id),
        data_dir=data_dir,
        password=password,
    )


@pytest.mark.parametrize(
    "previous_image",
    [
        "clickhouse/clickhouse-server:26.3",
        "clickhouse/clickhouse-server:26.3.59.10",
        "docker.io/clickhouse/clickhouse-server:26.3",
    ],
)
def test_reconcile_replaces_managed_container_on_previous_default_image(
    previous_image: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    old = _managed_container(data_dir, image=previous_image)
    sentinel = data_dir / "store" / "part.bin"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_bytes(b"spans")
    client = FakeDockerClient({old.name: old})
    _patch_reconciliation(monkeypatch, client, tmp_path)

    assert _reconcile_local_clickhouse(settings) == "http://127.0.0.1:55123"

    assert old.stopped is True
    assert old.removed is True
    assert len(client.containers.run_calls) == 1
    run = client.containers.run_calls[0]
    assert run["image"] == DEFAULT_CLICKHOUSE_IMAGE
    assert run["name"] == old.name
    assert run["volumes"] == {str(data_dir): {"bind": CLICKHOUSE_DATA_PATH, "mode": "rw"}}
    assert run["labels"] == old.labels
    assert sentinel.read_bytes() == b"spans"

    _reconcile_local_clickhouse(settings)

    assert len(client.containers.run_calls) == 1
    assert client.containers.get(old.name).removed is False


def test_reconcile_reuses_container_recorded_by_pinned_digest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    container = _managed_container(data_dir, image=f"clickhouse/clickhouse-server@{DEFAULT_CLICKHOUSE_DIGEST}")
    client = FakeDockerClient({container.name: container})
    _patch_reconciliation(monkeypatch, client, tmp_path)

    _reconcile_local_clickhouse(settings)

    assert client.containers.run_calls == []
    assert container.removed is False


@pytest.mark.parametrize(
    ("existing_image", "desired_image"),
    [
        ("registry.example.com/mirror/clickhouse-server:26.3", DEFAULT_CLICKHOUSE_IMAGE),
        ("clickhouse/clickhouse-server:26.3", "clickhouse/clickhouse-server:26.3.62.3"),
        ("clickhouse/clickhouse-server:26.8.36.3", DEFAULT_CLICKHOUSE_IMAGE),
        ("clickhouse/clickhouse-server:latest", DEFAULT_CLICKHOUSE_IMAGE),
        ("clickhouse/clickhouse-server:26.3-alpine", DEFAULT_CLICKHOUSE_IMAGE),
    ],
    ids=["custom-repository", "operator-image-override", "newer-release-line", "floating-latest", "variant-tag"],
)
def test_reconcile_fails_closed_for_image_mismatch_it_does_not_own(
    existing_image: str,
    desired_image: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    container = _managed_container(data_dir, image=existing_image)
    client = FakeDockerClient({container.name: container})
    _patch_reconciliation(monkeypatch, client, tmp_path)

    with pytest.raises(LocalClickHouseProvisioningError, match=f"uses {re.escape(existing_image)}") as error:
        _reconcile_local_clickhouse(settings, image=desired_image)

    assert "python -m nhx.intake.local_clickhouse --remove" in str(error.value)
    assert container.removed is False
    assert client.containers.run_calls == []


def test_reconcile_fails_closed_for_unlabeled_legacy_container_on_previous_image(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    legacy = FakeContainer(
        name=LEGACY_CONTAINER_NAME,
        image="clickhouse/clickhouse-server:26.3",
        data_dir=data_dir,
        host_port=8123,
    )
    client = FakeDockerClient({LEGACY_CONTAINER_NAME: legacy})
    _patch_reconciliation(monkeypatch, client, tmp_path)

    with pytest.raises(LocalClickHouseProvisioningError, match="uses clickhouse/clickhouse-server:26.3"):
        _reconcile_local_clickhouse(settings)

    assert legacy.removed is False
    assert client.containers.run_calls == []


def test_reconcile_reports_changed_credentials_before_replacing_previous_image(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    container = _managed_container(data_dir, image="clickhouse/clickhouse-server:26.3", password="old-password")
    client = FakeDockerClient({container.name: container})
    _patch_reconciliation(monkeypatch, client, tmp_path)

    with pytest.raises(LocalClickHouseProvisioningError, match="credentials changed"):
        _reconcile_local_clickhouse(settings)

    assert container.removed is False
    assert client.containers.run_calls == []


def test_failed_create_after_image_replacement_recovers_on_next_reconcile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    old = _managed_container(data_dir, image="clickhouse/clickhouse-server:26.3")
    sentinel = data_dir / "store" / "part.bin"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_bytes(b"spans")
    client = FakeDockerClient({old.name: old})
    client.containers.run_errors.append(APIError("image pull failed", response=MagicMock(status_code=500)))
    _patch_reconciliation(monkeypatch, client, tmp_path)

    with pytest.raises(LocalClickHouseProvisioningError, match="Failed to reconcile local ClickHouse"):
        _reconcile_local_clickhouse(settings)

    assert old.removed is True
    with pytest.raises(NotFound):
        client.containers.get(old.name)

    assert _reconcile_local_clickhouse(settings) == "http://127.0.0.1:55123"
    assert len(client.containers.run_calls) == 2
    assert client.containers.run_calls[1]["image"] == DEFAULT_CLICKHOUSE_IMAGE
    assert client.containers.get(old.name).removed is False
    assert sentinel.read_bytes() == b"spans"


def test_create_conflict_after_image_replacement_reuses_concurrent_container(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: ClickHouseSettings,
) -> None:
    data_dir = (tmp_path / "intake-clickhouse").resolve()
    old = _managed_container(data_dir, image="clickhouse/clickhouse-server:26.3")
    client = FakeDockerClient({old.name: old})
    concurrent = _managed_container(data_dir, image=DEFAULT_CLICKHOUSE_IMAGE)
    concurrent.ports[CLICKHOUSE_HTTP_PORT_KEY][0]["HostPort"] = "55999"

    def create_concurrently() -> None:
        client.containers._containers[old.name] = concurrent

    client.containers.on_run = create_concurrently
    client.containers.run_errors.append(APIError("conflict", response=MagicMock(status_code=409)))
    _patch_reconciliation(monkeypatch, client, tmp_path)

    assert _reconcile_local_clickhouse(settings) == "http://127.0.0.1:55999"
    assert old.removed is True
    assert concurrent.removed is False
    assert len(client.containers.run_calls) == 1
