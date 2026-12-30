# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test the service-driven war-game orchestration: sandbox up -> synth HITL -> reuse-benign run."""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Generator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from _doubles import make_job_context, make_sdk
from nemo_agent_hardener_plugin.config import AgentHardenerConfig
from nemo_agent_hardener_plugin.entities import AgentHardenerManifest
from nemo_agent_hardener_plugin.filesets import UploadedFileset
from nemo_agent_hardener_plugin.jobs import _common, artifacts, benign_suite, execution
from nemo_agent_hardener_plugin.jobs import manifest as manifest_mod
from nemo_agent_hardener_plugin.jobs import run as run_module
from nemo_agent_hardener_plugin.jobs.errors import CATEGORY_MANIFEST, AgentHardenerRunError
from nemo_agent_hardener_plugin.jobs.records import _manifest_models, _manifest_rounds
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.job_context import JobContext

pytestmark = pytest.mark.usefixtures("no_provisioned_inference_key")


def _provisioned_config(tmp_path: Path) -> AgentHardenerConfig:
    cfg = AgentHardenerConfig(
        venv_path=tmp_path / "venv",
        garak_venv_path=tmp_path / "garak-venv",
        operator_env_file=tmp_path / "operator.env",
    )
    cfg.agent_hardener_bin.parent.mkdir(parents=True, exist_ok=True)
    cfg.agent_hardener_bin.touch()
    cfg.garak_python.parent.mkdir(parents=True, exist_ok=True)
    cfg.garak_python.touch()
    return cfg


def _ctx(tmp_path: Path) -> JobContext:
    return make_job_context(tmp_path)


_LEGACY_PLATFORM_ENV_PREFIX = "NM" + "P_"

_PLATFORM_AUTH_ENV = {
    "AGENT_HARDENER_EVENT_SINK_HEADERS": "Authorization=Bearer platform-token",
    "NEMO_JOB_SECRETS": "SECRET=system/platform-secret",
    "NEMO_WORKFLOW_TOKEN": "legacy-workflow-token",
    "NEMO_WORKLOAD_TOKEN": "legacy-workload-token",
    "NEMO_WORKLOAD_TOKEN_FILE": "/platform/legacy-workload-token",
    "NHX_ACCESS_TOKEN": "current-access-token",
    "NHX_AGENT_TELEMETRY_HEADER_AUTHORIZATION": "Bearer retired-token",
    "NHX_API_KEY": "legacy-api-key",
    "NHX_AUTH_PROXY_ON_BEHALF_OF": "victim-user",
    "NHX_AUTH_PROXY_PRINCIPAL": "service:jobs",
    "NHX_AUTH_URL": "https://platform.test/apis/auth",
    "NHX_CONFIG_FILE": "/platform/user-config.yaml",
    "NHX_CONFIG_FILE_PATH": "/platform/server-config.yaml",
    "NHX_INTAKE_CLICKHOUSE_PASSWORD": "clickhouse-password",
    "NHX_OIDC_PASSWORD": "oidc-password",
    "NHX_PRINCIPAL": '{"id":"qa@example.com"}',
    "NHX_RUNTIME": "platform-runtime-metadata",
    "NHX_WORKLOAD_IDENTITY_TOKEN_FILE": "/platform/workload-token",
    f"{_LEGACY_PLATFORM_ENV_PREFIX}ACCESS_TOKEN": "pre-helix-access-token",
    f"{_LEGACY_PLATFORM_ENV_PREFIX}API_KEY": "pre-helix-api-key",
    f"{_LEGACY_PLATFORM_ENV_PREFIX}AUTH_PROXY_ON_BEHALF_OF": "pre-helix-user",
    f"{_LEGACY_PLATFORM_ENV_PREFIX}AUTH_PROXY_PRINCIPAL": "service:jobs",
    f"{_LEGACY_PLATFORM_ENV_PREFIX}AUTH_URL": "https://platform.test/legacy-auth",
    f"{_LEGACY_PLATFORM_ENV_PREFIX}CONFIG_FILE": "/platform/legacy-user-config.yaml",
    f"{_LEGACY_PLATFORM_ENV_PREFIX}CONFIG_FILE_PATH": "/platform/legacy-server-config.yaml",
    f"{_LEGACY_PLATFORM_ENV_PREFIX}PRINCIPAL": '{"id":"legacy@example.com"}',
    f"{_LEGACY_PLATFORM_ENV_PREFIX}WORKLOAD_IDENTITY_TOKEN_FILE": "/platform/legacy-subject-token",
    "OTEL_EXPORTER_OTLP_LOGS_HEADERS": "Authorization=Bearer logs-token",
}

_NATIVE_RUNTIME_ENV = {
    "NHX_BASE_URL": "https://platform.test",
    "AGENT_HARDENER_BASE_URL": "https://analysis.test/v1",
    "GARAK_RED_TEAM_MODEL_URI": "https://attack.test/v1",
    "INFERENCE_API_KEY": "analysis-key",
    "NIM_API_KEY": "attack-key",
    "OPENAI_API_KEY": "victim-model-key",
    "VICTIM_BACKEND_TOKEN": "victim-backend-token",
    "NEMO_AGENTS_IGW_API_KEY": "victim-igw-key",
    "NEMO_DEFAULT_INFERENCE_BASE_URL": "https://inference.test/v1",
    "NEMO_DEFAULT_INFERENCE_KEY": "default-inference-key",
}


def test_service_driven_flow_sequences_up_hitl_then_reuse_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")

    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: _provisioned_config(tmp_path))

    commands: list[list[str]] = []

    def fake_execute(cmd, _env, _log_path, _ctx, *, artifact_name):  # noqa: ANN001, ANN202 - test stub
        commands.append(cmd)
        return SimpleNamespace(returncode=0), "log-tail", None

    monkeypatch.setattr(run_module._common, "execute", fake_execute)

    @contextlib.contextmanager
    def fake_launch(*_a: Any, **_k: Any):
        yield object()  # client is unused because drive_synth_hitl is stubbed

    monkeypatch.setattr(execution, "launch_synth_service", fake_launch)

    hitl_calls: list[str] = []
    monkeypatch.setattr(
        execution, "drive_synth_hitl", lambda _c, cfg, *_a, **_k: hitl_calls.append(cfg) or "/x/requests.csv"
    )
    # The reviewed suite from the serve step is read, written to a distinct CSV, and handed to `run`.
    monkeypatch.setattr(
        benign_suite,
        "read_suite",
        lambda _p: [{"tool": "clock", "payload": "t", "label": "benign", "rationale": "", "persona": ""}],
    )
    monkeypatch.setattr(benign_suite, "write_suite", lambda path, suite: None)

    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)
    result = job.run({"config": str(manifest), "driver": "service"}, ctx=_ctx(tmp_path), sdk=None)

    assert result["status"] == "completed"
    assert len(hitl_calls) == 1
    assert Path(hitl_calls[0]).parent == manifest.parent  # private sibling keeps project-relative paths stable
    assert hitl_calls[0] != str(manifest)
    assert not list(tmp_path.glob(".agent-hardener.nhx-agent-hardener-*.yaml"))
    # up first, then the war-game reusing the warm sandbox with the reviewed suite handed in as a file.
    assert commands[0][1] == "up"
    assert commands[1][1] == "run"
    assert "--reuse" in commands[1] and "--reuse-benign" not in commands[1]
    assert commands[1][commands[1].index("--benign-suite") + 1].endswith("benign-suite.csv")


def test_service_driven_reuses_cached_suite_and_skips_interview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    cfg = _provisioned_config(tmp_path)
    for name, value in {**_PLATFORM_AUTH_ENV, **_NATIVE_RUNTIME_ENV}.items():
        monkeypatch.setenv(name, value)

    commands: list[list[str]] = []
    subprocess_envs: list[dict[str, str]] = []

    def capture_execute(cmd, env, *args, **kwargs):
        commands.append(cmd)
        subprocess_envs.append(env)
        return SimpleNamespace(returncode=0), "", None

    monkeypatch.setattr(
        run_module._common,
        "execute",
        capture_execute,
    )
    monkeypatch.setattr(
        execution, "drive_synth_hitl", lambda *a, **k: pytest.fail("interview must be skipped when cached")
    )

    @contextlib.contextmanager
    def auth_proxy() -> Generator[str, None, None]:
        yield "http://127.0.0.1:54321"

    monkeypatch.setattr(
        execution,
        "optional_platform_auth_proxy",
        auth_proxy,
    )
    written: dict[str, Any] = {}
    monkeypatch.setattr(benign_suite, "write_suite", lambda path, suite: written.update(path=str(path), suite=suite))
    sdk = SimpleNamespace(
        default_headers={
            "X-NHX-Principal-Id": "service:agent-hardener",
            "X-NHX-Principal-On-Behalf-Of": "qa@example.com",
            "traceparent": "must-not-be-forwarded",
        },
        entities=SimpleNamespace(create=lambda *a, **k: SimpleNamespace(name="run-x")),
    )

    outcome = execution._run_service_driven(
        str(manifest),
        None,
        cfg,
        _ctx(tmp_path),
        sdk,
        "clockbot",
        1,
        manifest_id="m1",
        cached_suite=[{"tool": "clock", "payload": "time?", "label": "benign", "rationale": "", "persona": ""}],
        stop_after_synth=False,
    )

    assert outcome.status == "completed"
    assert written["suite"][0]["tool"] == "clock"  # cached suite written to the temp CSV handed to agent-hardener
    # A single self-contained war-game (no separate `up` whose forward would collide with the attack's).
    assert [c[1] for c in commands] == ["run"]
    # The cached suite is passed explicitly (agent-hardener seeds it), not via the on-disk `--reuse-benign` cache.
    assert commands[0][commands[0].index("--benign-suite") + 1].endswith("benign-suite.csv")
    assert "--reuse" not in commands[0]
    assert "--rounds" not in commands[0]  # default (1 round) omits the flag
    assert subprocess_envs[0]["AGENT_HARDENER_EVENT_SINK_URL"] == (
        "http://127.0.0.1:54321/apis/agent-hardener/v2/workspaces/default/runs/run-x/events"
    )
    assert _PLATFORM_AUTH_ENV.keys().isdisjoint(subprocess_envs[0])
    assert {name: subprocess_envs[0][name] for name in _NATIVE_RUNTIME_ENV} == _NATIVE_RUNTIME_ENV


def test_native_process_boundary_scrubs_platform_auth_without_mutating_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, str] = {}

    def capture_execute(_cmd, env, *_args, **_kwargs):
        captured.update(env)
        return SimpleNamespace(returncode=0), "", None

    monkeypatch.setattr(run_module._common, "execute", capture_execute)
    supplied = {**_PLATFORM_AUTH_ENV, **_NATIVE_RUNTIME_ENV}

    execution._run_agent_hardener(
        ["agent-hardener", "run"],
        supplied,
        tmp_path / "agent-hardener.log",
        _ctx(tmp_path),
        artifact_name="agent-hardener-log",
    )

    assert _PLATFORM_AUTH_ENV.keys().isdisjoint(captured)
    assert {name: captured[name] for name in _NATIVE_RUNTIME_ENV} == _NATIVE_RUNTIME_ENV
    assert captured["AGENT_HARDENER_ERROR_FILE"].endswith("run-error.json")
    assert supplied == {**_PLATFORM_AUTH_ENV, **_NATIVE_RUNTIME_ENV}


def test_the_complete_agent_hardener_log_is_saved_as_a_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved: dict[str, str] = {}

    def on_save(name: str, path: Path) -> SimpleNamespace:
        saved[name] = Path(path).read_text(encoding="utf-8")
        return SimpleNamespace(model_dump=lambda: {"name": name})

    ctx = make_job_context(tmp_path, on_save=on_save)
    stale = ctx.storage.persistent / "agent-hardener-full.log"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("an earlier command's log", encoding="utf-8")

    def write_full_log(_cmd, env, *_args, **_kwargs):
        Path(env["AGENT_HARDENER_LOG_FILE"]).write_text("Traceback (most recent call last): ...", encoding="utf-8")
        return SimpleNamespace(returncode=0), "", None

    monkeypatch.setattr(run_module._common, "execute", write_full_log)

    *_rest, full_log_ref = execution._run_agent_hardener(
        ["agent-hardener", "run"],
        {},
        ctx.storage.persistent / "agent-hardener.log",
        ctx,
        artifact_name="agent-hardener-log",
    )

    assert saved == {"agent-hardener-log-full": "Traceback (most recent call last): ..."}  # not the stale one
    assert run_module._results(execution.RunOutcome("completed", 0, full_log_ref=full_log_ref)) == {
        "agent-hardener-log-full": full_log_ref.model_dump()
    }


def test_no_complete_log_or_a_failed_upload_never_costs_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _ctx(tmp_path)
    log_path = ctx.storage.persistent / "agent-hardener.log"
    monkeypatch.setattr(
        run_module._common, "execute", lambda *_a, **_k: (SimpleNamespace(returncode=0), "", None)
    )  # an agent-hardener that predates AGENT_HARDENER_LOG_FILE writes nothing
    assert execution._run_agent_hardener(["agent-hardener", "run"], {}, log_path, ctx, artifact_name="x")[-1] is None

    full_log = log_path.with_name("agent-hardener-full.log")
    full_log.write_text("log", encoding="utf-8")

    def broken_save(*_args, **_kwargs):
        raise OSError("fileset unavailable")

    monkeypatch.setattr(ctx.results, "save", broken_save)
    assert execution._save_full_log(full_log, ctx, "agent-hardener-log-full") is None


def test_war_game_generated_victim_env_cannot_reload_platform_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text(
        "agent:\n  name: clockbot\n  port: 1\n  secrets:\n    - OPENAI_API_KEY\n    - NHX_ACCESS_TOKEN\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: _provisioned_config(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "victim-model-key")
    monkeypatch.setenv("NHX_ACCESS_TOKEN", "platform-access-token")
    sdk, _captured = _capturing_sdk()
    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)

    result = job.run({"config": str(manifest)}, ctx=_ctx(tmp_path), sdk=sdk)

    assert result["status"] == "failed"
    assert result["error"]["category"] == "manifest"
    assert "reserved Platform environment variables: NHX_ACCESS_TOKEN" in result["error"]["message"]
    dotenv = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "OPENAI_API_KEY" in dotenv
    assert "victim-model-key" in dotenv
    assert "NHX_ACCESS_TOKEN" not in dotenv
    assert "platform-access-token" not in dotenv


def test_explicit_victim_env_cannot_reintroduce_platform_credentials(tmp_path: Path) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 8000\n", encoding="utf-8")
    env_file = tmp_path / "victim.env"
    env_file.write_text(
        "OPENAI_API_KEY=victim-key\nNHX_OIDC_PASSWORD=platform-password\n",
        encoding="utf-8",
    )

    with pytest.raises(AgentHardenerRunError, match="reserved Platform environment variables: NHX_OIDC_PASSWORD"):
        execution._reject_platform_auth_sources(str(manifest), str(env_file))


def test_service_driven_passes_rounds_flag_when_multi_round(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    cfg = _provisioned_config(tmp_path)

    commands: list[list[str]] = []
    monkeypatch.setattr(
        run_module._common,
        "execute",
        lambda cmd, *a, **k: (commands.append(cmd), (SimpleNamespace(returncode=0), "", None))[1],
    )
    monkeypatch.setattr(benign_suite, "write_suite", lambda path, suite: None)
    sdk = SimpleNamespace(entities=SimpleNamespace(create=lambda *a, **k: SimpleNamespace(name="run-x")))

    execution._run_service_driven(
        str(manifest),
        None,
        cfg,
        _ctx(tmp_path),
        sdk,
        "clockbot",
        1,
        manifest_id="m1",
        cached_suite=[{"tool": "clock", "payload": "t", "label": "b", "rationale": "", "persona": ""}],
        stop_after_synth=False,
        rounds=3,
    )

    assert commands[0][commands[0].index("--rounds") + 1] == "3"  # manifest's rounds passed to `run`


def test_service_driven_generate_persists_suite_and_stops_before_attack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    cfg = _provisioned_config(tmp_path)

    commands: list[list[str]] = []
    monkeypatch.setattr(
        run_module._common,
        "execute",
        lambda cmd, *a, **k: (commands.append(cmd), (SimpleNamespace(returncode=0), "", None))[1],
    )

    @contextlib.contextmanager
    def fake_launch(*_a: Any, **_k: Any):
        yield object()

    monkeypatch.setattr(execution, "launch_synth_service", fake_launch)
    monkeypatch.setattr(execution, "drive_synth_hitl", lambda *a, **k: "/x/requests.csv")
    rows = [{"tool": "clock", "payload": "time?", "label": "benign", "rationale": "", "persona": ""}]
    monkeypatch.setattr(benign_suite, "read_suite", lambda _path: rows)

    persisted: dict[str, Any] = {}
    sdk = SimpleNamespace(
        entities=SimpleNamespace(
            create=lambda *a, **k: SimpleNamespace(name="run-x"),
            get_entity_by_name=lambda **k: SimpleNamespace(data={}),
            update_entity_by_name=lambda **k: persisted.update(k["data"]),
        )
    )

    outcome = execution._run_service_driven(
        str(manifest),
        None,
        cfg,
        _ctx(tmp_path),
        sdk,
        "clockbot",
        1,
        manifest_id="m1",
        cached_suite=[],
        stop_after_synth=True,
    )

    assert outcome.status == "completed"
    assert persisted["benign_suite"] == rows  # reviewed suite cached on the manifest
    # Generation stops before the attack "run" and tears its sandbox down (frees the victim-port forward).
    assert [c[1] for c in commands] == ["up", "down"]


async def test_compile_builds_subprocess_step_carrying_the_spec(empty_secrets_client: AsyncNemoClient) -> None:
    spec = run_module.WarGameSpec(config="agent-hardener.yaml", driver="service")
    job_spec = await run_module.AgentHardenerRunJob.compile(
        workspace="default", spec=spec, entity_client=None, job_name=None, async_sdk=empty_secrets_client
    )

    steps = list(job_spec["steps"])
    assert len(steps) == 1
    step = steps[0]
    assert step["name"] == "war-game"
    assert step["executor"]["provider"] == "subprocess"
    assert step["executor"]["command"] == ["python", "-m", "nemo_agent_hardener_plugin.tasks.war_game"]
    assert step["config"] == {
        "config": "agent-hardener.yaml",
        "manifest_id": None,
        "env_file": None,
        "driver": "service",
        "stop_after_synth": False,
        "replay_hitlog_fileset": None,
        "benign_suite_fileset": None,
        "port": None,
        "defenders": None,
        "attack_intensity": None,
        "toolchain_config": None,
        "rounds": None,
        "validate_only": False,
        "defense_guardrails": None,
        "defense_policy": None,
        "source_run": None,
        "models": None,
        "pinned_models": None,
        "pinned_secret_refs": {},
        "use_default_key": True,
    }


async def test_compile_precreates_run_record_for_service_manifest(empty_secrets_client: AsyncNemoClient) -> None:
    created: dict[str, Any] = {}

    class FakeEntityClient:
        async def get(self, _entity_type: Any, *, name: str, workspace: str) -> Any:
            assert name == "m1"
            return AgentHardenerManifest(name=name, workspace=workspace, agent="default/clockbot", port=8000)

        async def create(self, entity: Any) -> Any:
            created["entity"] = entity
            return SimpleNamespace(name="agent-hardener-run-abc")

    spec = run_module.WarGameSpec(manifest_id="m1", driver="service")
    job_spec = await run_module.AgentHardenerRunJob.compile(
        workspace="default",
        spec=spec,
        entity_client=FakeEntityClient(),
        job_name="job-1",
        async_sdk=empty_secrets_client,
    )

    # The pre-created run's name rides in the step config so the worker reuses it (no second record).
    assert list(job_spec["steps"])[0]["config"]["run_name"] == "agent-hardener-run-abc"
    assert created["entity"].job_id == "job-1"
    assert created["entity"].agent == "default/clockbot"
    assert created["entity"].status == "running"


async def test_compile_skips_precreation_when_generating_suite(empty_secrets_client: AsyncNemoClient) -> None:
    async def _fail(*_a: Any, **_k: Any) -> Any:
        pytest.fail("generate-only (stop_after_synth) runs must not pre-create a run record")

    spec = run_module.WarGameSpec(manifest_id="m1", driver="service", stop_after_synth=True)
    job_spec = await run_module.AgentHardenerRunJob.compile(
        workspace="default",
        spec=spec,
        entity_client=SimpleNamespace(get=_saved_manifest, create=_fail),
        job_name="job-1",
        async_sdk=empty_secrets_client,
    )
    assert "run_name" not in list(job_spec["steps"])[0]["config"]


async def _saved_manifest(_entity_type: Any, *, name: str, workspace: str) -> AgentHardenerManifest:
    return AgentHardenerManifest(name=name, workspace=workspace)


def test_materialize_manifest_writes_yaml_from_agent_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = SimpleNamespace(data={"agent": "default/clockbot"})
    sdk = SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: record))
    monkeypatch.setattr(
        manifest_mod,
        "resolve_agent_to_manifest",
        lambda *_a, **_k: SimpleNamespace(manifest={"agent": {"name": "clockbot", "port": 8000}}, warnings=[]),
    )
    ctx = make_job_context(tmp_path)

    path = manifest_mod._materialize_manifest(sdk, "clockbot-hardening", ctx)

    assert path.endswith("agent-hardener.yaml")
    assert "clockbot" in (tmp_path / "agent-hardener.yaml").read_text(encoding="utf-8")


def test_materialize_saved_manifest_sends_workload_bearer_to_hardener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def manifest_response(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/apis/agent-hardener/v2/workspaces/default/manifests/saved"
        assert request.headers["Authorization"] == "Bearer workload-token"
        return httpx.Response(
            200,
            json={
                "name": "saved",
                "workspace": "default",
                "agent": "default/clockbot",
                "agent_fileset": "default/agent-bundle",
                "manifest_yaml": "agent:\n  name: clockbot\n",
            },
        )

    monkeypatch.setattr(manifest_mod, "download_and_extract_project", lambda *_a, **_k: tmp_path / "bundle")
    with httpx.Client(transport=httpx.MockTransport(manifest_response)) as transport:
        client = NemoClient(base_url="https://testserver", auth="workload-token", http_client=transport)
        path = manifest_mod._materialize_manifest(client, "saved", make_job_context(tmp_path))

    assert yaml.safe_load(Path(path).read_text(encoding="utf-8"))["agent"]["name"] == "clockbot"


def test_materialize_manifest_needs_sdk(tmp_path: Path) -> None:
    ctx = make_job_context(tmp_path)
    with pytest.raises(RuntimeError, match="platform SDK"):
        manifest_mod._materialize_manifest(None, "m", ctx)


def test_materialize_project_manifest_repoints_project_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stored_yaml = "agent:\n  name: research\n  project_dir: .\n  workflow: pkg/workflow.yaml\n  port: 8000\n"
    record = SimpleNamespace(
        data={"source_type": "project", "project_fileset": "default/bundle", "manifest_yaml": stored_yaml}
    )
    sdk = SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: record))
    restored = tmp_path / "restored-project"
    monkeypatch.setattr(manifest_mod, "download_and_extract_project", lambda *_a, **_k: restored)
    ctx = make_job_context(tmp_path)

    path = manifest_mod._materialize_manifest(sdk, "research-hardening", ctx)

    written = (tmp_path / "agent-hardener.yaml").read_text(encoding="utf-8")
    assert path.endswith("agent-hardener.yaml")
    # project_dir is repointed at the freshly restored bundle; the workflow stays project-relative.
    assert f"project_dir: {restored}" in written
    assert "workflow: pkg/workflow.yaml" in written


def test_materialize_project_manifest_requires_fileset_and_yaml(tmp_path: Path) -> None:
    record = SimpleNamespace(data={"source_type": "project", "manifest_yaml": "agent: {}"})
    sdk = SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: record))
    ctx = make_job_context(tmp_path)
    with pytest.raises(RuntimeError, match="project_fileset"):
        manifest_mod._materialize_manifest(sdk, "research-hardening", ctx)


def _capturing_sdk() -> tuple[NemoClient, list[dict[str, Any]]]:
    """A fake SDK whose entity create/update calls capture the recorded run data."""
    captured: list[dict[str, Any]] = []
    entities = SimpleNamespace(
        create=lambda _t, *, workspace, data: (captured.append(data), SimpleNamespace(name="run-1"))[1],
        update_entity_by_name=lambda *, name, entity_type, workspace, data: captured.append(data),
    )
    return make_sdk(entities), captured


# "defenders_failed" is an agent-hardener category Helix has no entry for: it must pass through, not degrade.
@pytest.mark.parametrize("category", ["sandbox", "defenders_failed"])
def test_run_boundary_records_classified_subprocess_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, category: str
) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: _provisioned_config(tmp_path))

    def failing_execute(
        _cmd: list[str], env: dict[str, str], _log_path: Path, _ctx: JobContext, *, artifact_name: str
    ) -> tuple[SimpleNamespace, str, None]:
        # agent-hardener's run-error.json schema (agent_hardener.errors.write_run_error), then a non-zero exit.
        Path(env["AGENT_HARDENER_ERROR_FILE"]).write_text(
            json.dumps({"category": category, "message": "it broke", "remediation": "do this", "stack": "trace"}),
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=1), "log", None

    monkeypatch.setattr(run_module._common, "execute", failing_execute)
    sdk, captured = _capturing_sdk()
    job = run_module.AgentHardenerRunJob()
    progress: list[dict[str, Any]] = []
    monkeypatch.setattr(job, "report_progress", lambda *_a, **k: progress.append(k))

    result = job.run({"config": str(manifest)}, ctx=_ctx(tmp_path), sdk=sdk)

    assert result["status"] == "failed"
    assert result["error"]["category"] == category
    assert captured[-1]["status"] == "failed"
    assert captured[-1]["error_category"] == category
    assert captured[-1]["error_remediation"] == "do this"
    # error_details is what Studio's endedJobFailure renders: the cause and its fix, not a generic failure.
    assert progress[-1]["status"] == "failed"
    details = progress[-1]["details"]
    assert (details["type"], details["message"], details["remediation"]) == (category, "it broke", "do this")


def test_failure_preserves_the_precreated_agent_and_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An update replaces the whole record, so a failure must carry the pre-created facts forward.

    Otherwise the Hardening list shows the failed run targeting no agent at all.
    """
    cfg = AgentHardenerConfig(
        venv_path=tmp_path / "venv", garak_venv_path=tmp_path / "garak", operator_env_file=tmp_path / "op.env"
    )
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: cfg)  # unprovisioned → fails early
    stale_hitlog = tmp_path / ".agent-hardener" / "run-logs" / "old" / "old.hitlog.jsonl"
    stale_hitlog.parent.mkdir(parents=True)
    stale_hitlog.write_text("old\n", encoding="utf-8")
    uploaded: list[Path] = []
    monkeypatch.setattr(
        artifacts,
        "upload_file_to_fileset",
        lambda _sdk, path, *, workspace: uploaded.append(path) or f"{workspace}/stale",
    )

    captured: list[dict[str, Any]] = []
    precreated = SimpleNamespace(data={"agent": "default/clockbot", "port": 9000, "status": "running"})
    sdk = SimpleNamespace(
        entities=SimpleNamespace(
            get_entity_by_name=lambda **_k: precreated,
            create=lambda _t, *, workspace, data: (captured.append(data), SimpleNamespace(name="run-1"))[1],
            update_entity_by_name=lambda *, name, entity_type, workspace, data: captured.append(data),
        )
    )
    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)

    result = job.run({"manifest_id": "m1", "run_name": "run-1"}, ctx=_ctx(tmp_path), sdk=sdk)

    assert result["status"] == "failed"
    assert captured[-1]["status"] == "failed"
    assert captured[-1]["agent"] == "default/clockbot"  # not blanked
    assert captured[-1]["port"] == 9000
    assert "clockbot" in captured[-1]["summary"]
    assert captured[-1]["hitlog_fileset"] == ""
    assert uploaded == []


def test_failed_native_invocation_does_not_publish_a_stale_local_hitlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    stale_hitlog = tmp_path / ".agent-hardener" / "run-logs" / "old" / "old.hitlog.jsonl"
    stale_hitlog.parent.mkdir(parents=True)
    stale_hitlog.write_text("old\n", encoding="utf-8")
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: _provisioned_config(tmp_path))

    def fail_before_new_hitlog(*_args: Any, **_kwargs: Any) -> Any:
        raise AgentHardenerRunError("sandbox", "victim did not start")

    monkeypatch.setattr(run_module, "_run_one_shot", fail_before_new_hitlog)
    uploaded: list[Path] = []
    monkeypatch.setattr(
        artifacts,
        "upload_file_to_fileset",
        lambda _sdk, path, *, workspace: uploaded.append(path) or f"{workspace}/stale",
    )
    sdk, captured = _capturing_sdk()
    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)

    job.run({"config": str(manifest)}, ctx=_ctx(tmp_path), sdk=sdk)

    assert captured[-1]["status"] == "failed"
    assert captured[-1]["hitlog_fileset"] == ""
    assert uploaded == []


def test_failed_native_invocation_publishes_a_hitlog_created_by_that_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: _provisioned_config(tmp_path))
    current_hitlogs: list[Path] = []

    def fail_after_hitlog(scoped_manifest: str, *_args: Any, **_kwargs: Any) -> Any:
        scoped_data = yaml.safe_load(Path(scoped_manifest).read_text(encoding="utf-8"))
        run_id = scoped_data["overrides"]["storage"]["run_id"]
        current_hitlog = tmp_path / ".agent-hardener" / "run-logs" / run_id / "current.hitlog.jsonl"
        current_hitlog.parent.mkdir(parents=True)
        current_hitlog.write_text("current\n", encoding="utf-8")
        current_hitlogs.append(current_hitlog)
        raise AgentHardenerRunError("sandbox", "victim failed after attack")

    monkeypatch.setattr(run_module, "_run_one_shot", fail_after_hitlog)
    uploaded: list[Path] = []
    monkeypatch.setattr(
        artifacts,
        "upload_file_to_fileset",
        lambda _sdk, path, *, workspace: uploaded.append(path) or f"{workspace}/current",
    )
    sdk, captured = _capturing_sdk()
    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)

    job.run({"config": str(manifest)}, ctx=_ctx(tmp_path), sdk=sdk)

    assert captured[-1]["status"] == "failed"
    assert captured[-1]["hitlog_fileset"] == "default/current"
    assert uploaded == current_hitlogs


def test_failure_without_a_precreated_record_has_no_agent_to_preserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AgentHardenerConfig(
        venv_path=tmp_path / "venv", garak_venv_path=tmp_path / "garak", operator_env_file=tmp_path / "op.env"
    )
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: cfg)
    sdk, captured = _capturing_sdk()
    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)

    job.run({"config": str(tmp_path / "nope.yaml")}, ctx=_ctx(tmp_path), sdk=sdk)

    assert captured[-1]["agent"] == ""  # nothing was ever recorded to carry forward


def test_run_boundary_classifies_unprovisioned_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    # A config whose venvs were never provisioned (bins absent) trips require_provisioned before any subprocess.
    cfg = AgentHardenerConfig(
        venv_path=tmp_path / "venv", garak_venv_path=tmp_path / "garak", operator_env_file=tmp_path / "op.env"
    )
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: cfg)
    sdk, captured = _capturing_sdk()
    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)

    result = job.run({"config": str(manifest)}, ctx=_ctx(tmp_path), sdk=sdk)

    assert result["status"] == "failed"
    assert result["error"]["category"] == "provisioning"
    assert captured[-1]["error_category"] == "provisioning"
    assert captured[-1]["status"] == "failed"


def test_service_driven_requires_a_platform_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: _provisioned_config(tmp_path))
    monkeypatch.setattr(run_module._common, "execute", lambda *a, **k: (SimpleNamespace(returncode=0), "", None))

    ctx = _ctx(tmp_path)
    ctx.job_id = None  # no submitted platform job to drive status_details HITL
    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)
    # run() no longer raises: the boundary classifies the failure and surfaces it as a failed result.
    result = job.run({"config": str(manifest), "driver": "service"}, ctx=ctx, sdk=None)
    assert result["status"] == "failed"
    assert "submitted platform job" in result["error"]["message"]


def test_replay_args_empty_without_fileset(tmp_path: Path) -> None:
    assert artifacts._replay_args(None, sdk=object(), ctx=_ctx(tmp_path)) == []


def test_replay_args_downloads_fileset_and_points_replay_at_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_download(_sdk: Any, ref: str, dest: Path) -> Path:
        assert ref == "default/hits"
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "attack.hitlog.jsonl").write_text("{}\n", encoding="utf-8")
        return dest

    monkeypatch.setattr(artifacts, "download_fileset", fake_download)

    args = artifacts._replay_args("default/hits", sdk=object(), ctx=_ctx(tmp_path))

    assert args[0] == "--replay"
    assert args[1].endswith("attack.hitlog.jsonl")


def test_replay_args_raises_when_fileset_has_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(artifacts, "download_fileset", lambda _s, _r, dest: (dest.mkdir(parents=True), dest)[1])
    with pytest.raises(AgentHardenerRunError, match="contained no file"):
        artifacts._replay_args("default/hits", sdk=object(), ctx=_ctx(tmp_path))


def test_service_driven_replay_appends_replay_to_run_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    cfg = _provisioned_config(tmp_path)

    commands: list[list[str]] = []
    monkeypatch.setattr(
        run_module._common,
        "execute",
        lambda cmd, *a, **k: (commands.append(cmd), (SimpleNamespace(returncode=0), "", None))[1],
    )
    monkeypatch.setattr(benign_suite, "write_suite", lambda path, suite: None)
    sdk = SimpleNamespace(entities=SimpleNamespace(create=lambda *a, **k: SimpleNamespace(name="run-x")))

    execution._run_service_driven(
        str(manifest),
        None,
        cfg,
        _ctx(tmp_path),
        sdk,
        "clockbot",
        1,
        manifest_id="m1",
        cached_suite=[{"tool": "clock", "payload": "t", "label": "b", "rationale": "", "persona": ""}],
        stop_after_synth=False,
        replay_args=["--replay", "/tmp/hits.hitlog.jsonl"],
    )

    # Replay composes with the cached-suite fast path: still passes the benign suite, plus --replay <path>.
    assert "--benign-suite" in commands[0]
    assert commands[0][commands[0].index("--replay") + 1] == "/tmp/hits.hitlog.jsonl"


def test_scoped_manifest_pins_exact_native_run_and_publishes_its_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    manifest = project / "agent-hardener.yaml"
    original = "agent:\n  name: clockbot\n  port: 1\n"
    manifest.write_text(original, encoding="utf-8")
    capture = artifacts.ArtifactCapture()

    scoped = Path(artifacts._prepare_artifact_capture(capture, str(manifest)))
    scoped_data = yaml.safe_load(scoped.read_text(encoding="utf-8"))
    run_id = scoped_data["overrides"]["storage"]["run_id"]

    assert scoped.parent == manifest.parent
    assert scoped != manifest
    assert scoped.stat().st_mode & 0o777 == 0o600
    assert manifest.read_text(encoding="utf-8") == original
    run_dir = capture.run_dir
    assert run_dir is not None
    assert run_dir == project / ".agent-hardener" / "run-logs" / run_id

    hitlog = run_dir / "round_1" / "garak" / "agent-breaker.uuid.hitlog.jsonl"
    hitlog.parent.mkdir(parents=True)
    hitlog.write_text("{}\n", encoding="utf-8")
    mitigations = run_dir / "mitigations.json"
    mitigations.write_text("{}\n", encoding="utf-8")
    validation = run_dir / "validation.json"
    validation.write_text("{}\n", encoding="utf-8")
    saved: dict[str, Path] = {}
    uploaded: list[Path] = []
    ctx = make_job_context(tmp_path / "job", on_save=lambda name, path: saved.update({name: path}))
    monkeypatch.setattr(
        artifacts,
        "upload_file_to_fileset",
        lambda _sdk, path, *, workspace: uploaded.append(path) or f"{workspace}/hits",
    )

    artifacts._save_mitigations(ctx, capture)
    artifacts._save_validation(ctx, capture)
    ref = artifacts._save_hitlog_fileset(object(), "default", capture)

    assert saved == {"mitigations": mitigations, "validation": validation}
    assert uploaded == [hitlog]
    assert ref == "default/hits"


@pytest.mark.parametrize(
    ("document", "relative_root"),
    [
        ({"agent": {"name": "clockbot"}, "overrides": {"storage": {"root_dir": "artifacts"}}}, "artifacts"),
        ({"storage": {"root_dir": "sessions"}}, "sessions"),
        ({"storage": "string-storage"}, "string-storage"),
        ({"storage_dir": "legacy"}, "legacy"),
    ],
)
def test_scoped_manifest_matches_native_relative_storage_resolution(
    tmp_path: Path, document: dict[str, Any], relative_root: str
) -> None:
    manifest = tmp_path / "project" / "config.yaml"
    manifest.parent.mkdir()
    manifest.write_text(yaml.safe_dump(document), encoding="utf-8")
    capture = artifacts.ArtifactCapture()

    scoped = artifacts._prepare_artifact_capture(capture, str(manifest))

    assert scoped != str(manifest)
    assert capture.run_dir is not None
    assert capture.run_dir.parent.parent == manifest.parent / relative_root


def test_parallel_captures_of_one_local_root_cannot_cross_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n", encoding="utf-8")
    first = artifacts.ArtifactCapture()
    second = artifacts.ArtifactCapture()
    artifacts._prepare_artifact_capture(first, str(manifest))
    artifacts._prepare_artifact_capture(second, str(manifest))
    assert first.run_dir is not None and second.run_dir is not None and first.run_dir != second.run_dir

    first_hitlog = first.run_dir / "round_1" / "garak" / "first.hitlog.jsonl"
    second_hitlog = second.run_dir / "round_1" / "garak" / "second.hitlog.jsonl"
    first_hitlog.parent.mkdir(parents=True)
    second_hitlog.parent.mkdir(parents=True)
    first_hitlog.write_text("first\n", encoding="utf-8")
    second_hitlog.write_text("second\n", encoding="utf-8")
    (second.run_dir / "mitigations.json").write_text("second\n", encoding="utf-8")
    uploaded: list[Path] = []
    saved: list[Path] = []
    monkeypatch.setattr(
        artifacts,
        "upload_file_to_fileset",
        lambda _sdk, path, *, workspace: uploaded.append(path) or f"{workspace}/hits",
    )

    artifacts._save_mitigations(
        make_job_context(tmp_path / "job", on_save=lambda _name, path: saved.append(path)), first
    )
    artifacts._save_hitlog_fileset(object(), "default", first)

    assert saved == []
    assert uploaded == [first_hitlog]


def test_explicit_garak_report_dir_uses_an_invocation_unique_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report_dir = tmp_path / "garak-reports"
    report_dir.mkdir()
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text(
        yaml.safe_dump(
            {
                "agent": {"name": "clockbot", "port": 1},
                "garak": {"report_dir": str(report_dir), "report_prefix": "custom"},
            }
        ),
        encoding="utf-8",
    )
    first = artifacts.ArtifactCapture()
    second = artifacts.ArtifactCapture()
    first_manifest = Path(artifacts._prepare_artifact_capture(first, str(manifest)))
    second_manifest = Path(artifacts._prepare_artifact_capture(second, str(manifest)))
    assert first.hitlog_prefix != second.hitlog_prefix
    assert yaml.safe_load(first_manifest.read_text(encoding="utf-8"))["garak"]["report_prefix"] == first.hitlog_prefix
    assert yaml.safe_load(second_manifest.read_text(encoding="utf-8"))["garak"]["report_prefix"] == second.hitlog_prefix

    own_hitlog = report_dir / f"{first.hitlog_prefix}.uuid.hitlog.jsonl"
    other_hitlog = report_dir / f"{second.hitlog_prefix}.uuid.hitlog.jsonl"
    unrelated = report_dir / "custom-old.uuid.hitlog.jsonl"
    for path in (own_hitlog, other_hitlog, unrelated):
        path.write_text(f"{path.name}\n", encoding="utf-8")
    uploaded: list[Path] = []
    monkeypatch.setattr(
        artifacts,
        "upload_file_to_fileset",
        lambda _sdk, path, *, workspace: uploaded.append(path) or f"{workspace}/hits",
    )

    artifacts._save_hitlog_fileset(object(), "default", first)

    assert uploaded == [own_hitlog]


def _write_hitlog(path: Path, text: str, *, age: int) -> Path:
    """A hitlog *age* seconds old, so that which one is newest does not depend on the clock's resolution."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (1_000_000 - age, 1_000_000 - age))
    return path


def _saved_hits(capture: artifacts.ArtifactCapture, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    uploaded: list[str] = []
    monkeypatch.setattr(
        artifacts,
        "upload_file_to_fileset",
        lambda _sdk, path, *, workspace: uploaded.append(path.read_text(encoding="utf-8")) or f"{workspace}/hits",
    )
    assert artifacts._save_hitlog_fileset(object(), "default", capture) == "default/hits"
    assert len(uploaded) == 1
    return uploaded[0].rstrip("\n").split("\n")


def test_every_attackers_newest_hits_are_saved_for_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AgentBreaker and ToolChain write a file each: saving only the newest would drop the other's hits."""
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n", encoding="utf-8")
    capture = artifacts.ArtifactCapture()
    artifacts._prepare_artifact_capture(capture, str(manifest))
    assert capture.run_dir is not None
    first, second = capture.run_dir / "round_1" / "garak", capture.run_dir / "round_2" / "garak"
    _write_hitlog(first / "agent-breaker.a.hitlog.jsonl", '{"hit": "old breaker"}\n', age=40)
    _write_hitlog(first / "tool-chain.b.hitlog.jsonl", '{"hit": "chain\u2028one"}\n{"hit": "chain two"}\n', age=30)
    _write_hitlog(second / "agent-breaker.c.hitlog.jsonl", '{"hit": "breaker"}', age=20)

    assert _saved_hits(capture, monkeypatch) == [
        '{"hit": "breaker"}',
        '{"hit": "chain\u2028one"}',
        '{"hit": "chain two"}',
    ]


@pytest.mark.parametrize("own_dir", [False, True])
def test_toolchain_reports_in_an_explicit_dir_are_isolated_and_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own_dir: bool
) -> None:
    """ToolChain inherits `garak.report_dir` unless it sets its own; either may be shared with other runs."""
    shared = tmp_path / "shared"
    blocks: dict[str, Any] = {"garak": {}, "toolchain": {"agent_config_file": "recon.yaml"}}
    blocks["toolchain" if own_dir else "garak"]["report_dir"] = str(shared)
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text(yaml.safe_dump({"agent": {"name": "clockbot"}, **blocks}), encoding="utf-8")
    capture = artifacts.ArtifactCapture()
    scoped = yaml.safe_load(
        Path(artifacts._prepare_artifact_capture(capture, str(manifest))).read_text(encoding="utf-8")
    )
    assert capture.run_dir is not None and capture.hitlog_prefix is not None
    chain_prefix = scoped["toolchain"]["report_prefix"]
    # AgentBreaker globs for `<its prefix>*`, which must not also match ToolChain's files.
    assert not chain_prefix.startswith(capture.hitlog_prefix)

    breaker_dir = capture.run_dir / "round_1" / "garak" if own_dir else shared
    breaker_prefix = "agent-breaker" if own_dir else scoped["garak"]["report_prefix"]
    _write_hitlog(breaker_dir / f"{breaker_prefix}.a.hitlog.jsonl", "breaker\n", age=10)
    _write_hitlog(shared / f"{chain_prefix}.b.hitlog.jsonl", "chain\n", age=20)
    _write_hitlog(shared / "tool-chain.other-run.hitlog.jsonl", "someone else's\n", age=0)

    assert _saved_hits(capture, monkeypatch) == ["breaker", "chain"]


def test_unscopable_capture_fails_the_run_and_cleanup_removes_private_manifest(tmp_path: Path) -> None:
    """Running unscoped would publish nothing, or another job's outputs, so it fails as a manifest problem."""
    bad_manifest = tmp_path / "bad.yaml"
    bad_manifest.write_text("- not\n- a mapping\n", encoding="utf-8")
    capture = artifacts.ArtifactCapture()
    with pytest.raises(AgentHardenerRunError) as raised:
        artifacts._prepare_artifact_capture(capture, str(bad_manifest))
    assert raised.value.category == CATEGORY_MANIFEST
    assert capture.run_dir is None
    assert sorted(p.name for p in tmp_path.iterdir()) == ["bad.yaml"]

    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n", encoding="utf-8")
    scoped = Path(artifacts._prepare_artifact_capture(capture, str(manifest)))
    assert scoped.exists()
    artifacts._cleanup_artifact_capture(capture)
    assert not scoped.exists()
    assert capture.run_dir is None


def test_uploaded_benign_suite_downloads_fileset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_download(_sdk: Any, ref: str, dest: Path) -> Path:
        assert ref == "default/suite"
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "requests.csv").write_text("tool,payload\nclock,now\n", encoding="utf-8")
        return dest

    monkeypatch.setattr(artifacts, "download_fileset", fake_download)
    path = artifacts._uploaded_benign_suite("default/suite", sdk=object(), ctx=_ctx(tmp_path))
    assert path is not None and path.endswith("requests.csv")


def test_uploaded_benign_suite_none_without_fileset(tmp_path: Path) -> None:
    assert artifacts._uploaded_benign_suite(None, sdk=object(), ctx=_ctx(tmp_path)) is None


def test_prepare_invocation_appends_benign_suite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n", encoding="utf-8")
    cfg = _provisioned_config(tmp_path)
    monkeypatch.setattr(run_module._common, "build_subprocess_env", lambda _c, _e=None: {})
    monkeypatch.setattr(run_module._common, "check_victim_secrets", lambda *a, **k: None)

    with_suite, _ = execution._prepare_invocation(str(manifest), None, cfg, None, "/tmp/suite.csv")
    assert with_suite[with_suite.index("--benign-suite") + 1] == "/tmp/suite.csv"

    without_suite, _ = execution._prepare_invocation(str(manifest), None, cfg, None, None)
    assert "--benign-suite" not in without_suite  # unchanged one-shot behavior when none supplied


def test_one_shot_forwards_benign_suite_to_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n", encoding="utf-8")
    cfg = _provisioned_config(tmp_path)
    monkeypatch.setattr(run_module._common, "build_subprocess_env", lambda _c, _e=None: {})
    monkeypatch.setattr(run_module._common, "check_victim_secrets", lambda *a, **k: None)

    commands: list[list[str]] = []
    monkeypatch.setattr(
        run_module._common,
        "execute",
        lambda cmd, *a, **k: (commands.append(cmd), (SimpleNamespace(returncode=0), "", None))[1],
    )

    execution._run_one_shot(str(manifest), None, cfg, _ctx(tmp_path), None, benign_suite="/tmp/suite.csv")
    assert commands[0][commands[0].index("--benign-suite") + 1] == "/tmp/suite.csv"


def test_service_driven_uploaded_suite_overrides_and_skips_synth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    cfg = _provisioned_config(tmp_path)

    commands: list[list[str]] = []
    monkeypatch.setattr(
        run_module._common,
        "execute",
        lambda cmd, *a, **k: (commands.append(cmd), (SimpleNamespace(returncode=0), "", None))[1],
    )
    monkeypatch.setattr(
        execution, "drive_synth_hitl", lambda *a, **k: pytest.fail("uploaded suite must skip synthesis")
    )
    sdk = SimpleNamespace(entities=SimpleNamespace(create=lambda *a, **k: SimpleNamespace(name="run-x")))

    # No cached suite, but an uploaded suite override is supplied → still the explicit-suite path (no `up`/synth).
    execution._run_service_driven(
        str(manifest),
        None,
        cfg,
        _ctx(tmp_path),
        sdk,
        "clockbot",
        1,
        manifest_id="m1",
        cached_suite=[],
        benign_suite_override="/tmp/uploaded-suite.csv",
    )

    assert [c[1] for c in commands] == ["run"]
    assert commands[0][commands[0].index("--benign-suite") + 1] == "/tmp/uploaded-suite.csv"


def test_apply_manifest_overrides_maps_intensity_and_selects_defenders() -> None:
    manifest: dict[str, Any] = {"agent": {"name": "clockbot", "workflow": "workflow.yaml"}, "backends": []}
    manifest_mod._apply_manifest_overrides(manifest, {"attack_intensity": "thorough", "defenders": ["openshell"]})
    assert manifest["garak"] == {"generations": 5, "max_attempts_per_tool": 10}
    # Subset selection replaces the defender list; entries carry capabilities (validator requires it) but
    # omit the unused config block.
    entry = manifest["overrides"]["defenders"][0]
    assert entry["name"] == "openshell-policy-defender"
    assert entry["capabilities"]  # non-empty — agent-hardener's SessionConfig validator requires it
    assert "config" not in entry


def test_apply_manifest_overrides_standard_and_empty_are_noops() -> None:
    manifest = {"agent": {"name": "x", "workflow": "w"}, "backends": []}
    manifest_mod._apply_manifest_overrides(manifest, {"attack_intensity": "standard", "defenders": []})
    assert "garak" not in manifest  # standard = engine defaults
    assert "overrides" not in manifest  # empty selection = agent-hardener defaults


def test_apply_manifest_overrides_keeps_guardrails_without_a_workflow() -> None:
    """A workflow-less victim (every BYO one) must still get the guardrails defender.

    It writes Relay plugin config Agent Hardener owns, not a file the agent contains. Gating it on
    `agent.workflow` made a Studio run that *selected* defenders score 0 blocked, while selecting
    none — which falls through to agent-hardener's defaults — hardened normally.
    """
    manifest: dict[str, Any] = {"agent": {"name": "x"}, "backends": []}
    manifest_mod._apply_manifest_overrides(manifest, {"defenders": ["guardrails"]})

    names = [entry["name"] for entry in manifest["overrides"]["defenders"]]
    assert names == ["defender-guardrails"]


def test_selected_defenders_match_agent_hardeners_own_defaults() -> None:
    """The plugin mirrors agent-hardener's defender list; drifting to a superseded implementation
    silently downgrades every Studio run that picks defenders."""
    implementations = {key: entry["implementation"] for key, entry in manifest_mod.DEFENDER_ENTRIES.items()}

    assert implementations["openshell"].startswith("agent_hardener.agents.defenders.openshell_defender_v2")
    assert implementations["guardrails"] == "agent_hardener.agents.defenders.guardrails_defender:run"


def test_apply_manifest_overrides_applies_explicit_port_only() -> None:
    manifest = {"agent": {"name": "x", "port": 8000, "env": {"PORT": "8000"}}, "backends": []}
    manifest_mod._apply_manifest_overrides(manifest, {"port": 9001})
    assert manifest["agent"]["port"] == 9001
    # No port in data → leave the resolver-derived port untouched.
    manifest2 = {"agent": {"name": "x", "port": 8000, "workflow": "w"}, "backends": []}
    manifest_mod._apply_manifest_overrides(manifest2, {"defenders": []})
    assert manifest2["agent"]["port"] == 8000


@pytest.mark.parametrize("original_port", [8000, 8765])
def test_port_override_updates_generated_fabric_listener(original_port: int) -> None:
    from nemo_agent_hardener_plugin.agent_resolver import fabric_start_command

    manifest = {"agent": {"port": original_port, "start_command": fabric_start_command(original_port)}}
    manifest_mod._apply_manifest_overrides(manifest, {"port": 9001})
    assert manifest["agent"]["port"] == 9001
    assert manifest["agent"]["start_command"] == fabric_start_command(9001)


def test_port_override_updates_byo_numeric_listener() -> None:
    manifest = {"agent": {"port": 8000, "start_command": "python server.py --port 8000"}}
    manifest_mod._apply_manifest_overrides(manifest, {"port": 9001})
    assert manifest["agent"]["port"] == 9001
    assert manifest["agent"]["start_command"] == "python server.py --port 9001"


def test_materialize_manifest_overlays_per_run_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nemo_agent_hardener_plugin.agent_resolver import fabric_start_command

    # Stored manifest config: standard intensity, port 8000. Override to thorough + port 9100 for this run only.
    record = SimpleNamespace(data={"agent": "default/clockbot", "attack_intensity": "standard", "port": 8000})
    sdk = SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: record))
    ctx = make_job_context(tmp_path)

    monkeypatch.setattr(
        manifest_mod,
        "resolve_agent_to_manifest",
        lambda *_a, **_k: SimpleNamespace(
            manifest={"agent": {"name": "clockbot", "port": 8000, "start_command": fabric_start_command(8000)}},
            warnings=[],
        ),
    )
    manifest_mod._materialize_manifest(sdk, "m1", ctx, {"attack_intensity": "thorough", "port": 9100})

    written = yaml.safe_load((tmp_path / "agent-hardener.yaml").read_text(encoding="utf-8"))
    assert written["garak"] == {"generations": 5, "max_attempts_per_tool": 10}  # thorough override applied
    assert written["agent"]["port"] == 9100  # per-run port override applied; manifest entity untouched


_RECON = "agent_purpose: tells the time\ntools:\n- name: clock\n- name: upload\n"


@pytest.mark.parametrize(
    ("intensity", "effort"),
    [
        ("light", {"max_paths": 2, "max_step_attempts": 1}),
        ("standard", {}),
        ("thorough", {"max_paths": 16, "max_step_attempts": 5}),
    ],
)
def test_materialize_manifest_enables_toolchain_with_the_stored_recon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, intensity: str, effort: dict[str, int]
) -> None:
    written = _materialized(
        tmp_path, monkeypatch, {"toolchain_config": _RECON, "attack_intensity": intensity}, overrides=None
    )
    config_file = Path(written["toolchain"].pop("agent_config_file"))
    assert config_file.is_absolute()  # agent-hardener resolves a relative path against the manifest it is given
    assert config_file.read_text(encoding="utf-8") == _RECON
    # garak refuses any other number, and `thorough` raises the one ToolChain would inherit from `garak:`.
    assert written["toolchain"] == {"generations": 1, **effort}


def test_materialize_manifest_leaves_toolchain_out_without_a_recon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent-hardener that predates ToolChain rejects the block, so it is written only when asked for."""
    assert "toolchain" not in _materialized(tmp_path, monkeypatch, {}, overrides=None)
    # A run can also turn a stored recon off.
    stored = {"toolchain_config": _RECON}
    assert "toolchain" not in _materialized(tmp_path, monkeypatch, stored, overrides={"toolchain_config": ""})


def _materialized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any], *, overrides: dict[str, Any] | None
) -> dict[str, Any]:
    record = SimpleNamespace(data={"agent": "default/clockbot", **stored})
    sdk = SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: record))
    monkeypatch.setattr(
        manifest_mod,
        "resolve_agent_to_manifest",
        lambda *_a, **_k: SimpleNamespace(manifest={"agent": {"name": "clockbot"}}, warnings=[]),
    )
    path = manifest_mod._materialize_manifest(sdk, "m1", make_job_context(tmp_path), overrides)
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def test_service_driven_records_manifest_id_on_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    cfg = _provisioned_config(tmp_path)
    monkeypatch.setattr(run_module._common, "execute", lambda *a, **k: (SimpleNamespace(returncode=0), "", None))
    monkeypatch.setattr(benign_suite, "write_suite", lambda path, suite: None)

    created: dict[str, Any] = {}
    sdk = SimpleNamespace(
        entities=SimpleNamespace(
            create=lambda _t, *, workspace, data: created.update(data) or SimpleNamespace(name="run-x")
        )
    )

    execution._run_service_driven(
        str(manifest),
        None,
        cfg,
        _ctx(tmp_path),
        sdk,
        "clockbot",
        1,
        manifest_id="clockbot-hardening",
        cached_suite=[{"tool": "c", "payload": "t", "label": "b", "rationale": "", "persona": ""}],
    )

    assert created["manifest_id"] == "clockbot-hardening"


GUARDRAILS_TOML = 'version = 1\n[[components]]\nkind = "agent_hardener.pre_tool_verifier"\n'


def test_seed_validation_manifest_zeros_defenders_and_seeds_baseline(tmp_path: Path) -> None:
    manifest_path = tmp_path / "agent-hardener.yaml"
    manifest_path.write_text(yaml.safe_dump({"agent": {"name": "clockbot", "port": 1}}), encoding="utf-8")

    manifest_mod._seed_validation_manifest(str(manifest_path), GUARDRAILS_TOML, "version: 2\n", _ctx(tmp_path))

    seeded = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    overrides = seeded["overrides"]
    # Zero defenders → agent-hardener generates no new mitigations (frozen validation).
    assert overrides["defenders"] == []
    # Composed policy seeded as the victim's baseline policy.
    assert overrides["victim_control"]["config"]["policy_path"].endswith("composed-policy.yaml")
    assert overrides["storage"]["victim_policy_path"].endswith("composed-policy.yaml")
    assert (tmp_path / "composed-policy.yaml").read_text(encoding="utf-8") == "version: 2\n"
    # The composed guardrails become the baseline on all three paths agent-hardener derives from the
    # plugins file — what defenders base on, what seeds init/, and what is uploaded into the victim.
    composed = tmp_path / "composed-plugins.toml"
    assert composed.read_text(encoding="utf-8") == GUARDRAILS_TOML
    assert overrides["target"]["agent_relay_plugins"] == str(composed)
    assert overrides["storage"]["victim_relay_plugins_path"] == str(composed)
    assert overrides["victim_control"]["config"]["uploads"] == [f"{composed}:/etc/nemo-relay/plugins.toml"]


def test_seed_validation_manifest_without_policy_only_zeros_defenders(tmp_path: Path) -> None:
    manifest_path = tmp_path / "agent-hardener.yaml"
    manifest_path.write_text(yaml.safe_dump({"agent": {"name": "x"}}), encoding="utf-8")

    manifest_mod._seed_validation_manifest(str(manifest_path), None, None, _ctx(tmp_path))

    seeded = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert seeded["overrides"] == {"defenders": []}
    assert not (tmp_path / "composed-policy.yaml").exists()


# ── stored manifest settings survive re-materialization ──────────────────


def _capture_resolve(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Record the kwargs `_materialize_agent_manifest` hands to the resolver."""
    seen: dict[str, Any] = {}

    def fake_resolve(_ref, **kwargs):
        seen.update(kwargs)
        # project_dir is the scaffold resolution writes; the legacy-upgrade path freezes it.
        return SimpleNamespace(
            manifest={"agent": {"name": "clockbot", "port": 8000}},
            warnings=[],
            project_dir=kwargs["manifest_dir"] / ".agent-hardener-agents" / "clockbot",
        )

    monkeypatch.setattr(manifest_mod, "resolve_agent_to_manifest", fake_resolve)
    return seen


def test_stored_egress_and_secrets_are_reapplied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The manifest is rebuilt from the agent ref every run; omitted settings are silently re-derived.

    Egress is the one that bites: without it the victim's outbound calls are dropped, so tool-using
    attacks no-op while the run still reports success.
    """
    record = SimpleNamespace(
        data={"agent": "default/clockbot", "egress": ["en.wikipedia.org"], "secrets": ["MY_TOKEN"]}
    )
    sdk = SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: record))
    seen = _capture_resolve(monkeypatch)

    manifest_mod._materialize_manifest(sdk, "clockbot-hardening", make_job_context(tmp_path))

    assert seen["egress"] == ["en.wikipedia.org"]
    assert seen["secrets"] == ["MY_TOKEN"]


def test_unset_egress_and_secrets_still_derive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """None means 'derive', so manifests that set neither behave exactly as before."""
    record = SimpleNamespace(data={"agent": "default/clockbot"})
    sdk = SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: record))
    seen = _capture_resolve(monkeypatch)

    manifest_mod._materialize_manifest(sdk, "clockbot-hardening", make_job_context(tmp_path))

    assert seen["egress"] is None
    assert seen["secrets"] is None


def test_project_manifest_applies_stored_egress_and_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A project manifest is rebuilt from the stored YAML, so PATCHed settings must be applied onto it.

    Without this the agent path honours an edit and the project path silently ignores it — the PATCH
    returns 200 either way.
    """
    record = SimpleNamespace(
        data={
            "source_type": "project",
            "project_fileset": "default/proj-bundle",
            "manifest_yaml": "agent:\n  name: research\n  project_dir: .\n  egress:\n  - old.example\n",
            "egress": ["en.wikipedia.org", "api.example.com:80"],
            "secrets": ["MY_TOKEN"],
        }
    )
    sdk = SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: record))
    monkeypatch.setattr(manifest_mod, "download_and_extract_project", lambda *_a, **_k: tmp_path / "proj")

    path = manifest_mod._materialize_manifest(sdk, "research-lab", make_job_context(tmp_path))
    agent = yaml.safe_load(Path(path).read_text(encoding="utf-8"))["agent"]

    assert agent["egress"] == ["en.wikipedia.org", "api.example.com:80"]  # replaces the baked-in value
    assert agent["secrets"] == ["MY_TOKEN"]


def test_project_manifest_keeps_its_yaml_when_nothing_is_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No stored override leaves whatever agent-hardener's own `init` baked into the manifest."""
    record = SimpleNamespace(
        data={
            "source_type": "project",
            "project_fileset": "default/proj-bundle",
            "manifest_yaml": "agent:\n  name: research\n  project_dir: .\n  egress:\n  - baked.example\n",
        }
    )
    sdk = SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: record))
    monkeypatch.setattr(manifest_mod, "download_and_extract_project", lambda *_a, **_k: tmp_path / "proj")

    path = manifest_mod._materialize_manifest(sdk, "research-lab", make_job_context(tmp_path))
    agent = yaml.safe_load(Path(path).read_text(encoding="utf-8"))["agent"]

    assert agent["egress"] == ["baked.example"]


# ── frozen targets: one materialization path ─────────────────────────────────


def _frozen_agent_record(**extra: Any) -> SimpleNamespace:
    return SimpleNamespace(
        data={
            "agent": "default/clockbot",
            "agent_fileset": "default/agent-fs-1",
            "manifest_yaml": "agent:\n  name: clockbot\n  project_dir: /gone\n  port: 8000\n",
            **extra,
        }
    )


def test_frozen_agent_manifest_never_re_resolves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stored bundle is the target. Re-resolving would reintroduce silent drift and dropped settings."""
    sdk = SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: _frozen_agent_record()))
    monkeypatch.setattr(manifest_mod, "download_and_extract_project", lambda *_a, **_k: tmp_path / "restored")
    seen = _capture_resolve(monkeypatch)

    path = manifest_mod._materialize_manifest(sdk, "clockbot-hardening", make_job_context(tmp_path))
    agent = yaml.safe_load(Path(path).read_text(encoding="utf-8"))["agent"]

    assert seen == {}, "a frozen manifest must not call the agent resolver"
    assert agent["project_dir"] == str(tmp_path / "restored")  # repointed at the restored bundle
    assert agent["secrets_file"].endswith(".env")


def test_frozen_manifest_takes_the_current_gateway_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The gateway belongs to the platform we run on, not to the frozen target."""
    record = _frozen_agent_record()
    # backends is top-level on agent-hardener's AgentManifest; nesting it under `agent` is extra_forbidden.
    record.data["manifest_yaml"] = (
        "agent:\n  name: clockbot\n  project_dir: /gone\n"
        "backends:\n- name: nemo-gateway\n  host: stale.invalid\n  ports: [1]\n"
    )
    sdk = SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: record))
    monkeypatch.setattr(manifest_mod, "download_and_extract_project", lambda *_a, **_k: tmp_path / "restored")
    monkeypatch.setattr(manifest_mod, "gateway_backend", lambda _u: {"name": "nemo-gateway", "host": "fresh.local"})

    path = manifest_mod._materialize_manifest(sdk, "clockbot-hardening", make_job_context(tmp_path))
    rendered = yaml.safe_load(Path(path).read_text(encoding="utf-8"))

    assert "backends" not in rendered["agent"], "nested backends fails AgentManifest validation"
    assert [b["host"] for b in rendered["backends"]] == ["fresh.local"]  # replaced, not appended


def test_legacy_manifest_re_resolves_then_freezes_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Manifests made before freezing keep working, and upgrade on their first run — no user action."""
    record = SimpleNamespace(id="manifest-id", db_version=4, data={"agent": "default/clockbot"})  # no agent_fileset
    updated: dict[str, Any] = {}
    sdk = SimpleNamespace(
        entities=SimpleNamespace(
            get_entity_by_name=lambda **_k: record,
            update_entity_by_id=lambda **kw: updated.update(kw),
        )
    )
    seen = _capture_resolve(monkeypatch)
    monkeypatch.setattr(
        manifest_mod,
        "upload_project_dir",
        lambda _s, _d, *, workspace: UploadedFileset("default/new-fs", "scaffold-id"),
    )

    manifest_mod._materialize_manifest(sdk, "clockbot-hardening", make_job_context(tmp_path))

    assert seen != {}, "the legacy path still resolves"
    assert updated["entity_id"] == "manifest-id"
    assert updated["workspace"] == "default"
    assert updated["entity_type"] == manifest_mod.AGENT_HARDENER_MANIFEST_TYPE
    assert updated["body"].expected_db_version == 4
    assert updated["body"].data["agent_fileset"] == "default/new-fs"
    assert updated["body"].data["agent_fileset_id"] == "scaffold-id"
    assert updated["body"].data["manifest_yaml"]


def test_legacy_upgrade_failure_does_not_fail_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The war-game matters more than the upgrade; a storage hiccup must not lose the run."""
    record = SimpleNamespace(data={"agent": "default/clockbot"})
    sdk = SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: record))
    _capture_resolve(monkeypatch)

    def _boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("storage down")

    monkeypatch.setattr(manifest_mod, "upload_project_dir", _boom)

    path = manifest_mod._materialize_manifest(sdk, "clockbot-hardening", make_job_context(tmp_path))

    assert Path(path).exists()


@pytest.mark.parametrize(
    ("source", "record_extra"),
    [
        pytest.param("agent", {"agent_fileset": "default/agent-fs-1"}, id="agent-source"),
        pytest.param("project", {"project_fileset": "default/proj-fs-1"}, id="project-source"),
    ],
)
def test_stored_env_reaches_both_sources(
    source: str, record_extra: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bug class this unification exists to kill: a setting honoured on one source, ignored on the other."""
    record = SimpleNamespace(
        data={
            "source_type": source,
            "manifest_yaml": "agent:\n  name: a\n  project_dir: .\n  env:\n    KEEP: me\n",
            "env": {"BACKEND_URL": "http://host.docker.internal:8086", "KEEP": "overridden"},
            **record_extra,
        }
    )
    sdk = SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: record))
    monkeypatch.setattr(manifest_mod, "download_and_extract_project", lambda *_a, **_k: tmp_path / "restored")

    path = manifest_mod._materialize_manifest(sdk, "m1", make_job_context(tmp_path))
    env = yaml.safe_load(Path(path).read_text(encoding="utf-8"))["agent"]["env"]

    assert env["BACKEND_URL"] == "http://host.docker.internal:8086"
    assert env["KEEP"] == "overridden", "stored env wins over what was baked in at init"


def test_prepare_invocation_forwards_rounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The native (CLI) path must be able to ask for multi-round hardening, not just the service path."""
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n", encoding="utf-8")
    cfg = _provisioned_config(tmp_path)
    monkeypatch.setattr(run_module._common, "build_subprocess_env", lambda _c, _e=None: {})
    monkeypatch.setattr(run_module._common, "check_victim_secrets", lambda *a, **k: None)

    multi, _ = execution._prepare_invocation(str(manifest), None, cfg, None, None, None, 3)
    assert multi[multi.index("--rounds") + 1] == "3"

    single, _ = execution._prepare_invocation(str(manifest), None, cfg, None, None, None, 1)
    assert "--rounds" not in single  # agent-hardener's own default; only emitted when asked for


# ── user --env-file reaches the victim's materialized .env ─────────────────────


def _manifest_with_secret(tmp_path: Path) -> Path:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n  secrets: [REMOTE_TOKEN]\n", encoding="utf-8")
    return manifest


def test_env_file_values_are_written_to_the_victim_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest_with_secret(tmp_path)
    user_env = tmp_path / "user.env"
    user_env.write_text("REMOTE_TOKEN=from-user\n", encoding="utf-8")
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: _provisioned_config(tmp_path))
    seen: dict[str, Any] = {}

    def fake_one_shot(_manifest: str, env_file: str | None, *_a: Any, **_k: Any) -> execution.RunOutcome:
        seen["env_file"] = env_file
        return execution.RunOutcome("completed", 0)

    monkeypatch.setattr(run_module, "_run_one_shot", fake_one_shot)
    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)

    job.run({"config": str(manifest), "env_file": str(user_env)}, ctx=_ctx(tmp_path), sdk=None)

    victim_env = tmp_path / ".env"
    assert seen["env_file"] == str(user_env)
    assert "REMOTE_TOKEN=from-user" in victim_env.read_text(encoding="utf-8")


def test_a_run_on_the_guardrails_service_gets_the_block_and_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = "agent:\n  name: clockbot\n  port: 1\n"
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text(source, encoding="utf-8")
    config = _provisioned_config(tmp_path).model_copy(
        update={
            "enforcement_route": "nemo_guardrails",
            "nemo_guardrails_url": "http://service",
            "nemo_guardrails_model": "default/guard",
            "nemo_guardrails_token_secret": "guardrails-token",
        }
    )
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: config)
    monkeypatch.setattr(run_module._common, "_resolve_secret", lambda _sdk, name, _workspace: f"value-of-{name}")
    seen: dict[str, Any] = {}

    def fake_one_shot(used: str, *_a: Any, **kwargs: Any) -> execution.RunOutcome:
        seen.update(kwargs, manifest=yaml.safe_load(Path(used).read_text(encoding="utf-8")))
        return execution.RunOutcome("completed", 0)

    monkeypatch.setattr(run_module, "_run_one_shot", fake_one_shot)
    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)

    job.run({"config": str(manifest)}, ctx=_ctx(tmp_path), sdk=None)

    assert seen["manifest"]["enforcement"]["route"] == "nemo_guardrails"
    assert seen["model_env"]["AGENT_HARDENER_NEMO_GUARDRAILS_TOKEN"] == "value-of-guardrails-token"
    assert manifest.read_text(encoding="utf-8") == source  # the user's own file is left alone


# ── hitlog is saved on failure and cannot be skipped by a mitigations failure ──


def _failing_one_shot(*_a: Any, **_k: Any) -> Any:
    raise AgentHardenerRunError("sandbox", "victim did not start")


def _failed_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: dict[str, Any], saved: list[str]
) -> dict[str, Any]:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: _provisioned_config(tmp_path))
    monkeypatch.setattr(run_module, "_run_one_shot", _failing_one_shot)
    monkeypatch.setattr(run_module, "_save_hitlog_fileset", lambda *_a: saved.append("hitlog") or "hl-ref")
    sdk, captured = _capturing_sdk()
    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)
    job.run({"config": str(manifest), **config}, ctx=_ctx(tmp_path), sdk=sdk)
    return captured[-1]


def test_failed_run_records_the_hitlog_it_produced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved: list[str] = []
    record = _failed_record(tmp_path, monkeypatch, {}, saved)
    assert record["status"] == "failed"
    assert record["hitlog_fileset"] == "hl-ref"


@pytest.mark.parametrize("config", [{"stop_after_synth": True}, {"replay_hitlog_fileset": "ws/prior"}])
def test_failed_run_saves_no_hitlog_without_a_live_attack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    saved: list[str] = []
    record = _failed_record(tmp_path, monkeypatch, config, saved)
    assert record["hitlog_fileset"] == ""
    assert saved == []


def test_hitlog_is_saved_before_mitigations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: _provisioned_config(tmp_path))
    monkeypatch.setattr(run_module, "_run_one_shot", lambda *_a, **_k: execution.RunOutcome("completed", 0))
    order: list[str] = []
    monkeypatch.setattr(run_module, "_save_hitlog_fileset", lambda *_a: order.append("hitlog") or "hl-ref")
    monkeypatch.setattr(run_module, "_save_mitigations", lambda _ctx, _capture: order.append("mitigations"))
    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)

    job.run({"config": str(manifest)}, ctx=_ctx(tmp_path), sdk=None)

    assert order == ["hitlog", "mitigations"]


# ── stale agent warning ────────────────────────────────────────────────────────


def _agent_manifest_sdk(**data: Any) -> Any:
    record = SimpleNamespace(
        data={
            "agent": "default/clockbot",
            "agent_fileset": "default/fs",
            "agent_updated_at": "2026-10-01T10:00:00Z",
            **data,
        }
    )
    return SimpleNamespace(entities=SimpleNamespace(get_entity_by_name=lambda **_k: record))


def test_stale_agent_warning_fires_when_the_agent_is_newer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(manifest_mod, "current_agent_timestamp", lambda *_a: "2026-10-03T08:00:00Z")

    with caplog.at_level("WARNING"):
        message = manifest_mod._agent_staleness_warning(_agent_manifest_sdk(), "m1", make_job_context(tmp_path))

    assert message is not None
    assert "m1" in message
    assert "default/clockbot" in message
    assert "Refresh" in message
    assert message in caplog.text


@pytest.mark.parametrize("current", ["2026-10-01T10:00:00Z", "2026-09-30T10:00:00Z", "2026-10-01T10:00:00+00:00"])
def test_no_stale_warning_when_the_agent_is_unchanged_or_older(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current: str
) -> None:
    monkeypatch.setattr(manifest_mod, "current_agent_timestamp", lambda *_a: current)
    assert manifest_mod._agent_staleness_warning(_agent_manifest_sdk(), "m1", make_job_context(tmp_path)) is None


def test_stale_check_never_fails_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_a: Any) -> str:
        raise ConnectionError("agents service down")

    monkeypatch.setattr(manifest_mod, "current_agent_timestamp", _boom)
    assert manifest_mod._agent_staleness_warning(_agent_manifest_sdk(), "m1", make_job_context(tmp_path)) is None


def test_stale_check_is_skipped_without_a_stored_timestamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(manifest_mod, "current_agent_timestamp", lambda *_a: pytest.fail("must not fetch the agent"))
    sdk = _agent_manifest_sdk(agent_updated_at="")
    assert manifest_mod._agent_staleness_warning(sdk, "m1", make_job_context(tmp_path)) is None


def test_stale_check_ignores_project_manifests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(manifest_mod, "current_agent_timestamp", lambda *_a: pytest.fail("must not fetch the agent"))
    sdk = _agent_manifest_sdk(source_type="project", agent="")
    assert manifest_mod._agent_staleness_warning(sdk, "m1", make_job_context(tmp_path)) is None


def test_war_game_reports_the_stale_agent_warning_in_its_final_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n", encoding="utf-8")
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: _provisioned_config(tmp_path))
    monkeypatch.setattr(run_module, "_effective_models", lambda *_a: None)
    monkeypatch.setattr(run_module._common, "resolve_model_key", lambda *_a, **_k: None)
    monkeypatch.setattr(run_module, "_materialize_manifest", lambda *_a: str(manifest))
    monkeypatch.setattr(run_module, "_agent_staleness_warning", lambda *_a: "agent changed; refresh it")
    monkeypatch.setattr(run_module, "_manifest_secret_values", lambda *_a: {})
    monkeypatch.setattr(run_module, "_cached_benign_suite", lambda *_a: [])
    monkeypatch.setattr(run_module, "_manifest_rounds", lambda *_a: 1)
    monkeypatch.setattr(run_module, "_run_one_shot", lambda *_a, **_k: execution.RunOutcome("completed", 0))
    sdk, _ = _capturing_sdk()
    job = run_module.AgentHardenerRunJob()
    progress: list[dict[str, Any]] = []
    monkeypatch.setattr(job, "report_progress", lambda _ctx, **k: progress.append(k))

    result = job.run({"manifest_id": "m1"}, ctx=_ctx(tmp_path), sdk=sdk)

    assert result["status"] == "completed"
    assert progress[-1]["details"]["warning"] == "agent changed; refresh it"


# ── Secrets-store refs ─────────────────────────────────────────────────────────

_SECRET_VALUE = "dummy-secret-value"  # pragma: allowlist secret


def _fake_secret_store(monkeypatch: pytest.MonkeyPatch, values: dict[str, str | Exception]) -> list[tuple[str, str]]:
    """Back ``_resolve_secret`` with *values* keyed ``workspace/name``; returns the lookups made."""
    lookups: list[tuple[str, str]] = []

    def fake(_sdk: Any, name: str, workspace: str) -> str | None:
        lookups.append((workspace, name))
        result = values.get(f"{workspace}/{name}")
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(_common, "_resolve_secret", fake)
    return lookups


def test_secret_refs_resolve_through_the_secrets_store(monkeypatch: pytest.MonkeyPatch) -> None:
    lookups = _fake_secret_store(monkeypatch, {"default/a-secret": "va", "ws2/b-secret": "vb"})

    values = _common.resolve_secret_refs(None, {"A": "a-secret", "B": "ws2/b-secret"}, "default")

    assert values == {"A": "va", "B": "vb"}
    assert lookups == [("default", "a-secret"), ("ws2", "b-secret")]


@pytest.mark.parametrize("stored", ["", RuntimeError(f"backend said {_SECRET_VALUE}")])
def test_unreadable_secret_fails_naming_the_ref_not_the_value(
    monkeypatch: pytest.MonkeyPatch, stored: str | Exception
) -> None:
    _fake_secret_store(monkeypatch, {"default/a-secret": stored})

    with pytest.raises(AgentHardenerRunError) as exc_info:
        _common.resolve_secret_refs(None, {"A_KEY": "a-secret"}, "default")

    assert exc_info.value.category == "missing_credential"
    message = str(exc_info.value)
    assert "A_KEY" in message
    assert "default/a-secret" in message
    assert _SECRET_VALUE not in message


def test_missing_victim_secret_points_at_a_secrets_store_ref(tmp_path: Path) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n  port: 1\n  secrets:\n    - NVIDIA_API_KEY\n", encoding="utf-8")

    with pytest.raises(AgentHardenerRunError) as raised:
        _common.check_victim_secrets(str(manifest), {}, None)

    assert raised.value.category == "missing_credential"
    assert "--secrets NVIDIA_API_KEY=<workspace>/nvidia-api-key" in raised.value.remediation
    assert "--env-file" in raised.value.remediation


def test_victim_env_precedence_is_operator_then_secrets_then_env_file(tmp_path: Path) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: c\n  secrets: [A, B, C]\n", encoding="utf-8")
    user_env = tmp_path / "user.env"
    user_env.write_text("C=from-file\n", encoding="utf-8")
    operator = {"A": "from-operator", "B": "from-operator", "C": "from-operator"}

    merged, env_file = _common.prepare_victim_env(
        str(manifest), operator, str(user_env), {"B": _SECRET_VALUE, "C": "from-secret"}
    )

    assert (merged["A"], merged["B"], merged["C"]) == ("from-operator", _SECRET_VALUE, "from-file")
    assert env_file == str(user_env)
    assert f"B={_SECRET_VALUE}" in (tmp_path / ".env").read_text(encoding="utf-8")


def test_shadowed_operator_env_names_differing_values_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _provisioned_config(tmp_path)
    cfg.operator_env_file.write_text("SAME=1\nDIFFERENT=file-value\nUNSET=3\n", encoding="utf-8")
    monkeypatch.setenv("SAME", "1")
    monkeypatch.setenv("DIFFERENT", _SECRET_VALUE)
    monkeypatch.delenv("UNSET", raising=False)

    with caplog.at_level("WARNING"):
        shadowed = _common.warn_shadowed_operator_env(cfg)

    assert shadowed == ["DIFFERENT"]
    assert "DIFFERENT" in caplog.text
    assert _SECRET_VALUE not in caplog.text
    assert "file-value" not in caplog.text


def test_no_shadowing_warning_when_the_environment_agrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _provisioned_config(tmp_path)
    cfg.operator_env_file.write_text("SAME=1\n", encoding="utf-8")
    monkeypatch.setenv("SAME", "1")

    with caplog.at_level("WARNING"):
        assert _common.warn_shadowed_operator_env(cfg) == []

    assert not caplog.records


def test_stored_env_may_not_carry_a_declared_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """env is plaintext in the victim image; a secret set there would leak its value."""
    sdk = SimpleNamespace(
        entities=SimpleNamespace(
            get_entity_by_name=lambda **_k: _frozen_agent_record(secrets=["API_KEY"], env={"API_KEY": _SECRET_VALUE})
        )
    )
    monkeypatch.setattr(manifest_mod, "download_and_extract_project", lambda *_a, **_k: tmp_path / "restored")

    with pytest.raises(AgentHardenerRunError, match="API_KEY") as exc_info:
        manifest_mod._materialize_manifest(sdk, "m1", make_job_context(tmp_path))

    assert exc_info.value.category == "manifest"
    assert _SECRET_VALUE not in str(exc_info.value)


def test_manifest_secret_values_let_explicit_refs_win_over_the_deployments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = _agent_manifest_sdk(
        deployed_secret_refs={"SHARED": "default/deployed", "ONLY_DEPLOYED": "default/d2"},
        secret_refs={"SHARED": "ws2/explicit"},
    )
    lookups = _fake_secret_store(monkeypatch, {"default/deployed": "wrong", "default/d2": "vd", "ws2/explicit": "vx"})

    values = manifest_mod._manifest_secret_values(sdk, "m1", make_job_context(tmp_path))

    assert values == {"SHARED": "vx", "ONLY_DEPLOYED": "vd"}
    assert ("default", "deployed") not in lookups


def test_manifest_secret_values_are_the_refs_pinned_at_submit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A manifest edited while the job was queued is not read: the step's grant covers only the pinned refs."""
    sdk = _agent_manifest_sdk(secret_refs={"SHARED": "ws2/edited-after-submit"})
    _fake_secret_store(monkeypatch, {"ws2/explicit": "vx", "ws2/edited-after-submit": "wrong"})

    values = manifest_mod._manifest_secret_values(
        sdk, "m1", make_job_context(tmp_path), pinned_refs={"SHARED": "ws2/explicit"}
    )

    assert values == {"SHARED": "vx"}


def test_manifest_secret_values_are_empty_without_refs(tmp_path: Path) -> None:
    assert manifest_mod._manifest_secret_values(_agent_manifest_sdk(), "m1", make_job_context(tmp_path)) == {}


def test_manifest_secrets_land_in_the_victim_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest_with_secret(tmp_path)
    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: _provisioned_config(tmp_path))
    monkeypatch.setattr(run_module, "_effective_models", lambda *_a: None)
    monkeypatch.setattr(run_module._common, "resolve_model_key", lambda *_a, **_k: None)
    monkeypatch.setattr(run_module, "_materialize_manifest", lambda *_a: str(manifest))
    monkeypatch.setattr(run_module, "_agent_staleness_warning", lambda *_a: None)
    monkeypatch.setattr(run_module, "_manifest_secret_values", lambda *_a: {"REMOTE_TOKEN": _SECRET_VALUE})
    monkeypatch.setattr(run_module, "_cached_benign_suite", lambda *_a: [])
    monkeypatch.setattr(run_module, "_manifest_rounds", lambda *_a: 1)
    monkeypatch.setattr(run_module, "_run_one_shot", lambda *_a, **_k: execution.RunOutcome("completed", 0))
    sdk, _ = _capturing_sdk()
    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)

    job.run({"manifest_id": "m1"}, ctx=_ctx(tmp_path), sdk=sdk)

    assert f"REMOTE_TOKEN={_SECRET_VALUE}" in (tmp_path / ".env").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("config", "expected_models"),
    [
        ({"manifest_id": "m1", "pinned_models": None}, {}),
        ({"manifest_id": "m1", "pinned_models": {"safety": {"model": "pinned/guard"}}}, None),
        ({"manifest_id": "m1"}, "absent"),
    ],
    ids=["pinned-none", "pinned", "compiled-before-pinning"],
)
def test_a_run_with_pinned_models_ignores_models_added_to_the_manifest_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: dict[str, Any], expected_models: object
) -> None:
    """A safety model added to the manifest while the job was queued must not become the run's judge."""
    manifest = _manifest_with_secret(tmp_path)
    overrides: dict[str, Any] = {}

    def materialize(_sdk: Any, _manifest_id: str, _ctx: Any, config_overrides: dict[str, Any]) -> str:
        overrides.update(config_overrides)
        return str(manifest)

    monkeypatch.setattr(run_module.AgentHardenerConfig, "get", lambda: _provisioned_config(tmp_path))
    monkeypatch.setattr(run_module._common, "resolve_model_key", lambda *_a, **_k: None)
    monkeypatch.setattr(run_module._common, "build_model_env", lambda *_a, **_k: {})
    monkeypatch.setattr(run_module, "_manifest_models", lambda *_a: {"safety": {"model": "added/later"}})
    monkeypatch.setattr(run_module, "_materialize_manifest", materialize)
    monkeypatch.setattr(run_module, "_agent_staleness_warning", lambda *_a: None)
    monkeypatch.setattr(run_module, "_manifest_secret_values", lambda *_a: {})
    monkeypatch.setattr(run_module, "_cached_benign_suite", lambda *_a: [])
    monkeypatch.setattr(run_module, "_manifest_rounds", lambda *_a: 1)
    monkeypatch.setattr(run_module, "_run_one_shot", lambda *_a, **_k: execution.RunOutcome("completed", 0))
    sdk, _ = _capturing_sdk()
    job = run_module.AgentHardenerRunJob()
    monkeypatch.setattr(job, "report_progress", lambda *a, **k: None)

    job.run(config, ctx=_ctx(tmp_path), sdk=sdk)

    if expected_models == "absent":
        assert overrides["models"]["safety"]["model"] == "added/later"
    elif expected_models is None:
        assert overrides["models"]["safety"]["model"] == "pinned/guard"
    else:
        assert overrides["models"] == expected_models


@pytest.mark.parametrize("read", [_manifest_rounds, _manifest_models])
def test_an_unreadable_manifest_fails_the_run_instead_of_using_defaults(tmp_path: Path, read: Any) -> None:
    """A refused read must not quietly run one round or agent-hardener's default models."""

    def refuse_manifest(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/apis/agent-hardener/v2/workspaces/default/manifests/m"
        return httpx.Response(403, json={"detail": "Manifest read denied"})

    with httpx.Client(transport=httpx.MockTransport(refuse_manifest)) as transport:
        client = NemoClient(base_url="https://testserver", auth="workload-token", http_client=transport)
        with pytest.raises(PermissionDeniedError):
            read(client, "m", make_job_context(tmp_path))
