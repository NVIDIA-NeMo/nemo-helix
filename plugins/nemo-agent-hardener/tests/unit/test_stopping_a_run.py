# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A cancelled run gets to clean up, and what a run leaves in the NeMo Guardrails service is deleted."""

from __future__ import annotations

import json
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml
from _doubles import make_job_context
from nemo_agent_hardener_plugin.config import NEMO_GUARDRAILS_TOKEN_ENVVAR, AgentHardenerConfig
from nemo_agent_hardener_plugin.jobs import _common, execution
from nemo_agent_hardener_plugin.jobs import run as run_module

#: A job process that runs a command, as the task entrypoint does: SIGTERM raises SystemExit.
JOB = """
import signal, sys
from nemo_agent_hardener_plugin.jobs import _common
def stop(signum, frame):
    raise SystemExit(128 + signum)
signal.signal(signal.SIGTERM, stop)
_common._STOP_TIMEOUT_S = float(sys.argv[1])
_common.run_until_stopped([sys.executable, "-c", sys.argv[2], sys.argv[3]])
"""
#: Cleans up when told to stop, which takes longer than an instant.
CLEANS_UP = """
import pathlib, signal, sys, time
out = pathlib.Path(sys.argv[1])
def stop(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(0.5)
    (out / "cleaned").touch()
    raise SystemExit(1)
signal.signal(signal.SIGTERM, stop)
(out / "ready").touch()
time.sleep(60)
"""
IGNORES_STOP = """
import os, pathlib, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
out = pathlib.Path(sys.argv[1])
(out / "pid").write_text(str(os.getpid()))
(out / "ready").touch()
time.sleep(60)
"""


def _cancel(tmp_path: Path, command: str, *, stop_timeout: float) -> int:
    """Start a job running *command*, cancel it once the command is up, and return the job's exit code."""
    job = subprocess.Popen([sys.executable, "-c", JOB, str(stop_timeout), command, str(tmp_path)])
    try:
        deadline = time.monotonic() + 30
        while not (tmp_path / "ready").exists():
            assert job.poll() is None and time.monotonic() < deadline, "the command did not start"
            time.sleep(0.02)
        job.terminate()
        return job.wait(timeout=20)
    finally:
        job.kill()
        job.wait()


def test_a_cancelled_job_lets_its_command_clean_up(tmp_path: Path) -> None:
    assert _cancel(tmp_path, CLEANS_UP, stop_timeout=15) == 128 + signal.SIGTERM
    assert (tmp_path / "cleaned").exists()


def test_a_command_that_does_not_stop_is_killed(tmp_path: Path) -> None:
    assert _cancel(tmp_path, IGNORES_STOP, stop_timeout=0.3) == 128 + signal.SIGTERM
    with pytest.raises(ProcessLookupError):
        _common.os.kill(int((tmp_path / "pid").read_text()), 0)


def test_ctrl_c_is_not_followed_by_a_second_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The terminal already sent it to the command, whose cleanup another signal would interrupt."""
    calls: list[str] = []

    class Process:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            self.waits = iter([KeyboardInterrupt()])

        def wait(self, timeout: float | None = None) -> int:
            calls.append("wait")
            if interrupt := next(self.waits, None):
                raise interrupt
            return 0

        def terminate(self) -> None:
            calls.append("terminate")

        def kill(self) -> None:
            calls.append("kill")

    monkeypatch.setattr(_common.subprocess, "Popen", Process)
    with pytest.raises(KeyboardInterrupt):
        _common.run_until_stopped(["agent-hardener"])
    assert calls == ["wait", "wait", "kill", "wait"]


# ── leftovers in the NeMo Guardrails service ────────────────────────────────


class _Service(BaseHTTPRequestHandler):
    """Records what is deleted; answers with the status the test set for the config, else 204."""

    server: Any

    def do_DELETE(self) -> None:
        self.server.seen.append((self.path, self.headers.get("Authorization")))
        self.send_response(self.server.statuses.get(self.path.rsplit("/", 1)[-1], 204))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def service() -> Iterator[Any]:
    server: Any = ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    server.seen, server.statuses = [], {}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _enforcement(host_url: str) -> dict[str, Any]:
    settings = {"url": "http://only.the.sandbox", "host_url": host_url, "workspace": "team", "model": "default/guard"}
    return {"route": "nemo_guardrails", "nemo_guardrails": settings}


def _left(run_dir: Path, *names: str) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    entries = [{"workspace": "team", "name": name} for name in names]
    entries.append({"workspace": "team", "name": "deleted-by-the-run", "deleted_at": "then"})
    inventory = run_dir / execution._SERVICE_CONFIGS_FILENAME
    inventory.write_text(json.dumps(entries), encoding="utf-8")
    return inventory


def _clean_up(tmp_path: Path, host_url: str) -> None:
    manifest = tmp_path / "m.yaml"
    manifest.write_text(yaml.safe_dump({"enforcement": _enforcement(host_url)}), encoding="utf-8")
    execution.delete_leftover_guardrails(str(manifest), tmp_path / "run-1", {NEMO_GUARDRAILS_TOKEN_ENVVAR: "tok"})


def _undeleted(inventory: Path) -> list[str]:
    return [entry["name"] for entry in json.loads(inventory.read_text(encoding="utf-8")) if "deleted_at" not in entry]


def test_leftover_guardrails_are_deleted(tmp_path: Path, service: Any, caplog: pytest.LogCaptureFixture) -> None:
    inventory = _left(tmp_path / "run-1", "a", "gone", "refused", "z")
    service.statuses = {"gone": 404, "refused": 403}
    _clean_up(tmp_path, f"http://127.0.0.1:{service.server_port}/")
    configs = "/apis/guardrails/v2/workspaces/team/configs"
    assert service.seen == [(f"{configs}/{name}", "Bearer tok") for name in ("a", "gone", "refused", "z")]
    assert _undeleted(inventory) == ["refused"]
    assert "still in the NeMo Guardrails service: team/refused" in caplog.text


def test_a_run_that_left_nothing_needs_no_cleanup(tmp_path: Path, service: Any) -> None:
    _clean_up(tmp_path, f"http://127.0.0.1:{service.server_port}")
    _left(tmp_path / "run-1")
    _clean_up(tmp_path, f"http://127.0.0.1:{service.server_port}")
    assert service.seen == []


def test_a_failed_cleanup_never_masks_the_run(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    inventory = _left(tmp_path / "run-1", "a", "b")
    with socket.socket() as unused:  # bound but not listening, so connecting is refused
        unused.bind(("127.0.0.1", 0))
        _clean_up(tmp_path, f"http://127.0.0.1:{unused.getsockname()[1]}")
    assert "team/a, team/b" in caplog.text
    inventory.write_text("not json", encoding="utf-8")
    _clean_up(tmp_path, "http://127.0.0.1:1")


def test_a_cancelled_run_deletes_what_it_left(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: Any) -> None:
    config = AgentHardenerConfig(venv_path=tmp_path / "venv", operator_env_file=tmp_path / "operator.env")
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: config)
    monkeypatch.setattr(run_module._common, "require_provisioned", lambda _config: None)
    manifest = tmp_path / "agent-hardener.yaml"
    enforcement = _enforcement(f"http://127.0.0.1:{service.server_port}")
    manifest.write_text(
        yaml.safe_dump({"agent": {"name": "clockbot", "port": 1}, "enforcement": enforcement}), encoding="utf-8"
    )

    def cancelled(used: str, *_a: Any, **_k: Any) -> None:
        run_id = Path(used).name.split(".")[2]
        _left(tmp_path / ".agent-hardener" / "run-logs" / run_id, "a")
        raise SystemExit(143)

    monkeypatch.setattr(run_module, "_run_one_shot", cancelled)
    with pytest.raises(SystemExit):
        run_module.AgentHardenerRunJob().run({"config": str(manifest)}, ctx=make_job_context(tmp_path), sdk=None)
    assert [path.rsplit("/", 1)[-1] for path, _token in service.seen] == ["a"]
