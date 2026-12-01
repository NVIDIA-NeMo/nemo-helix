# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ``InMemoryRunnerBackend`` log/config layout and lifecycle.

Pin contracts that out-of-process callers (notably the ``nemo agents logs``
CLI) rely on:

- The log file path is deterministic (``<system_dir>/<name>.log``), exposed
  on ``DeploymentInfo.log_path``, and matches the path returned by
  ``log_path_for(name)`` — so the CLI can locate logs without round-trip
  through the API.
- Subprocess exit (``proc.poll() is not None``) is surfaced through
  ``get_deployment_status`` with the exit code and startup log diagnostics in
  ``DeploymentInfo.error``, so the controller can mark deployments failed
  without waiting for the health-check timeout.
- The system dir lives under the configured ``workspace_dir`` (default:
  ``nhx_user_data_dir() / "agents"``), not the plugin source tree.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import httpx
import pytest
import yaml
from nemo_agents_plugin.config import AgentsConfig, ControllerConfig
from nemo_agents_plugin.runner.backend import DeploymentInfo
from nemo_agents_plugin.runner.fabric_artifact_staging import FabricArtifactStagingError
from nemo_agents_plugin.runner.in_memory import InMemoryRunnerBackend, _resolve_nat_bin
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.config import Configuration, nhx_user_data_dir
from nemo_helix_plugin.files.storage_config import GithubStorageConfig
from nemo_helix_plugin.refs import FilesetRef

# The hermes adapter is not installed on Python 3.14 (see this plugin's pyproject.toml).
requires_hermes_adapter = pytest.mark.skipif(
    find_spec("nemo_fabric_adapters") is None or find_spec("nemo_fabric_adapters.hermes") is None,
    reason="needs the hermes harness adapter, which is not installed on Python 3.14",
)

STAGED_SHA = "1" * 40


def _files_client_at(revision: str) -> AsyncMock:
    """A files client whose Ethos fileset reports *revision*."""
    fileset = SimpleNamespace(
        data=lambda: SimpleNamespace(
            storage=GithubStorageConfig(owner="acme", repo="agents", revision=revision, original_revision="main")
        )
    )
    client = AsyncMock()
    client.get_fileset = AsyncMock(return_value=fileset)
    return client


def _backend(workspace_dir: Path) -> InMemoryRunnerBackend:
    cfg = ControllerConfig(workspace_dir=workspace_dir)
    return InMemoryRunnerBackend(cfg)


def _without_telemetry(config: dict[str, Any]) -> dict[str, Any]:
    """Drop the ``telemetry`` the backend wires in on its own.

    Tests about staging and validation care that the *agent's* config reaches
    the child unchanged. The auto-wired export is the backend's addition and is
    pinned by the telemetry tests at the bottom of this module.
    """
    return {key: value for key, value in config.items() if key != "telemetry"}


# ---------------------------------------------------------------------------
# Default workspace_dir resolves through nhx_user_data_dir()
# ---------------------------------------------------------------------------


def test_default_workspace_dir_is_under_user_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The default workspace_dir resolves to ``nhx_user_data_dir() / 'agents'``.

    Earlier versions defaulted to the plugin source root, which leaked
    runtime state into the source tree (and was undocumented).  Artifacts
    now route through the standard NHX user-data location so they survive
    ``/tmp/`` cleanup and live in a well-known place.
    """
    monkeypatch.setenv("NHX_DATA_DIR", str(tmp_path))
    Configuration.clear_cache()
    try:
        cfg = AgentsConfig.get()
        # workspace_dir is computed relative to the user-data root.
        assert cfg.controller.workspace_dir == nhx_user_data_dir() / "agents"
        assert cfg.controller.workspace_dir == tmp_path / "agents"
    finally:
        Configuration.clear_cache()


def test_workspace_dir_follows_xdg_data_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``XDG_DATA_HOME`` shifts the workspace_dir alongside the rest of NHX state."""
    monkeypatch.delenv("NHX_DATA_DIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    Configuration.clear_cache()
    try:
        cfg = AgentsConfig.get()
        assert cfg.controller.workspace_dir == tmp_path / "nemo" / "agents"
    finally:
        Configuration.clear_cache()


def test_workspace_dir_passed_directly_to_controller_config(tmp_path: Path) -> None:
    """Constructing ``ControllerConfig`` with an explicit ``workspace_dir`` honours it."""
    custom = tmp_path / "custom"
    cfg = ControllerConfig(workspace_dir=custom)
    backend = InMemoryRunnerBackend(cfg)
    assert backend.output_base_dir == custom.resolve()
    assert backend.system_dir == custom.resolve() / "system"


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def test_log_path_for_is_deterministic(tmp_path: Path) -> None:
    """``log_path_for`` returns ``<system_dir>/<workspace>/<name>.log``."""
    backend = _backend(tmp_path)
    assert backend.log_path_for("ws", "react-agent-abcd1234") == tmp_path / "system" / "ws" / "react-agent-abcd1234.log"


def test_log_path_and_config_path_share_basename(tmp_path: Path) -> None:
    """Config and log files share a deterministic basename so they pair up."""
    backend = _backend(tmp_path)
    name = "calc-1"
    assert backend.log_path_for("ws", name).stem == backend.config_path_for("ws", name).stem
    assert backend.log_path_for("ws", name).suffix == ".log"
    assert backend.config_path_for("ws", name).suffix == ".yaml"


def test_log_path_separates_workspaces(tmp_path: Path) -> None:
    """Same-named deployments in two workspaces resolve to distinct files."""
    backend = _backend(tmp_path)
    a = backend.log_path_for("ws-a", "foo")
    b = backend.log_path_for("ws-b", "foo")
    assert a != b
    assert a.parent != b.parent


def test_sanitize_name_strips_unsafe_chars(tmp_path: Path) -> None:
    """Pathological deployment names are coerced to a safe filename component."""
    backend = _backend(tmp_path)
    log = backend.log_path_for("ws", "../oops/../escape")
    # No path traversal: the resolved path stays under system_dir.
    assert backend.system_dir in log.resolve().parents
    # Slashes are replaced (so the path can't escape system_dir).
    assert "/" not in log.name


def test_system_dir_is_under_workspace_dir(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    assert backend.system_dir == tmp_path / "system"
    assert backend.output_base_dir == tmp_path


# ---------------------------------------------------------------------------
# _write_config writes deterministically under system_dir
# ---------------------------------------------------------------------------


def test_write_config_uses_deterministic_path(tmp_path: Path) -> None:
    """Repeated writes target the same file (no random suffix)."""
    backend = _backend(tmp_path)
    config = {"workflow": {"_type": "react_agent"}}
    p1 = backend._write_config("ws", "calc", config)
    p2 = backend._write_config("ws", "calc", config)
    assert p1 == p2
    assert p1 == backend.config_path_for("ws", "calc")
    # Round-trip the YAML to confirm contents are correct.
    assert yaml.safe_load(p1.read_text()) == config


def test_write_config_creates_system_dir(tmp_path: Path) -> None:
    backend = _backend(tmp_path / "fresh")
    backend._write_config("ws", "calc", {"a": 1})
    # The workspace-namespaced subdirectory exists; ``system/`` is its parent.
    assert (tmp_path / "fresh" / "system" / "ws").is_dir()


# ---------------------------------------------------------------------------
# create_deployment populates DeploymentInfo.log_path and writes the log
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("requested_port", [0, 49200])
async def test_create_deployment_records_log_path(tmp_path: Path, requested_port: int) -> None:
    """``DeploymentInfo.log_path`` is populated and matches ``log_path_for``."""
    backend = _backend(tmp_path)

    # Replace the spawn step with a no-op fake process that immediately
    # "starts" (poll returns None) so the test doesn't depend on ``nat``.
    class _FakeProc:
        pid = 4242
        returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

    fake = _FakeProc()

    def _fake_spawn(self_, name, config_path, log_path, port):  # noqa: ANN001
        assert port == (requested_port or 49200)
        # Touch the log file so callers can locate it — mirrors real spawn.
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("")
        return fake

    with (
        patch.object(InMemoryRunnerBackend, "_spawn", _fake_spawn),
        patch.object(backend, "allocate_port", return_value=49200) as allocate,
    ):
        info = await backend.create_deployment("ws", "calc-1", {"workflow": {}}, port=requested_port)
        assert allocate.call_count == (1 if requested_port == 0 else 0)

    assert info.log_path == str(backend.log_path_for("ws", "calc-1"))
    assert Path(info.log_path).exists()
    assert info.pid == 4242
    assert info.status == "starting"


@pytest.mark.asyncio
async def test_create_deployment_validates_platform_agent_config(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    config = {
        "config_format": "nemo-agents-spec-v1",
        "name": "fabric-agent",
        "default_harness": "hermes",
        "harnesses": {"hermes": {"kind": "hermes"}},
        "models": {
            "default": {
                "provider": "nvidia",
                "model": "default/test-model",
                "base_url": "http://platform/apis/inference-gateway/v2/workspaces/ws/openai/-/v1",
                "api_key_env": "NVIDIA_API_KEY",
            }
        },
    }
    validation_calls: list[Any] = []

    async def _validate_platform_agent_config(config_: dict[str, Any], *, base_dir: Path) -> Any:
        validation_calls.append({"config": config_, "base_dir": base_dir})
        return SimpleNamespace(agent_config=SimpleNamespace(name="fabric-agent"))

    fake_process = SimpleNamespace(pid=4242, returncode=None, poll=lambda: None)

    def _spawn_fabric(self_, name, config_path, log_path, port, credential_env=None, *, socket_fd):  # noqa: ANN001
        del self_, name, config_path, port
        assert credential_env == {"NVIDIA_API_KEY": "not-used"}
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("")
        return fake_process

    with (
        patch("nemo_agents_plugin.runner.in_memory.validate_platform_agent_config", _validate_platform_agent_config),
        patch.object(InMemoryRunnerBackend, "_spawn_fabric", _spawn_fabric),
    ):
        info = await backend.create_deployment("ws", "fabric-dep", config, port=49210)

    assert info.status == "starting"
    assert info.endpoint == f"http://127.0.0.1:{info.port}"
    assert info.port > 0
    assert info.pid == 4242
    assert Path(info.log_path).exists()
    assert validation_calls == [
        {"config": ANY, "base_dir": tmp_path / "system" / "ws" / "fabric-dep-fabric"},
    ]
    assert _without_telemetry(validation_calls[0]["config"]) == config
    assert _without_telemetry(yaml.safe_load((Path(info.extra["base_dir"]) / "agent.yaml").read_text())) == config
    status = await backend.get_deployment_status("ws", "fabric-dep")
    assert status is info


@pytest.mark.asyncio
async def test_delete_deployment_removes_fabric_deployment(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    config = {
        "config_format": "nemo-agents-spec-v1",
        "name": "fabric-agent",
        "default_harness": "hermes",
        "harnesses": {"hermes": {"kind": "hermes"}},
        "models": {"default": {"provider": "openai", "model": "openai/gpt-5.4"}},
    }

    async def _validate_platform_agent_config(config_: dict[str, Any], *, base_dir: Path) -> Any:
        del config_, base_dir
        return SimpleNamespace(agent_config=SimpleNamespace(name="fabric-agent"))

    fake_process = SimpleNamespace(pid=4242, returncode=None, poll=lambda: None)
    terminate_calls: list[tuple[str, Any]] = []

    def _spawn_fabric(self_, name, config_path, log_path, port, credential_env=None, *, socket_fd):  # noqa: ANN001
        del self_, name, config_path, port, credential_env
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("")
        return fake_process

    def _terminate(self_, name, proc):  # noqa: ANN001
        del self_
        terminate_calls.append((name, proc))

    with (
        patch("nemo_agents_plugin.runner.in_memory.validate_platform_agent_config", _validate_platform_agent_config),
        patch.object(InMemoryRunnerBackend, "_spawn_fabric", _spawn_fabric),
        patch.object(InMemoryRunnerBackend, "_terminate", _terminate),
    ):
        info = await backend.create_deployment("ws", "fabric-dep", config, port=49211)
        base_dir = Path(info.extra["base_dir"])
        assert base_dir.exists()
        cleaned = await backend.delete_deployment("ws", "fabric-dep")

    assert cleaned is True
    assert terminate_calls == [("fabric-dep", fake_process)]
    assert not base_dir.exists()
    assert await backend.get_deployment_status("ws", "fabric-dep") is None


@pytest.mark.parametrize("spawn_fails", [False, True], ids=["success", "spawn-failure"])
def test_spawn_fabric_uses_current_python_and_platform_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spawn_fails: bool,
) -> None:
    backend = _backend(tmp_path)
    config_path = tmp_path / "agent.yaml"
    config_path.write_text("name: test-agent\n")
    log_path = tmp_path / "agent.log"
    process = SimpleNamespace()
    monkeypatch.setenv("NVIDIA_API_KEY", "real-controller-key")

    with patch(
        "nemo_agents_plugin.runner.in_memory.Popen",
        return_value=process,
        side_effect=OSError("spawn failed") if spawn_fails else None,
    ) as popen:
        with pytest.raises(OSError, match="spawn failed") if spawn_fails else nullcontext():
            spawned = backend._spawn_fabric(
                "fabric-dep",
                config_path,
                log_path,
                49212,
                {"NVIDIA_API_KEY": "not-used"},
                socket_fd=123,
            )
            assert spawned is process

    popen.assert_called_once_with(
        [
            sys.executable,
            "-m",
            "nemo_agents_plugin.fabric.server",
            "--agent-config",
            str(config_path),
            "--host",
            "127.0.0.1",
            "--port",
            "49212",
            "--socket-fd",
            "123",
        ],
        stdout=ANY,
        stderr=subprocess.STDOUT,
        env=ANY,
        pass_fds=(123,),
    )
    assert popen.call_args.kwargs["env"]["NVIDIA_API_KEY"] == "not-used"
    assert popen.call_args.kwargs["stdout"].closed
    assert os.environ["NVIDIA_API_KEY"] == "real-controller-key"


@pytest.mark.asyncio
async def test_shutdown_removes_fabric_deployment_directory(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    base_dir = backend._fabric_base_dir_for("ws", "fabric-dep")
    base_dir.mkdir(parents=True)
    backend._deployments[("ws", "fabric-dep")] = DeploymentInfo(
        name="fabric-dep",
        extra={"base_dir": str(base_dir)},
    )

    await backend.shutdown()

    assert not base_dir.exists()


# ---------------------------------------------------------------------------
# get_deployment_status surfaces subprocess exit code
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_deployment_status_reports_dead_subprocess(tmp_path: Path) -> None:
    """A dead subprocess is reported as ``failed`` with the OS exit code.

    Without this contract the deployment could sit in ``starting`` until
    the health-check timeout elapsed; the controller relies on this to
    fail fast when the spawned process exits during startup.
    """
    backend = _backend(tmp_path)

    class _FakeProc:
        pid = 7777
        returncode = 1

        def poll(self) -> int | None:
            return 1  # always reports exited with code 1

    fake = _FakeProc()

    def _fake_spawn(self_, name, config_path, log_path, port):  # noqa: ANN001
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("")
        return fake

    with patch.object(InMemoryRunnerBackend, "_spawn", _fake_spawn):
        info = await backend.create_deployment("ws", "calc-1", {}, port=49201)
    assert info.status == "starting"

    status = await backend.get_deployment_status("ws", "calc-1")
    assert status is not None
    assert status.status == "failed"
    assert "exited with code 1" in status.error


@pytest.mark.asyncio
async def test_get_deployment_status_preserves_startup_log_diagnostics(tmp_path: Path) -> None:
    """A failed subprocess reports actionable startup logs, not only an exit code."""
    backend = _backend(tmp_path)

    class _FakeProc:
        pid = 7777
        returncode = 1

        def poll(self) -> int | None:
            return 1

    def _fake_spawn(self_, name, config_path, log_path, port):  # noqa: ANN001
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("Unsupported workflow target_id 'nvidia.unsupported.workflow'\n")
        return _FakeProc()

    with patch.object(InMemoryRunnerBackend, "_spawn", _fake_spawn):
        await backend.create_deployment("ws", "calc-1", {}, port=49201)

    status = await backend.get_deployment_status("ws", "calc-1")

    assert status is not None
    assert status.status == "failed"
    assert "Process exited with code 1" in status.error
    assert "Unsupported workflow target_id 'nvidia.unsupported.workflow'" in status.error


@pytest.mark.asyncio
async def test_get_deployment_status_alive_subprocess_unchanged(tmp_path: Path) -> None:
    """Backward behaviour: an alive process keeps its ``starting`` status."""
    backend = _backend(tmp_path)

    class _FakeProc:
        pid = 1111
        returncode: int | None = None

        def poll(self) -> int | None:
            return None

    fake = _FakeProc()

    def _fake_spawn(self_, name, config_path, log_path, port):  # noqa: ANN001
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("")
        return fake

    with patch.object(InMemoryRunnerBackend, "_spawn", _fake_spawn):
        await backend.create_deployment("ws", "calc-1", {}, port=49202)

    status = await backend.get_deployment_status("ws", "calc-1")
    assert status is not None
    assert status.status == "starting"
    assert status.error == ""


# ---------------------------------------------------------------------------
# End-to-end: real subprocess that exits 1 — log path is reachable.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_real_subprocess_exit_writes_log_at_recorded_path(tmp_path: Path) -> None:
    """Spawn a real (trivial) subprocess and verify the log file is at the
    location recorded in ``DeploymentInfo.log_path``.

    Catches regressions where the log path advertised by the backend
    drifts from where the file is actually written — which would
    silently break the ``nemo agents logs`` post-mortem flow.
    """
    backend = _backend(tmp_path)

    # Patch _spawn to run a tiny python one-liner that prints and exits 1.
    def _spawn_python(self_, name, config_path, log_path, port):  # noqa: ANN001
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_file = log_path.open("w")
        try:
            return subprocess.Popen(
                [sys.executable, "-c", "import sys; print('agent boot failed'); sys.exit(1)"],
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
        finally:
            log_file.close()

    with patch.object(InMemoryRunnerBackend, "_spawn", _spawn_python):
        info = await backend.create_deployment("ws", "calc-1", {}, port=49203)

    # Wait briefly for the subprocess to exit.
    proc = backend._processes[("ws", "calc-1")]
    proc.wait(timeout=10)

    log_path = Path(info.log_path)
    assert log_path == backend.log_path_for("ws", "calc-1")
    assert log_path.exists()
    assert "agent boot failed" in log_path.read_text()

    status = await backend.get_deployment_status("ws", "calc-1")
    assert status is not None
    assert status.status == "failed"
    assert "exited with code 1" in status.error


# ---------------------------------------------------------------------------
# _resolve_nat_bin: how the runner finds the `nat` executable.
#
# The runner spawns `nat start fastapi` per deployment.  Resolution must work
# under every supported install path (activated venv, agentic container,
# `uv tool install`, and explicit override) without requiring users to massage
# PATH themselves.
# ---------------------------------------------------------------------------


def test_resolve_nat_bin_uses_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """`shutil.which` is preferred — covers activated venvs and the container."""
    monkeypatch.setattr("nemo_agents_plugin.runner.in_memory.which", lambda name: f"/usr/local/bin/{name}")
    assert _resolve_nat_bin() == "/usr/local/bin/nat"


def test_resolve_nat_bin_uses_sibling_of_sys_executable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """When `nat` is not on PATH, look next to `sys.executable`.

    This is the `uv tool install nemo-helix` case: the tool venv contains
    `nat` (it's co-installed with `nemo` via the `[services]` chain), but the
    venv's `bin/` is not prepended to PATH, so `shutil.which` returns None.
    """
    monkeypatch.setattr("nemo_agents_plugin.runner.in_memory.which", lambda _: None)

    fake_venv_bin = tmp_path / "bin"
    fake_venv_bin.mkdir()
    fake_python = fake_venv_bin / "python"
    fake_python.touch()
    fake_nat = fake_venv_bin / "nat"
    fake_nat.write_text("#!/bin/sh\necho nat-stub\n")
    monkeypatch.setattr("nemo_agents_plugin.runner.in_memory.executable", str(fake_python))

    assert _resolve_nat_bin() == str(fake_nat)


def test_resolve_nat_bin_falls_back_to_container_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """When nothing else matches, return the container path. This preserves
    backwards-compatible behavior in the agentic container even if the PATH
    lookup somehow fails inside it."""
    monkeypatch.setattr("nemo_agents_plugin.runner.in_memory.which", lambda _: None)

    # sys.executable points somewhere with no sibling `nat`.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_python = fake_bin / "python"
    fake_python.touch()
    monkeypatch.setattr("nemo_agents_plugin.runner.in_memory.executable", str(fake_python))

    assert _resolve_nat_bin() == "/app/.venv/bin/nat"


@pytest.mark.asyncio
@pytest.mark.parametrize("source_fileset", [None, FilesetRef("sources/agent-source")])
async def test_create_deployment_stages_ethos_fileset_into_base_dir(
    tmp_path: Path, source_fileset: FilesetRef | None
) -> None:
    backend = _backend(tmp_path)
    config = {
        "config_format": "nemo-agents-spec-v1",
        "name": "fabric-agent",
        "default_harness": "hermes",
        "harnesses": {"hermes": {"kind": "hermes"}},
        "models": {"default": {"provider": "openai", "model": "openai/gpt-5.4"}},
    }
    staged: list[dict[str, Any]] = []

    async def _stage_fabric_ethos_dir(
        *,
        workspace: str,
        agent_name: str,
        agent_config: dict[str, Any],
        base_dir: Path,
        files_client: Any | None,
        source_fileset: FilesetRef | None,
    ) -> None:
        del files_client
        staged.append(
            {"workspace": workspace, "agent_name": agent_name, "base_dir": base_dir, "source_fileset": source_fileset}
        )
        assert not (base_dir / "agent.yaml").exists()
        (base_dir / "mcps").mkdir()
        (base_dir / "mcps" / "calculator.py").write_text("print(1)\n")
        assert agent_config == config

    async def _validate_platform_agent_config(config_: dict[str, Any], *, base_dir: Path) -> Any:
        del config_, base_dir
        return SimpleNamespace(agent_config=SimpleNamespace(name="fabric-agent"))

    fake_process = SimpleNamespace(pid=4343, returncode=None, poll=lambda: None)

    def _spawn_fabric(self_, name, config_path, log_path, port, credential_env=None, *, socket_fd):  # noqa: ANN001
        del self_, name, config_path, port, credential_env
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("")
        return fake_process

    with (
        patch("nemo_agents_plugin.runner.in_memory.validate_platform_agent_config", _validate_platform_agent_config),
        patch("nemo_agents_plugin.runner.in_memory.stage_fabric_ethos_dir", _stage_fabric_ethos_dir),
        patch("nemo_agents_plugin.runner.in_memory.get_async_nemo_client", MagicMock()),
        patch(
            "nemo_agents_plugin.runner.in_memory.AsyncFilesClient.from_client",
            return_value=_files_client_at(STAGED_SHA),
        ),
        patch.object(InMemoryRunnerBackend, "_spawn_fabric", _spawn_fabric),
    ):
        info = await backend.create_deployment(
            "ws", "fabric-dep", config, port=49212, agent="fabric-agent", source_fileset=source_fileset
        )

    base_dir = Path(info.extra["base_dir"])
    assert staged == [
        {"workspace": "ws", "agent_name": "fabric-agent", "base_dir": base_dir, "source_fileset": source_fileset}
    ]
    assert info.staged_spec is not None
    assert (info.staged_spec.revision, info.staged_spec.tracked_revision) == (STAGED_SHA, "main")
    assert (base_dir / "mcps" / "calculator.py").exists()
    assert _without_telemetry(yaml.safe_load((base_dir / "agent.yaml").read_text())) == config


@pytest.mark.asyncio
async def test_create_deployment_cleans_base_dir_when_staging_fails(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    config = {
        "config_format": "nemo-agents-spec-v1",
        "name": "fabric-agent",
        "default_harness": "hermes",
        "harnesses": {"hermes": {"kind": "hermes"}},
        "models": {"default": {"provider": "openai", "model": "openai/gpt-5.4"}},
    }
    base_dir = tmp_path / "system" / "ws" / "fabric-dep-fabric"

    async def _stage_fabric_ethos_dir(**kwargs: Any) -> None:
        del kwargs
        raise FabricArtifactStagingError("skills/review missing")

    with (
        patch("nemo_agents_plugin.runner.in_memory.stage_fabric_ethos_dir", _stage_fabric_ethos_dir),
        patch("nemo_agents_plugin.runner.in_memory.get_async_nemo_client", MagicMock()),
        patch("nemo_agents_plugin.runner.in_memory.AsyncFilesClient.from_client", return_value=MagicMock()),
    ):
        with pytest.raises(FabricArtifactStagingError, match="skills/review"):
            await backend.create_deployment("ws", "fabric-dep", config, port=0, agent="fabric-agent")

    assert not base_dir.exists()
    assert await backend.get_deployment_status("ws", "fabric-dep") is None


@pytest.mark.asyncio
async def test_redeploy_after_crash_does_not_merge_previous_fileset(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    config = {
        "config_format": "nemo-agents-spec-v1",
        "name": "fabric-agent",
        "default_harness": "hermes",
        "harnesses": {"hermes": {"kind": "hermes"}},
        "models": {"default": {"provider": "openai", "model": "openai/gpt-5.4"}},
    }

    def _files_client_serving(skill_name: str) -> SimpleNamespace:
        async def _download(*, local_path: str, fileset: str | None = None, workspace: str | None = None) -> None:
            del fileset, workspace
            skills = Path(local_path) / "skills"
            skills.mkdir(parents=True, exist_ok=True)
            (skills / skill_name).write_text("# skill\n")

        return SimpleNamespace(download=_download)

    async def _download_fileset(
        files_client: Any,
        *,
        workspace: str,
        fileset_name: str,
        local_path: Path,
    ) -> None:
        await files_client.download(local_path=str(local_path), fileset=fileset_name, workspace=workspace)

    async def _validate(config_: dict[str, Any], *, base_dir: Path) -> Any:
        del config_, base_dir
        return SimpleNamespace(agent_config=SimpleNamespace(name="fabric-agent"))

    fake_process = SimpleNamespace(pid=5150, returncode=None, poll=lambda: None)

    def _spawn_fabric(self_, name, config_path, log_path, port, credential_env=None, *, socket_fd):  # noqa: ANN001
        del self_, name, config_path, port, credential_env
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("")
        return fake_process

    base_dirs: list[Path] = []
    for skill_name in ("old.md", "new.md"):
        files_client = _files_client_serving(skill_name)
        with (
            patch("nemo_agents_plugin.runner.in_memory.validate_platform_agent_config", _validate),
            patch(
                "nemo_agents_plugin.runner.in_memory.get_async_nemo_client",
                return_value=MagicMock(),
            ),
            patch("nemo_agents_plugin.runner.in_memory.AsyncFilesClient.from_client", return_value=files_client),
            patch("nemo_agents_plugin.runner.fabric_artifact_staging._download_fileset", _download_fileset),
            patch.object(InMemoryRunnerBackend, "_spawn_fabric", _spawn_fabric),
        ):
            info = await backend.create_deployment("ws", "dep", config, port=49300, agent="fabric-agent")
        base_dirs.append(Path(info.extra["base_dir"]))
        # Crash case: in-memory state disappears without delete_deployment's rmtree.
        backend._processes.pop(("ws", "dep"), None)
        backend._deployments.pop(("ws", "dep"), None)

    assert base_dirs[0] == base_dirs[1]
    assert sorted(path.name for path in (base_dirs[1] / "skills").iterdir()) == ["new.md"]


# ---------------------------------------------------------------------------
# Intake ATIF telemetry is auto-wired for Fabric-backed subprocess deployments
#
# The child runs on the platform host, so the platform's own base URL reaches
# it with no container rebase and no auth-proxy sidecar in front.
# ---------------------------------------------------------------------------


_INTAKE_ENDPOINT = "http://platform.test:8080/apis/intake/v2/workspaces/ws/ingest/atif"


def _telemetry_agent_config(telemetry: dict[str, Any] | None = None) -> dict[str, Any]:
    config: dict[str, Any] = {
        "config_format": "nemo-agents-spec-v1",
        "name": "fabric-agent",
        "default_harness": "hermes",
        "harnesses": {"hermes": {"kind": "hermes"}},
        "models": {
            "default": {
                "provider": "nvidia",
                "model": "default/test-model",
                "base_url": "http://platform/apis/inference-gateway/v2/workspaces/ws/openai/-/v1",
                "api_key_env": "NVIDIA_API_KEY",
            }
        },
    }
    if telemetry is not None:
        config["telemetry"] = telemetry
    return config


async def _deploy_and_read_staged_config(
    backend: InMemoryRunnerBackend,
    config: dict[str, Any],
    *,
    port: int = 49400,
) -> tuple[DeploymentInfo, dict[str, Any]]:
    """Deploy *config* with validation and spawn stubbed; return the staged YAML."""

    async def _validate(config_: dict[str, Any], *, base_dir: Path) -> Any:
        del config_, base_dir
        return SimpleNamespace(agent_config=SimpleNamespace(name="fabric-agent"))

    def _spawn_fabric(self_, name, config_path, log_path, port_, credential_env=None, *, socket_fd):  # noqa: ANN001
        del self_, name, config_path, port_, credential_env
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("")
        return SimpleNamespace(pid=4242, returncode=None, poll=lambda: None)

    with (
        patch("nemo_agents_plugin.runner.in_memory.validate_platform_agent_config", _validate),
        patch.object(InMemoryRunnerBackend, "_spawn_fabric", _spawn_fabric),
    ):
        info = await backend.create_deployment("ws", "fabric-dep", config, port=port)

    staged = yaml.safe_load((Path(info.extra["base_dir"]) / "agent.yaml").read_text())
    return info, staged


@pytest.fixture
def platform_base_url(monkeypatch: pytest.MonkeyPatch) -> str:
    """Pin the platform URL the wired endpoint must be built from."""
    monkeypatch.delenv("NEMO_BASE_URL", raising=False)
    monkeypatch.setenv("NHX_BASE_URL", "http://platform.test:8080")
    return "http://platform.test:8080"


@requires_hermes_adapter
@pytest.mark.asyncio
@pytest.mark.usefixtures("platform_base_url")
async def test_fabric_deployment_wires_intake_telemetry_when_config_is_silent(tmp_path: Path) -> None:
    backend = _backend(tmp_path)

    _, staged = await _deploy_and_read_staged_config(backend, _telemetry_agent_config())

    assert staged["telemetry"]["enabled"] is True
    assert staged["telemetry"]["provider"] == "relay"
    assert staged["telemetry"]["agent_name"] == "fabric-agent"
    assert staged["telemetry"]["atif"] == {
        "enabled": True,
        "storage": [{"type": "http", "endpoint": _INTAKE_ENDPOINT}],
    }


@requires_hermes_adapter
@pytest.mark.asyncio
@pytest.mark.usefixtures("platform_base_url")
async def test_fabric_deployment_omits_header_env(tmp_path: Path) -> None:
    """No sidecar and no env-named credentials: subprocess exports unauthenticated.

    Pinned so that wiring identity here later is a deliberate change rather than
    a silent one — it only makes sense together with the rest of subprocess mode
    under platform auth.
    """
    backend = _backend(tmp_path)

    _, staged = await _deploy_and_read_staged_config(backend, _telemetry_agent_config())

    assert "header_env" not in staged["telemetry"]["atif"]["storage"][0]


@pytest.mark.asyncio
@pytest.mark.usefixtures("platform_base_url")
async def test_fabric_deployment_honors_telemetry_opt_out(tmp_path: Path) -> None:
    backend = _backend(tmp_path)

    _, staged = await _deploy_and_read_staged_config(backend, _telemetry_agent_config({"enabled": False}))

    assert staged["telemetry"] == {"enabled": False}


@pytest.mark.asyncio
@pytest.mark.usefixtures("platform_base_url")
async def test_fabric_deployment_preserves_declared_atif_storage(tmp_path: Path) -> None:
    """An explicit destination beats an inferred one."""
    declared = {
        "atif": {"storage": [{"type": "http", "endpoint": "https://telemetry.example.com/atif"}]},
    }
    backend = _backend(tmp_path)

    _, staged = await _deploy_and_read_staged_config(backend, _telemetry_agent_config(declared))

    assert staged["telemetry"] == declared


@requires_hermes_adapter
@pytest.mark.asyncio
@pytest.mark.usefixtures("platform_base_url")
async def test_fabric_deployment_does_not_mutate_the_caller_config(tmp_path: Path) -> None:
    """The mapping passed in is the live AgentDeployment entity the controller re-saves.

    Wiring it in place would persist an inferred endpoint into the stored
    deployment, which no later run would know to recompute.
    """
    backend = _backend(tmp_path)
    config = _telemetry_agent_config()

    _, staged = await _deploy_and_read_staged_config(backend, config)

    assert "telemetry" not in config
    assert "telemetry" in staged


@pytest.mark.asyncio
@pytest.mark.usefixtures("platform_base_url")
async def test_fabric_deployment_starts_when_adapter_cannot_export_atif(tmp_path: Path) -> None:
    """An adapter with no Relay ATIF output runs untraced rather than failing.

    Patched at the probe rather than expressed as a config, because "this
    adapter does not advertise ATIF" is a property of the adapter descriptor,
    not of anything the agent config can say.
    """
    backend = _backend(tmp_path)
    config = _telemetry_agent_config()

    with patch("nemo_agents_plugin.telemetry.intake_export.supports_intake_atif_export", return_value=False):
        info, staged = await _deploy_and_read_staged_config(backend, config)

    assert info.status == "starting"
    assert "telemetry" not in staged


@pytest.mark.asyncio
@pytest.mark.usefixtures("platform_base_url")
async def test_fabric_deployment_skips_adapter_probe_when_telemetry_is_opted_out(tmp_path: Path) -> None:
    """The opt-out is answered before the probe resolves a Fabric plan.

    Ordering, not behavior: the staged config is the same either way. Pinned
    because the wasted plan is invisible from the output -- only the call count
    shows it.
    """
    backend = _backend(tmp_path)
    probe = MagicMock(return_value=True)

    with patch("nemo_agents_plugin.telemetry.intake_export.supports_intake_atif_export", probe):
        _, staged = await _deploy_and_read_staged_config(backend, _telemetry_agent_config({"enabled": False}))

    probe.assert_not_called()
    assert staged["telemetry"] == {"enabled": False}


@pytest.mark.asyncio
@pytest.mark.usefixtures("platform_base_url")
async def test_fabric_deployment_probes_adapter_when_config_is_silent(tmp_path: Path) -> None:
    """The counterpart: a config that wants wiring does reach the probe."""
    backend = _backend(tmp_path)
    probe = MagicMock(return_value=True)

    with patch("nemo_agents_plugin.telemetry.intake_export.supports_intake_atif_export", probe):
        _, staged = await _deploy_and_read_staged_config(backend, _telemetry_agent_config())

    probe.assert_called_once()
    assert staged["telemetry"]["atif"]["storage"] == [{"type": "http", "endpoint": _INTAKE_ENDPOINT}]


def test_spawn_fabric_inherits_socket_after_parent_closes(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    popen = subprocess.Popen

    def spawn_probe(
        cmd: list[str], *, stdout: object, stderr: int, env: dict[str, str], pass_fds: tuple[int, ...]
    ) -> subprocess.Popen[bytes]:
        # Keep the real call's environment and inherited socket, but pipe stdin/stdout to the probe.
        fd = cmd[cmd.index("--socket-fd") + 1]
        return popen(
            [
                sys.executable,
                "-c",
                "import socket, sys; sys.stdin.read(); "
                "s = socket.socket(fileno=int(sys.argv[1])); s.listen(); "
                "print(s.getsockname()[1])",
                fd,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            env=env,
            pass_fds=pass_fds,
        )

    proc = None
    try:
        with backend.reserve_socket() as reserved:
            port = reserved.getsockname()[1]
            with patch("nemo_agents_plugin.runner.in_memory.Popen", spawn_probe):
                proc = backend._spawn_fabric(
                    "probe",
                    tmp_path / "agent.yaml",
                    tmp_path / "agent.log",
                    port,
                    socket_fd=reserved.fileno(),
                )
        assert reserved.fileno() == -1
        stdout, _ = proc.communicate(input=b"", timeout=10)
        assert proc.returncode == 0
        assert stdout.strip() == str(port).encode()
        with socket.socket() as replacement:
            replacement.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            replacement.bind(("127.0.0.1", port))
            replacement.listen()
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["stage", "validation", "spawn", "cancel_stage", "cancel_validation", "cancel_spawn", "cancel_spawn_twice", None],
)
async def test_fabric_reservation_lifetime(tmp_path: Path, failure: str | None) -> None:
    backend = _backend(tmp_path)
    sockets: list[socket.socket] = []
    addresses: list[tuple[str, int]] = []
    reserve = backend.reserve_socket
    spawn_started = threading.Event()
    allow_spawn = threading.Event()
    process = SimpleNamespace(pid=4242, returncode=None, poll=lambda: None)

    @contextmanager
    def track_reservation() -> Generator[socket.socket, None, None]:
        with reserve() as sock:
            sockets.append(sock)
            addresses.append(sock.getsockname())
            yield sock

    async def stage(*args: Any, source_fileset: FilesetRef | None = None) -> None:
        assert sockets[0].fileno() >= 0
        with socket.socket() as competitor:
            with pytest.raises(OSError):
                competitor.bind(sockets[0].getsockname())
        if failure == "cancel_stage":
            raise asyncio.CancelledError
        if failure == "stage":
            raise ValueError("stage failed")

    async def validate(*args: Any, base_dir: Path) -> None:
        (base_dir / "validation.txt").write_text("created during validation")
        if failure == "cancel_validation":
            raise asyncio.CancelledError
        if failure == "validation":
            raise ValueError("validation failed")

    def spawn(*args: Any, socket_fd: int) -> Any:
        assert socket_fd == sockets[0].fileno()
        if failure == "spawn":
            raise OSError("spawn failed")
        if failure in {"cancel_spawn", "cancel_spawn_twice"}:
            spawn_started.set()
            assert allow_spawn.wait(5)
            os.fstat(socket_fd)
        return process

    with (
        patch.object(backend, "reserve_socket", track_reservation),
        patch.object(backend, "_stage_ethos", stage),
        patch.object(backend, "_spawn_fabric", spawn),
        patch.object(backend, "_terminate") as terminate,
        patch("nemo_agents_plugin.runner.in_memory.validate_platform_agent_config", validate),
        patch(
            "nemo_agents_plugin.runner.in_memory.configure_intake_telemetry", side_effect=lambda config, **kw: config
        ),
        patch("nemo_agents_plugin.runner.in_memory.platform_gateway_credential_env", return_value={}),
    ):
        task = asyncio.create_task(
            backend.create_deployment(
                "ws",
                "dep",
                {"config_format": "nemo-agents-spec-v1"},
                port=0,
            )
        )
        if failure in {"cancel_spawn", "cancel_spawn_twice"}:
            try:
                assert await asyncio.to_thread(spawn_started.wait, 5)
                task.cancel()
                await asyncio.sleep(0)
                if failure == "cancel_spawn_twice":
                    task.cancel()
                    await asyncio.sleep(0)
                assert sockets[0].fileno() >= 0
            finally:
                allow_spawn.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            terminate.assert_called_once_with("dep", process)
        elif failure in {"cancel_stage", "cancel_validation"}:
            with pytest.raises(asyncio.CancelledError):
                await task
            terminate.assert_not_called()
        elif failure:
            with pytest.raises((ValueError, OSError), match=failure):
                await task
        else:
            info = await task
            assert info.port > 0
            assert info.endpoint == f"http://127.0.0.1:{info.port}"
        assert sockets[0].fileno() == -1
        if failure:
            with socket.socket() as replacement:
                replacement.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                replacement.bind(addresses[0])
                replacement.listen()
            assert not backend._fabric_base_dir_for("ws", "dep").exists()
            assert await backend.get_deployment_status("ws", "dep") is None


def _fabric_config() -> dict[str, Any]:
    return {
        "config_format": "nemo-agents-spec-v1",
        "name": "fabric-agent",
        "default_harness": "hermes",
        "harnesses": {"hermes": {"kind": "hermes"}},
        "models": {"default": {"provider": "openai", "model": "openai/gpt-5.4", "api_key_env": "OPENAI_API_KEY"}},
    }


def _secrets_nemo_client(values: dict[tuple[str, str], str]) -> tuple[MagicMock, AsyncMock]:
    async def _access_secret(*, workspace: str, name: str) -> SimpleNamespace:
        return SimpleNamespace(data=lambda: SimpleNamespace(value=values[(workspace, name)]))

    secrets_client = AsyncMock()
    secrets_client.access_secret = AsyncMock(side_effect=_access_secret)
    nemo_client = MagicMock()
    nemo_client.__aenter__ = AsyncMock(return_value=nemo_client)
    nemo_client.__aexit__ = AsyncMock(return_value=None)
    return nemo_client, secrets_client


@pytest.mark.asyncio
async def test_fabric_deployment_gets_secret_env_resolved_on_behalf_of_the_creator(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    nemo_client, secrets_client = _secrets_nemo_client({("default", "remote-key"): "s3cret"})
    auth_context = AuthContext(principal_id="user:alice")
    spawned_env: dict[str, str] = {}

    async def _validate(config_: dict[str, Any], *, base_dir: Path) -> Any:
        return SimpleNamespace(agent_config=SimpleNamespace(name="fabric-agent"))

    def _spawn_fabric(self_, name, config_path, log_path, port, credential_env=None, *, socket_fd):  # noqa: ANN001
        spawned_env.update(credential_env or {})
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("")
        return SimpleNamespace(pid=4242, returncode=None, poll=lambda: None)

    with (
        patch("nemo_agents_plugin.runner.in_memory.validate_platform_agent_config", _validate),
        patch.object(InMemoryRunnerBackend, "_spawn_fabric", _spawn_fabric),
        patch("nemo_agents_plugin.runner.in_memory.platform_auth_enabled", return_value=True),
        patch("nemo_agents_plugin.runner.in_memory.get_async_nemo_client", return_value=nemo_client) as get_client,
        patch("nemo_agents_plugin.runner.in_memory.AsyncSecretsClient.from_client", return_value=secrets_client),
    ):
        info = await backend.create_deployment(
            "default",
            "fabric-dep",
            _fabric_config(),
            port=0,
            auth_context=auth_context,
            secrets={"REMOTE_AGENT_API_KEY": "remote-key"},
        )

    assert info.status == "starting"
    assert spawned_env["REMOTE_AGENT_API_KEY"] == "s3cret"
    assert "REMOTE_AGENT_API_KEY" not in os.environ
    get_client.assert_called_once_with(as_service="agents", internal=True, on_behalf_of=auth_context.to_principal())
    secrets_client.access_secret.assert_awaited_once_with(workspace="default", name="remote-key")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("secrets", "auth_context", "error"),
    [
        ({"NHX_BASE_URL": "default/x"}, AuthContext(principal_id="user:alice"), "would override the platform"),
        ({"PYTHONPATH": "default/x"}, AuthContext(principal_id="user:alice"), "would override the platform"),
        ({"API_KEY": "default/x"}, None, "creator's auth context"),
    ],
)
async def test_fabric_deployment_fails_when_secret_env_cannot_be_injected(
    tmp_path: Path, secrets: dict[str, str], auth_context: AuthContext | None, error: str
) -> None:
    backend = _backend(tmp_path)

    with patch("nemo_agents_plugin.runner.in_memory.platform_auth_enabled", return_value=True):
        info = await backend.create_deployment(
            "default", "fabric-dep", _fabric_config(), port=0, auth_context=auth_context, secrets=secrets
        )

    assert info.status == "failed"
    assert error in (info.error or "")


@pytest.mark.asyncio
async def test_fabric_deployment_fails_when_a_secret_cannot_be_read(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    nemo_client, secrets_client = _secrets_nemo_client({})
    secrets_client.access_secret.side_effect = PermissionDeniedError(httpx.Response(403, json={"detail": "no"}))

    with (
        patch("nemo_agents_plugin.runner.in_memory.platform_auth_enabled", return_value=False),
        patch("nemo_agents_plugin.runner.in_memory.get_async_nemo_client", return_value=nemo_client),
        patch("nemo_agents_plugin.runner.in_memory.AsyncSecretsClient.from_client", return_value=secrets_client),
    ):
        info = await backend.create_deployment(
            "default", "fabric-dep", _fabric_config(), port=0, secrets={"API_KEY": "team/key"}
        )

    assert info.status == "failed"
    assert info.error == "Could not read secret 'team/key' for env var API_KEY: PermissionDeniedError."


@pytest.mark.asyncio
async def test_nat_deployment_with_secret_env_fails_instead_of_dropping_it(tmp_path: Path) -> None:
    backend = _backend(tmp_path)

    info = await backend.create_deployment("default", "nat-dep", {"workflow": {}}, port=0, secrets={"K": "ws/k"})

    assert info.status == "failed"
    assert "NAT workflow deployments cannot receive them" in (info.error or "")
