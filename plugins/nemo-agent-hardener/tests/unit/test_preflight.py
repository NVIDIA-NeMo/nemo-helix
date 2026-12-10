# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the preflight gate and the host tools check that delegates to agent-hardener."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import typer
from nemo_agent_hardener_plugin.cli import _shared, checks, lifecycle
from nemo_agent_hardener_plugin.cli import main as cli_main
from nemo_agent_hardener_plugin.config import GARAK_PYTHON_ENVVAR, AgentHardenerConfig
from nemo_agent_hardener_plugin.sdk import AgentHardenerPluginResource
from nemo_helix_plugin.client.errors import NemoTransportError
from typer.testing import CliRunner, Result


def _config(tmp_path: Path, *, require_sandbox: bool = True) -> AgentHardenerConfig:
    return AgentHardenerConfig(
        venv_path=tmp_path / "venv",
        garak_venv_path=tmp_path / "garak-venv",
        require_sandbox=require_sandbox,
    )


def _installed(tmp_path: Path) -> AgentHardenerConfig:
    config = _config(tmp_path)
    config.agent_hardener_bin.parent.mkdir(parents=True)
    config.agent_hardener_bin.touch()
    return config


def _agent_hardener_answers(monkeypatch: pytest.MonkeyPatch, returncode: int, output: str) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append({"args": args, **kwargs})
        return subprocess.CompletedProcess(args, returncode, stdout=output, stderr="")

    monkeypatch.setattr(checks, "run", fake_run)
    return calls


def test_host_tools_are_checked_by_agent_hardeners_own_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _installed(tmp_path)
    calls = _agent_hardener_answers(monkeypatch, 0, "✓ All checks passed.\n")

    ok, _detail = checks.host_tools_ok(config)

    assert ok is True
    assert calls[0]["args"] == [str(config.agent_hardener_bin), "preflight"]
    env = calls[0]["env"]
    assert isinstance(env, dict) and env[GARAK_PYTHON_ENVVAR] == str(config.garak_python)


def test_agent_hardener_failures_are_shown_with_their_fixes_but_not_its_log_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = (
        "✗ OpenShell gateway 'auto-defender' is 0.1.4, older than the required v0.1.6.\n"
        "  → Check `openshell status --gateway auto-defender`.\n"
        "  → log: .agent-hardener/logs/preflight.log\n"
    )
    _agent_hardener_answers(monkeypatch, 1, output)

    ok, detail = checks.host_tools_ok(_installed(tmp_path))

    assert ok is False
    assert detail.splitlines() == [
        "✗ OpenShell gateway 'auto-defender' is 0.1.4, older than the required v0.1.6.",
        "  → Check `openshell status --gateway auto-defender`.",
    ]


def test_an_agent_hardener_without_the_command_asks_for_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _agent_hardener_answers(monkeypatch, 2, "Error: No such command 'preflight'.\n")

    ok, detail = checks.host_tools_ok(_installed(tmp_path))

    assert ok is False and "nemo agent-hardener setup" in detail


def test_host_tools_are_not_checked_without_the_agent_hardener_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checks, "run", lambda *_a, **_k: pytest.fail("nothing to run"))

    assert checks.host_tools_ok(_config(tmp_path)) == (False, "not checked: the agent-hardener venv is missing.")


def test_a_hung_agent_hardener_preflight_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def hang(*_args: object, **_kwargs: object) -> object:
        raise subprocess.TimeoutExpired(cmd="agent-hardener", timeout=checks.PREFLIGHT_TIMEOUT_SECONDS)

    monkeypatch.setattr(checks, "run", hang)

    ok, detail = checks.host_tools_ok(_installed(tmp_path))

    assert ok is False and "timed out" in detail


def test_require_preflight_is_a_noop_without_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path, require_sandbox=False)
    monkeypatch.setattr(checks, "run_checks", lambda _c: pytest.fail("checks must not run"))
    checks.require_preflight(config)


def test_require_preflight_exits_when_a_check_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checks, "run_checks", lambda _c: [checks.CheckResult("docker", False, "daemon down")])
    with pytest.raises(typer.Exit):
        checks.require_preflight(_config(tmp_path))


@pytest.mark.parametrize(("runs_in_containers", "checked"), [(True, False), (False, True)])
def test_host_preflight_runs_only_where_war_games_run_on_this_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runs_in_containers: bool, checked: bool
) -> None:
    asked: list[str] = []
    ran: list[bool] = []

    class _Deployment(AgentHardenerPluginResource):
        def __init__(self) -> None:  # no platform: only the execution answer is consulted
            pass

        def runs_in_containers(self, *, workspace: str = "default") -> bool:
            asked.append(workspace)
            return runs_in_containers

    monkeypatch.setattr(checks, "run_checks", lambda _c: ran.append(True) or [])

    _shared.require_host_preflight(_config(tmp_path), _Deployment(), workspace="ws1")

    assert asked == ["ws1"]
    assert bool(ran) is checked


def _doctor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, in_containers: bool | None) -> tuple[Result, list[bool]]:
    ran: list[bool] = []
    monkeypatch.setattr(lifecycle, "war_games_run_in_containers", lambda _config: in_containers)
    monkeypatch.setattr(checks, "run_checks", lambda _config: ran.append(True) or [])
    monkeypatch.setattr(lifecycle.AgentHardenerConfig, "get", classmethod(lambda _cls: _config(tmp_path)))
    return CliRunner().invoke(cli_main.AgentHardenerCLI().get_cli(), ["doctor"]), ran


def test_doctor_skips_host_tools_when_war_games_run_in_the_cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, ran = _doctor(monkeypatch, tmp_path, in_containers=True)

    assert (result.exit_code, ran) == (0, [])
    assert "War-games run in the cluster" in result.output


@pytest.mark.parametrize("in_containers", [False, None], ids=["local", "platform-unreachable"])
def test_doctor_checks_this_host_when_war_games_run_here_or_it_cannot_tell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_containers: bool | None
) -> None:
    result, ran = _doctor(monkeypatch, tmp_path, in_containers=in_containers)

    assert (result.exit_code, ran) == (0, [True]), result.output


def test_an_unreachable_platform_reads_as_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*, workspace: str) -> bool:
        raise NemoTransportError(httpx.ConnectError("connection refused"))

    sdk = SimpleNamespace(agent_hardener=SimpleNamespace(runs_in_containers=refused))
    monkeypatch.setattr(_shared, "platform_client", lambda: sdk)

    assert _shared.war_games_run_in_containers(_config(tmp_path)) is None
