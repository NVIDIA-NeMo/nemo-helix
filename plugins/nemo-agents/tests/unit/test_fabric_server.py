# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from fastapi.testclient import TestClient
from nemo_agents_plugin.agent_config import AgentConfig, AgentConfigLoadError
from nemo_agents_plugin.fabric import environment, server
from nemo_agents_plugin.fabric.runtime import (
    FabricRuntimeExecutionError,
    FabricRuntimeResult,
    FabricRuntimeStartError,
    FabricRuntimeStream,
    FabricRuntimeTimeoutError,
    StreamingMethod,
)
from nemo_agents_plugin.fabric.server import SESSION_ID_HEADER, FabricServingSettings, create_fabric_serving_app
from nemo_agents_plugin.fabric.serving_models import ChatCompletionRequest
from nemo_agents_plugin.fabric.session_manager import (
    FabricSessionManager,
    FabricSessionStartError,
    FabricSessionStopError,
)
from nemo_agents_plugin.fabric.session_registry import FabricSessionNotFoundError, FabricSessionRegistry
from nemo_fabric import Fabric, FabricError, RuntimeStatus
from starlette.requests import ClientDisconnect

SESSION_ID = "agent-session-RFppQd3GgwudZJeKDx5t8K"
SESSION_UUID = "c46d3588-d205-497f-b96b-37f938263064"


class _FakeStreamContext:
    def __init__(
        self,
        stream: Any = None,
        enter_error: BaseException | None = None,
        *,
        exit_checkpoint: bool = False,
        exit_waiter: asyncio.Event | None = None,
        exit_error: BaseException | None = None,
    ) -> None:
        self.stream = stream
        self.enter_error = enter_error
        self.exit_checkpoint = exit_checkpoint
        self.exit_waiter = exit_waiter
        self.exit_error = exit_error
        self.exit_calls = 0
        self.exit_completions = 0

    async def __aenter__(self) -> Any:
        if self.enter_error is not None:
            raise self.enter_error
        return self.stream

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.exit_calls += 1
        if self.exit_checkpoint:
            await asyncio.sleep(0)
        if self.exit_waiter is not None:
            await self.exit_waiter.wait()
        if self.exit_error is not None:
            raise self.exit_error
        self.exit_completions += 1


class _FakeFabricStream:
    def __init__(
        self,
        records: list[dict[str, Any]] | None = None,
        *,
        result: FabricRuntimeResult | None = None,
        block_after_records: bool = False,
        close_checkpoint: bool = False,
        streaming_method: StreamingMethod = StreamingMethod.RELAY,
    ) -> None:
        self.streaming_method = streaming_method
        self._records = records or []
        self._result = result or FabricRuntimeResult(status="succeeded", response="done")
        self._block_after_records = block_after_records
        self._close_checkpoint = close_checkpoint
        self.aclose_calls = 0
        self.aclose_completions = 0

    async def records(self) -> Any:
        if self.streaming_method is StreamingMethod.BUFFERED:
            return
        for record in self._records:
            yield record
        if self._block_after_records:
            await asyncio.Event().wait()

    async def result(self) -> FabricRuntimeResult:
        if self.streaming_method is StreamingMethod.BUFFERED and self._block_after_records:
            await asyncio.Event().wait()
        return self._result

    async def aclose(self) -> None:
        self.aclose_calls += 1
        if self._close_checkpoint:
            await asyncio.sleep(0)
        self.aclose_completions += 1


class _RecordingRuntime:
    def __init__(self, sent: list[tuple[int, Any]], index: int) -> None:
        self._sent = sent
        self._index = index
        self.stop_calls = 0
        self.status = RuntimeStatus.ACTIVE

    async def invoke(self, *, request: Any) -> SimpleNamespace:
        self._sent.append((self._index, request.input))
        return SimpleNamespace(
            status="succeeded",
            output={"response": "ok"},
            error=None,
            artifacts=None,
            telemetry=None,
            events=None,
            metadata=None,
            runtime_id=None,
            invocation_id=None,
            request_id=None,
        )

    async def stop(self) -> None:
        self.stop_calls += 1
        self.status = RuntimeStatus.STOPPED


def _message(role: str, content: str) -> dict[str, str]:
    return {"role": role, "content": content}


def _session_turn(*messages: dict[str, str]) -> Any:
    request = ChatCompletionRequest.model_validate({"messages": list(messages)})
    return server._to_fabric_session_turn(request, session_id=SESSION_ID)


@pytest.fixture()
def mock_validate_agent_config(monkeypatch: pytest.MonkeyPatch) -> list[tuple[AgentConfig, Path]]:
    validation_calls: list[tuple[AgentConfig, Path]] = []

    async def validate(config: AgentConfig, *, base_dir: Path) -> object:
        validation_calls.append((config, base_dir))
        return object()

    monkeypatch.setattr(server, "_validate_agent_config", validate)
    return validation_calls


def _example_config() -> dict[str, Any]:
    return {
        "config_format": "nemo-agents-spec-v1",
        "name": "test-agent",
        "default_harness": "hermes",
        "harnesses": {
            "hermes": {
                "kind": "hermes",
                "model": {
                    "provider": "nvidia",
                    "model": "nvidia/test-model",
                },
            }
        },
    }


def _write_agent_config(tmp_path: Path, config: dict[str, Any] | None = None) -> Path:
    config_path = tmp_path / "agent.yaml"
    config_path.write_text(yaml.safe_dump(config or _example_config()), encoding="utf-8")
    return config_path


def _sse_payload(event: str) -> dict[str, object]:
    assert event.startswith("data: ")
    assert event.endswith("\n\n")
    return json.loads(event.removeprefix("data: ").removesuffix("\n\n"))


def _sse_line_payload(line: str) -> dict[str, object]:
    assert line.startswith("data: ")
    return json.loads(line.removeprefix("data: "))


@pytest.mark.parametrize("stop_failed", [False, True])
def test_shutdown_removes_a_staged_agent_root_only_after_runtime_stop(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    stop_failed: bool,
) -> None:
    mounted = tmp_path / "mounted"
    mounted.mkdir()
    config = _example_config()
    config["harnesses"]["hermes"]["kind"] = "deepagents"
    config_path = _write_agent_config(mounted, config)
    mounted.chmod(0o555)
    app = create_fabric_serving_app(config_path)
    try:
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            staged = Path(app.state.base_dir)

            assert staged != mounted
            assert (staged / "agent.yaml").exists()
            runtime = SimpleNamespace(
                stop=AsyncMock(side_effect=FabricError("stop failed") if stop_failed else None),
                status=RuntimeStatus.FAILED if stop_failed else RuntimeStatus.STOPPED,
            )
            assert client.portal is not None
            session = client.portal.call(app.state.session_registry.register, runtime)
            session.workspace_dir = environment.create_deepagents_workspace(app.state.workspace_baseline)

        assert staged.exists() is stop_failed
        assert config_path.exists()
    finally:
        mounted.chmod(0o755)
        if app.state.base_dir.exists():
            environment.release_runtime_base_dir(environment.RuntimeBaseDir(path=app.state.base_dir, staged=True))


def test_failed_startup_removes_a_staged_agent_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mounted = tmp_path / "mounted"
    mounted.mkdir()
    config_path = _write_agent_config(mounted)
    mounted.chmod(0o555)
    staged: list[Path] = []
    real_resolve = server.resolve_runtime_base_dir

    def record(path: Path) -> Any:
        base_dir = real_resolve(path)
        staged.append(base_dir.path)
        return base_dir

    async def fail(config: AgentConfig, *, base_dir: Path) -> object:
        raise AgentConfigLoadError("invalid agent")

    monkeypatch.setattr(server, "resolve_runtime_base_dir", record)
    monkeypatch.setattr(server, "_validate_agent_config", fail)
    app = create_fabric_serving_app(config_path)
    try:
        with pytest.raises(AgentConfigLoadError), TestClient(app):
            pass

        assert len(staged) == 1
        assert not staged[0].exists()
    finally:
        mounted.chmod(0o755)


def test_startup_loads_and_validates_agent_config(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
) -> None:
    config_path = _write_agent_config(tmp_path)
    app = create_fabric_serving_app(config_path)

    with TestClient(app) as client:
        response = client.get("/health")
        repeated_response = client.get("/health")

        assert response.status_code == 200
        health = response.json()
        assert health["status"] == "ok"
        assert uuid.UUID(health["runtime_instance_id"])
        assert repeated_response.json()["runtime_instance_id"] == health["runtime_instance_id"]
        assert datetime.fromisoformat(health["runtime_started_at"]).tzinfo is not None
        assert repeated_response.json()["runtime_started_at"] == health["runtime_started_at"]
        assert app.state.agent_config.name == "test-agent"
        assert app.state.base_dir == tmp_path
        assert app.state.validation_result is not None
        assert isinstance(app.state.session_registry, FabricSessionRegistry)
        assert isinstance(app.state.session_manager, FabricSessionManager)

    assert mock_validate_agent_config == [(app.state.agent_config, tmp_path)]


@pytest.mark.parametrize("configured_workspace", ["workspace", ".", ""])
def test_startup_captures_workspace_inputs_and_reuses_them_after_restart(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    configured_workspace: str,
) -> None:
    base_dir = tmp_path / "agent"
    workspace = base_dir / configured_workspace
    (workspace / "data").mkdir(parents=True)
    source = workspace / "data" / "input.bin"
    source.write_bytes(b"original input")
    (workspace / "absolute-link").symlink_to(source.resolve())
    external = tmp_path / "outside.txt"
    external.write_text("outside workspace")
    (workspace / "external-link").symlink_to(external)
    excluded = (
        ".venv",
        "large_tool_results",
        "conversation_history",
        "traces",
    )
    for name in excluded:
        (workspace / name).mkdir()
        (workspace / name / "existing.txt").write_text("not an input")
    config = _example_config()
    config["harnesses"]["hermes"]["kind"] = "deepagents"
    config["environment"] = {
        "workspace": configured_workspace,
        "artifacts": str(Path(configured_workspace) / "traces"),
    }
    config_path = _write_agent_config(base_dir, config)

    app = create_fabric_serving_app(config_path)
    with TestClient(app):
        baseline = app.state.workspace_baseline
        assert baseline.is_relative_to(workspace.resolve())
        assert (baseline / "data/input.bin").read_bytes() == b"original input"
        assert (baseline / "absolute-link").resolve() == baseline / "data/input.bin"
        for name in (*excluded, "external-link", environment.DEEPAGENTS_WORKSPACE_DIR):
            assert not (baseline / name).exists()
        assert (workspace / ".venv/existing.txt").exists()
        source.write_text("changed during a conversation")
        (workspace / "late.txt").write_text("later conversation output")

    restarted = create_fabric_serving_app(config_path)
    with TestClient(restarted):
        assert restarted.state.workspace_baseline == baseline
        assert (baseline / "data/input.bin").read_bytes() == b"original input"
        assert not (baseline / "late.txt").exists()


@pytest.mark.parametrize(
    ("kind", "settings", "provider"),
    [
        ("hermes", {}, "local"),
        ("acme.image-only-adapter", {}, "local"),
        ("deepagents", {"deepagents": {"backend": {"type": "local_shell"}}}, "local"),
        ("deepagents", {}, "remote"),
    ],
)
def test_startup_leaves_other_backends_without_a_workspace_baseline(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    kind: str,
    settings: dict[str, Any],
    provider: str,
) -> None:
    config = _example_config()
    config["harnesses"]["hermes"].update(kind=kind, settings=settings)
    config["environment"] = {"provider": provider}
    app = create_fabric_serving_app(_write_agent_config(tmp_path, config))

    with TestClient(app):
        assert app.state.workspace_baseline is None
        assert not (tmp_path / "workspace").exists()


@pytest.mark.parametrize("policy", [None, "first_wins", "last_wins", "reject"])
@pytest.mark.parametrize("overlapping", [False, True])
def test_startup_copies_skill_sources_into_private_workspaces(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
    policy: str | None,
    overlapping: bool,
) -> None:
    from nemo_fabric_adapter_contract.models import AgentSkillConfig
    from nemo_fabric_adapters.common.lifecycle import LifecycleError
    from nemo_fabric_adapters.deepagents.skills import plan_skills

    asset = tmp_path / "asset.txt"
    asset.write_text("original asset")
    for name in ("skills", "other"):
        bundle = tmp_path / name / "review"
        bundle.parent.mkdir(parents=True)
        if overlapping and name == "other":
            bundle.symlink_to(tmp_path / "skills/review")
            continue
        bundle.mkdir()
        (bundle / "SKILL.md").write_text(f"---\nname: review\ndescription: Review inputs\n---\n{name}\n")
        (bundle / "asset.txt").symlink_to(asset)
    config = _example_config()
    config["harnesses"]["hermes"]["kind"] = "deepagents"
    sources = ["skills/review", "other"]
    directories = [{"skill": "skills/review"}, {"folder": "other"}]
    if overlapping:
        sources.append("skills/review")
        directories.append({"skill": "skills/review"})
    config["skills"] = {"paths": sources} if policy is None else {"directories": directories, "duplicates": policy}
    start_runtime = AsyncMock(
        side_effect=lambda *args, **kwargs: SimpleNamespace(stop=AsyncMock(), status=RuntimeStatus.STOPPED)
    )
    fabric = Fabric()
    monkeypatch.setattr(fabric, "start_runtime", start_runtime)
    config_path = _write_agent_config(tmp_path, config)

    app = create_fabric_serving_app(config_path)
    with TestClient(app) as client:
        app.state.session_manager._fabric = fabric
        assert client.portal is not None
        first = client.portal.call(app.state.session_manager.open_session)
        runtime_config = start_runtime.call_args.args[0]
        assert tmp_path / runtime_config.environment.workspace == first.workspace_dir
        skills = runtime_config.skills
        paths = skills.paths if policy is None else [skills.directories[0].skill, skills.directories[1].folder]
        copied = [Path(paths[0]), Path(paths[1]) / "review"]
        assert all(path.resolve().is_relative_to(first.workspace_dir) for path in copied)
        assert all((path / "asset.txt").read_text() == "original asset" for path in copied)
        assert all(not (path / "asset.txt").is_symlink() for path in copied)
        assert app.state.agent_config.skills.model_dump(exclude_unset=True) == config["skills"]
        contract_skills = AgentSkillConfig.from_mapping(skills.model_dump(exclude_none=True))
        if policy == "reject" and not overlapping:
            with pytest.raises(LifecycleError):
                plan_skills(contract_skills, first.workspace_dir)
        else:
            mounts = plan_skills(contract_skills, first.workspace_dir)
            assert mounts.load is not None
            selected = copied[0 if policy == "first_wins" else 1]
            assert [skill.path for skill in mounts.load.selected] == [selected.resolve()]

        original_manifest = (tmp_path / "skills/review/SKILL.md").read_text()
        (copied[0] / "SKILL.md").write_text("conversation edit")
        (copied[0] / "asset.txt").write_text("conversation edit")
        if overlapping:
            assert (copied[1] / "SKILL.md").read_text() == "conversation edit"
        asset.write_text("source changed after startup")
        second = client.portal.call(app.state.session_manager.open_session)
        second_config = start_runtime.call_args.args[0]
        second_source = Path(
            second_config.skills.paths[0] if policy is None else second_config.skills.directories[0].skill
        )
        assert second_source.is_relative_to(second.workspace_dir)
        assert (second_source / "SKILL.md").read_text() == original_manifest
        assert (tmp_path / "skills/review/SKILL.md").read_text() == original_manifest
        assert (second_source / "asset.txt").read_text() == "original asset"
        assert asset.read_text() == "source changed after startup"
        baseline = app.state.workspace_baseline
    assert not first.workspace_dir.exists()
    assert not second.workspace_dir.exists()
    assert not list(baseline.parent.glob("skills-*"))

    restarted = create_fabric_serving_app(config_path)
    with TestClient(restarted) as client:
        restarted.state.session_manager._fabric = fabric
        assert client.portal is not None
        client.portal.call(restarted.state.session_manager.open_session)
        refreshed = start_runtime.call_args.args[0].skills
        source = Path(refreshed.paths[0] if policy is None else refreshed.directories[0].skill)
        assert (source / "asset.txt").read_text() == "source changed after startup"
        assert restarted.state.workspace_baseline == baseline


def test_failed_skill_snapshot_cleans_up_partial_copy(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
) -> None:
    (tmp_path / "SKILL.md").write_text("---\nname: root\ndescription: Root skill\n---\n")
    config = _example_config()
    config["harnesses"]["hermes"]["kind"] = "deepagents"
    config["environment"] = {"workspace": "."}
    config["skills"] = {"paths": [".", "missing"]}
    app = create_fabric_serving_app(_write_agent_config(tmp_path, config))

    with pytest.raises(FileNotFoundError), TestClient(app):
        pass

    assert not list((tmp_path / environment.DEEPAGENTS_WORKSPACE_DIR).glob("skills-*"))


@pytest.mark.parametrize("socket_fd", [None, 123])
def test_main_starts_packaged_server(tmp_path: Path, socket_fd: int | None) -> None:
    config_path = _write_agent_config(tmp_path)
    app = object()

    with (
        patch("nemo_agents_plugin.fabric.server.create_fabric_serving_app", return_value=app) as create_app,
        patch("nemo_agents_plugin.fabric.server.run") as run,
    ):
        result = server.main(
            [
                "--agent-config",
                str(config_path),
                "--host",
                "0.0.0.0",
                "--port",
                "8000",
            ]
            + (["--socket-fd", str(socket_fd)] if socket_fd is not None else [])
        )

    assert result == 0
    create_app.assert_called_once_with(config_path, settings=FabricServingSettings())
    run.assert_called_once_with(app, host="0.0.0.0", port=8000, fd=socket_fd, log_config=None)


def test_shutdown_stops_all_registered_runtimes(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
) -> None:
    class _Runtime:
        def __init__(self) -> None:
            self.stop_calls = 0

        async def stop(self) -> None:
            self.stop_calls += 1

    runtime = _Runtime()
    app = create_fabric_serving_app(_write_agent_config(tmp_path))

    with TestClient(app) as client:
        registry = app.state.session_registry

        async def register_runtime() -> None:
            await registry.register(cast(Any, runtime), session_id=SESSION_ID)

        assert client.portal is not None
        client.portal.call(register_runtime)

    assert runtime.stop_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_error", [RuntimeError("cleanup failed"), asyncio.CancelledError()])
async def test_shutdown_stops_sessions_when_cleanup_task_fails(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
    cleanup_error: BaseException,
) -> None:
    close_calls = 0

    async def fail_cleanup(*args: Any, **kwargs: Any) -> None:
        raise cleanup_error

    async def close_all_sessions(self: FabricSessionManager) -> int:
        nonlocal close_calls
        close_calls += 1
        return 0

    monkeypatch.setattr(server, "_run_idle_session_cleanup", fail_cleanup)
    monkeypatch.setattr(FabricSessionManager, "close_all_sessions", close_all_sessions)
    app = create_fabric_serving_app(_write_agent_config(tmp_path))

    with pytest.raises(type(cleanup_error)):
        async with app.router.lifespan_context(app):
            pass

    assert close_calls == 1


def test_startup_fails_for_invalid_agent_config(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
) -> None:
    config_path = _write_agent_config(tmp_path, {"name": "invalid"})
    app = create_fabric_serving_app(config_path)

    with pytest.raises(AgentConfigLoadError), TestClient(app):
        pass

    assert mock_validate_agent_config == []


def test_rejects_invalid_serving_settings() -> None:
    with pytest.raises(ValueError, match="max_concurrent_invocations"):
        FabricServingSettings(max_concurrent_invocations=-1)
    with pytest.raises(ValueError, match="idle_session_timeout_seconds"):
        FabricServingSettings(idle_session_timeout_seconds=0)
    with pytest.raises(ValueError, match="session_cleanup_interval_seconds"):
        FabricServingSettings(session_cleanup_interval_seconds=0)


def test_chat_completion_without_session_id_invokes_once_without_creating_session(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = _write_agent_config(tmp_path)
    app = create_fabric_serving_app(config_path)
    invocation_calls: list[Any] = []

    async def resolve_session(session_id: str) -> Any:
        pytest.fail(f"headerless request resolved session {session_id!r}")

    async def invoke_once(request: Any) -> FabricRuntimeResult:
        invocation_calls.append(request)
        return FabricRuntimeResult(
            status="succeeded",
            output={"response": "hello", "usage": {"total_tokens": 3}},
            response="hello",
            invocation_id="invocation-1",
        )

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "resolve_session", resolve_session)
        monkeypatch.setattr(app.state.session_manager, "invoke_once", invoke_once)
        response = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hello"}]},
        )
        repeated_response = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "again"}]},
        )

    assert response.status_code == 200
    assert repeated_response.status_code == 200
    assert SESSION_ID_HEADER not in response.headers
    assert SESSION_ID_HEADER not in repeated_response.headers
    assert response.json() == {
        "id": "invocation-1",
        "object": "chat.completion",
        "model": "unknown-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hello"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"total_tokens": 3},
    }
    assert [request.input for request in invocation_calls] == ["hello", "again"]
    assert all(request.caller_context == {} for request in invocation_calls)
    assert all(request.relay_session_root is None for request in invocation_calls)
    assert asyncio.run(app.state.session_registry.count()) == 0


def test_chat_completion_returns_reasoning_from_fabric_messages(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = _write_agent_config(tmp_path)
    app = create_fabric_serving_app(config_path)

    async def invoke_once(request: Any) -> FabricRuntimeResult:
        return FabricRuntimeResult(
            status="succeeded",
            output={
                "response": "There are 0 entries.",
                "messages": [
                    {"role": "human", "content": "List /"},
                    {
                        "role": "ai",
                        "content": [
                            {"type": "reasoning", "reasoning": "I should list it."},
                            {"type": "text", "text": "Listing."},
                        ],
                        "tool_calls": [{"name": "ls", "args": {"path": "/"}, "id": "call_1"}],
                    },
                    {"role": "tool", "content": "No files found"},
                    {"role": "ai", "content": "There are 0 entries."},
                ],
            },
            response="There are 0 entries.",
            invocation_id="invocation-1",
        )

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "invoke_once", invoke_once)
        response = client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "List /"}]})

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"] == {
        "role": "assistant",
        "content": "There are 0 entries.",
        "reasoning_content": "I should list it.\n\nListing.",
    }


@pytest.mark.parametrize(
    ("session_id", "relay_session_root"),
    [(SESSION_ID, SESSION_UUID), (SESSION_UUID, SESSION_UUID), ("session-1", None)],
)
def test_chat_completion_with_session_id_reuses_session(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
    session_id: str,
    relay_session_root: str | None,
) -> None:
    config_path = _write_agent_config(tmp_path)
    app = create_fabric_serving_app(config_path)
    resolve_calls: list[str] = []

    async def resolve_session(requested_session_id: str) -> Any:
        resolve_calls.append(requested_session_id)
        return SimpleNamespace(session_id=requested_session_id, runtime=object())

    async def invoke_session(session: Any, turn: Any) -> FabricRuntimeResult:
        for sent in (turn.transcript_request, turn.latest_turn_request):
            assert sent.caller_context == {"session_id": session_id}
            assert sent.relay_session_root == relay_session_root
        return FabricRuntimeResult(status="succeeded", response="hello again")

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "resolve_session", resolve_session)
        monkeypatch.setattr(app.state.session_manager, "invoke_session", invoke_session)
        response = client.post(
            "/v1/chat/completions",
            headers={SESSION_ID_HEADER: session_id},
            json={"messages": [{"role": "user", "content": "hello again"}]},
        )

    assert response.status_code == 200
    assert response.headers[SESSION_ID_HEADER] == session_id
    assert resolve_calls == [session_id]


@pytest.mark.parametrize("stream", [False, True])
def test_session_runtime_follows_append_only_turns_and_restarts_when_the_transcript_diverges(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    app = create_fabric_serving_app(_write_agent_config(tmp_path))
    sent: list[tuple[int, Any]] = []
    runtimes: list[_RecordingRuntime] = []

    async def start_runtime() -> tuple[Any, None, StreamingMethod]:
        runtime = _RecordingRuntime(sent, len(runtimes))
        runtimes.append(runtime)
        return runtime, None, StreamingMethod.BUFFERED

    first_question = _message("user", "What is 2+3?")
    follow_up = [first_question, _message("assistant", "5"), _message("user", "Multiply that by 10.")]
    edited_question = _message("user", "What is 4+4?")
    edited_follow_up = [edited_question, _message("assistant", "8"), _message("user", "Square it.")]
    conversations = [
        [first_question],
        follow_up,
        follow_up,
        [edited_question],
        edited_follow_up,
        [_message("system", "Be terse."), *edited_follow_up],
    ]

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "_start_runtime", start_runtime)
        for messages in conversations:
            response = client.post(
                "/v1/chat/completions",
                headers={SESSION_ID_HEADER: SESSION_ID},
                json={"messages": messages, "stream": stream},
            )
            assert response.status_code == 200

    assert sent == [
        (0, "What is 2+3?"),
        (0, "Multiply that by 10."),
        (1, "user: What is 2+3?\n\nassistant: 5\n\nuser: Multiply that by 10."),
        (2, "What is 4+4?"),
        (2, "Square it."),
        (3, "system: Be terse.\n\nuser: What is 4+4?\n\nassistant: 8\n\nuser: Square it."),
    ]
    assert [runtime.stop_calls for runtime in runtimes] == [1, 1, 1, 1]


def test_session_chat_completion_rejects_a_transcript_not_ending_with_a_user_turn(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_fabric_serving_app(_write_agent_config(tmp_path))

    async def resolve_session(session_id: str) -> Any:
        pytest.fail(f"invalid transcript resolved session {session_id!r}")

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "resolve_session", resolve_session)
        response = client.post(
            "/v1/chat/completions",
            headers={SESSION_ID_HEADER: SESSION_ID},
            json={
                "messages": [
                    {"role": "user", "content": "Look this up."},
                    {"role": "tool", "content": "lookup result"},
                ]
            },
        )

    assert response.status_code == 422


def test_chat_completion_without_session_id_replays_the_transcript_on_every_turn(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_fabric_serving_app(_write_agent_config(tmp_path))
    sent_inputs: list[Any] = []

    async def invoke_once(request: Any) -> FabricRuntimeResult:
        sent_inputs.append(request.input)
        return FabricRuntimeResult(status="succeeded", response="ok")

    messages = [
        {"role": "user", "content": "What is 2+3?"},
        {"role": "assistant", "content": "5"},
        {"role": "user", "content": "Multiply that by 10."},
    ]
    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "invoke_once", invoke_once)
        for _ in range(2):
            assert client.post("/v1/chat/completions", json={"messages": messages}).status_code == 200

    transcript = "user: What is 2+3?\n\nassistant: 5\n\nuser: Multiply that by 10."
    assert sent_inputs == [transcript, transcript]


@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        (FabricRuntimeStartError("startup failed"), 503),
        (FabricRuntimeTimeoutError("timed out"), 504),
        (FabricRuntimeExecutionError("invoke failed"), 502),
    ],
)
def test_chat_completion_maps_runtime_errors(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    status_code: int,
) -> None:
    app = create_fabric_serving_app(_write_agent_config(tmp_path))

    async def invoke_once(request: Any) -> FabricRuntimeResult:
        raise error

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "invoke_once", invoke_once)
        response = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hello"}]},
        )

    assert response.status_code == status_code
    assert SESSION_ID_HEADER not in response.headers
    assert response.json() == {"detail": str(error)}


def test_session_chat_completion_runtime_error_returns_session_header(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_fabric_serving_app(_write_agent_config(tmp_path))

    async def resolve_session(session_id: str) -> Any:
        return SimpleNamespace(session_id=session_id, runtime=object())

    async def invoke_session(session: Any, turn: Any) -> FabricRuntimeResult:
        raise FabricRuntimeTimeoutError("timed out")

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "resolve_session", resolve_session)
        monkeypatch.setattr(app.state.session_manager, "invoke_session", invoke_session)
        response = client.post(
            "/v1/chat/completions",
            headers={SESSION_ID_HEADER: SESSION_ID},
            json={"messages": [{"role": "user", "content": "hello"}]},
        )

    assert response.status_code == 504
    assert response.headers[SESSION_ID_HEADER] == SESSION_ID
    assert response.json() == {"detail": "timed out"}


@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        (FabricSessionNotFoundError("missing session"), 404),
        (FabricSessionStartError("startup failed"), 503),
    ],
)
def test_chat_completion_maps_session_resolution_errors(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    status_code: int,
) -> None:
    app = create_fabric_serving_app(_write_agent_config(tmp_path))

    async def resolve_session(session_id: str) -> Any:
        raise error

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "resolve_session", resolve_session)
        response = client.post(
            "/v1/chat/completions",
            headers={SESSION_ID_HEADER: "missing"},
            json={"messages": [{"role": "user", "content": "hello"}]},
        )

    assert response.status_code == status_code
    assert SESSION_ID_HEADER not in response.headers
    assert response.json() == {"detail": str(error)}


@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        (FabricRuntimeStartError("startup failed"), 503),
        (FabricRuntimeExecutionError("stream failed"), 502),
        (FabricRuntimeTimeoutError("timed out"), 504),
    ],
)
def test_streaming_chat_completion_without_session_maps_stream_start_errors(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    status_code: int,
) -> None:
    app = create_fabric_serving_app(_write_agent_config(tmp_path))

    def stream_once(request: Any) -> _FakeStreamContext:
        return _FakeStreamContext(enter_error=error)

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "stream_once", stream_once)
        response = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hello"}], "stream": True},
        )

    assert response.status_code == status_code
    assert SESSION_ID_HEADER not in response.headers
    assert response.json() == {"detail": str(error)}


@pytest.mark.parametrize("method", [StreamingMethod.RELAY, StreamingMethod.BUFFERED])
def test_streaming_chat_completion_without_session_uses_one_shot_stream(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
    method: StreamingMethod,
) -> None:
    app = create_fabric_serving_app(_write_agent_config(tmp_path))
    stream_calls: list[Any] = []
    fabric_stream = _FakeFabricStream(
        [
            {"kind": "scope", "scope_category": "start", "name": "request"},
            {"data": {"choices": [{"delta": {"content": "hel"}}]}},
            {"data": {"type": "agentMessage", "phase": "final_answer", "text": "lo"}},
        ]
        if method is StreamingMethod.RELAY
        else [],
        result=FabricRuntimeResult(status="succeeded", response="hello"),
        streaming_method=method,
    )
    stream_context = _FakeStreamContext(fabric_stream)

    def stream_once(request: Any) -> _FakeStreamContext:
        stream_calls.append(request)
        return stream_context

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "stream_once", stream_once)
        with client.stream(
            "POST",
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hello"}], "stream": True, "model": "test-model"},
        ) as response:
            lines = [line for line in response.iter_lines() if line]

    assert response.status_code == 200
    assert "text/event-stream" in response.headers["content-type"]
    assert SESSION_ID_HEADER not in response.headers
    invocation_request = stream_calls[0]
    assert invocation_request.input == "hello"
    assert invocation_request.caller_context == {}
    assert invocation_request.relay_session_root is None
    assert stream_context.exit_calls == 1
    assert fabric_stream.aclose_calls == 0

    assert lines[-1] == "data: [DONE]"
    assert _sse_line_payload(lines[0])["choices"] == [{"index": 0, "delta": {"role": "assistant"}}]
    contents = ["hel", "lo"] if method is StreamingMethod.RELAY else ["hello"]
    assert [_sse_line_payload(line)["choices"] for line in lines[1:-2]] == [
        [{"index": 0, "delta": {"content": content}}] for content in contents
    ]
    assert _sse_line_payload(lines[-2])["choices"] == [{"index": 0, "delta": {}, "finish_reason": "stop"}]


@pytest.mark.parametrize(
    ("session_id", "relay_session_root"),
    [(SESSION_ID, SESSION_UUID), (SESSION_UUID, SESSION_UUID), ("session-1", None)],
)
def test_streaming_chat_completion_reuses_supplied_session_id(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
    session_id: str,
    relay_session_root: str | None,
) -> None:
    app = create_fabric_serving_app(_write_agent_config(tmp_path))
    resolve_calls: list[str] = []

    async def resolve_session(requested_session_id: str) -> Any:
        resolve_calls.append(requested_session_id)
        return SimpleNamespace(session_id=requested_session_id, runtime=object())

    def stream_session(session: Any, turn: Any) -> _FakeStreamContext:
        for sent in (turn.transcript_request, turn.latest_turn_request):
            assert sent.caller_context == {"session_id": session_id}
            assert sent.relay_session_root == relay_session_root
        return _FakeStreamContext(_FakeFabricStream(result=FabricRuntimeResult(status="succeeded", response="done")))

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "resolve_session", resolve_session)
        monkeypatch.setattr(app.state.session_manager, "stream_session", stream_session)
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers={SESSION_ID_HEADER: session_id},
            json={"messages": [{"role": "user", "content": "hello"}], "stream": True},
        ) as response:
            lines = [line for line in response.iter_lines() if line]

    assert response.status_code == 200
    assert response.headers[SESSION_ID_HEADER] == session_id
    assert resolve_calls == [session_id]
    assert _sse_line_payload(lines[1])["choices"] == [{"index": 0, "delta": {"content": "done"}}]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(StreamingMethod))
async def test_streaming_chat_completion_emits_sse_error_and_closes_stream(method: StreamingMethod) -> None:
    chunk = {"choices": [{"delta": {"content": "partial"}}]}
    records = {
        StreamingMethod.RELAY: [{"data": chunk}],
        StreamingMethod.OPENAI: [chunk],
        StreamingMethod.BUFFERED: [],
    }
    fabric_stream = _FakeFabricStream(
        records[method],
        result=FabricRuntimeResult(
            status="failed",
            error={"message": "terminal failure"},
        ),
        streaming_method=method,
    )
    stream_context = _FakeStreamContext(fabric_stream)

    events = [
        event
        async for event in server._iter_streaming_chat_completion(
            stream_context,
            cast(FabricRuntimeStream, fabric_stream),
            completion_id="chatcmpl-test",
            model="test-model",
        )
    ]

    if method is not StreamingMethod.BUFFERED:
        choice = {"delta": {"content": "partial"}}
        expected_choices = [{"index": 0, **choice}] if method is StreamingMethod.RELAY else [choice]
        assert _sse_payload(events[-2])["choices"] == expected_choices
    assert _sse_payload(events[-1]) == {
        "error": {
            "message": "terminal failure",
            "type": "FabricStreamResultError",
        }
    }
    assert "data: [DONE]\n\n" not in events
    assert fabric_stream.aclose_calls == 1
    assert stream_context.exit_calls == 1


@pytest.mark.asyncio
async def test_streaming_chat_completion_closes_stream_on_generator_close() -> None:
    fabric_stream = _FakeFabricStream([{"data": {"choices": [{"delta": {"content": "partial"}}]}}])
    stream_context = _FakeStreamContext(fabric_stream)
    events = server._iter_streaming_chat_completion(
        stream_context,
        cast(FabricRuntimeStream, fabric_stream),
        completion_id="chatcmpl-test",
        model="test-model",
    )

    assert _sse_payload(await events.__anext__())["choices"] == [{"index": 0, "delta": {"role": "assistant"}}]

    await cast(AsyncGenerator[str], events).aclose()

    assert fabric_stream.aclose_calls == 1
    assert stream_context.exit_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(StreamingMethod))
async def test_streaming_chat_completion_closes_stream_before_first_event(method: StreamingMethod) -> None:
    fabric_stream = _FakeFabricStream(streaming_method=method)
    stream_context = _FakeStreamContext(fabric_stream)
    events = server._iter_streaming_chat_completion(
        stream_context,
        cast(FabricRuntimeStream, fabric_stream),
        completion_id="chatcmpl-test",
        model="test-model",
    )

    await cast(AsyncGenerator[str], events).aclose()

    assert fabric_stream.aclose_calls == 1
    assert stream_context.exit_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(StreamingMethod))
async def test_streaming_response_closes_stream_after_client_disconnect(method: StreamingMethod) -> None:
    fabric_stream = _FakeFabricStream([{"choices": [{"delta": {"content": "partial"}}]}], streaming_method=method)
    stream_context = _FakeStreamContext(fabric_stream)
    iterator = server._iter_streaming_chat_completion(
        stream_context,
        cast(FabricRuntimeStream, fabric_stream),
        completion_id="chatcmpl-test",
        model="test-model",
    )
    response = server._FabricStreamingResponse(iterator, media_type="text/event-stream")

    async def receive() -> Any:
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            raise OSError("client disconnected")

    scope = cast(Any, {"type": "http", "asgi": {"spec_version": "2.4"}})
    with pytest.raises(ClientDisconnect):
        await response(scope, receive, cast(Any, send))

    assert fabric_stream.aclose_calls == 1
    assert stream_context.exit_calls == 1


@pytest.mark.asyncio
async def test_streaming_response_cleanup_failure_does_not_mask_client_disconnect(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cleanup_error = RuntimeError("cleanup failed")
    fabric_stream = _FakeFabricStream()
    stream_context = _FakeStreamContext(fabric_stream, exit_error=cleanup_error)
    iterator = server._iter_streaming_chat_completion(
        stream_context,
        cast(FabricRuntimeStream, fabric_stream),
        completion_id="chatcmpl-test",
        model="test-model",
    )
    response = server._FabricStreamingResponse(iterator, media_type="text/event-stream")

    async def receive() -> Any:
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            raise OSError("client disconnected")

    scope = cast(Any, {"type": "http", "asgi": {"spec_version": "2.4"}})
    with caplog.at_level("ERROR"):
        with pytest.raises(ClientDisconnect):
            await response(scope, receive, cast(Any, send))

    assert "Fabric stream cleanup failed for completion chatcmpl-test." in caplog.text
    assert iterator._closed
    await iterator.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(StreamingMethod))
async def test_streaming_response_completes_cleanup_after_asgi_cancellation(method: StreamingMethod) -> None:
    fabric_stream = _FakeFabricStream(
        [{"choices": [{"delta": {"content": "partial"}}]}],
        block_after_records=True,
        close_checkpoint=True,
        streaming_method=method,
    )
    stream_context = _FakeStreamContext(fabric_stream, exit_checkpoint=True)
    iterator = server._iter_streaming_chat_completion(
        stream_context,
        cast(FabricRuntimeStream, fabric_stream),
        completion_id="chatcmpl-test",
        model="test-model",
    )
    response = server._FabricStreamingResponse(iterator, media_type="text/event-stream")
    body_sent = asyncio.Event()

    async def receive() -> Any:
        await body_sent.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and message.get("body"):
            body_sent.set()

    scope = cast(Any, {"type": "http", "asgi": {"spec_version": "2.3"}})
    await asyncio.wait_for(response(scope, receive, cast(Any, send)), timeout=1)

    assert fabric_stream.aclose_calls == 1
    assert fabric_stream.aclose_completions == 1
    assert stream_context.exit_calls == 1
    assert stream_context.exit_completions == 1


@pytest.mark.asyncio
async def test_streaming_response_bounds_cleanup_wait_without_cancelling_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cleanup_release = asyncio.Event()
    fabric_stream = _FakeFabricStream()
    stream_context = _FakeStreamContext(fabric_stream, exit_waiter=cleanup_release)
    iterator = server._iter_streaming_chat_completion(
        stream_context,
        cast(FabricRuntimeStream, fabric_stream),
        completion_id="chatcmpl-test",
        model="test-model",
    )
    response = server._FabricStreamingResponse(iterator, media_type="text/event-stream")
    monkeypatch.setattr(server, "_FABRIC_STREAM_CLEANUP_TIMEOUT_SECONDS", 0.01)

    async def receive() -> Any:
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            raise OSError("client disconnected")

    scope = cast(Any, {"type": "http", "asgi": {"spec_version": "2.4"}})
    with caplog.at_level("WARNING"):
        with pytest.raises(ClientDisconnect):
            await response(scope, receive, cast(Any, send))

    assert stream_context.exit_calls == 1
    assert stream_context.exit_completions == 0
    assert "cleanup will continue in the background" in caplog.text

    cleanup_release.set()
    assert iterator._close_task is not None
    await iterator._close_task

    assert stream_context.exit_completions == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(StreamingMethod))
async def test_streaming_response_bounds_cleanup_after_direct_task_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    method: StreamingMethod,
) -> None:
    cleanup_release = asyncio.Event()
    fabric_stream = _FakeFabricStream(
        [{"choices": [{"delta": {"content": "partial"}}]}],
        block_after_records=True,
        streaming_method=method,
    )
    stream_context = _FakeStreamContext(fabric_stream, exit_waiter=cleanup_release)
    iterator = server._iter_streaming_chat_completion(
        stream_context,
        cast(FabricRuntimeStream, fabric_stream),
        completion_id="chatcmpl-test",
        model="test-model",
    )
    response = server._FabricStreamingResponse(iterator, media_type="text/event-stream")
    body_sent = asyncio.Event()
    monkeypatch.setattr(server, "_FABRIC_STREAM_CLEANUP_TIMEOUT_SECONDS", 0.01)

    async def receive() -> Any:
        await asyncio.Event().wait()

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and message.get("body"):
            body_sent.set()

    scope = cast(Any, {"type": "http", "asgi": {"spec_version": "2.4"}})
    response_task = asyncio.create_task(response(scope, receive, cast(Any, send)))
    await body_sent.wait()
    response_task.cancel()

    with caplog.at_level("WARNING"):
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(response_task, timeout=1)

    assert stream_context.exit_calls == 1
    assert stream_context.exit_completions == 0
    assert "cleanup will continue in the background" in caplog.text

    cleanup_release.set()
    assert iterator._close_task is not None
    await iterator._close_task

    assert stream_context.exit_completions == 1


@pytest.mark.asyncio
async def test_streaming_response_logs_cleanup_failure_after_timeout(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cleanup_release = asyncio.Event()
    cleanup_error = RuntimeError("cleanup failed")
    fabric_stream = _FakeFabricStream()
    stream_context = _FakeStreamContext(
        fabric_stream,
        exit_waiter=cleanup_release,
        exit_error=cleanup_error,
    )
    iterator = server._iter_streaming_chat_completion(
        stream_context,
        cast(FabricRuntimeStream, fabric_stream),
        completion_id="chatcmpl-test",
        model="test-model",
    )
    response = server._FabricStreamingResponse(iterator, media_type="text/event-stream")
    monkeypatch.setattr(server, "_FABRIC_STREAM_CLEANUP_TIMEOUT_SECONDS", 0.01)

    async def receive() -> Any:
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            raise OSError("client disconnected")

    scope = cast(Any, {"type": "http", "asgi": {"spec_version": "2.4"}})
    with caplog.at_level("WARNING"):
        with pytest.raises(ClientDisconnect):
            await response(scope, receive, cast(Any, send))

        cleanup_release.set()
        assert iterator._close_task is not None
        with pytest.raises(RuntimeError, match="cleanup failed"):
            await iterator._close_task
        await asyncio.sleep(0)

    assert "Background Fabric stream cleanup failed for completion chatcmpl-test." in caplog.text
    assert iterator._closed
    await iterator.aclose()


@pytest.mark.parametrize(
    ("stage", "code", "status_code"),
    [("invoke", None, 502), ("invoke", "timeout", 504), ("start", "timeout", 502), ("stop", "timeout", 502)],
)
def test_chat_completion_maps_failed_run_result(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    code: str | None,
    status_code: int,
) -> None:
    app = create_fabric_serving_app(_write_agent_config(tmp_path))

    async def invoke_once(request: Any) -> FabricRuntimeResult:
        return FabricRuntimeResult(
            status="failed",
            error={"stage": stage, "code": code, "message": "adapter failed"},
        )

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "invoke_once", invoke_once)
        response = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hello"}]},
        )

    assert response.status_code == status_code
    assert SESSION_ID_HEADER not in response.headers
    assert response.json() == {"detail": "adapter failed"}


def test_chat_completion_request_preserves_single_user_turn() -> None:
    request = ChatCompletionRequest.model_validate(
        {
            "messages": [{"role": "user", "content": "Say hello."}],
            "model": "test-model",
            "stream": False,
        }
    )

    invocation_request = server._to_fabric_invocation_request(request, session_id=SESSION_ID)

    assert invocation_request.input == "Say hello."
    assert invocation_request.caller_context == {"session_id": SESSION_ID}
    assert invocation_request.relay_session_root == SESSION_UUID


def test_chat_completion_request_serializes_full_transcript() -> None:
    request = ChatCompletionRequest.model_validate(
        {
            "messages": [
                {"role": "system", "content": "Be concise."},
                {"role": "assistant", "content": "How can I help?"},
                {"role": "user", "content": "Say hello."},
            ],
            "model": "test-model",
            "stream": False,
        }
    )

    invocation_request = server._to_fabric_invocation_request(request, session_id=SESSION_ID)

    assert invocation_request.input == ("system: Be concise.\n\nassistant: How can I help?\n\nuser: Say hello.")
    assert invocation_request.caller_context == {"session_id": SESSION_ID}
    assert invocation_request.relay_session_root == SESSION_UUID


def test_latest_turn_request_keeps_only_the_final_user_message() -> None:
    request = ChatCompletionRequest.model_validate(
        {
            "messages": [
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": "What is 2+3?"},
                {"role": "assistant", "content": "5"},
                {"role": "user", "content": "Multiply that by 10."},
            ]
        }
    )

    invocation_request = server._to_fabric_invocation_request(request, session_id=SESSION_ID, latest_turn_only=True)

    assert invocation_request.input == "Multiply that by 10."
    assert invocation_request.caller_context == {"session_id": SESSION_ID}
    assert invocation_request.relay_session_root == SESSION_UUID


def test_session_turn_history_ignores_assistant_text_but_not_user_or_system_text() -> None:
    turn = _session_turn(_message("user", "Hi"), _message("assistant", "Hello!"), _message("user", "Bye"))

    rerendered = _session_turn(_message("user", "Hi"), _message("assistant", "Hello!\n\n"), _message("user", "Bye"))
    edited = _session_turn(_message("user", "Hey"), _message("assistant", "Hello!"), _message("user", "Bye"))
    with_system = _session_turn(
        _message("system", "Be terse."),
        _message("user", "Hi"),
        _message("assistant", "Hello!"),
        _message("user", "Bye"),
    )

    assert rerendered.prior_history == turn.prior_history
    assert edited.prior_history != turn.prior_history
    assert with_system.prior_history != turn.prior_history


def test_only_an_append_only_follow_up_continues_from_a_turn() -> None:
    first = _session_turn(_message("user", "Hi"))

    follow_up = _session_turn(_message("user", "Hi"), _message("assistant", "Hello"), _message("user", "Bye"))
    regenerated = _session_turn(_message("user", "Hi"))
    edited = _session_turn(_message("user", "Hey"))

    assert follow_up.prior_history == first.history_after_reply
    assert regenerated.prior_history != first.history_after_reply
    assert edited.prior_history != first.history_after_reply


def test_stateless_chat_completion_request_serializes_full_transcript_without_session_context() -> None:
    request = ChatCompletionRequest.model_validate(
        {
            "messages": [
                {"role": "system", "content": "Be concise."},
                {"role": "assistant", "content": "How can I help?"},
                {"role": "user", "content": "Say hello."},
            ]
        }
    )

    invocation_request = server._to_fabric_invocation_request(request, session_id=None)

    assert invocation_request.input == ("system: Be concise.\n\nassistant: How can I help?\n\nuser: Say hello.")
    assert invocation_request.caller_context == {}
    assert invocation_request.relay_session_root is None


def test_close_session_stops_registered_runtime(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_fabric_serving_app(_write_agent_config(tmp_path))
    close_calls: list[str] = []

    async def close_session(session_id: str) -> None:
        close_calls.append(session_id)

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "close_session", close_session)
        response = client.delete(f"/v1/sessions/{SESSION_ID}")

    assert response.status_code == 204
    assert response.content == b""
    assert close_calls == [SESSION_ID]


@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        (FabricSessionNotFoundError("missing session"), 404),
        (FabricSessionStopError("shutdown failed"), 502),
    ],
)
def test_close_session_maps_errors(
    tmp_path: Path,
    mock_validate_agent_config: list[tuple[AgentConfig, Path]],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    status_code: int,
) -> None:
    app = create_fabric_serving_app(_write_agent_config(tmp_path))

    async def close_session(session_id: str) -> None:
        raise error

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.session_manager, "close_session", close_session)
        response = client.delete("/v1/sessions/session-1")

    assert response.status_code == status_code
    assert response.json() == {"detail": str(error)}


@pytest.mark.asyncio
async def test_idle_cleanup_runs_periodically_until_shutdown() -> None:
    cleanup_calls: list[float] = []
    cleanup_ran = asyncio.Event()
    shutdown = asyncio.Event()

    class _Manager:
        async def expire_idle_sessions(self, *, idle_timeout_seconds: float) -> int:
            cleanup_calls.append(idle_timeout_seconds)
            cleanup_ran.set()
            return 0

    cleanup = asyncio.create_task(
        server._run_idle_session_cleanup(
            cast(Any, _Manager()),
            idle_timeout_seconds=30.0,
            cleanup_interval_seconds=0.01,
            shutdown_event=shutdown,
        )
    )
    await asyncio.wait_for(cleanup_ran.wait(), timeout=1)
    shutdown.set()
    await cleanup

    assert cleanup_calls == [30.0]
