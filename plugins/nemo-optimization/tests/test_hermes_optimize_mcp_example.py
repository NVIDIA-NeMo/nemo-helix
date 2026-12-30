# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The hermes-optimize MCP example is self-contained: its analyzer, config and scoring all resolve.

No model is called. The example's value is that a Hermes run against it needs nothing outside this
repository, so these tests pin the three pieces that would otherwise only be checked by a live run.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from nemo_optimization.backends.optuna.fabric_trial import _build_metrics
from nhx_evals_sdk.agent_eval.metrics import ToolCallCountMetric
from nhx_evals_sdk.metrics.tunable_rag_evaluator import TunableRagEvaluatorMetric

#: The Hermes adapter is an optional harness, not a platform dependency. It is pinned
#: `python_version < '3.14'` in the pyprojects that ship it, so it is genuinely absent on 3.14 --
#: and a user who does not run Hermes never installs it either. Tests that need Fabric to *plan* a
#: Hermes config skip rather than fail when it is missing; the ones that only read YAML still run.
requires_hermes_adapter = pytest.mark.skipif(
    importlib.util.find_spec("nemo_fabric_adapters.hermes") is None,
    reason="the nemo-fabric Hermes adapter is not installed (it is unavailable on Python 3.14)",
)

_EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "hermes-optimize"
# Loaded from the bundle rather than imported: the bundle is a workspace member the platform venv
# installs, but a test run synced without `--all-packages` must still exercise the fixture.
_SERVER_PATH = _EXAMPLE / "phishing_analyzer_mcp" / "server.py"
# The example proper runs the real analyzer; the mock variant is what these tests can spawn.
_CONFIG = yaml.safe_load((_EXAMPLE / "optimize-mcp-mock.yaml").read_text(encoding="utf-8"))
_LIVE_CONFIG = yaml.safe_load((_EXAMPLE / "optimize-mcp.yaml").read_text(encoding="utf-8"))
_DATASET = json.loads((_EXAMPLE / "dataset-mcp.json").read_text(encoding="utf-8"))


def _server_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("hermes_optimize_phishing_analyzer", _SERVER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _email(row: dict[str, str]) -> str:
    """The instruction the optimizer builds from a row (``_row_instruction``): ``subject\\n\\nbody``."""
    return f"{row['subject']}\n\n{row['body']}"


def test_the_mock_analyzer_replays_each_row_s_canned_analysis() -> None:
    """The judge scores the coordinator against the row label, so the replayed analysis must agree with it."""
    server = _server_module()
    analyze, load_responses = server.analyze, server.load_responses

    responses = load_responses(_EXAMPLE / "dataset-mcp.json")
    for row in _DATASET:
        verbatim = analyze(_email(row), responses)
        assert verbatim["label"] == row["label"] == row["analysis"]["label"], row["id"]
        assert verbatim["matched"] == "exact"
        # Framing around the email is tolerated as long as the body is intact, whether the agent
        # wrapped the body alone or the full subject + body (which matches both of the row's keys)...
        for wrapped in (row["body"], _email(row)):
            framed = analyze(f"Please analyze this:\n{wrapped}\nThanks", responses)
            assert (framed["label"], framed["matched"]) == (row["label"], "body"), row["id"]
    # ...but an edited body is not analyzed: the fixture is the input-binding check.
    edited = analyze(_DATASET[0]["body"].replace("iPhone", "laptop"), responses)
    assert (edited["label"], edited["matched"]) == ("unknown", "none")


async def test_the_analyzer_serves_its_tool_over_mcp_stdio() -> None:
    """Hermes reaches the analyzer as a stdio MCP server, so exercise that transport, not the function."""
    params = StdioServerParameters(command=sys.executable, args=[str(_SERVER_PATH)])
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        assert [tool.name for tool in tools.tools] == ["email_phishing_analyzer"]
        result = await session.call_tool("email_phishing_analyzer", {"text": _email(_DATASET[0])})
    assert result.structuredContent is not None
    assert result.structuredContent["label"] == "phishing"


def test_the_example_config_declares_the_bundled_server_and_the_exactly_once_evaluator() -> None:
    server = _CONFIG["mcp"]["servers"]["email-phishing-analyzer"]
    assert server == {
        "transport": "stdio",
        "url": "python3",
        "args": ["phishing_analyzer_mcp/server.py"],
        "exposure": "harness_native",
    }
    assert "run_hook" not in _CONFIG["eval"]
    assert _CONFIG["eval"]["fabric"]["capture_trajectory"] is True  # the evaluator reads the trajectory

    metrics = _build_metrics(_CONFIG, _CONFIG["eval"])
    (exactly_once,) = [metric for metric in metrics if isinstance(metric, ToolCallCountMetric)]
    assert (exactly_once.tool_name, exactly_once.expected_calls) == (
        "mcp__email_phishing_analyzer__email_phishing_analyzer",
        1,
    )
    # Every study objective must be an output some evaluator actually emits.
    emitted = {spec.name for metric in metrics for spec in metric.output_spec()}
    for objective in _CONFIG["optimizer"]["eval_metrics"].values():
        assert objective["evaluator_name"] in emitted, objective


def test_the_trial_config_spawns_the_server_from_the_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hermes launches stdio servers from the task workspace, so the trial config must carry an absolute path."""
    from nemo_optimization.backends.optuna.fabric_trial import _runtime_agent_config

    monkeypatch.chdir(_EXAMPLE)
    (script,) = _runtime_agent_config(_CONFIG)["mcp"]["servers"]["email-phishing-analyzer"]["args"]
    assert Path(script).is_absolute() and Path(script) == _SERVER_PATH


@pytest.mark.parametrize("config", [_CONFIG, _LIVE_CONFIG], ids=["mock", "live"])
def test_the_judge_has_room_to_write_its_score(config: dict[str, Any]) -> None:
    """A judge that thinks can use up a small limit first, so thinking is off and the limit leaves room."""
    (judge,) = [m for m in _build_metrics(config, config["eval"]) if isinstance(m, TunableRagEvaluatorMetric)]
    assert judge.inference is not None
    assert judge.inference.model_dump(exclude_none=True) == {
        "max_tokens": 2048,
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
    }


@requires_hermes_adapter
def test_fabric_accepts_the_example_agent_config() -> None:
    """The MCP block must survive Fabric's own validation and planning, not just our YAML reading."""
    pytest.importorskip("nemo_fabric")
    from nemo_fabric import Fabric, FabricConfig

    agent = {key: value for key, value in _CONFIG.items() if key not in {"optimizer", "eval"}}
    plan = Fabric().plan(FabricConfig.from_mapping(agent))
    servers = plan.capability_plan["mcp_servers"]
    assert servers["email-phishing-analyzer"]["args"] == ["phishing_analyzer_mcp/server.py"]


def test_the_mock_variant_differs_from_the_example_only_in_how_the_server_is_launched() -> None:
    """The example (real server) and its mock variant must be the same study; only the tool changes."""
    live_server = _LIVE_CONFIG["mcp"]["servers"]["email-phishing-analyzer"]
    assert live_server == {
        "transport": "stdio",
        "url": "${PHISHING_MCP_BIN}",
        "env": {"NVIDIA_API_KEY": "${PHISHING_ANALYZER_API_KEY}"},
        "exposure": "harness_native",
    }
    strip = {"metadata", "mcp"}
    assert {k: v for k, v in _LIVE_CONFIG.items() if k not in strip} == {
        k: v for k, v in _CONFIG.items() if k not in strip
    }
    # The same evaluators build, so the two variants score on identical objectives.
    live_types = sorted(type(m).__name__ for m in _build_metrics(_LIVE_CONFIG, _LIVE_CONFIG["eval"]))
    assert live_types == sorted(type(m).__name__ for m in _build_metrics(_CONFIG, _CONFIG["eval"]))


@requires_hermes_adapter
def test_fabric_accepts_the_example_with_its_credential_in_env(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("nemo_fabric")
    import os

    from nemo_fabric import Fabric, FabricConfig

    # The optimizer expands ${VAR} on load; do the same here with placeholder values.
    monkeypatch.setenv("PHISHING_MCP_BIN", "/opt/analyzer/.venv/bin/email-phishing-analyzer-mcp")
    monkeypatch.setenv("PHISHING_ANALYZER_API_KEY", "placeholder")
    agent = json.loads(
        os.path.expandvars(json.dumps({k: v for k, v in _LIVE_CONFIG.items() if k not in {"optimizer", "eval"}}))
    )
    server = Fabric().plan(FabricConfig.from_mapping(agent)).capability_plan["mcp_servers"]["email-phishing-analyzer"]
    assert server["url"] == "/opt/analyzer/.venv/bin/email-phishing-analyzer-mcp"
    assert server["env"] == {"NVIDIA_API_KEY": "placeholder"}
