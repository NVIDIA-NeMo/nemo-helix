# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nemo compass analyze`` — run the Compass analyst on an agent's telemetry."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
import respx
import typer
from click.testing import Result
from nemo_compass_plugin.analyst import CompassContext
from nemo_compass_plugin.testing.cli import (
    BASE_URL,
    CONFIGURED_DEFAULT,
    CONFIGURED_FAST,
    FakeCompassAPI,
    WireState,
    page_json,
)
from nemo_helix_plugin.agents import context_defaults
from typer.testing import CliRunner

runner = CliRunner()

COMPASS_AGENT = {"name": "compass-analyst", "plugin_managed_agent": {"type": "compass.analyst"}}
JOB = {"name": "job-1", "status": "created"}


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """The models chosen at ``nemo setup``, read from the active CLI context."""
    configured = SimpleNamespace(default_model=CONFIGURED_DEFAULT, fast_model=CONFIGURED_FAST)
    monkeypatch.setattr(context_defaults, "get_context", lambda: configured)


@pytest.fixture
def unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(context_defaults, "get_context", lambda: SimpleNamespace(default_model=None, fast_model=None))


@pytest.fixture
def compass_agent(api: FakeCompassAPI) -> None:
    api.on("GET", "/agents", page_json([COMPASS_AGENT]))
    api.on("POST", "/jobs/execute", JOB)


def _invoke(app: typer.Typer, *args: str) -> Result:
    return runner.invoke(app, ["compass", "analyze", *args])


def _submitted(api: FakeCompassAPI) -> Any:
    [submit] = [request for request in api.requests if request.method == "POST"]
    assert submit.path == "/jobs/execute"
    return submit.body


@pytest.mark.usefixtures("configured", "compass_agent")
def test_submits_the_compass_agent_with_the_configured_models(app: typer.Typer, api: FakeCompassAPI) -> None:
    result = _invoke(app, "my-agent")

    assert result.exit_code == 0, result.output
    lookup = api.requests[0]
    assert (lookup.method, lookup.path) == ("GET", "/agents")
    assert json.loads(lookup.params["filter"]) == {"plugin_managed_agent.type": "compass.analyst"}
    assert _submitted(api)["spec"] == {
        "agent": "compass-analyst",
        "context": {"agent": "my-agent", "default_model": CONFIGURED_DEFAULT, "fast_model": CONFIGURED_FAST},
    }
    assert json.loads(result.stdout) == JOB
    assert f"Using the configured default model for context.default_model: {CONFIGURED_DEFAULT}" in result.stderr
    assert "nemo jobs watch job-1 --workspace default" in result.stderr


@pytest.mark.usefixtures("configured", "compass_agent")
def test_optional_flags_reach_the_context(app: typer.Typer, api: FakeCompassAPI) -> None:
    result = _invoke(
        app,
        "my-agent",
        "--since",
        "2026-11-01T00:00:00Z",
        "--evaluation-id",
        "eval-7",
        "--default-model",
        "default/big",
        "--fast-model",
        "default/small",
        "--workspace",
        "research",
    )

    assert result.exit_code == 0, result.output
    assert {request.workspace for request in api.requests} == {"research"}
    assert _submitted(api)["spec"]["context"] == {
        "agent": "my-agent",
        "default_model": "default/big",
        "fast_model": "default/small",
        "since": "2026-11-01T00:00:00Z",
        "evaluation_id": "eval-7",
    }
    assert "Using the configured" not in result.stderr


@pytest.mark.usefixtures("configured", "compass_agent")
def test_an_explicit_default_model_still_takes_the_configured_fast_model(app: typer.Typer, api: FakeCompassAPI) -> None:
    result = _invoke(app, "my-agent", "--default-model", "default/big")

    assert result.exit_code == 0, result.output
    context = _submitted(api)["spec"]["context"]
    assert (context["default_model"], context["fast_model"]) == ("default/big", CONFIGURED_FAST)


@pytest.mark.usefixtures("configured", "compass_agent")
def test_a_malformed_since_fails_before_any_request(app: typer.Typer, api: FakeCompassAPI) -> None:
    result = _invoke(app, "my-agent", "--since", "last tuesday")

    assert result.exit_code == 2
    assert "since" in result.output
    assert api.requests == []


@pytest.mark.usefixtures("unconfigured", "compass_agent")
def test_no_model_given_or_configured_fails_before_any_request(app: typer.Typer, api: FakeCompassAPI) -> None:
    result = _invoke(app, "my-agent")

    assert result.exit_code != 0
    assert "No default model is configured" in " ".join(result.output.split())
    assert api.requests == []


@pytest.mark.usefixtures("configured")
def test_a_workspace_without_a_compass_agent_submits_nothing(app: typer.Typer, api: FakeCompassAPI) -> None:
    api.on("GET", "/agents", page_json([]))

    result = _invoke(app, "my-agent")

    assert result.exit_code == 1
    output = " ".join(result.output.split())
    assert "Error: Workspace 'default' has no Compass agent" in output
    assert "nemo agents create compass.analyst" in output
    assert "Unexpected error" not in output
    assert [request.method for request in api.requests] == ["GET"]


@pytest.mark.usefixtures("configured")
def test_code_prints_the_typed_client_call(app: typer.Typer, api: FakeCompassAPI) -> None:
    result = _invoke(app, "my-agent", "--evaluation-id", "eval-7", "-f", "code")

    assert result.exit_code == 0, result.output
    assert api.requests == []
    assert "client.analyze(" in result.stdout
    assert "target_agent='my-agent'" in result.stdout or 'target_agent="my-agent"' in result.stdout
    # The SDK never reads the CLI config, so the snippet carries the configured models.
    assert CONFIGURED_DEFAULT in result.stdout
    assert CONFIGURED_FAST in result.stdout


@pytest.mark.usefixtures("configured")
@pytest.mark.parametrize(
    ("analyze_args", "context"),
    [
        ([], {}),
        (
            ["--since", "2026-11-01T00:00:00Z", "--evaluation-id", "eval-7", "--default-model", "default/big"],
            {"since": "2026-11-01T00:00:00Z", "evaluation_id": "eval-7", "default_model": "default/big"},
        ),
    ],
    ids=["defaults", "every-flag"],
)
def test_submits_the_same_job_as_agents_execute(
    app: typer.Typer, api: FakeCompassAPI, state: WireState, analyze_args: list[str], context: dict[str, str]
) -> None:
    """The acceptance criterion: the same request body as the equivalent ``nemo agents execute``."""
    from nemo_agents_plugin.cli import AgentsCLI
    from nemo_agents_plugin.jobs.execute import ExecuteAgentJob
    from nemo_helix_plugin.commands import add_job_commands

    api.on("GET", "/agents", page_json([COMPASS_AGENT]))
    api.on(
        "GET",
        "/agents/compass-analyst",
        {**COMPASS_AGENT, "context_schema": CompassContext.model_json_schema()},
    )
    api.on("POST", "/jobs/execute", JOB)

    analyze = _invoke(app, "my-agent", *analyze_args)
    assert analyze.exit_code == 0, analyze.output
    from_analyze = _submitted(api)

    api.requests.clear()
    agents = typer.Typer()

    @agents.callback()
    def _root(ctx: typer.Context) -> None:
        ctx.obj = state

    add_job_commands(agents, {"execute": ExecuteAgentJob}, cli=AgentsCLI())
    spec = {"context": {"agent": "my-agent", **context}}
    # The generated submit posts on its own short-lived httpx client, not the CLI state's.
    with respx.mock:
        submit = respx.post(f"{BASE_URL}/apis/agents/v2/workspaces/default/jobs/execute").respond(json=JOB)
        execute = runner.invoke(
            agents,
            ["execute", "--agent", "compass-analyst", "--spec", json.dumps(spec)],
            env={"NHX_BASE_URL": BASE_URL},
        )
    assert execute.exit_code == 0, execute.output

    assert from_analyze == json.loads(submit.calls.last.request.content)
