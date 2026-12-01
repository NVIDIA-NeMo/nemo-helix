# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import copy
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from nemo_agents_plugin.agent_config import AgentConfig
from nemo_agents_plugin.fabric import invocation, session_manager
from nemo_agents_plugin.fabric.runtime import FabricInvocationRequest, FabricRuntimeResult
from nemo_agents_plugin.fabric.session_manager import FabricSessionManager
from nemo_agents_plugin.fabric.session_registry import FabricSessionRegistry
from nemo_agents_plugin.fabric.translator import translate_agent_config
from nemo_agents_plugin.telemetry.intake_export import configure_intake_atif_export, supports_intake_atif_export
from nemo_agents_plugin.telemetry.remote_trajectory import (
    FABRIC_REQUEST_ID_KEY,
    RemoteAgentTrajectoryRecorder,
    RemoteAgentTurn,
    recorded_turn,
)
from nemo_fabric import Fabric

INTAKE_ENDPOINT = "http://proxy.local:9000/apis/intake/v2/workspaces/default/ingest/atif"
SESSION_ROOT = "c46d3588-d205-497f-b96b-37f938263064"


def _remote_config(**telemetry: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "config_format": "nemo-agents-spec-v1",
        "name": "support-agent",
        "default_harness": "remote-agent",
        "harnesses": {
            "remote-agent": {
                "kind": "remote-agent",
                "settings": {"base_url": "https://agent.example.com/v1", "api_type": "openai-responses"},
            }
        },
        "models": {"default": {"provider": "remote", "model": "support-model"}},
    }
    if telemetry:
        config["telemetry"] = telemetry
    return config


def _wired_config() -> dict[str, Any]:
    config = _remote_config()
    configure_intake_atif_export(config, workspace="default", base_url="http://proxy.local:9000")
    return config


class _Intake:
    def __init__(self, status_code: int = 201) -> None:
        self.status_code = status_code
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status_code)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]


def _recorder(intake: _Intake, config: dict[str, Any] | None = None) -> RemoteAgentTrajectoryRecorder:
    recorder = RemoteAgentTrajectoryRecorder.from_agent_config(
        AgentConfig.model_validate(config or _wired_config()), transport=intake.transport()
    )
    assert recorder is not None
    return recorder


def _result(**overrides: Any) -> FabricRuntimeResult:
    fields: dict[str, Any] = {
        "status": "succeeded",
        "output": {"response": "Your order shipped."},
        "response": "Your order shipped.",
        "runtime_id": "runtime-1",
        "invocation_id": "invocation-1",
        "request_id": "request-1",
        "usage": {"input_tokens": 12, "output_tokens": 5, "cached_input_tokens": 2, "total_tokens": 17},
    }
    return FabricRuntimeResult(**{**fields, **overrides})


def test_wiring_marks_remote_agent_exportable_and_fabric_accepts_the_result(tmp_path: Path) -> None:
    config = _remote_config()

    assert supports_intake_atif_export(config, base_dir=tmp_path) is True

    configure_intake_atif_export(config, workspace="default", base_url="http://proxy.local:9000")
    fabric_config = translate_agent_config(AgentConfig.model_validate(config))
    assert fabric_config.relay is None
    Fabric().plan(fabric_config, base_dir=tmp_path)


def test_relay_streaming_keeps_atof_and_drops_atif(tmp_path: Path) -> None:
    config = _remote_config(
        enabled=True,
        atof={
            "enabled": True,
            "sinks": [{"type": "stream", "name": "nemo-fabric-stream", "url": "https://collector.example.com"}],
        },
    )
    config["harnesses"]["remote-agent"]["settings"]["relay_streaming"] = True
    configure_intake_atif_export(config, workspace="default", base_url="http://proxy.local:9000")

    fabric_config = translate_agent_config(AgentConfig.model_validate(config))

    assert fabric_config.relay is not None
    observability = fabric_config.relay.model_dump()["observability"]
    assert observability["atif"] is None
    assert observability["atof"]["enabled"] is True
    Fabric().plan(fabric_config, base_dir=tmp_path)


@pytest.mark.parametrize(
    "config",
    [
        pytest.param(_remote_config(), id="telemetry-unset"),
        pytest.param(_remote_config(enabled=False), id="opted-out"),
        pytest.param(
            _remote_config(enabled=True, atif={"enabled": False, "storage": [{"type": "http", "endpoint": "x"}]}),
            id="atif-declined",
        ),
        pytest.param(
            _remote_config(enabled=True, atif={"enabled": True, "output_directory": "./atif"}),
            id="no-http-storage",
        ),
    ],
)
def test_recorder_needs_enabled_atif_http_storage(config: dict[str, Any]) -> None:
    assert RemoteAgentTrajectoryRecorder.from_agent_config(AgentConfig.model_validate(config)) is None


def test_recorder_ignores_other_harnesses() -> None:
    config = _wired_config()
    config["harnesses"]["remote-agent"]["kind"] = "deepagents"

    assert RemoteAgentTrajectoryRecorder.from_agent_config(AgentConfig.model_validate(config)) is None


async def test_successful_turn_exports_one_timed_trajectory() -> None:
    intake = _Intake()
    recorder = _recorder(intake)
    turn = RemoteAgentTurn(
        input="Where is my order?",
        session_root=SESSION_ROOT,
        started_at=datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC),
    )
    turn.complete(_result())
    turn.ended_at = datetime(2026, 11, 30, 12, 0, 3, tzinfo=UTC)

    recorder.submit(turn)
    await recorder.aclose()

    assert [str(request.url) for request in intake.requests] == [INTAKE_ENDPOINT]
    assert intake.bodies() == [
        {
            "schema_version": "ATIF-v1.7",
            "session_id": SESSION_ROOT,
            "trajectory_id": "invocation-1",
            "agent": {"name": "support-agent", "version": "unknown", "model_name": "support-model"},
            "steps": [
                {
                    "step_id": 1,
                    "source": "user",
                    "timestamp": "2026-11-30T12:00:00+00:00",
                    "message": "Where is my order?",
                },
                {
                    "step_id": 2,
                    "source": "agent",
                    "timestamp": "2026-11-30T12:00:03+00:00",
                    "message": "Your order shipped.",
                    "model_name": "support-model",
                    "metrics": {"prompt_tokens": 12, "completion_tokens": 5, "cached_tokens": 2},
                    "extra": {"invocation": {"start_timestamp": 1796040000.0, "end_timestamp": 1796040003.0}},
                },
            ],
            "final_metrics": {
                "total_steps": 2,
                "total_prompt_tokens": 12,
                "total_completion_tokens": 5,
                "total_cached_tokens": 2,
            },
            "extra": {
                "harness_adapter_id": "nvidia.fabric.remote-agent",
                FABRIC_REQUEST_ID_KEY: "request-1",
                "fabric_runtime_id": "runtime-1",
            },
        }
    ]


def test_session_falls_back_to_the_request_id() -> None:
    recorder = _recorder(_Intake())
    turn = RemoteAgentTurn(input={"question": "hi"}, request_id="job-1")

    trajectory = recorder.build_trajectory(turn)

    assert trajectory["session_id"] == "job-1"
    assert trajectory["steps"][0]["message"] == '{"question": "hi"}'
    assert trajectory["extra"][FABRIC_REQUEST_ID_KEY] == "job-1"


@pytest.mark.parametrize(
    ("result", "error"),
    [
        (
            _result(
                status="failed",
                response=None,
                usage=None,
                error={"code": "remote_agent_http_error", "message": "Remote agent returned HTTP status 503"},
            ),
            {"type": "remote_agent_http_error", "message": "Remote agent returned HTTP status 503"},
        ),
        (
            _result(status="cancelled", response=None, error=None),
            {"type": "cancelled", "message": "Remote agent invocation cancelled."},
        ),
        (
            None,
            {"type": "incomplete", "message": "The request ended before the remote agent returned a result."},
        ),
    ],
)
def test_unsuccessful_turn_marks_the_trajectory_failed(
    result: FabricRuntimeResult | None, error: dict[str, str]
) -> None:
    recorder = _recorder(_Intake())
    turn = RemoteAgentTurn(input="hi")
    if result is not None:
        turn.complete(result)

    trajectory = recorder.build_trajectory(turn)

    assert trajectory["extra"]["error"] == error
    assert trajectory["steps"][1]["message"] == ""


async def test_recorded_turn_exports_a_raised_error_and_reraises() -> None:
    intake = _Intake()
    recorder = _recorder(intake)

    with pytest.raises(RuntimeError, match="transport failed"):
        async with recorded_turn(recorder, "hi", request_id="request-9"):
            raise RuntimeError("transport failed")
    await recorder.aclose()

    [body] = intake.bodies()
    assert body["extra"]["error"] == {"type": "RuntimeError", "message": "transport failed"}
    assert body["session_id"] == "request-9"


async def test_recorded_turn_without_recorder_exports_nothing() -> None:
    async with recorded_turn(None, "hi") as turn:
        turn.complete(_result())


async def test_failed_export_is_logged_not_raised(caplog: pytest.LogCaptureFixture) -> None:
    intake = _Intake(status_code=503)
    recorder = _recorder(intake)

    with caplog.at_level(logging.WARNING):
        await recorder.export(recorder.build_trajectory(RemoteAgentTurn(input="hi")))

    assert len(intake.requests) == 1
    assert "Could not export a Remote Agent trajectory" in caplog.text


async def test_storage_headers_and_timeout_follow_relay_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INTAKE_TOKEN", "Bearer secret")
    config = _remote_config(
        enabled=True,
        atif={
            "enabled": True,
            "storage": [
                {
                    "type": "http",
                    "endpoint": INTAKE_ENDPOINT,
                    "headers": {"x-team": "support"},
                    "header_env": {"authorization": "INTAKE_TOKEN", "x-missing": "UNSET_INTAKE_HEADER"},
                    "timeout_millis": 5000,
                },
                {"type": "s3", "bucket": "trajectories"},
            ],
        },
    )
    intake = _Intake()
    recorder = _recorder(intake, config)

    await recorder.export(recorder.build_trajectory(RemoteAgentTurn(input="hi")))

    [request] = intake.requests
    assert request.headers["x-team"] == "support"
    assert request.headers["authorization"] == "Bearer secret"
    assert "x-missing" not in request.headers
    assert request.extensions["timeout"]["read"] == 5.0


async def test_session_manager_records_each_one_shot_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake = _Intake()
    recorder = _recorder(intake)
    monkeypatch.setattr(
        session_manager.RemoteAgentTrajectoryRecorder, "from_agent_config", classmethod(lambda cls, config: recorder)
    )
    monkeypatch.setattr(session_manager, "translate_agent_config", lambda config: object())

    async def run_fabric_agent_once(request: Any, *, fabric: Any) -> FabricRuntimeResult:
        return _result()

    monkeypatch.setattr(session_manager, "run_fabric_agent_once", run_fabric_agent_once)
    manager = FabricSessionManager(
        AgentConfig.model_validate(_wired_config()),
        base_dir=tmp_path,
        session_registry=FabricSessionRegistry(),
        fabric=None,
    )

    await manager.invoke_once(FabricInvocationRequest(input="Where is my order?", relay_session_root=SESSION_ROOT))
    await manager.flush_trajectories()

    [body] = intake.bodies()
    assert body["session_id"] == SESSION_ROOT
    assert body["steps"][1]["message"] == "Your order shipped."


async def test_one_shot_config_invocation_waits_for_its_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    intake = _Intake()
    recorder = _recorder(intake)
    monkeypatch.setattr(
        invocation.RemoteAgentTrajectoryRecorder, "from_agent_config", classmethod(lambda cls, config: recorder)
    )

    async def run_fabric_agent_once(request: Any) -> FabricRuntimeResult:
        return _result(request_id=request.request_id)

    monkeypatch.setattr(invocation, "run_fabric_agent_once", run_fabric_agent_once)

    await invocation.invoke_agent_config_request_once(
        invocation.AgentConfigInvocationRequest(
            agent_config=AgentConfig.model_validate(copy.deepcopy(_wired_config())),
            input="Where is my order?",
            base_dir=tmp_path,
            request_id="job-7",
        )
    )

    [body] = intake.bodies()
    assert body["session_id"] == "job-7"
    assert body["extra"][FABRIC_REQUEST_ID_KEY] == "job-7"
