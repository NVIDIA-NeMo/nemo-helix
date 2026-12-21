# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from config import PodSize, Step, Sweep
from job_profile import ProfileFacts
from main import _cleanup_workspaces, _finish, app, configure_logging
from nemo_helix_plugin.client.errors import NemoClientError
from records import marker_path, write_json
from rich.text import Text
from typer.testing import CliRunner

runner = CliRunner()


def test_list_prints_sweeps_and_steps() -> None:
    result = runner.invoke(app, ["list"])
    assert result.exit_code == 0
    assert "sweep.yaml" in result.stdout
    assert "exit-01" in result.stdout
    assert "auth-25" in result.stdout


def test_list_reports_the_path_of_invalid_yaml(tmp_path: Path) -> None:
    config = tmp_path / "broken.yaml"
    config.write_text("steps: [")
    result = runner.invoke(app, ["list", "--config", str(config)])
    assert result.exit_code == 1
    assert f"invalid YAML in {config}" in result.stderr


def test_workspace_override_rejects_invalid_names_before_opening_the_cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "override.yaml"
    config.write_text(
        f"run_key: {'a' * 47}\npayload_bytes: 8\n"
        "pods:\n  exit: {cpu_request: 100m, memory_request: 256Mi, cpu_limit: 500m, memory_limit: 512Mi}\n"
        "steps:\n  - {id: a, kind: exit, count: 1}\n"
    )

    def unexpected_open(*args: object) -> None:
        pytest.fail("an invalid override opened a workspace")

    monkeypatch.setattr("main._open_workspace", unexpected_open)
    result = runner.invoke(app, ["run", "--context", "local", "--config", str(config), "--workspaces", "10"])
    assert result.exit_code == 1
    assert "52 characters; the maximum is 51" in result.stderr


def test_naked_run_prints_help() -> None:
    result = runner.invoke(app, ["run"])
    assert result.exit_code != 0
    help_text = Text.from_ansi(result.output).plain
    assert "Usage" in help_text
    assert "--context" in help_text


def test_short_help_matches_long_help() -> None:
    invocations = [[], ["run"], ["list"], ["publish"], ["report"], ["clean-jobs"], ["clean-results"]]
    for args in invocations:
        long = runner.invoke(app, [*args, "--help"])
        short = runner.invoke(app, [*args, "-h"])
        assert long.exit_code == 0
        assert short.exit_code == 0
        assert short.output == long.output


class _Files:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def write_file(self, path: str, data: bytes) -> None:
        self.files[path] = data


def test_debug_flag_controls_http_logging() -> None:
    names = ("stress", "httpx", "httpcore", "urllib3")
    previous = {name: (logging.getLogger(name).level, list(logging.getLogger(name).handlers)) for name in names}
    try:
        configure_logging(False)
        assert logging.getLogger("stress").level == logging.INFO
        assert logging.getLogger("httpx").level == logging.WARNING
        configure_logging(True)
        assert logging.getLogger("stress").level == logging.DEBUG
        assert logging.getLogger("httpx").level == logging.DEBUG
        assert logging.getLogger("httpcore").handlers
    finally:
        for name, (level, handlers) in previous.items():
            logger = logging.getLogger(name)
            logger.setLevel(level)
            for handler in list(logger.handlers):
                if handler not in handlers:
                    logger.removeHandler(handler)


def test_run_help_offers_debug() -> None:
    result = runner.invoke(app, ["run", "-h"])
    help_text = Text.from_ansi(result.output).plain
    assert "--debug" in help_text
    assert "--image" in help_text
    assert "--force" in help_text
    assert "--workspaces" in help_text


def test_run_rejects_an_empty_image() -> None:
    result = runner.invoke(app, ["run", "--context", "local", "--image", " "])
    assert result.exit_code == 1
    assert "--image is empty" in result.output


def test_clean_results_rejects_a_missing_explicit_config(tmp_path: Path) -> None:
    missing = tmp_path / "misspelled.yaml"
    result = runner.invoke(app, ["clean-results", "--config", str(missing)])
    assert result.exit_code == 1
    assert f"sweep file {missing} was not found" in result.output


def test_cleanup_recovers_workspace_count_from_the_bundle(tmp_path: Path) -> None:
    step = Step("exit-01", "exit", 1, None, None, None)
    sweep = Sweep("stress", 8, {}, (step,))
    write_json(marker_path(tmp_path, step.id), {**step.measurement(), "workspaces": 2})
    assert _cleanup_workspaces(sweep, tmp_path) == ["stressr-stress", "stress-stress-1", "stress-stress-2"]


def test_run_writes_a_report_when_the_client_fails_mid_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class ReportCluster(_Files):
        def verify_run_fileset(self, *, claim: bool) -> bool:
            return True

    cluster = ReportCluster()
    facts = ProfileFacts("default", "cpu", "kubernetes_job", None, 5, 5)
    run_dir, output_dir = tmp_path / "run", tmp_path / "report"
    monkeypatch.setattr("main._dirs", lambda _key: (run_dir, output_dir))
    monkeypatch.setattr("main._open_workspace", lambda *_args: (cluster, facts, "https://platform.test", True))

    def unavailable(*_args: object, **_kwargs: object) -> int:
        raise NemoClientError("job listing failed")

    monkeypatch.setattr("main.execute_steps", unavailable)
    result = runner.invoke(app, ["run", "--context", "local", "--step", "exit-01"])
    assert result.exit_code == 1
    assert "job listing failed" in result.output
    assert (output_dir / "report.md").is_file()
    assert "reports/report.md" in cluster.files


def test_finish_writes_the_report_and_says_what_each_step_did(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    pods = {
        "exit": PodSize("100m", "256Mi", "500m", "512Mi"),
        "idle": PodSize("100m", "256Mi", "500m", "512Mi"),
        "hammer": PodSize("500m", "512Mi", "1", "1Gi"),
    }
    ran = Step("exit-01", "exit", 1, None, None, None)
    done = Step("exit-10", "exit", 1, None, None, None)
    pending = Step("idle-01", "idle", 1, None, None, None)
    skipped = Step("auth-01", "hammer", 1, 60, "auth", 1.0)
    sweep = Sweep("stress", 8, pods, (ran, done, pending, skipped))
    run_dir = tmp_path / "runs"
    write_json(
        run_dir / "steps" / ran.id / "stress-exit-01-1.record.json",
        {"job_name": "stress-exit-01-1", "submit": "accepted", "status_history": ["error"]},
    )
    write_json(marker_path(run_dir, done.id), dict(done.measurement()))
    files = _Files()
    output = tmp_path / "output"
    with caplog.at_level(logging.DEBUG, logger="stress"):
        _finish(sweep, run_dir, output, ran=[ran.id], skipped=[skipped.id], only=None, cluster=files)
    err = capsys.readouterr().err
    assert "exit-01: 1 submitted, 1 error, 0 with results; no marker" in caplog.text
    assert "exit-10: already complete" in caplog.text
    assert "idle-01: not run" in caplog.text
    assert "auth-01: skipped because auth is disabled" in caplog.text
    assert "already complete" not in err
    assert f"report: {output / 'report.md'}" in err
    assert "report copied to the stressr-stress fileset" in err
    assert (output / "report.md").is_file()
    assert "reports/report.md" in files.files


def test_finish_marks_steps_outside_one_step_rerun_as_not_selected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    pods = {"exit": PodSize("100m", "256Mi", "500m", "512Mi")}
    chosen = Step("exit-01", "exit", 1, None, None, None)
    other = Step("exit-10", "exit", 1, None, None, None)
    sweep = Sweep("stress", 8, pods, (chosen, other))
    run_dir = tmp_path / "runs"
    write_json(run_dir / "meta.json", {"backend": "docker"})
    with caplog.at_level(logging.DEBUG, logger="stress"):
        _finish(sweep, run_dir, tmp_path / "output", ran=[chosen.id], skipped=[], only=chosen.id, cluster=None)
    assert "exit-01: not run" in caplog.text
    assert "exit-10: not selected" in caplog.text
    assert "report copied" not in capsys.readouterr().err


def test_run_rejects_a_blank_context() -> None:
    result = runner.invoke(app, ["run", "--context", " "])
    assert result.exit_code == 1
    assert "--context is required" in result.output
