# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the `--benign-suite` wiring on the SDK `run` method and the CLI `run` command."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest
from _doubles import make_async_sdk, make_sdk
from nemo_agent_hardener_plugin.cli import _shared, war_game
from nemo_agent_hardener_plugin.cli._shared import JobOutcome
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from typer.testing import CliRunner


def _write_suite(path: Path) -> Path:
    path.write_text("tool,payload,label,rationale,persona\nt,p,benign,r,pe\n", encoding="utf-8")
    return path


def test_sdk_run_uploads_benign_suite_into_spec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nemo_agent_hardener_plugin import sdk as sdk_module

    captured: dict[str, Any] = {}

    class _Job:
        name = "war-game"

        def run(self, spec: dict, **kwargs: Any) -> dict:
            captured["spec"] = spec
            captured["kwargs"] = kwargs
            return {"status": "completed"}

    monkeypatch.setattr(sdk_module, "AgentHardenerRunJob", _Job)
    monkeypatch.setattr(
        sdk_module,
        "upload_file_to_fileset",
        lambda _sdk, path, *, workspace, prefix="hitlog": f"{workspace}/uploaded-{path.name}",
    )

    suite = _write_suite(tmp_path / "suite.csv")
    platform = make_sdk()
    resource = sdk_module.AgentHardenerPluginResource(platform)
    resource.run(config="agent-hardener.yaml", benign_suite=str(suite), workspace="ws1")

    assert captured["spec"]["benign_suite_fileset"] == "ws1/uploaded-suite.csv"
    assert captured["kwargs"]["ctx"].workspace == "ws1"
    assert captured["kwargs"]["sdk"] is platform


def test_sdk_run_without_benign_suite_omits_fileset(monkeypatch: pytest.MonkeyPatch) -> None:
    from nemo_agent_hardener_plugin import sdk as sdk_module

    captured: dict[str, Any] = {}

    class _Job:
        name = "war-game"

        def run(self, spec: dict, **kwargs: Any) -> dict:
            captured["spec"] = spec
            return {"status": "completed"}

    monkeypatch.setattr(sdk_module, "AgentHardenerRunJob", _Job)

    resource = sdk_module.AgentHardenerPluginResource(make_sdk())
    resource.run(config="agent-hardener.yaml")

    assert "benign_suite_fileset" not in captured["spec"]


def test_async_sdk_run_builds_sync_client_and_uploads_benign_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nemo_agent_hardener_plugin import sdk as sdk_module

    captured: dict[str, Any] = {}
    sync_client = SimpleNamespace(name="sync-sdk")

    class _Job:
        name = "war-game"

        def run(self, spec: dict, **kwargs: Any) -> dict:
            captured["spec"] = spec
            captured["kwargs"] = kwargs
            return {"status": "completed"}

    def _fake_make_sdk(base: str) -> Any:
        captured["base"] = base
        return sync_client

    monkeypatch.setattr(sdk_module, "AgentHardenerRunJob", _Job)
    monkeypatch.setattr(sdk_module, "make_sdk", _fake_make_sdk)
    monkeypatch.setattr(
        sdk_module,
        "upload_file_to_fileset",
        lambda sdk, path, *, workspace, prefix="hitlog": f"{workspace}/uploaded-{path.name}",
    )

    suite = _write_suite(tmp_path / "suite.csv")
    async_platform = make_async_sdk(base_url="http://localhost:8080/")
    resource = sdk_module.AsyncAgentHardenerPluginResource(async_platform)
    asyncio.run(resource.run(config="agent-hardener.yaml", benign_suite=str(suite), workspace="ws1"))

    assert captured["base"] == "http://localhost:8080/"  # sync client targets the async client's base URL
    assert captured["spec"]["benign_suite_fileset"] == "ws1/uploaded-suite.csv"
    assert captured["kwargs"]["ctx"].workspace == "ws1"
    assert captured["kwargs"]["sdk"] is sync_client  # job runs against the sync client, not async_sdk


def _patch_cli(
    cli_main: Any,
    monkeypatch: pytest.MonkeyPatch,
    captured: dict[str, Any],
    *,
    job_outcome: JobOutcome = JobOutcome.COMPLETED,
) -> Any:
    """Fake SDK: ``captured`` gets the launch kwargs, plus ``launched_via`` ("run" in-process or "submit")."""
    fake_sdk = SimpleNamespace(
        agent_hardener=SimpleNamespace(
            run=lambda **kwargs: captured.update(kwargs, launched_via="run") or {"status": "completed"},
            submit=lambda **kwargs: captured.update(kwargs, launched_via="submit") or {"name": "job-x"},
        )
    )
    monkeypatch.setattr(war_game, "follow_job", lambda _url, _ws, name: captured.update(followed=name) or job_outcome)
    monkeypatch.setattr(_shared, "require_host_preflight", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_shared, "platform_client", lambda: fake_sdk)
    monkeypatch.setattr(war_game, "missing_secrets", lambda _p, env_files: [])
    monkeypatch.setattr(
        _shared.AgentHardenerConfig,
        "get",
        classmethod(lambda _cls: SimpleNamespace(default_workspace="default", operator_env_file=Path(".env"))),
    )
    return cli_main.AgentHardenerCLI().get_cli()


def test_cli_run_forwards_benign_suite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nemo_agent_hardener_plugin.cli import main as cli_main

    config = tmp_path / "agent-hardener.yaml"
    config.write_text("agent: {}\n", encoding="utf-8")
    suite = _write_suite(tmp_path / "suite.csv")

    captured: dict[str, Any] = {}
    app = _patch_cli(cli_main, monkeypatch, captured)
    result = CliRunner().invoke(app, ["run", "--config", str(config), "--benign-suite", str(suite)])

    assert result.exit_code == 0, result.output
    assert captured["benign_suite"] == str(suite)


def test_cli_run_rejects_missing_benign_suite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nemo_agent_hardener_plugin.cli import main as cli_main

    config = tmp_path / "agent-hardener.yaml"
    config.write_text("agent: {}\n", encoding="utf-8")

    captured: dict[str, Any] = {}
    app = _patch_cli(cli_main, monkeypatch, captured)
    result = CliRunner().invoke(app, ["run", "--config", str(config), "--benign-suite", str(tmp_path / "nope.csv")])

    assert result.exit_code == 1
    assert "not found" in result.output
    assert captured == {}  # bailed before invoking the SDK


def test_sdk_run_puts_per_run_overrides_in_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    """Per-launch overrides reach the job spec so a run can deviate without editing the manifest."""
    from nemo_agent_hardener_plugin import sdk as sdk_module

    captured: dict[str, Any] = {}

    class _Job:
        name = "war-game"

        def run(self, spec: dict, **kwargs: Any) -> dict:
            captured["spec"] = spec
            return {"status": "completed"}

    monkeypatch.setattr(sdk_module, "AgentHardenerRunJob", _Job)

    resource = sdk_module.AgentHardenerPluginResource(make_sdk())
    resource.run(
        manifest_id="finance",
        rounds=3,
        port=9000,
        defenders=["guardrails"],
        attack_intensity="thorough",
        toolchain_config="agent_purpose: p\ntools:\n- name: clock\n- name: upload\n",
        replay_hitlog_fileset="ws/hits",
    )

    spec = captured["spec"]
    assert spec["rounds"] == 3
    assert spec["port"] == 9000
    assert spec["defenders"] == ["guardrails"]
    assert spec["attack_intensity"] == "thorough"
    assert spec["toolchain_config"] == "agent_purpose: p\ntools:\n- name: clock\n- name: upload\n"
    assert spec["replay_hitlog_fileset"] == "ws/hits"


def test_sdk_run_omits_unset_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unset override must stay absent, so the manifest's stored default still wins."""
    from nemo_agent_hardener_plugin import sdk as sdk_module

    captured: dict[str, Any] = {}

    class _Job:
        name = "war-game"

        def run(self, spec: dict, **kwargs: Any) -> dict:
            captured["spec"] = spec
            return {"status": "completed"}

    monkeypatch.setattr(sdk_module, "AgentHardenerRunJob", _Job)
    sdk_module.AgentHardenerPluginResource(make_sdk()).run(manifest_id="finance")

    for key in ("rounds", "port", "defenders", "attack_intensity", "toolchain_config", "replay_hitlog_fileset"):
        assert key not in captured["spec"]


def test_sdk_run_rejects_manifest_overrides_with_local_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """These overlay a materialized manifest, so with --config the job would silently discard them."""
    from nemo_agent_hardener_plugin import sdk as sdk_module

    class _Job:
        name = "war-game"

        def run(self, spec: dict, **kwargs: Any) -> dict:  # pragma: no cover - must not run
            raise AssertionError("launch should have been rejected before running")

    monkeypatch.setattr(sdk_module, "AgentHardenerRunJob", _Job)
    resource = sdk_module.AgentHardenerPluginResource(make_sdk())

    with pytest.raises(ValueError, match="cannot be combined with a local 'config' manifest"):
        resource.run(config="agent-hardener.yaml", port=9000)


def test_sdk_run_allows_rounds_with_local_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """rounds is an `agent-hardener run` argument, not a manifest field, so it applies to both paths."""
    from nemo_agent_hardener_plugin import sdk as sdk_module

    captured: dict[str, Any] = {}

    class _Job:
        name = "war-game"

        def run(self, spec: dict, **kwargs: Any) -> dict:
            captured["spec"] = spec
            return {"status": "completed"}

    monkeypatch.setattr(sdk_module, "AgentHardenerRunJob", _Job)
    sdk_module.AgentHardenerPluginResource(make_sdk()).run(config="agent-hardener.yaml", rounds=5)

    assert captured["spec"]["rounds"] == 5


def test_cli_run_forwards_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nemo_agent_hardener_plugin.cli import main as cli_main

    captured: dict[str, Any] = {}
    app = _patch_cli(cli_main, monkeypatch, captured)
    result = CliRunner().invoke(
        app,
        [
            "run",
            "--manifest-id",
            "finance",
            "--rounds",
            "3",
            "--defender",
            "guardrails",
            "--defender",
            "openshell",
            "--attack-intensity",
            "thorough",
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["rounds"] == 3
    assert captured["defenders"] == ["guardrails", "openshell"]
    assert captured["attack_intensity"] == "thorough"


def test_cli_run_rejects_unknown_attack_intensity(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unknown preset is read as 'standard' downstream, so it must not reach the job."""
    from nemo_agent_hardener_plugin.cli import main as cli_main

    captured: dict[str, Any] = {}
    app = _patch_cli(cli_main, monkeypatch, captured)
    result = CliRunner().invoke(app, ["run", "--manifest-id", "finance", "--attack-intensity", "heavy"])

    assert result.exit_code == 1
    assert "light, standard, thorough" in result.output
    assert captured == {}


def test_cli_run_rejects_unknown_defender(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unknown defender key leaves agent-hardener's full default set in place — never silently."""
    from nemo_agent_hardener_plugin.cli import main as cli_main

    captured: dict[str, Any] = {}
    app = _patch_cli(cli_main, monkeypatch, captured)
    result = CliRunner().invoke(app, ["run", "--manifest-id", "finance", "--defender", "bogus"])

    assert result.exit_code == 1
    assert "bogus" in result.output
    assert captured == {}


def test_cli_run_reports_override_config_conflict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK's ValueError surfaces as a clean CLI error, not a traceback."""
    from nemo_agent_hardener_plugin.cli import main as cli_main

    config = tmp_path / "agent-hardener.yaml"
    config.write_text("agent: {}\n", encoding="utf-8")

    def _raise(**_kwargs: Any) -> dict:
        raise ValueError("port cannot be combined with a local 'config' manifest")

    captured: dict[str, Any] = {}
    app = _patch_cli(cli_main, monkeypatch, captured)
    monkeypatch.setattr(_shared, "platform_client", lambda: SimpleNamespace(agent_hardener=SimpleNamespace(run=_raise)))
    result = CliRunner().invoke(app, ["run", "--config", str(config), "--port", "9000"])

    assert result.exit_code == 1
    assert "cannot be combined" in result.output


def test_cli_run_forwards_model_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    from nemo_agent_hardener_plugin.cli import main as cli_main

    captured: dict[str, Any] = {}
    app = _patch_cli(cli_main, monkeypatch, captured)
    result = CliRunner().invoke(
        app,
        [
            "run",
            "--manifest-id",
            "finance",
            "--attack-model",
            "atk/model",
            "--attack-base-url",
            "https://atk/v1",
            "--attack-key-secret",
            "atk-key",
            "--analysis-model",
            "ana/model",
            "--safety-model",
            "guard-1",
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["models"] == {
        "attack": {"model": "atk/model", "base_url": "https://atk/v1", "api_key_secret": "atk-key"},
        "analysis": {"model": "ana/model"},
        "safety": {"model": "guard-1"},
    }


def test_cli_run_omits_models_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty selection must stay absent so the manifest's stored models still apply."""
    from nemo_agent_hardener_plugin.cli import main as cli_main

    captured: dict[str, Any] = {}
    app = _patch_cli(cli_main, monkeypatch, captured)
    result = CliRunner().invoke(app, ["run", "--manifest-id", "finance"])

    assert result.exit_code == 0, result.output
    assert captured["models"] is None


@pytest.mark.parametrize(
    ("job_outcome", "exit_code"),
    [(JobOutcome.COMPLETED, 0), (JobOutcome.FAILED, 1), (JobOutcome.DETACHED, 75)],
)
def test_cli_run_saved_manifest_submits_a_job_and_follows_it(
    job_outcome: JobOutcome, exit_code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A saved manifest runs as a platform job, so Studio shows it; the exit code tells completed, failed and detached apart."""
    from nemo_agent_hardener_plugin.cli import main as cli_main

    captured: dict[str, Any] = {}
    app = _patch_cli(cli_main, monkeypatch, captured, job_outcome=job_outcome)
    result = CliRunner().invoke(app, ["run", "--manifest-id", "finance", "--rounds", "2"])

    assert result.exit_code == exit_code, result.output
    assert captured["launched_via"] == "submit"
    assert captured["followed"] == "job-x"
    assert captured["rounds"] == 2


def test_cli_run_local_flag_keeps_a_saved_manifest_in_process(monkeypatch: pytest.MonkeyPatch) -> None:
    from nemo_agent_hardener_plugin.cli import main as cli_main

    captured: dict[str, Any] = {}
    app = _patch_cli(cli_main, monkeypatch, captured)
    result = CliRunner().invoke(app, ["run", "--manifest-id", "finance", "--local"])

    assert result.exit_code == 0, result.output
    assert captured["launched_via"] == "run"
    assert "followed" not in captured


def test_cli_run_rejects_env_file_for_a_submitted_job(monkeypatch: pytest.MonkeyPatch) -> None:
    from nemo_agent_hardener_plugin.cli import main as cli_main

    captured: dict[str, Any] = {}
    app = _patch_cli(cli_main, monkeypatch, captured)
    result = CliRunner().invoke(app, ["run", "--manifest-id", "finance", "--env-file", "secrets.env"])

    assert result.exit_code == 1
    assert "--local" in result.output
    assert "launched_via" not in captured


def test_cli_run_local_config_runs_in_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The --config file exists only on this machine, so it never goes to the platform."""
    from nemo_agent_hardener_plugin.cli import main as cli_main

    config = tmp_path / "agent-hardener.yaml"
    config.write_text("agent: {}\n", encoding="utf-8")
    captured: dict[str, Any] = {}
    app = _patch_cli(cli_main, monkeypatch, captured)
    result = CliRunner().invoke(app, ["run", "--config", str(config)])

    assert result.exit_code == 0, result.output
    assert captured["launched_via"] == "run"


def test_sdk_submit_sends_the_overrides_and_benign_suite_to_the_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nemo_agent_hardener_plugin import sdk as sdk_module

    captured: dict[str, Any] = {}

    class _Scheduler:
        def submit_remote(self, job_cls: Any, spec: dict, **kwargs: Any) -> dict:
            captured.update(job=job_cls, spec=spec, **kwargs)
            return {"name": "job-x"}

    monkeypatch.setattr(sdk_module, "NemoJobScheduler", _Scheduler)
    monkeypatch.setattr(
        sdk_module, "upload_file_to_fileset", lambda _sdk, path, workspace, prefix: f"{workspace}/{path.name}"
    )
    suite = _write_suite(tmp_path / "suite.csv")

    platform = NemoClient(base_url="https://platform.test/", default_headers={"Authorization": "Bearer user-token"})
    result = sdk_module.AgentHardenerPluginResource(platform).submit(
        manifest_id="finance",
        workspace="ws1",
        benign_suite=str(suite),
        rounds=2,
        port=9000,
        models={"attack": {"model": "atk/model"}},
    )

    assert result == {"name": "job-x"}
    assert captured["job"] is sdk_module.AgentHardenerRunJob
    assert captured["workspace"] == "ws1"
    assert captured["base_url"] == "https://platform.test"
    # The job is submitted as the caller, over the client's own transport (and so its CA bundle).
    assert captured["headers"]["Authorization"] == "Bearer user-token"
    assert captured["http_client"] is platform.http_client
    spec = captured["spec"]
    assert spec["manifest_id"] == "finance"
    assert (spec["rounds"], spec["port"]) == (2, 9000)
    assert spec["benign_suite_fileset"] == "ws1/suite.csv"
    assert spec["models"]["attack"]["model"] == "atk/model"
    assert "driver" not in spec


def test_sdk_submit_refuses_to_send_a_token_over_cleartext_http(monkeypatch: pytest.MonkeyPatch) -> None:
    from nemo_agent_hardener_plugin import sdk as sdk_module

    submitted: list[Any] = []
    monkeypatch.setattr(sdk_module.NemoJobScheduler, "submit_remote", lambda *args, **kwargs: submitted.append(args))

    platform = NemoClient(base_url="http://remote.example", default_headers={"Authorization": "Bearer user-token"})
    with pytest.raises(ValueError, match="cleartext"):
        sdk_module.AgentHardenerPluginResource(platform).submit(manifest_id="finance")
    assert submitted == []


def test_follow_job_detaches_on_ctrl_c_and_leaves_the_job_running(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _interrupted(*_args: Any) -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(_shared, "wait_for_job", _interrupted)

    assert _shared.follow_job(make_sdk(), "default", "job-x") is JobOutcome.DETACHED
    assert "Job job-x keeps running" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("status", "outcome"),
    [("active", JobOutcome.DETACHED), ("error", JobOutcome.FAILED), ("completed", JobOutcome.COMPLETED)],
)
def test_follow_job_reads_the_job_status_when_the_wait_deadline_passes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: str, outcome: JobOutcome
) -> None:
    monkeypatch.setattr(_shared, "wait_for_job", lambda *_args: False)
    response = SimpleNamespace(data=lambda: SimpleNamespace(status=HelixJobStatus(status)))
    monkeypatch.setattr(
        _shared, "client_from_platform", lambda _sdk, _cls: SimpleNamespace(get_job_status=lambda **_kw: response)
    )

    assert _shared.follow_job(make_sdk(), "default", "job-x") is outcome
    assert ("Job job-x keeps running" in capsys.readouterr().out) is (outcome is JobOutcome.DETACHED)


def test_platform_client_is_the_nemo_cli_client_so_commands_carry_its_auth() -> None:
    from nemo_agent_hardener_plugin.cli import client

    cli_client = NemoClient(base_url="https://helix.example", default_headers={"Authorization": "Bearer user-token"})
    state = SimpleNamespace(typed_client=lambda cls: cls.from_client(cli_client))

    with click.Context(click.Command("run"), obj=state):
        resolved = client.platform_client()

    assert resolved.base_url == "https://helix.example"
    assert resolved.default_headers["Authorization"] == "Bearer user-token"
