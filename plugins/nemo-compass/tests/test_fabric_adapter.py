# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fabric adapter contract for Compass."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from aiohttp import web
from nemo_compass_plugin import fabric_adapter
from nemo_compass_plugin.analysis import relay_compat
from nemo_compass_plugin.analysis.result import CompassResult
from nemo_fabric_adapter_contract import models as contract
from nooa.runtime.event_manager import EventManager
from nooa.runtime.middleware import MIDDLEWARE_EXECUTE_PYTHON, ExecutePythonContext


def _agent_config() -> contract.AgentConfig:
    """``compass.analyst``'s derived config: no settings and no models, since a run's inputs arrive in its context."""
    return contract.AgentConfig.from_mapping({"harness": {"settings": {}}})


def _run_context(*, workspace: str | None = "workspace", **fields: Any) -> dict[str, Any]:
    """A prepared Compass context, plus the platform's ``nemo_helix`` key as a job adds it."""
    context: dict[str, Any] = {
        "agent": "research-agent",
        "default_model": "default/gpt-5",
        "fast_model": "default/gpt-5-mini",
        **fields,
    }
    if workspace is not None:
        context["nemo_helix"] = {"job_workspace": workspace}
    return context


class _StubClient:
    """Stands in for the async client handle so a leak shows up as an unclosed client."""

    def __init__(self, service: str) -> None:
        self.service = service
        self.closed = False

    async def __aenter__(self) -> _StubClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.closed = True


def _stub_client_factory(clients: list[_StubClient]) -> Any:
    """Record every client handed out so a test can assert none were left open."""

    def factory(service: str) -> _StubClient:
        client = _StubClient(service)
        clients.append(client)
        return client

    return factory


def _runtime_context(telemetry: contract.RuntimeTelemetryContext | None = None) -> contract.RuntimeContext:
    """The context Fabric hands every invocation; telemetry is the part we read."""
    return contract.RuntimeContext(
        runtime_id="runtime-1",
        invocation_id="invocation-1",
        request_id="request-1",
        environment=contract.EnvironmentHandle(
            environment_id="environment-1",
            provider="local",
            control_location=contract.ControlLocation.IN_ENV_CONTROL,
            ownership=contract.EnvironmentOwnership.CALLER_OWNED,
        ),
        artifacts=contract.ArtifactManifest(),
        telemetry=telemetry,
    )


def _request(context: dict[str, Any] | None = None) -> contract.AgentRunRequest:
    return contract.AgentRunRequest(input="Analyze telemetry.", context=context or {})


@pytest.fixture
def isolated_relay_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    config_home = tmp_path / "xdg"
    config_home.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.chdir(tmp_path)
    return config_home


def _clean_activation() -> SimpleNamespace:
    return SimpleNamespace(report={"config": {"diagnostics": []}})


def _minimal_relay_telemetry(tmp_path: Path) -> contract.RuntimeTelemetryContext:
    config_path = tmp_path / "relay-minimal.json"
    config_path.write_text(
        json.dumps({"relay": {"config": {"version": 1, "components": [{"kind": "observability", "enabled": True}]}}}),
        encoding="utf-8",
    )
    return contract.RuntimeTelemetryContext(relay_enabled=True, config_path=str(config_path), env={})


async def test_fabric_adapter_returns_unpersisted_compass_result(monkeypatch) -> None:
    seen: dict[str, Any] = {}
    clients: list[_StubClient] = []

    async def fake_run_compass_change_set(**kwargs: Any) -> tuple[CompassResult, object]:
        seen.update(kwargs)
        return CompassResult(summary="No high-impact failures found."), object()

    monkeypatch.setattr(fabric_adapter, "run_compass_change_set", fake_run_compass_change_set)
    monkeypatch.setattr(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory(clients))
    monkeypatch.setenv("NHX_BASE_URL", "http://platform")

    runtime = fabric_adapter.CompassRuntime()
    await runtime.start({"config": _agent_config()})

    result = await runtime.invoke(
        _request(_run_context(ethos="# Ethos", since="2026-08-21T12:00:00+00:00", evaluation_id="eval-123")),
        _runtime_context(),
    )

    assert result.status is contract.AgentRunStatus.SUCCEEDED
    assert result.output == {
        "response": "No high-impact failures found.",
        "compass_result": {
            "summary": "No high-impact failures found.",
            "new_insights": [],
            "updated_insights": [],
            "notes": [],
        },
    }
    assert seen["agent"] == "research-agent"
    assert seen["ethos"] == "# Ethos"
    assert seen["workspace"] == "workspace"
    assert seen["base_url"] == "http://platform"
    assert seen["client"] is clients[0]
    assert clients[0].service == "compass"
    assert seen["since"].isoformat() == "2026-08-21T12:00:00+00:00"
    assert seen["evaluation_id"] == "eval-123"
    assert seen["model_refs"].default == "default/gpt-5"
    assert seen["model_refs"].fast == "default/gpt-5-mini"
    # The adapter owns the client now, so a successful run must close it too.
    assert clients[0].closed


async def test_fabric_adapter_never_enables_self_observability(monkeypatch) -> None:
    """Compass's own OTLP exporter cannot authenticate in a task pod, and the
    derived config has no setting to turn it off, so the adapter must."""
    seen: dict[str, Any] = {}

    async def fake_run_compass_change_set(**kwargs: Any) -> tuple[CompassResult, object]:
        seen.update(kwargs)
        return CompassResult(summary="ok"), object()

    monkeypatch.setattr(fabric_adapter, "run_compass_change_set", fake_run_compass_change_set)
    monkeypatch.setattr(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory([]))

    runtime = fabric_adapter.CompassRuntime()
    await runtime.start({"config": _agent_config()})
    await runtime.invoke(_request(_run_context()), _runtime_context())

    assert seen["enable_observability"] is False


@pytest.mark.parametrize(
    "context",
    [
        pytest.param(_run_context(workspace=None), id="no-platform-key"),
        pytest.param({**_run_context(workspace=None), "job_workspace": "caller"}, id="top-level-only"),
        pytest.param(_run_context(workspace="  "), id="blank"),
    ],
)
async def test_fabric_adapter_fails_without_a_job_workspace(monkeypatch, context: dict[str, Any]) -> None:
    """There is no fallback workspace: outside an execute job, Compass has nowhere to read from."""
    clients: list[_StubClient] = []

    async def fail_if_called(**kwargs: Any) -> tuple[CompassResult, object]:
        raise AssertionError("run_compass_change_set should not be reached")

    monkeypatch.setattr(fabric_adapter, "run_compass_change_set", fail_if_called)
    monkeypatch.setattr(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory(clients))
    monkeypatch.setenv("NHX_WORKSPACE", "ambient")

    runtime = fabric_adapter.CompassRuntime()
    await runtime.start({"config": _agent_config()})

    result = await runtime.invoke(_request(context), _runtime_context())

    assert result.status is contract.AgentRunStatus.FAILED
    assert result.error is not None
    assert "context.nemo_helix.job_workspace is required" in result.error.message
    assert clients == []


async def test_fabric_adapter_runs_unscoped_without_since_or_evaluation_id(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    async def fake_run_compass_change_set(**kwargs: Any) -> tuple[CompassResult, object]:
        seen.update(kwargs)
        return CompassResult(summary="ok"), object()

    monkeypatch.setattr(fabric_adapter, "run_compass_change_set", fake_run_compass_change_set)
    monkeypatch.setattr(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory([]))

    runtime = fabric_adapter.CompassRuntime()
    await runtime.start({"config": _agent_config()})

    await runtime.invoke(_request(_run_context(workspace="w")), _runtime_context())

    assert seen["since"] is None
    assert seen["evaluation_id"] is None


@pytest.mark.parametrize(
    ("fields", "field"),
    [
        pytest.param({"since": "last tuesday"}, "since", id="bad-since"),
        pytest.param({"evaluation_id": 7}, "evaluation_id", id="numeric-eval"),
        pytest.param({"agent": None}, "agent", id="no-agent"),
        pytest.param({"default_model": None}, "default_model", id="no-default-model"),
        pytest.param({"workspace": "other"}, "workspace", id="unknown-key"),
    ],
)
async def test_fabric_adapter_rejects_a_context_that_is_not_a_compass_run(
    monkeypatch, fields: dict[str, Any], field: str
) -> None:
    """A malformed context must fail the run, not widen it to every trace, and
    before the ``async with`` opens a client at all."""
    clients: list[_StubClient] = []

    async def fail_if_called(**kwargs: Any) -> tuple[CompassResult, object]:
        raise AssertionError("run_compass_change_set should not be reached")

    monkeypatch.setattr(fabric_adapter, "run_compass_change_set", fail_if_called)
    monkeypatch.setattr(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory(clients))

    runtime = fabric_adapter.CompassRuntime()
    await runtime.start({"config": _agent_config()})
    context = {key: value for key, value in {**_run_context(), **fields}.items() if value is not None}

    result = await runtime.invoke(_request(context), _runtime_context())

    assert result.status is contract.AgentRunStatus.FAILED
    assert result.error is not None
    assert "the request context is not a Compass run context" in result.error.message
    assert field in result.error.message
    assert clients == []


async def test_fabric_adapter_logs_the_failure_with_its_traceback(monkeypatch, caplog) -> None:
    """``str(error)`` alone loses the traceback, and the adapter's stderr is
    captured to a run artifact the job dumps on failure - so logging here is
    what puts the traceback somewhere anyone will actually read."""
    clients: list[_StubClient] = []

    async def fail(**kwargs: Any) -> tuple[CompassResult, object]:
        raise RuntimeError("gateway returned 502")

    monkeypatch.setattr(fabric_adapter, "run_compass_change_set", fail)
    monkeypatch.setattr(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory(clients))

    runtime = fabric_adapter.CompassRuntime()
    await runtime.start({"config": _agent_config()})

    with caplog.at_level("ERROR", logger="nemo_compass_plugin.fabric_adapter"):
        result = await runtime.invoke(_request(_run_context()), _runtime_context())

    assert result.status is contract.AgentRunStatus.FAILED
    assert result.error is not None
    assert result.error.code == "compass_failed"
    assert "Compass run failed." in caplog.text
    assert "gateway returned 502" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text


async def test_fabric_adapter_logs_the_whole_cause_chain(monkeypatch, caplog) -> None:
    """The originating error is what distinguishes one failure from another:
    an LLM error raised after retries reads identically whatever provoked it."""
    clients: list[_StubClient] = []

    originating = "Function 'abc-123': Not found for account"
    raised = "LLM API error after 3 retries"

    async def fail(**kwargs: Any) -> tuple[CompassResult, object]:
        try:
            raise ValueError(originating)
        except ValueError as cause:
            raise RuntimeError(raised) from cause

    monkeypatch.setattr(fabric_adapter, "run_compass_change_set", fail)
    monkeypatch.setattr(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory(clients))

    runtime = fabric_adapter.CompassRuntime()
    await runtime.start({"config": _agent_config()})

    with caplog.at_level("ERROR", logger="nemo_compass_plugin.fabric_adapter"):
        await runtime.invoke(_request(_run_context()), _runtime_context())

    assert originating in caplog.text, "root cause was dropped"
    assert raised in caplog.text


async def test_relay_activates_fabrics_config_and_scopes_the_agent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_relay_config: Path
) -> None:
    """Fabric resolves the whole export; the adapter activates it and names the scope.

    Nothing about the destination is decided here — the endpoint, credentials
    and agent name all arrive in the config file Fabric wrote.
    """
    relay_config = tmp_path / "relay-config.json"
    relay_config.write_text(
        json.dumps(
            {
                "relay": {
                    "config": {
                        "version": 1,
                        "components": [
                            {
                                "kind": "observability",
                                "enabled": True,
                                # The shape Fabric writes from the agents plugin's
                                # auto-wiring: destination and credentials already
                                # resolved, nothing for the adapter to decide.
                                "config": {
                                    "version": 4,
                                    "atif": {
                                        "enabled": True,
                                        "agent_name": "compass",
                                        "storage": [
                                            {
                                                "type": "http",
                                                "endpoint": "http://platform/apis/intake/v2/workspaces/w/ingest/atif",
                                                "header_env": {"X-NHX-Principal-Id": "NHX_HEADER"},
                                            }
                                        ],
                                    },
                                },
                            }
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    seen: dict[str, Any] = {}

    async def fake_run_compass_change_set(**kwargs: Any) -> tuple[CompassResult, object]:
        seen.update(kwargs)
        return CompassResult(summary="done"), object()

    @asynccontextmanager
    async def fake_activate(config: Any) -> AsyncGenerator[SimpleNamespace, None]:
        seen["plugin_config"] = config
        # Relay resolves header_env against the environment while exporting,
        # so the variables have to be set for the duration of the run.
        seen["env_during_run"] = os.environ.get("FABRIC_RELAY_CONFIG_PATH")
        yield _clean_activation()

    monkeypatch.setattr(fabric_adapter, "run_compass_change_set", fake_run_compass_change_set)
    monkeypatch.setattr(fabric_adapter, "activate_relay_plugin", fake_activate)
    monkeypatch.setattr(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory([]))

    runtime = fabric_adapter.CompassRuntime()
    await runtime.start({"config": _agent_config()})
    telemetry = contract.RuntimeTelemetryContext(
        relay_enabled=True,
        config_path=str(relay_config),
        env={"FABRIC_RELAY_CONFIG_PATH": str(relay_config)},
    )

    result = await runtime.invoke(_request(_run_context(workspace="w")), _runtime_context(telemetry))

    assert result.status is contract.AgentRunStatus.SUCCEEDED
    assert seen["relay_scope_name"] == fabric_adapter.COMPASS_RELAY_SCOPE
    assert seen["plugin_config"]["components"][0]["kind"] == "observability"
    assert seen["env_during_run"] == str(relay_config)
    # The runtime serves many invocations; a leftover config path would make
    # the next one export against a stale, possibly deleted, config.
    assert "FABRIC_RELAY_CONFIG_PATH" not in os.environ


async def test_relay_refuses_an_ambient_user_plugin_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_relay_config: Path
) -> None:
    (isolated_relay_config / "nemo-relay").mkdir()
    (isolated_relay_config / "nemo-relay" / "plugins.toml").write_text("version = 1\n", encoding="utf-8")
    activated: list[Any] = []

    @asynccontextmanager
    async def fake_activate(config: Any) -> AsyncGenerator[SimpleNamespace, None]:
        activated.append(config)
        yield _clean_activation()

    async def fail_if_called(**kwargs: Any) -> tuple[CompassResult, object]:
        raise AssertionError("compass ran")

    monkeypatch.setattr(fabric_adapter, "run_compass_change_set", fail_if_called)
    monkeypatch.setattr(fabric_adapter, "activate_relay_plugin", fake_activate)
    monkeypatch.setattr(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory([]))

    runtime = fabric_adapter.CompassRuntime()
    await runtime.start({"config": _agent_config()})

    result = await runtime.invoke(
        _request(_run_context(workspace="w")), _runtime_context(_minimal_relay_telemetry(tmp_path))
    )

    assert result.status is contract.AgentRunStatus.FAILED
    assert "ambient user or project configuration" in result.output["response"]
    assert activated == []


@pytest.mark.parametrize("teardown_fails", [False, True])
async def test_relay_refuses_plugin_config_inherited_during_activation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_relay_config: Path, teardown_fails: bool
) -> None:
    inherited = SimpleNamespace(
        report={
            "config": {
                "diagnostics": [
                    {
                        "code": "plugin.configuration_inherited",
                        "level": "warning",
                        "message": "inherited plugin configuration from discovered file: /home/user/plugins.toml",
                    }
                ]
            }
        }
    )

    @asynccontextmanager
    async def fake_activate(config: Any) -> AsyncGenerator[SimpleNamespace, None]:
        try:
            yield inherited
        finally:
            if teardown_fails:
                raise RuntimeError("teardown broke")

    async def fail_if_called(**kwargs: Any) -> tuple[CompassResult, object]:
        raise AssertionError("compass ran")

    monkeypatch.setattr(fabric_adapter, "run_compass_change_set", fail_if_called)
    monkeypatch.setattr(fabric_adapter, "activate_relay_plugin", fake_activate)
    monkeypatch.setattr(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory([]))

    runtime = fabric_adapter.CompassRuntime()
    await runtime.start({"config": _agent_config()})

    result = await runtime.invoke(
        _request(_run_context(workspace="w")), _runtime_context(_minimal_relay_telemetry(tmp_path))
    )

    assert result.status is contract.AgentRunStatus.FAILED
    assert "/home/user/plugins.toml" in result.output["response"]


# Relay's teardown error when ATIF export did not reach Intake in time.
_DELIVERY_FAILURE = (
    "registration failed: dynamic plugin teardown failed: registration failed: plugin teardown failed: "
    "observability registration 'nemo-relay-plugin.v1.observability:1:atif.shutdown' reported a delivery "
    "failure: registration failed: ATIF runtime delivery failures: atif.remote_delivery_failed (1)"
)


def _activation_whose_teardown_fails(error: BaseException | None = None) -> Any:
    @asynccontextmanager
    async def fake_activate(config: Any) -> AsyncGenerator[SimpleNamespace, None]:
        try:
            yield _clean_activation()
        finally:
            raise error if error is not None else RuntimeError(_DELIVERY_FAILURE)

    return fake_activate


async def test_a_finished_run_survives_a_telemetry_delivery_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated_relay_config: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The run's own trace is a side output; losing it must not discard the result."""

    async def fake_run_compass_change_set(**kwargs: Any) -> tuple[CompassResult, object]:
        return CompassResult(summary="done"), object()

    monkeypatch.setattr(fabric_adapter, "run_compass_change_set", fake_run_compass_change_set)
    monkeypatch.setattr(fabric_adapter, "activate_relay_plugin", _activation_whose_teardown_fails())
    monkeypatch.setattr(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory([]))
    monkeypatch.setenv("COMPASS_TEST_ENV", "original")
    telemetry = _minimal_relay_telemetry(tmp_path)
    telemetry.env = {"COMPASS_TEST_ENV": "invocation"}

    result = await fabric_adapter.CompassRuntime().invoke(_request(_run_context()), _runtime_context(telemetry))

    assert result.status is contract.AgentRunStatus.SUCCEEDED
    assert result.output["compass_result"]["summary"] == "done"
    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 1
    assert warnings[0].exc_info is not None
    assert "atif.remote_delivery_failed" in caplog.text
    assert os.environ["COMPASS_TEST_ENV"] == "original"


@pytest.mark.parametrize("explicit_cause", [False, True])
async def test_a_failed_run_reports_its_own_error_when_teardown_also_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated_relay_config: Path,
    caplog: pytest.LogCaptureFixture,
    explicit_cause: bool,
) -> None:
    original_cause = ValueError("original cause")
    analysis_error = RuntimeError("analysis broke")

    async def fake_run_compass_change_set(**kwargs: Any) -> tuple[CompassResult, object]:
        try:
            raise original_cause
        except ValueError as cause:
            if explicit_cause:
                raise analysis_error from cause
            raise analysis_error

    monkeypatch.setattr(fabric_adapter, "run_compass_change_set", fake_run_compass_change_set)
    monkeypatch.setattr(fabric_adapter, "activate_relay_plugin", _activation_whose_teardown_fails())
    monkeypatch.setattr(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory([]))

    result = await fabric_adapter.CompassRuntime().invoke(
        _request(_run_context()), _runtime_context(_minimal_relay_telemetry(tmp_path))
    )

    assert result.status is contract.AgentRunStatus.FAILED
    assert result.output["response"] == "analysis broke"
    # Re-raising inside the teardown handler would replace the implicit cause
    # even though the earlier teardown warning still prints the original chain.
    assert analysis_error.__context__ is original_cause
    assert analysis_error.__cause__ is (original_cause if explicit_cause else None)
    assert "original cause" in caplog.text
    assert "atif.remote_delivery_failed" in caplog.text


@pytest.mark.parametrize("error_type", [asyncio.CancelledError, SystemExit, KeyboardInterrupt])
@pytest.mark.parametrize("teardown_fails", [False, True])
async def test_body_control_flow_is_not_replaced_by_teardown_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated_relay_config: Path,
    error_type: type[BaseException],
    teardown_fails: bool,
) -> None:
    error = error_type("stop analysis")

    async def fail(request: Any, **kwargs: Any) -> CompassResult:
        raise error

    @asynccontextmanager
    async def clean_activate(config: Any) -> AsyncGenerator[SimpleNamespace, None]:
        yield _clean_activation()

    monkeypatch.setattr(fabric_adapter.CompassRuntime, "_run_analysis", staticmethod(fail))
    monkeypatch.setattr(
        fabric_adapter,
        "activate_relay_plugin",
        _activation_whose_teardown_fails() if teardown_fails else clean_activate,
    )
    telemetry = _minimal_relay_telemetry(tmp_path)
    telemetry.env = {"COMPASS_TEST_ENV": "invocation"}
    monkeypatch.delenv("COMPASS_TEST_ENV", raising=False)

    with pytest.raises(error_type) as raised:
        await fabric_adapter.CompassRuntime().invoke(_request(), _runtime_context(telemetry))
    assert raised.value is error
    assert "COMPASS_TEST_ENV" not in os.environ


@pytest.mark.parametrize("error_type", [asyncio.CancelledError, SystemExit, KeyboardInterrupt])
async def test_teardown_control_flow_is_not_swallowed_after_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_relay_config: Path, error_type: type[BaseException]
) -> None:
    error = error_type("stop teardown")

    async def succeed(request: Any, **kwargs: Any) -> CompassResult:
        return CompassResult(summary="done")

    monkeypatch.setattr(fabric_adapter.CompassRuntime, "_run_analysis", staticmethod(succeed))
    monkeypatch.setattr(fabric_adapter, "activate_relay_plugin", _activation_whose_teardown_fails(error))
    with pytest.raises(error_type) as raised:
        await fabric_adapter.CompassRuntime().invoke(_request(), _runtime_context(_minimal_relay_telemetry(tmp_path)))
    assert raised.value is error


@pytest.mark.parametrize("stage", ["analysis", "teardown"])
async def test_task_cancellation_remains_cancellation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_relay_config: Path, stage: str
) -> None:
    entered = asyncio.Event()
    blocked = asyncio.Event()

    async def analysis(request: Any, **kwargs: Any) -> CompassResult:
        if stage == "analysis":
            entered.set()
            await blocked.wait()
        return CompassResult(summary="done")

    @asynccontextmanager
    async def activate(config: Any) -> AsyncGenerator[SimpleNamespace, None]:
        try:
            yield _clean_activation()
        finally:
            if stage == "teardown":
                entered.set()
                await blocked.wait()
            else:
                raise RuntimeError(_DELIVERY_FAILURE)

    monkeypatch.setattr(fabric_adapter.CompassRuntime, "_run_analysis", staticmethod(analysis))
    monkeypatch.setattr(fabric_adapter, "activate_relay_plugin", activate)
    telemetry = _minimal_relay_telemetry(tmp_path)
    telemetry.env = {"COMPASS_TEST_ENV": "invocation"}
    monkeypatch.delenv("COMPASS_TEST_ENV", raising=False)
    task = asyncio.create_task(fabric_adapter.CompassRuntime().invoke(_request(), _runtime_context(telemetry)))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()
        assert "COMPASS_TEST_ENV" not in os.environ
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


async def test_activation_failure_does_not_run_analysis(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_relay_config: Path
) -> None:
    @asynccontextmanager
    async def fail_activate(config: Any) -> AsyncGenerator[SimpleNamespace, None]:
        raise RuntimeError("activation broke")
        yield _clean_activation()

    analysis = mock.AsyncMock()
    monkeypatch.setattr(fabric_adapter.CompassRuntime, "_run_analysis", analysis)
    monkeypatch.setattr(fabric_adapter, "activate_relay_plugin", fail_activate)
    result = await fabric_adapter.CompassRuntime().invoke(
        _request(), _runtime_context(_minimal_relay_telemetry(tmp_path))
    )
    assert result.status is contract.AgentRunStatus.FAILED
    assert result.output["response"] == "activation broke"
    analysis.assert_not_awaited()


@pytest.mark.parametrize("delivery_fails", [False, True])
@pytest.mark.parametrize("body_outcome", ["success", "callback-error", "cancelled"])
async def test_current_relay_atif_delivery_and_callback_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated_relay_config: Path,
    caplog: pytest.LogCaptureFixture,
    delivery_fails: bool,
    body_outcome: str,
) -> None:
    """Exercise the installed Relay host/exporter, not a fake activation.

    A short explicit exporter deadline keeps the regression quick; the delayed
    receiver still accepts the trajectory, just as a busy Intake may do.
    """
    received: list[dict[str, Any]] = []
    accepted = asyncio.Event()

    async def ingest(request: web.Request) -> web.Response:
        received.append(await request.json())
        if delivery_fails:
            await asyncio.sleep(0.2)
        accepted.set()
        return web.Response(status=201)

    app = web.Application()
    app.router.add_post("/ingest/atif", ingest)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    config_path = tmp_path / "relay-real.json"
    config_path.write_text(
        json.dumps(
            {
                "relay": {
                    "config": {
                        "version": 1,
                        "components": [
                            {
                                "kind": "observability",
                                "config": {
                                    "version": 4,
                                    "atif": {
                                        "enabled": True,
                                        "agent_name": "compass",
                                        "storage": [
                                            {
                                                "type": "http",
                                                "endpoint": f"http://127.0.0.1:{port}/ingest/atif",
                                                "timeout_millis": 50 if delivery_fails else 3000,
                                            }
                                        ],
                                    },
                                },
                            }
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    callback_error = ValueError("callback broke") if body_outcome == "callback-error" else asyncio.CancelledError()
    manager = EventManager()

    async def execute(context: ExecutePythonContext) -> ExecutePythonContext:
        raise callback_error

    async def analysis(**kwargs: Any) -> tuple[CompassResult, object]:
        async with relay_compat.relay_scope(manager, kwargs["relay_scope_name"]):
            if body_outcome != "success":
                await manager.run_middleware(MIDDLEWARE_EXECUTE_PYTHON, ExecutePythonContext(code="fails"), execute)
        return CompassResult(summary="done"), object()

    monkeypatch.setattr(fabric_adapter, "run_compass_change_set", analysis)
    monkeypatch.setattr(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory([]))
    telemetry = contract.RuntimeTelemetryContext(relay_enabled=True, config_path=str(config_path), env={})
    try:
        if body_outcome == "cancelled":
            with pytest.raises(asyncio.CancelledError) as raised:
                await fabric_adapter.CompassRuntime().invoke(_request(_run_context()), _runtime_context(telemetry))
            assert raised.value is callback_error
        else:
            result = await fabric_adapter.CompassRuntime().invoke(_request(_run_context()), _runtime_context(telemetry))
            if body_outcome == "success":
                assert result.status is contract.AgentRunStatus.SUCCEEDED
                assert result.output["compass_result"]["summary"] == "done"
            else:
                assert result.status is contract.AgentRunStatus.FAILED
                assert result.output["response"] == "callback broke"
        await asyncio.wait_for(accepted.wait(), timeout=5)
        assert received
        assert not any(manager._middleware.values())
        if delivery_fails:
            assert "atif.remote_delivery_failed" in caplog.text
        else:
            assert "atif.remote_delivery_failed" not in caplog.text
    finally:
        await runner.cleanup()


async def test_without_relay_the_agent_runs_unscoped() -> None:
    """Relay is opt-in per invocation; Fabric says when."""
    seen: dict[str, Any] = {}

    async def fake_run_compass_change_set(**kwargs: Any) -> tuple[CompassResult, object]:
        seen.update(kwargs)
        return CompassResult(summary="done"), object()

    runtime = fabric_adapter.CompassRuntime()
    await runtime.start({"config": _agent_config()})

    with (
        mock.patch.object(fabric_adapter, "run_compass_change_set", fake_run_compass_change_set),
        mock.patch.object(fabric_adapter, "get_async_task_nemo_client", _stub_client_factory([])),
    ):
        await runtime.invoke(_request(_run_context(workspace="w")), _runtime_context(None))

    assert seen["relay_scope_name"] is None
