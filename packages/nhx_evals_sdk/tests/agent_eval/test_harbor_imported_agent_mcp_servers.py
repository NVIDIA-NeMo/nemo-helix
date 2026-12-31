# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""An imported agent given a run's MCP servers, through the installed Harbor and an environment that does nothing."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("harbor", reason="the agents here subclass Harbor's BaseAgent and run through its Job")

from harbor.agents.base import BaseAgent
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.factory import AgentFactory
from harbor.environments.base import BaseEnvironment, ExecResult
from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import (
    HarborEnvironmentConfig,
    HarborRuntimeConfig,
    _build_native_job,
    _refuse_agent_without_mcp_servers_argument,
)

_MODULE = "imported_agent_mcp_servers_probe"
_TASK_SERVERS = """
[[environment.mcp_servers]]
name = "docs"
url = "https://task.example.com/sse"

[[environment.mcp_servers]]
name = "tickets"
url = "https://tickets.example.com/sse"
"""


class _Environment(BaseEnvironment):
    @staticmethod
    def type() -> str:
        return "noop"

    def _validate_definition(self) -> None: ...

    async def start(self, force_build: bool) -> None: ...

    async def stop(self, delete: bool) -> None: ...

    async def upload_file(self, source_path: Path | str, target_path: str) -> None: ...

    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None: ...

    async def download_file(self, source_path: str, target_path: Path | str) -> None: ...

    async def download_dir(self, source_dir: str, target_dir: Path | str) -> None: ...

    async def exec(self, command: str, *args: Any, **kwargs: Any) -> ExecResult:
        return ExecResult(stdout="", stderr="", return_code=0)


class _BrokenEnvironment(_Environment):
    """Can't be created, because a call it makes rejects an argument with the same name as the agent's."""

    def __init__(self, *args: Any, **kwargs: Any):
        raise TypeError("connect() got an unexpected keyword argument 'mcp_servers'")


class _Agent(BaseAgent):
    """Declares no capabilities, as a custom agent does by default."""

    given: dict[str, dict[str, str | None]] = {}

    @staticmethod
    def name() -> str:
        return "custom"

    def version(self) -> str:
        return "1"

    async def setup(self, environment: BaseEnvironment) -> None:
        task = self.logs_dir.parent.name.partition("__")[0]
        self.given[task] = {server.name: server.url for server in self.mcp_servers}

    async def run(self, *args: Any, **kwargs: Any) -> None: ...


class _McpAgent(_Agent):
    capabilities = AgentCapabilities(mcp_servers=True)


class _NarrowAgent(_Agent):
    """Its constructor has no ``mcp_servers`` argument, so Harbor can't create it with any."""

    def __init__(self, logs_dir: Path, model_name: str | None = None, logger: Any = None, extra_env: Any = None):
        super().__init__(logs_dir, model_name, logger, extra_env=extra_env)


class _BrokenAgent(_McpAgent):
    """Takes MCP servers, but a call it makes with them rejects them."""

    def __init__(self, *args: Any, **kwargs: Any):
        raise TypeError("connect() got an unexpected keyword argument 'mcp_servers'")


def _connect(*, timeout: int = 0) -> None: ...


class _BrokenNewAgent(_McpAgent):
    """Takes MCP servers, but its ``__new__`` calls a helper that rejects them, so the error ends in ``__new__``."""

    def __new__(cls, *args: Any, mcp_servers: Any = None, **kwargs: Any) -> Any:
        options = {"mcp_servers": mcp_servers}
        _connect(**options)
        return super().__new__(cls)


class _AgentWithoutEnv(_McpAgent):
    """Takes MCP servers, but not the variables Harbor also passes to every agent."""

    def __init__(self, logs_dir: Path, model_name: str | None = None, logger: Any = None, mcp_servers: Any = None):
        super().__init__(logs_dir, model_name, logger, mcp_servers)


async def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: type[_Agent],
    environment: type[_Environment] = _Environment,
) -> list[dict[str, Any] | None]:
    """Run ``agent`` over a task with its own MCP servers and one without; returns each trial's exception."""
    monkeypatch.setitem(sys.modules, _MODULE, sys.modules[__name__])
    monkeypatch.setattr(_Agent, "given", {})
    for name, servers in (("plain", ""), ("tools", _TASK_SERVERS)):
        task = tmp_path / "dataset" / name
        (task / "environment").mkdir(parents=True)
        (task / "tests").mkdir()
        (task / "environment" / "Dockerfile").write_text("FROM scratch\n")
        (task / "tests" / "test.sh").write_text("exit 0\n")
        (task / "instruction.md").write_text("Do it.\n")
        (task / "task.toml").write_text(f'[task]\nname = "probe/{name}"\n{servers}')
    config = HarborRuntimeConfig.model_validate(
        {
            "jobs_dir": tmp_path / "jobs",
            "job_name": "job",
            "agent_import_path": f"{_MODULE}:{agent.__name__}",
            "mcp_servers": [{"name": "docs", "url": "https://run.example.com/sse"}],
            "environment": HarborEnvironmentConfig(import_path=f"{_MODULE}:{environment.__name__}"),
        }
    )
    job_dir, run_job = _build_native_job(config, tmp_path / "dataset", None, env_templates={})
    await run_job()
    return [json.loads(path.read_text())["exception_info"] for path in job_dir.glob("*/result.json")]


async def test_an_imported_agent_gets_the_runs_servers_and_its_tasks_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _run(tmp_path, monkeypatch, _McpAgent)

    assert _Agent.given == {
        "plain": {"docs": "https://run.example.com/sse"},
        # The run's `docs` replaces the task's.
        "tools": {"docs": "https://run.example.com/sse", "tickets": "https://tickets.example.com/sse"},
    }


async def test_an_imported_agent_that_declares_no_mcp_support_fails_each_trial_saying_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _run(tmp_path, monkeypatch, _Agent)

    assert len(errors) == 2
    for error in errors:
        assert error is not None
        assert "Agent 'custom' does not support MCP servers" in error["exception_message"]
    assert _Agent.given == {}


async def test_an_imported_agent_whose_constructor_takes_no_mcp_servers_fails_the_run_saying_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harbor's own error is a task group's, whose message names neither the agent nor the cause."""
    with pytest.raises(ValueError, match=r"does not support MCP servers.*_NarrowAgent.*'mcp_servers'"):
        await _run(tmp_path, monkeypatch, _NarrowAgent)


@pytest.mark.parametrize(
    ("agent", "environment", "message"),
    [
        (_McpAgent, _BrokenEnvironment, r"connect\(\) .* 'mcp_servers'"),
        (_BrokenAgent, _Environment, r"connect\(\) .* 'mcp_servers'"),
        (_BrokenNewAgent, _Environment, r"connect\(\) .* 'mcp_servers'"),
        (_AgentWithoutEnv, _Environment, "'extra_env'"),
    ],
)
async def test_another_creation_error_is_not_reported_as_missing_mcp_support(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: type[_Agent],
    environment: type[_Environment],
    message: str,
) -> None:
    with pytest.raises(ExceptionGroup) as excinfo:
        await _run(tmp_path, monkeypatch, agent, environment)
    assert excinfo.group_contains(TypeError, match=message)


def test_an_error_beside_the_missing_argument_is_not_hidden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, _MODULE, sys.modules[__name__])
    with pytest.raises(TypeError) as excinfo:
        AgentFactory.create_agent_from_import_path(f"{_MODULE}:_NarrowAgent", logs_dir=tmp_path, mcp_servers=[])
    missing = excinfo.value

    _refuse_agent_without_mcp_servers_argument(ExceptionGroup("trials", [missing, RuntimeError("disk full")]))

    with pytest.raises(ValueError, match="does not support MCP servers"):
        _refuse_agent_without_mcp_servers_argument(ExceptionGroup("trials", [ExceptionGroup("trial", [missing])]))
