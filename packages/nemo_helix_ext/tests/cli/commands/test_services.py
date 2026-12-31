# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""CLI-level tests for ``nemo services`` commands.

Tests use the Typer CliRunner with mocked process internals.  The ``base_dir``
fixture + ``_NHX_STATE_DIR`` env var ensure all state goes to a temp directory.
"""

from __future__ import annotations

import os
import signal
import socket
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest
from nemo_helix_ext.cli.app import app
from nemo_helix_ext.cli.commands.services.cli import _wait_for_healthy
from nemo_helix_ext.local.process import (
    ForegroundInstanceError,
    InstanceDescriptor,
    StopResult,
    acquire_lock,
    instance_dir,
    read_descriptor,
    write_descriptor,
)
from nhx.common.private_ca import create_ca, issue_server_certificate
from nhx.platform_runner.config import HelixAppConfig
from nhx.platform_runner.tls import ListenerTLS
from typer.testing import CliRunner

runner = CliRunner()


def _leader_process() -> MagicMock:
    """A launcher identity captured before the pid can be reused."""
    leader = MagicMock()
    leader.create_time.return_value = 10.0
    return leader


_PROCESS_MODULE = "nemo_helix_ext.local.process"
_CLI_MODULE = "nemo_helix_ext.cli.commands.services.cli"


def _seed_stopped_scope(base_dir: Path, scope: str, *, log_content: str = "x\n") -> Path:
    """Create a stopped scope directory with service logs."""
    d = instance_dir(scope, base_dir=base_dir)
    (d / "services.log").write_text(log_content)
    return d


_original_find_spec = __import__("importlib").util.find_spec


def _no_pyleak(name, *a, **kw):
    """Mock find_spec that hides ``pyleak`` while passing everything else through."""
    if name == "pyleak":
        return None
    return _original_find_spec(name, *a, **kw)


@pytest.fixture()
def base_dir(tmp_path: Path, monkeypatch) -> Path:
    d = tmp_path / "state" / "nhx"
    monkeypatch.setenv("_NHX_STATE_DIR", str(d))
    return d


# ---------------------------------------------------------------------------
# Group-level help
# ---------------------------------------------------------------------------


def test_services_group_is_registered():
    result = runner.invoke(app, ["services", "--help"])
    assert result.exit_code == 0
    assert "Run Helix services locally." in result.stdout
    assert "run" in result.stdout


def test_services_help_lists_all_commands():
    result = runner.invoke(app, ["services", "--help"])
    assert result.exit_code == 0
    for cmd in ("run", "start", "stop", "restart", "status", "ls", "logs", "rm", "prune"):
        assert cmd in result.stdout, f"'{cmd}' not in help output"


@pytest.mark.parametrize("command", ["run", "start", "restart"])
def test_controllers_help_points_at_status_keys(command: str) -> None:
    result = runner.invoke(app, ["services", command, "--help"])

    assert result.exit_code == 0
    assert "GET /status controllers.status" in " ".join(result.stdout.split())


@pytest.mark.parametrize("command", ["run", "start", "restart"])
@pytest.mark.parametrize("timeout", ["0", "-1"])
def test_services_reject_non_positive_keep_alive_timeout(command: str, timeout: str):
    with patch(f"{_CLI_MODULE}.stop_instance") as mock_stop:
        result = runner.invoke(app, ["services", command, "--keep-alive-timeout-seconds", timeout])

    assert result.exit_code != 0
    assert "--keep-alive-timeout-seconds" in f"{result.stdout}{result.stderr}"
    if command == "restart":
        mock_stop.assert_not_called()


# ---------------------------------------------------------------------------
# run (foreground)
# ---------------------------------------------------------------------------


def test_run_shows_services_extra_hint_when_pyleak_missing():
    with patch(f"{_CLI_MODULE}.find_spec", side_effect=_no_pyleak):
        result = runner.invoke(app, ["services", "run"])
    assert result.exit_code == 1
    assert "nemo-helix[all]" in result.stderr


def test_run_invokes_runner(base_dir: Path):
    mock_module = ModuleType("nhx.platform_runner.run")
    mock_run_platform = MagicMock()
    mock_module.run_platform = mock_run_platform

    with (
        patch.dict("sys.modules", {"nhx.platform_runner.run": mock_module}),
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
        patch(f"{_PROCESS_MODULE}.get_create_time", return_value=1000.0),
    ):
        result = runner.invoke(
            app,
            [
                "services",
                "run",
                "--services",
                "auth,entities",
                "--controllers",
                "jobs,models",
                "--host",
                "127.0.0.1",
                "--port",
                "9000",
                "--keep-alive-timeout-seconds",
                "12",
                "--instance",
                "test-run",
            ],
        )

    assert result.exit_code == 0, result.stderr
    mock_run_platform.assert_called_once()
    _, kwargs = mock_run_platform.call_args
    config = kwargs["config"]
    assert config.services == ["auth", "entities"]
    assert config.service_group is None
    assert config.controllers == ["jobs", "models"]
    assert config.controller_group is None
    assert config.sidecars is None
    assert config.config_path is None
    assert config.host == "127.0.0.1"
    assert config.port == 9000
    assert config.keep_alive_timeout_seconds == 12
    assert config.tls is None
    assert kwargs["on_shutdown"] is not None


@pytest.fixture
def tls_pair(tmp_path: Path) -> tuple[str, str]:
    issued = issue_server_certificate(create_ca("Test CA"), "api", dns_names=["localhost"])
    (tmp_path / "tls.crt").write_bytes(issued.certificate_pem)
    (tmp_path / "tls.key").write_bytes(issued.key_pem)
    return str(tmp_path / "tls.crt"), str(tmp_path / "tls.key")


def test_run_passes_tls_files_to_runner(base_dir: Path, tls_pair: tuple[str, str]):
    mock_module = ModuleType("nhx.platform_runner.run")
    mock_module.run_platform = MagicMock()

    with (
        patch.dict("sys.modules", {"nhx.platform_runner.run": mock_module}),
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
        patch(f"{_PROCESS_MODULE}.get_create_time", return_value=1000.0),
    ):
        result = runner.invoke(
            app,
            ["services", "run", "--instance", "tls-run", "--tls-cert-file", tls_pair[0], "--tls-key-file", tls_pair[1]],
        )

    assert result.exit_code == 0, result.stderr
    config = mock_module.run_platform.call_args.kwargs["config"]
    assert (config.tls.cert_file, config.tls.key_file) == tls_pair


@pytest.mark.parametrize("command", ["run", "start"])
def test_tls_files_are_checked_before_anything_starts(command: str, tmp_path: Path):
    mock_module = ModuleType("nhx.platform_runner.run")
    mock_module.run_platform = MagicMock()
    missing = ["--tls-cert-file", str(tmp_path / "no.crt"), "--tls-key-file", str(tmp_path / "no.key")]

    with (
        patch.dict("sys.modules", {"nhx.platform_runner.run": mock_module}),
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
        patch(f"{_CLI_MODULE}.start_background") as start_background,
    ):
        result = runner.invoke(app, ["services", command, *missing])

    assert result.exit_code == 2
    assert "TLS certificate or key file not found" in " ".join(result.stderr.split())
    mock_module.run_platform.assert_not_called()
    start_background.assert_not_called()


@pytest.mark.parametrize("command", ["run", "start"])
@pytest.mark.parametrize("flag", ["--tls-cert-file", "--tls-key-file"])
def test_one_tls_file_alone_is_rejected(command: str, flag: str):
    with (
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
        patch(f"{_CLI_MODULE}.start_background") as start_background,
    ):
        result = runner.invoke(app, ["services", command, "--instance", "tls-one", flag, "/tls/file.pem"])

    assert result.exit_code == 2
    assert "Set both --tls-cert-file and --tls-key-file, or neither" in " ".join(result.stderr.split())
    start_background.assert_not_called()


def test_start_launches_and_probes_over_https(base_dir: Path, tls_pair: tuple[str, str]):
    mock_proc = MagicMock(pid=33333)
    mock_proc.poll.return_value = None

    with (
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
        patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc) as start_background,
        patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=True) as wait,
    ):
        result = runner.invoke(
            app,
            [
                "services",
                "start",
                "--instance",
                "tls-start",
                "--tls-cert-file",
                tls_pair[0],
                "--tls-key-file",
                tls_pair[1],
            ],
        )

    assert result.exit_code == 0, result.stderr
    assert start_background.call_args.args[0].tls.cert_file == tls_pair[0]
    assert wait.call_args.kwargs["tls"] is True


def test_wait_for_healthy_probes_https_with_the_client_ca(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NHX_CLIENT_SSL_CERT_FILE", "/ca/ca.crt")
    response = MagicMock(status_code=200)

    with patch(f"{_CLI_MODULE}.http_get", return_value=response) as http_get:
        assert _wait_for_healthy("0.0.0.0", 8443, timeout=1, tls=True) is True  # noqa: S104

    assert http_get.call_args.args[0] == "https://localhost:8443/status"
    assert http_get.call_args.kwargs["verify"] == "/ca/ca.crt"


def test_wait_for_healthy_stays_plain_http_without_tls():
    response = MagicMock(status_code=200)

    with patch(f"{_CLI_MODULE}.http_get", return_value=response) as http_get:
        assert _wait_for_healthy("127.0.0.1", 8080, timeout=1) is True

    assert http_get.call_args.args[0] == "http://127.0.0.1:8080/status"
    assert "verify" not in http_get.call_args.kwargs


@pytest.fixture(autouse=True)
def _no_default_model_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEMO_DEFAULT_MODEL", raising=False)


def _invoke_run_with_setup_default(default_model: str | None) -> None:
    mock_module = ModuleType("nhx.platform_runner.run")
    mock_module.run_platform = MagicMock()
    context = MagicMock(default_model=default_model)
    with (
        patch.dict("sys.modules", {"nhx.platform_runner.run": mock_module}),
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
        patch(f"{_PROCESS_MODULE}.get_create_time", return_value=1000.0),
        patch("nemo_helix_ext.config.get_context", return_value=context),
    ):
        result = runner.invoke(app, ["services", "run", "--port", "9001", "--instance", "default-model"])
    assert result.exit_code == 0, result.stderr


def test_run_hands_the_setup_default_model_to_the_platform(base_dir: Path):
    _invoke_run_with_setup_default("default/setup-model")

    assert os.environ["NEMO_DEFAULT_MODEL"] == "default/setup-model"


def test_run_fills_an_empty_default_model_env(base_dir: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NEMO_DEFAULT_MODEL", "")

    _invoke_run_with_setup_default("default/setup-model")

    assert os.environ["NEMO_DEFAULT_MODEL"] == "default/setup-model"


def test_run_keeps_an_explicit_default_model_env(base_dir: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NEMO_DEFAULT_MODEL", "default/explicit-model")

    _invoke_run_with_setup_default("default/setup-model")

    assert os.environ["NEMO_DEFAULT_MODEL"] == "default/explicit-model"


def test_run_starts_when_the_client_config_cannot_be_read(base_dir: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NHX_CONFIG_FILE", str(base_dir / "missing-config.yaml"))
    mock_module = ModuleType("nhx.platform_runner.run")
    mock_module.run_platform = MagicMock()
    with (
        patch.dict("sys.modules", {"nhx.platform_runner.run": mock_module}),
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
        patch(f"{_PROCESS_MODULE}.get_create_time", return_value=1000.0),
    ):
        result = runner.invoke(app, ["services", "run", "--port", "9001", "--instance", "broken-config"])

    assert result.exit_code == 0, result.stderr
    mock_module.run_platform.assert_called_once()
    assert not os.environ.get("NEMO_DEFAULT_MODEL")


def test_run_leaves_the_default_model_unset_without_one(base_dir: Path):
    _invoke_run_with_setup_default(None)

    assert not os.environ.get("NEMO_DEFAULT_MODEL")


def test_run_refuses_when_already_running(base_dir: Path):
    fd = acquire_lock("already-8080", base_dir=base_dir)
    try:
        with (
            patch(f"{_CLI_MODULE}._require_services_extra"),
            patch(f"{_CLI_MODULE}.compute_scope", return_value="already-8080"),
        ):
            result = runner.invoke(app, ["services", "run"])
        assert result.exit_code == 1
        assert "already running" in result.stderr
    finally:
        os.close(fd)


def test_run_writes_descriptor(base_dir: Path):
    mock_module = ModuleType("nhx.platform_runner.run")
    mock_module.run_platform = MagicMock()

    with (
        patch.dict("sys.modules", {"nhx.platform_runner.run": mock_module}),
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
        patch(f"{_PROCESS_MODULE}.get_create_time", return_value=1000.0),
    ):
        result = runner.invoke(
            app,
            ["services", "run", "--instance", "desc-test", "--port", "9999"],
        )

    assert result.exit_code == 0, result.stderr
    desc = read_descriptor("desc-test", base_dir=base_dir)
    assert desc is not None
    assert desc.mode == "foreground"
    assert desc.config.port == 9999


def test_run_records_background_mode_when_launched_by_start(base_dir: Path):
    mock_module = ModuleType("nhx.platform_runner.run")
    mock_module.run_platform = MagicMock()

    with (
        patch.dict("sys.modules", {"nhx.platform_runner.run": mock_module}),
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
        patch(f"{_PROCESS_MODULE}.get_create_time", return_value=1000.0),
        patch.dict(os.environ, {"_NHX_LAUNCH_MODE": "background"}),
    ):
        result = runner.invoke(
            app,
            ["services", "run", "--instance", "bg-mode-test", "--port", "9999"],
        )

    assert result.exit_code == 0, result.stderr
    desc = read_descriptor("bg-mode-test", base_dir=base_dir)
    assert desc is not None
    assert desc.mode == "background"


# ---------------------------------------------------------------------------
# start (background)
# ---------------------------------------------------------------------------


def test_start_shows_extra_hint_when_pyleak_missing():
    with patch(f"{_CLI_MODULE}.find_spec", side_effect=_no_pyleak):
        result = runner.invoke(app, ["services", "start"])
    assert result.exit_code == 1
    assert "nemo-helix[all]" in result.stderr


def test_start_launches_background(base_dir: Path):
    mock_proc = MagicMock()
    mock_proc.pid = 99999
    mock_proc.poll.return_value = None

    with (
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc) as mock_start,
        patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=True),
    ):
        result = runner.invoke(
            app,
            ["services", "start", "--instance", "bg-test", "--keep-alive-timeout-seconds", "12"],
        )

    assert result.exit_code == 0
    assert "99999" in result.stdout
    config = mock_start.call_args.args[0]
    assert config.keep_alive_timeout_seconds == 12


def test_start_refuses_when_already_running(base_dir: Path):
    fd = acquire_lock("already-8080", base_dir=base_dir)
    try:
        with (
            patch(f"{_CLI_MODULE}._require_services_extra"),
            patch(f"{_CLI_MODULE}.compute_scope", return_value="already-8080"),
        ):
            result = runner.invoke(app, ["services", "start"])
        assert result.exit_code == 1
        assert "already running" in result.stderr
    finally:
        os.close(fd)


def test_start_exits_early_when_port_occupied_by_foreign_process(base_dir: Path):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.listen(1)

        with (
            patch(f"{_CLI_MODULE}._require_services_extra"),
            patch(f"{_CLI_MODULE}.start_background") as mock_start,
            patch(f"{_CLI_MODULE}.compute_scope", return_value=f"port-test-{port}"),
        ):
            result = runner.invoke(
                app,
                ["services", "start", "--port", str(port), "--instance", f"port-test-{port}"],
            )

    assert result.exit_code == 1
    assert "already in use" in result.stderr
    assert "lsof" in result.stderr
    assert "services.log" not in result.stderr
    mock_start.assert_not_called()


def test_run_exits_early_when_port_occupied_by_foreign_process(base_dir: Path):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.listen(1)

        with (
            patch(f"{_CLI_MODULE}._require_services_extra"),
            patch(f"{_CLI_MODULE}.compute_scope", return_value=f"run-port-test-{port}"),
        ):
            result = runner.invoke(
                app,
                ["services", "run", "--port", str(port), "--instance", f"run-port-test-{port}"],
            )

    assert result.exit_code == 1
    assert "already in use" in result.stderr
    assert "lsof" in result.stderr


def test_start_reports_failure(base_dir: Path):
    mock_proc = MagicMock()
    mock_proc.pid = 88888
    mock_proc.poll.return_value = 1

    with (
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc),
        patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=False),
        patch(f"{_CLI_MODULE}.stop_instance") as mock_stop,
        patch(f"{_CLI_MODULE}._saved_process_group", return_value=None),
        patch(f"{_PROCESS_MODULE}.killpg"),
    ):
        result = runner.invoke(
            app,
            ["services", "start", "--instance", "fail-test"],
        )

    assert result.exit_code == 1
    assert "exited early" in result.stderr
    mock_stop.assert_not_called()


def test_start_help_documents_ready_timeout():
    result = runner.invoke(app, ["services", "start", "--help"])
    assert result.exit_code == 0
    assert "--ready-timeout" in result.stdout
    assert "240" in result.stdout
    assert "nemo services start --ready-timeout 360" in result.stdout


def test_start_default_ready_timeout_is_240(base_dir: Path):
    mock_proc = MagicMock()
    mock_proc.pid = 99999
    mock_proc.poll.return_value = None

    with (
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc),
        patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=True) as mock_wait,
        patch(f"{_CLI_MODULE}.stop_instance") as mock_stop,
    ):
        result = runner.invoke(app, ["services", "start", "--instance", "timeout-default"])

    assert result.exit_code == 0, result.stderr
    assert mock_wait.call_args.kwargs["timeout"] == 240
    assert mock_wait.call_args.kwargs["proc"] is mock_proc
    mock_stop.assert_not_called()


def test_start_ready_timeout_override(base_dir: Path):
    mock_proc = MagicMock()
    mock_proc.pid = 99999
    mock_proc.poll.return_value = None

    with (
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc) as mock_start,
        patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=True) as mock_wait,
    ):
        result = runner.invoke(
            app,
            ["services", "start", "--instance", "timeout-override", "--ready-timeout", "360"],
        )

    assert result.exit_code == 0, result.stderr
    assert mock_wait.call_args.kwargs["timeout"] == 360
    mock_start.assert_called_once()


@pytest.mark.parametrize("command", ["start", "restart"])
@pytest.mark.parametrize("timeout", ["0", "-1"])
def test_services_reject_non_positive_ready_timeout(command: str, timeout: str):
    with patch(f"{_CLI_MODULE}.start_background") as mock_start:
        result = runner.invoke(app, ["services", command, "--ready-timeout", timeout])

    assert result.exit_code != 0
    assert "--ready-timeout" in f"{result.stdout}{result.stderr}"
    mock_start.assert_not_called()


def test_start_stops_child_when_ready_times_out(base_dir: Path):
    mock_proc = MagicMock()
    mock_proc.pid = 88888
    mock_proc.poll.return_value = None

    def _stop(*_args, **_kwargs):
        mock_proc.poll.return_value = 0
        return StopResult(stopped_pids=[88888])

    with (
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc),
        patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=False),
        patch(f"{_CLI_MODULE}.stop_instance", side_effect=_stop) as mock_stop,
        patch(f"{_PROCESS_MODULE}._SIGKILL_WAIT_TIMEOUT", 0),
        patch(f"{_PROCESS_MODULE}.killpg") as mock_killpg,
    ):
        result = runner.invoke(app, ["services", "start", "--instance", "timeout-stop"])

    assert result.exit_code == 1
    assert "did not become ready within 240s" in result.stderr
    assert "was stopped" in result.stderr
    assert "Platform services started" not in result.stdout
    mock_stop.assert_called_once()
    assert mock_stop.call_args.kwargs["force"] is True
    assert mock_stop.call_args.kwargs["timeout"] == 30.0
    mock_killpg.assert_not_called()


def test_start_reports_child_still_running_when_stop_fails(base_dir: Path):
    mock_proc = MagicMock()
    mock_proc.pid = 88888
    mock_proc.poll.return_value = None

    with (
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc),
        patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=False),
        patch(f"{_CLI_MODULE}.stop_instance", return_value=StopResult(stopped_pids=[])) as mock_stop,
        patch(f"{_CLI_MODULE}.getpgid", return_value=88888),
        patch(f"{_CLI_MODULE}.Process", return_value=_leader_process()),
        patch(f"{_PROCESS_MODULE}._SIGKILL_WAIT_TIMEOUT", 0),
        patch(f"{_PROCESS_MODULE}.killpg") as mock_killpg,
    ):
        result = runner.invoke(app, ["services", "start", "--instance", "timeout-stuck"])

    assert result.exit_code == 1
    assert "88888" in result.stderr
    assert "nemo services stop --force" in result.stderr
    assert "nemo services restart" in result.stderr
    assert "was stopped" not in result.stderr
    mock_stop.assert_called_once()
    assert mock_stop.call_args.kwargs["force"] is True
    assert [call.args[1] for call in mock_killpg.call_args_list] == [signal.SIGTERM, signal.SIGKILL]


def test_start_does_not_signal_a_reused_pid_when_group_lookup_fails(base_dir: Path):
    mock_proc = MagicMock()
    mock_proc.pid = 88888
    mock_proc.poll.return_value = None

    with (
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc),
        patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=False),
        patch(f"{_CLI_MODULE}.stop_instance", return_value=StopResult(stopped_pids=[])),
        patch(f"{_CLI_MODULE}.getpgid", side_effect=ProcessLookupError),
        patch(f"{_PROCESS_MODULE}._SIGKILL_WAIT_TIMEOUT", 0),
        patch(f"{_PROCESS_MODULE}.killpg") as mock_killpg,
    ):
        result = runner.invoke(app, ["services", "start", "--instance", "timeout-missing-pid"])

    assert result.exit_code == 1
    assert "still running" in result.stderr
    assert "88888" in result.stderr
    mock_killpg.assert_not_called()


def test_start_signals_group_when_launcher_exits_but_lock_remains(base_dir: Path):
    mock_proc = MagicMock()
    mock_proc.pid = 88888
    mock_proc.poll.return_value = None
    alive_checks = {"n": 0}

    def _stop(*_args, **_kwargs):
        mock_proc.poll.return_value = 0
        return StopResult(stopped_pids=[88888])

    def _alive(*_args, **_kwargs):
        alive_checks["n"] += 1
        return alive_checks["n"] > 1

    with (
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc),
        patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=False),
        patch(f"{_CLI_MODULE}.is_instance_alive", side_effect=_alive),
        patch(f"{_CLI_MODULE}.stop_instance", side_effect=_stop),
        patch(f"{_CLI_MODULE}.getpgid", return_value=88888),
        patch(f"{_CLI_MODULE}.Process", return_value=_leader_process()),
        patch(f"{_PROCESS_MODULE}._SIGKILL_WAIT_TIMEOUT", 0),
        patch(f"{_PROCESS_MODULE}.killpg") as mock_killpg,
    ):
        result = runner.invoke(app, ["services", "start", "--instance", "timeout-orphan-lock"])

    assert result.exit_code == 1
    assert "was stopped" not in result.stderr
    assert "still running" in result.stderr
    assert [call.args[1] for call in mock_killpg.call_args_list] == [signal.SIGTERM, signal.SIGKILL]


def test_start_releases_lock_when_launcher_exits_early(base_dir: Path):
    mock_proc = MagicMock()
    mock_proc.pid = 88888
    mock_proc.poll.return_value = 1
    alive_checks = {"n": 0}
    events: list[str] = []

    def _alive(*_args, **_kwargs):
        alive_checks["n"] += 1
        return alive_checks["n"] > 1

    def _stop(*_args, **_kwargs):
        events.append("stop")
        return StopResult(stopped_pids=[88888])

    def _killpg(*_args, **_kwargs):
        events.append("killpg")

    with (
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc),
        patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=False),
        patch(f"{_CLI_MODULE}.is_instance_alive", side_effect=_alive),
        patch(f"{_CLI_MODULE}.stop_instance", side_effect=_stop) as mock_stop,
        patch(f"{_CLI_MODULE}.getpgid", return_value=88888),
        patch(f"{_CLI_MODULE}.Process", return_value=_leader_process()),
        patch(f"{_PROCESS_MODULE}._SIGKILL_WAIT_TIMEOUT", 0),
        patch(f"{_PROCESS_MODULE}.killpg", side_effect=_killpg) as mock_killpg,
    ):
        result = runner.invoke(app, ["services", "start", "--instance", "early-exit-lock"])

    assert result.exit_code == 1
    assert "exited early" in result.stderr
    assert "was stopped" not in result.stderr
    assert "still running" in result.stderr
    mock_stop.assert_called_once()
    assert mock_stop.call_args.kwargs["force"] is True
    assert [call.args[1] for call in mock_killpg.call_args_list] == [signal.SIGTERM, signal.SIGKILL]
    assert events == ["killpg", "killpg", "stop"]


def test_start_signals_group_when_launcher_exits_before_lock(base_dir: Path):
    mock_proc = MagicMock()
    mock_proc.pid = 88888
    mock_proc.poll.return_value = 1

    with (
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc),
        patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=False),
        patch(f"{_CLI_MODULE}.stop_instance") as mock_stop,
        patch(f"{_CLI_MODULE}.getpgid", return_value=88888),
        patch(f"{_CLI_MODULE}.Process", return_value=_leader_process()),
        patch(f"{_PROCESS_MODULE}._SIGKILL_WAIT_TIMEOUT", 0),
        patch(f"{_PROCESS_MODULE}.killpg") as mock_killpg,
    ):
        result = runner.invoke(app, ["services", "start", "--instance", "early-exit-nolock"])

    assert result.exit_code == 1
    assert "exited early" in result.stderr
    assert "was stopped" not in result.stderr
    mock_stop.assert_not_called()
    assert [call.args[1] for call in mock_killpg.call_args_list] == [signal.SIGTERM, signal.SIGKILL]


def test_start_stops_scope_when_lock_appears_after_early_exit_signal(base_dir: Path):
    mock_proc = MagicMock()
    mock_proc.pid = 88888
    mock_proc.poll.return_value = 1
    alive_checks = {"n": 0}

    def _alive(*_args, **_kwargs):
        alive_checks["n"] += 1
        return alive_checks["n"] > 2

    with (
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc),
        patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=False),
        patch(f"{_CLI_MODULE}.is_instance_alive", side_effect=_alive),
        patch(f"{_CLI_MODULE}.stop_instance", return_value=StopResult(stopped_pids=[])) as mock_stop,
        patch(f"{_CLI_MODULE}.getpgid", return_value=88888),
        patch(f"{_CLI_MODULE}.Process", return_value=_leader_process()),
        patch(f"{_PROCESS_MODULE}._SIGKILL_WAIT_TIMEOUT", 0),
        patch(f"{_PROCESS_MODULE}.killpg"),
    ):
        result = runner.invoke(app, ["services", "start", "--instance", "early-exit-late-lock"])

    assert result.exit_code == 1
    assert "exited early" in result.stderr
    assert "still running" in result.stderr
    mock_stop.assert_called_once()
    assert mock_stop.call_args.kwargs["force"] is True


# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------


class TestServicesStop:
    def test_no_running_services(self, base_dir: Path):
        with patch(f"{_CLI_MODULE}.stop_instance", return_value=StopResult(stopped_pids=[])):
            result = runner.invoke(app, ["services", "stop", "--instance", "none"])
        assert result.exit_code == 0
        assert "not running" in result.stdout.lower()

    def test_stops_running_services(self, base_dir: Path):
        with patch(f"{_CLI_MODULE}.stop_instance", return_value=StopResult(stopped_pids=[12345])):
            with patch(f"{_CLI_MODULE}.compute_scope", return_value="stop-scope"):
                result = runner.invoke(app, ["services", "stop", "--instance", "stop-scope"])
        assert result.exit_code == 0
        assert "12345" in result.stdout
        assert "nemo services rm stop-scope" in result.stdout

    def test_stop_timeout_option(self, base_dir: Path):
        with patch(f"{_CLI_MODULE}.stop_instance", return_value=StopResult(stopped_pids=[])) as mock_stop:
            runner.invoke(app, ["services", "stop", "--timeout", "60", "--instance", "test"])
        _, kwargs = mock_stop.call_args
        assert kwargs["timeout"] == 60.0

    def test_stop_refuses_foreground_instance(self, base_dir: Path):
        with patch(
            f"{_CLI_MODULE}.stop_instance",
            side_effect=ForegroundInstanceError("fg-scope", 12345),
        ):
            result = runner.invoke(app, ["services", "stop", "--instance", "fg-scope"])
        assert result.exit_code == 1
        assert "foreground" in result.stderr

    def test_stop_force_overrides_foreground_protection(self, base_dir: Path):
        with patch(
            f"{_CLI_MODULE}.stop_instance",
            return_value=StopResult(stopped_pids=[12345]),
        ) as mock_stop:
            result = runner.invoke(
                app,
                ["services", "stop", "--instance", "fg-scope", "--force"],
            )
        assert result.exit_code == 0
        _, kwargs = mock_stop.call_args
        assert kwargs["force"] is True


# ---------------------------------------------------------------------------
# restart
# ---------------------------------------------------------------------------


class TestServicesRestart:
    def test_restart_rejects_services_with_service_group(self, base_dir: Path):
        result = runner.invoke(
            app,
            ["services", "restart", "--services", "entities", "--service-group", "default"],
        )
        assert result.exit_code != 0

    def test_restart_rejects_controllers_with_controller_group(self, base_dir: Path):
        result = runner.invoke(
            app,
            ["services", "restart", "--controllers", "jobs", "--controller-group", "default"],
        )
        assert result.exit_code != 0

    def test_restart_checks_extras_before_stopping(self, base_dir: Path):
        with (
            patch(f"{_CLI_MODULE}.find_spec", side_effect=_no_pyleak),
            patch(f"{_CLI_MODULE}.stop_instance") as mock_stop,
        ):
            result = runner.invoke(app, ["services", "restart"])
        assert result.exit_code == 1
        assert "nemo-helix[all]" in result.stderr
        mock_stop.assert_not_called()

    def test_restart_errors_when_no_prior_instance(self, base_dir: Path):
        with patch(f"{_CLI_MODULE}._require_services_extra"):
            result = runner.invoke(
                app,
                ["services", "restart", "--instance", "ghost"],
            )
        assert result.exit_code == 1
        assert "No instance found for scope" in result.stderr
        assert "nemo services start" in result.stderr

    def test_restart_stops_and_starts(self, base_dir: Path):
        scope = "restart-test"
        fd = acquire_lock(scope, base_dir=base_dir)
        desc = InstanceDescriptor(
            pid=os.getpid(),
            config=HelixAppConfig(scope=scope),
            mode="background",
            create_time=1.0,
        )
        write_descriptor(desc, base_dir=base_dir)

        mock_proc = MagicMock()
        mock_proc.pid = 99999
        mock_proc.poll.return_value = None

        try:
            with (
                patch(f"{_CLI_MODULE}._require_services_extra"),
                patch(f"{_CLI_MODULE}.stop_instance", return_value=StopResult(stopped_pids=[os.getpid()])),
                patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc),
                patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=True),
            ):
                result = runner.invoke(
                    app,
                    ["services", "restart", "--instance", scope],
                )
        finally:
            os.close(fd)

        assert result.exit_code == 0
        assert "restarted" in result.stdout.lower()

    def test_restart_exits_early_when_port_occupied_by_foreign_process(self, base_dir: Path):
        scope = "restart-foreign-port"
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.listen(1)

            desc = InstanceDescriptor(
                pid=99999,
                config=HelixAppConfig(scope=scope, host="127.0.0.1", port=port),
                mode="background",
                create_time=1.0,
            )
            write_descriptor(desc, base_dir=base_dir)

            with (
                patch(f"{_CLI_MODULE}._require_services_extra"),
                patch(f"{_CLI_MODULE}.stop_instance", return_value=StopResult(stopped_pids=[99999])),
                patch(f"{_CLI_MODULE}.start_background") as mock_start,
                patch(f"{_CLI_MODULE}.compute_scope", return_value=scope),
            ):
                result = runner.invoke(
                    app,
                    ["services", "restart", "--instance", scope, "--port", str(port)],
                )

        assert result.exit_code == 1
        assert "already in use" in result.stderr
        assert "lsof" in result.stderr
        assert "services.log" not in result.stderr
        mock_start.assert_not_called()

    def test_restart_preserves_previous_args(self, base_dir: Path):
        scope = "preserve-test"
        fd = acquire_lock(scope, base_dir=base_dir)
        desc = InstanceDescriptor(
            pid=os.getpid(),
            config=HelixAppConfig(
                scope=scope,
                services=["entities", "models"],
                controllers=["jobs"],
                host="127.0.0.1",
                port=9000,
                keep_alive_timeout_seconds=12,
            ),
            mode="background",
            create_time=1.0,
        )
        write_descriptor(desc, base_dir=base_dir)

        mock_proc = MagicMock()
        mock_proc.pid = 22222
        mock_proc.poll.return_value = None

        try:
            with (
                patch(f"{_CLI_MODULE}._require_services_extra"),
                patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
                patch(f"{_CLI_MODULE}.stop_instance", return_value=StopResult(stopped_pids=[os.getpid()])),
                patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc) as mock_start,
                patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=True),
            ):
                result = runner.invoke(
                    app,
                    ["services", "restart", "--instance", scope],
                )
        finally:
            os.close(fd)

        assert result.exit_code == 0
        args, _kwargs = mock_start.call_args
        config = args[0]
        assert config.services == ["entities", "models"]
        assert config.controllers == ["jobs"]
        assert config.host == "127.0.0.1"
        assert config.port == 9000
        assert config.keep_alive_timeout_seconds == 12

    def test_restart_keeps_serving_https(self, base_dir: Path, tls_pair: tuple[str, str]):
        scope = "restart-tls"
        fd = acquire_lock(scope, base_dir=base_dir)
        desc = InstanceDescriptor(
            pid=os.getpid(),
            config=HelixAppConfig(
                scope=scope, host="127.0.0.1", port=9000, tls_cert_file=tls_pair[0], tls_key_file=tls_pair[1]
            ),
            mode="background",
            create_time=1.0,
        )
        write_descriptor(desc, base_dir=base_dir)
        mock_proc = MagicMock(pid=22224)
        mock_proc.poll.return_value = None

        try:
            with (
                patch(f"{_CLI_MODULE}._require_services_extra"),
                patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
                patch(f"{_CLI_MODULE}.stop_instance", return_value=StopResult(stopped_pids=[os.getpid()])),
                patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc) as mock_start,
                patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=True) as wait,
            ):
                result = runner.invoke(app, ["services", "restart", "--instance", scope])
        finally:
            os.close(fd)

        assert result.exit_code == 0, result.stderr
        assert mock_start.call_args.args[0].tls == ListenerTLS(*tls_pair)
        assert wait.call_args.kwargs["tls"] is True

    def test_restart_with_a_broken_tls_pair_leaves_the_running_instance_alone(self, base_dir: Path, tmp_path: Path):
        scope = "restart-bad-tls"
        fd = acquire_lock(scope, base_dir=base_dir)
        desc = InstanceDescriptor(
            pid=os.getpid(),
            config=HelixAppConfig(
                scope=scope,
                host="127.0.0.1",
                port=9000,
                tls_cert_file=str(tmp_path / "gone.crt"),
                tls_key_file=str(tmp_path / "gone.key"),
            ),
            mode="background",
            create_time=1.0,
        )
        write_descriptor(desc, base_dir=base_dir)

        try:
            with (
                patch(f"{_CLI_MODULE}._require_services_extra"),
                patch(f"{_CLI_MODULE}.stop_instance") as stop,
                patch(f"{_CLI_MODULE}.start_background") as mock_start,
            ):
                result = runner.invoke(app, ["services", "restart", "--instance", scope])
        finally:
            os.close(fd)

        assert result.exit_code == 2
        stop.assert_not_called()
        mock_start.assert_not_called()

    def test_restart_overrides_previous_keep_alive_timeout(self, base_dir: Path):
        scope = "override-keep-alive-test"
        fd = acquire_lock(scope, base_dir=base_dir)
        desc = InstanceDescriptor(
            pid=os.getpid(),
            config=HelixAppConfig(
                scope=scope,
                host="127.0.0.1",
                port=9000,
                keep_alive_timeout_seconds=12,
            ),
            mode="background",
            create_time=1.0,
        )
        write_descriptor(desc, base_dir=base_dir)

        mock_proc = MagicMock()
        mock_proc.pid = 22223
        mock_proc.poll.return_value = None

        try:
            with (
                patch(f"{_CLI_MODULE}._require_services_extra"),
                patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
                patch(f"{_CLI_MODULE}.stop_instance", return_value=StopResult(stopped_pids=[os.getpid()])),
                patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc) as mock_start,
                patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=True),
            ):
                result = runner.invoke(
                    app,
                    ["services", "restart", "--instance", scope, "--keep-alive-timeout-seconds", "15"],
                )
        finally:
            os.close(fd)

        assert result.exit_code == 0
        config = mock_start.call_args.args[0]
        assert config.keep_alive_timeout_seconds == 15

    def test_restart_help_documents_ready_timeout(self):
        result = runner.invoke(app, ["services", "restart", "--help"])
        assert result.exit_code == 0
        assert "--ready-timeout" in result.stdout
        assert "240" in result.stdout
        assert "nemo services restart --ready-timeout 360" in result.stdout

    def test_restart_default_ready_timeout_is_240(self, base_dir: Path):
        scope = "restart-timeout-default"
        fd = acquire_lock(scope, base_dir=base_dir)
        write_descriptor(
            InstanceDescriptor(
                pid=os.getpid(),
                config=HelixAppConfig(scope=scope),
                mode="background",
                create_time=1.0,
            ),
            base_dir=base_dir,
        )
        mock_proc = MagicMock()
        mock_proc.pid = 33333
        mock_proc.poll.return_value = None
        try:
            with (
                patch(f"{_CLI_MODULE}._require_services_extra"),
                patch(f"{_CLI_MODULE}.stop_instance", return_value=StopResult(stopped_pids=[os.getpid()])) as mock_stop,
                patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc),
                patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=True) as mock_wait,
            ):
                result = runner.invoke(app, ["services", "restart", "--instance", scope])
        finally:
            os.close(fd)

        assert result.exit_code == 0, result.stderr
        assert mock_wait.call_args.kwargs["timeout"] == 240
        assert mock_wait.call_args.kwargs["proc"] is mock_proc
        mock_stop.assert_called_once()

    def test_restart_ready_timeout_override(self, base_dir: Path):
        scope = "restart-timeout-override"
        fd = acquire_lock(scope, base_dir=base_dir)
        write_descriptor(
            InstanceDescriptor(
                pid=os.getpid(),
                config=HelixAppConfig(scope=scope),
                mode="background",
                create_time=1.0,
            ),
            base_dir=base_dir,
        )
        mock_proc = MagicMock()
        mock_proc.pid = 33334
        mock_proc.poll.return_value = None
        try:
            with (
                patch(f"{_CLI_MODULE}._require_services_extra"),
                patch(f"{_CLI_MODULE}.stop_instance", return_value=StopResult(stopped_pids=[os.getpid()])),
                patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc),
                patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=True) as mock_wait,
            ):
                result = runner.invoke(
                    app,
                    ["services", "restart", "--instance", scope, "--ready-timeout", "360"],
                )
        finally:
            os.close(fd)

        assert result.exit_code == 0, result.stderr
        assert mock_wait.call_args.kwargs["timeout"] == 360

    def test_restart_stops_new_child_when_ready_times_out(self, base_dir: Path):
        scope = "restart-timeout-stop"
        write_descriptor(
            InstanceDescriptor(
                pid=44444,
                config=HelixAppConfig(scope=scope, host="127.0.0.1"),
                mode="background",
                create_time=1.0,
            ),
            base_dir=base_dir,
        )
        mock_proc = MagicMock()
        mock_proc.pid = 44444
        mock_proc.poll.return_value = None

        def _stop(*_args, **_kwargs):
            if mock_stop.call_count >= 2:
                mock_proc.poll.return_value = 0
            return StopResult(stopped_pids=[44444])

        with (
            patch(f"{_CLI_MODULE}._require_services_extra"),
            patch(f"{_CLI_MODULE}.stop_instance", side_effect=_stop) as mock_stop,
            patch(f"{_CLI_MODULE}.start_background", return_value=mock_proc),
            patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=False) as mock_wait,
            patch(f"{_CLI_MODULE}._saved_process_group", return_value=None),
            patch(f"{_PROCESS_MODULE}._SIGKILL_WAIT_TIMEOUT", 0),
            patch(f"{_PROCESS_MODULE}.killpg") as mock_killpg,
        ):
            result = runner.invoke(app, ["services", "restart", "--instance", scope])

        assert result.exit_code == 1
        assert mock_wait.call_args.kwargs["timeout"] == 240
        assert "did not become ready within 240s" in result.stderr
        assert "was stopped" in result.stderr
        assert "Platform services restarted" not in result.stdout
        assert mock_stop.call_count == 2
        assert mock_stop.call_args_list[1].kwargs["force"] is True
        mock_killpg.assert_not_called()


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


class TestServicesStatus:
    def test_not_running(self, base_dir: Path):
        result = runner.invoke(app, ["services", "status", "--instance", "none"])
        assert result.exit_code == 0
        assert "No running instance for scope" in result.stdout

    def test_running_instance(self, base_dir: Path):
        scope = "status-test"
        fd = acquire_lock(scope, base_dir=base_dir)
        desc = InstanceDescriptor(
            pid=os.getpid(),
            config=HelixAppConfig(scope=scope),
            mode="foreground",
            create_time=1.0,
        )
        write_descriptor(desc, base_dir=base_dir)

        try:
            with patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=True):
                result = runner.invoke(app, ["services", "status", "--instance", scope])
        finally:
            os.close(fd)

        assert result.exit_code == 0
        assert scope in result.stdout
        assert str(os.getpid()) in result.stdout
        assert "foreground" in result.stdout
        assert "healthy" in result.stdout

    def test_status_probes_with_three_second_timeout(self, base_dir: Path):
        scope = "status-timeout"
        fd = acquire_lock(scope, base_dir=base_dir)
        write_descriptor(
            InstanceDescriptor(
                pid=os.getpid(),
                config=HelixAppConfig(scope=scope),
                mode="background",
                create_time=1.0,
            ),
            base_dir=base_dir,
        )
        try:
            with patch(f"{_CLI_MODULE}._wait_for_healthy", return_value=True) as mock_wait:
                result = runner.invoke(app, ["services", "status", "--instance", scope])
        finally:
            os.close(fd)

        assert result.exit_code == 0
        assert mock_wait.call_args.kwargs["timeout"] == 3


# ---------------------------------------------------------------------------
# ls
# ---------------------------------------------------------------------------


class TestServicesLs:
    def test_no_instances(self, base_dir: Path):
        result = runner.invoke(app, ["services", "ls"])
        assert result.exit_code == 0
        assert "No running instances" in result.stdout

    def test_lists_running_instance(self, base_dir: Path):
        scope = "ls-test"
        fd = acquire_lock(scope, base_dir=base_dir)
        desc = InstanceDescriptor(
            pid=os.getpid(),
            config=HelixAppConfig(scope=scope),
            mode="background",
            create_time=1.0,
        )
        write_descriptor(desc, base_dir=base_dir)

        try:
            result = runner.invoke(app, ["services", "ls"])
        finally:
            os.close(fd)

        assert result.exit_code == 0
        assert scope in result.stdout
        assert "running" in result.stdout

    def test_hides_stopped_by_default(self, base_dir: Path):
        _seed_stopped_scope(base_dir, "stopped-hidden")

        result = runner.invoke(app, ["services", "ls"])
        assert result.exit_code == 0
        assert "stopped-hidden" not in result.stdout
        assert "1 stopped instance directory" in result.stdout
        assert "ls --all" in result.stdout

    def test_all_shows_stopped_with_footer(self, base_dir: Path):
        _seed_stopped_scope(base_dir, "stopped-visible")

        result = runner.invoke(app, ["services", "ls", "--all"])
        assert result.exit_code == 0
        assert "stopped-visible" in result.stdout
        assert "stopped" in result.stdout
        assert "nemo services prune" in result.stdout

    def test_all_no_instances(self, base_dir: Path):
        result = runner.invoke(app, ["services", "ls", "--all"])
        assert result.exit_code == 0
        assert "No instances found" in result.stdout

    def test_mixed_running_and_stopped(self, base_dir: Path):
        running_scope = "running-mixed"
        fd = acquire_lock(running_scope, base_dir=base_dir)
        write_descriptor(
            InstanceDescriptor(
                pid=os.getpid(),
                config=HelixAppConfig(scope=running_scope),
                mode="background",
                create_time=1.0,
            ),
            base_dir=base_dir,
        )
        _seed_stopped_scope(base_dir, "stopped-mixed")

        try:
            default = runner.invoke(app, ["services", "ls"])
            all_rows = runner.invoke(app, ["services", "ls", "--all"])
        finally:
            os.close(fd)

        assert default.exit_code == 0
        assert running_scope in default.stdout
        assert "stopped-mixed" not in default.stdout

        assert all_rows.exit_code == 0
        assert running_scope in all_rows.stdout
        assert "stopped-mixed" in all_rows.stdout
        assert "nemo services prune" in all_rows.stdout


class TestServicesRm:
    @pytest.mark.parametrize(
        ("scope", "args"),
        [
            ("rm-cli", ["services", "rm", "rm-cli"]),
            ("rm-flag", ["services", "rm", "--instance", "rm-flag"]),
        ],
    )
    def test_rm_removes_stopped_scope(self, base_dir: Path, scope: str, args: list[str]) -> None:
        d = _seed_stopped_scope(base_dir, scope)

        result = runner.invoke(app, args)
        assert result.exit_code == 0
        assert f"Removed instance '{scope}'" in result.stdout
        assert not d.exists()

    def test_rm_not_found(self, base_dir: Path):
        result = runner.invoke(app, ["services", "rm", "missing-scope"])
        assert result.exit_code == 1
        assert "No stopped instance directory found" in result.stderr

    def test_rm_refuses_running(self, base_dir: Path):
        fd = acquire_lock("running-rm-cli", base_dir=base_dir)
        try:
            result = runner.invoke(app, ["services", "rm", "running-rm-cli"])
        finally:
            os.close(fd)
        assert result.exit_code == 1
        assert "still running" in result.stderr

    def test_rm_requires_scope(self, base_dir: Path):
        result = runner.invoke(app, ["services", "rm"])
        assert result.exit_code == 1
        assert "Scope required" in result.stderr

    def test_rm_rejects_invalid_scope(self, base_dir: Path):
        result = runner.invoke(app, ["services", "rm", "../escape"])
        assert result.exit_code == 1
        assert "Invalid scope" in result.stderr

    def test_rm_rejects_conflicting_scope_args(self, base_dir: Path):
        result = runner.invoke(app, ["services", "rm", "scope-a", "--instance", "scope-b"])
        assert result.exit_code != 0
        assert "Cannot pass different values" in result.stderr


class TestServicesPrune:
    def test_prune_force_removes_stopped(self, base_dir: Path):
        d = _seed_stopped_scope(base_dir, "prune-me")

        result = runner.invoke(app, ["services", "prune", "--force"])
        assert result.exit_code == 0
        assert "prune-me" in result.stdout
        assert not d.exists()

    def test_prune_noop_when_clean(self, base_dir: Path):
        result = runner.invoke(app, ["services", "prune", "--force"])
        assert result.exit_code == 0
        assert "No stopped instance directories" in result.stdout

    def test_prune_cancelled(self, base_dir: Path):
        d = _seed_stopped_scope(base_dir, "keep-me")

        result = runner.invoke(app, ["services", "prune"], input="n\n")
        assert result.exit_code == 0
        assert "Prune cancelled" in result.stdout
        assert d.exists()


# ---------------------------------------------------------------------------
# logs
# ---------------------------------------------------------------------------


class TestServicesLogs:
    def test_path_only(self, base_dir: Path):
        result = runner.invoke(
            app,
            ["services", "logs", "--path", "--instance", "log-test"],
        )
        assert result.exit_code == 0
        assert "services.log" in result.stdout

    def test_tail_log(self, base_dir: Path):
        scope = "tail-test"
        d = instance_dir(scope, base_dir=base_dir)
        (d / "services.log").write_text("line1\nline2\nline3\n")

        result = runner.invoke(
            app,
            ["services", "logs", "--instance", scope, "-n", "2"],
        )
        assert result.exit_code == 0
        assert "line2" in result.stdout
        assert "line3" in result.stdout

    def test_no_log_file(self, base_dir: Path):
        result = runner.invoke(
            app,
            ["services", "logs", "--instance", "nolog"],
        )
        assert result.exit_code == 0
        assert "No log file" in result.stdout


# ---------------------------------------------------------------------------
# Default host (127.0.0.1)
# ---------------------------------------------------------------------------


def test_default_host_is_loopback(base_dir: Path):
    mock_module = ModuleType("nhx.platform_runner.run")
    mock_run_platform = MagicMock()
    mock_module.run_platform = mock_run_platform

    with (
        patch.dict("sys.modules", {"nhx.platform_runner.run": mock_module}),
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
        patch(f"{_PROCESS_MODULE}.get_create_time", return_value=1000.0),
    ):
        result = runner.invoke(
            app,
            ["services", "run", "--instance", "loopback-test"],
        )

    assert result.exit_code == 0, result.stderr
    _, kwargs = mock_run_platform.call_args
    assert kwargs["config"].host == "127.0.0.1"


def test_bind_all_warning(base_dir: Path):
    mock_module = ModuleType("nhx.platform_runner.run")
    mock_module.run_platform = MagicMock()

    with (
        patch.dict("sys.modules", {"nhx.platform_runner.run": mock_module}),
        patch(f"{_CLI_MODULE}._require_services_extra"),
        patch(f"{_CLI_MODULE}.check_port_available_for_start", return_value=None),
        patch(f"{_PROCESS_MODULE}.get_create_time", return_value=1000.0),
    ):
        result = runner.invoke(
            app,
            ["services", "run", "--host", "0.0.0.0", "--instance", "warn-test"],
        )

    assert result.exit_code == 0
    assert "0.0.0.0" in result.stderr
    assert "network interfaces" in result.stderr


# ---------------------------------------------------------------------------
# start --services / --service-group mutual exclusion
# ---------------------------------------------------------------------------


def test_start_rejects_services_with_service_group(base_dir: Path):
    with patch(f"{_CLI_MODULE}._require_services_extra"):
        result = runner.invoke(
            app,
            ["services", "start", "--services", "a", "--service-group", "b"],
        )
    assert result.exit_code != 0


def test_start_rejects_controllers_with_controller_group(base_dir: Path):
    with patch(f"{_CLI_MODULE}._require_services_extra"):
        result = runner.invoke(
            app,
            ["services", "start", "--controllers", "a", "--controller-group", "b"],
        )
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# _wait_for_healthy
# ---------------------------------------------------------------------------


class TestWaitForHealthy:
    """Unit tests for the health polling function."""

    def test_returns_true_on_immediate_200(self):
        from nemo_helix_ext.cli.commands.services.cli import _wait_for_healthy

        mock_resp = MagicMock()
        mock_resp.status_code = 200

        with patch(f"{_CLI_MODULE}.http_get", return_value=mock_resp):
            result = _wait_for_healthy("127.0.0.1", 8080, timeout=5, poll_interval=0.1)

        assert result is True

    def test_returns_false_on_timeout(self):
        import httpx
        from nemo_helix_ext.cli.commands.services.cli import _wait_for_healthy

        with patch(f"{_CLI_MODULE}.http_get", side_effect=httpx.ConnectError("")):
            result = _wait_for_healthy("127.0.0.1", 8080, timeout=0.3, poll_interval=0.1)

        assert result is False

    def test_returns_false_when_child_already_exited(self):
        from nemo_helix_ext.cli.commands.services.cli import _wait_for_healthy

        proc = MagicMock()
        proc.poll.return_value = 1

        with patch(f"{_CLI_MODULE}.http_get") as mock_get:
            result = _wait_for_healthy("127.0.0.1", 8080, timeout=240, poll_interval=30, proc=proc)

        assert result is False
        mock_get.assert_not_called()

    def test_retries_until_success(self):
        import httpx
        from nemo_helix_ext.cli.commands.services.cli import _wait_for_healthy

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        call_count = 0

        def fail_then_succeed(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise httpx.ConnectError("")
            return mock_resp

        with patch(f"{_CLI_MODULE}.http_get", side_effect=fail_then_succeed):
            result = _wait_for_healthy("127.0.0.1", 8080, timeout=5, poll_interval=0.1)

        assert result is True
        assert call_count == 3

    def test_translates_wildcard_host_to_localhost(self):
        from nemo_helix_ext.cli.commands.services.cli import _wait_for_healthy

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        captured_urls: list[str] = []

        def capture_get(url, **kwargs):
            captured_urls.append(url)
            return mock_resp

        with patch(f"{_CLI_MODULE}.http_get", side_effect=capture_get):
            _wait_for_healthy("0.0.0.0", 9090, timeout=2, poll_interval=0.1)

        assert "localhost" in captured_urls[0]
        assert "0.0.0.0" not in captured_urls[0]

    def test_probes_again_after_sleep_before_deadline(self):
        import httpx
        from nemo_helix_ext.cli.commands.services.cli import _wait_for_healthy

        clock = {"now": 0.0}
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        calls = {"n": 0}

        def monotonic():
            return clock["now"]

        def sleep(seconds):
            clock["now"] += seconds

        def get(url, timeout):
            calls["n"] += 1
            assert timeout <= 1
            if calls["n"] == 1:
                raise httpx.ConnectError("")
            return mock_resp

        with (
            patch(f"{_CLI_MODULE}.monotonic", side_effect=monotonic),
            patch(f"{_CLI_MODULE}.sleep", side_effect=sleep),
            patch(f"{_CLI_MODULE}.http_get", side_effect=get),
        ):
            result = _wait_for_healthy("127.0.0.1", 8080, timeout=1, poll_interval=2)

        assert result is True
        assert calls["n"] == 2

    def test_status_probe_timeout_stays_within_ready_budget(self):
        import httpx
        from nemo_helix_ext.cli.commands.services.cli import _wait_for_healthy

        clock = {"now": 0.0}
        seen: list[float] = []

        def monotonic():
            return clock["now"]

        def sleep(seconds):
            clock["now"] += seconds

        def get(url, timeout):
            seen.append(timeout)
            clock["now"] += timeout
            raise httpx.ConnectError("")

        with (
            patch(f"{_CLI_MODULE}.monotonic", side_effect=monotonic),
            patch(f"{_CLI_MODULE}.sleep", side_effect=sleep),
            patch(f"{_CLI_MODULE}.http_get", side_effect=get),
        ):
            result = _wait_for_healthy("127.0.0.1", 8080, timeout=1, poll_interval=2)

        assert result is False
        assert seen == [1]

    def test_observes_readiness_in_the_final_slice(self):
        import httpx
        from nemo_helix_ext.cli.commands.services.cli import _wait_for_healthy

        clock = {"now": 0.0}

        def monotonic():
            return clock["now"]

        def sleep(seconds):
            clock["now"] += seconds

        def get(url, timeout):
            if clock["now"] < 1:
                assert timeout <= 1
            else:
                assert timeout == 0.5
            if clock["now"] >= 0.99:
                response = MagicMock()
                response.status_code = 200
                return response
            raise httpx.ConnectError("")

        with (
            patch(f"{_CLI_MODULE}.monotonic", side_effect=monotonic),
            patch(f"{_CLI_MODULE}.sleep", side_effect=sleep),
            patch(f"{_CLI_MODULE}.http_get", side_effect=get),
        ):
            result = _wait_for_healthy("127.0.0.1", 8080, timeout=1, poll_interval=2)

        assert result is True
        assert clock["now"] <= 1.05

    def test_uses_the_full_budget_before_giving_up(self):
        import httpx
        from nemo_helix_ext.cli.commands.services.cli import _wait_for_healthy

        clock = {"now": 0.0}
        probes = {"n": 0}

        def monotonic():
            return clock["now"]

        def sleep(seconds):
            clock["now"] += seconds

        def get(url, timeout):
            probes["n"] += 1
            if clock["now"] < 1:
                assert timeout <= 1
            else:
                assert timeout == 0.5
            assert clock["now"] <= 1
            raise httpx.ConnectError("")

        with (
            patch(f"{_CLI_MODULE}.monotonic", side_effect=monotonic),
            patch(f"{_CLI_MODULE}.sleep", side_effect=sleep),
            patch(f"{_CLI_MODULE}.http_get", side_effect=get),
        ):
            result = _wait_for_healthy("127.0.0.1", 8080, timeout=1, poll_interval=2)

        assert result is False
        assert probes["n"] >= 2
        assert clock["now"] == pytest.approx(1)

    def test_non_200_keeps_polling(self):
        from nemo_helix_ext.cli.commands.services.cli import _wait_for_healthy

        resp_503 = MagicMock()
        resp_503.status_code = 503
        resp_200 = MagicMock()
        resp_200.status_code = 200
        responses = [resp_503, resp_503, resp_200]

        with patch(f"{_CLI_MODULE}.http_get", side_effect=responses):
            result = _wait_for_healthy("127.0.0.1", 8080, timeout=5, poll_interval=0.1)

        assert result is True
