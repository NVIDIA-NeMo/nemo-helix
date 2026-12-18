# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""CLI tests for ``nemo agents redeploy``.

``redeploy`` wraps the forced four-step "iterate on a deployed agent" dance
(``undeploy`` -> ``delete`` -> ``create`` -> ``deploy``) into one command,
because the agent entity is immutable by name (``create`` 409s on a duplicate)
and there is no update route. These tests pin the user-visible contract:

- **Sequence order:** undeploy live deployments, delete the entity, recreate
  from the new config, then deploy.
- **Fail-fast:** an invalid config aborts *before* any teardown (zero side
  effects).
- **Confirmation:** ``--yes`` skips the prompt; declining aborts with no calls.
- **Idempotent skips:** no live deployments -> no deployment DELETE; agent
  already absent -> no agent DELETE, still proceeds to create.
- **``--wait`` exit codes:** running -> exit 0; failed -> exit 1.
- **Hybrid arg detection:** omitted runtime flags reuse the existing
  deployment; explicit flags override; disagreeing deployments error.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import patch

import click
import httpx
import pytest
from nemo_agents_plugin.cli import AgentsCLI
from nemo_helix_plugin.agents.types import RegisterAgentRequest
from typer.testing import CliRunner

runner = CliRunner()

_PATCH_PREFIX = "nemo_agents_plugin.cli"


def _page(data: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "data": data,
        "pagination": {
            "page": 1,
            "page_size": len(data),
            "current_page_size": len(data),
            "total_pages": 1,
            "total_results": len(data),
        },
    }


def _write_config(tmp_path: Path, *, config_format: str | None = "nat-workflow-v1") -> Path:
    """Write a minimal NAT-workflow agent config (no ethos fileset upload)."""
    cfg = tmp_path / "agent.yaml"
    lines = ["workflow:", "  _type: react_agent"]
    if config_format is not None:
        lines.insert(0, f"config_format: {config_format}")
    cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return cfg


class _Recorder:
    """Records (method, path) of every request and drives status polling."""

    def __init__(
        self,
        *,
        deployments: list[dict[str, Any]],
        poll_statuses: list[str | None] | None = None,
        create_agent_status: int = 201,
        subprocess_enabled: bool = True,
    ) -> None:
        self.deployments = deployments
        self.calls: list[tuple[str, str]] = []
        self.deploy_bodies: list[dict[str, Any]] = []
        self._subprocess_enabled = subprocess_enabled
        self._poll = iter(poll_statuses or ["running"])
        self._create_agent_status = create_agent_status
        self.supports_locks = True
        self.locked = False
        self.lock_id: str | None = None
        self.renewed = Event()

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.calls.append((req.method, path))
        if req.method == "GET" and path.endswith("/deployment-modes"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"mode": "subprocess", "enabled": self._subprocess_enabled, "requires_image": False},
                        {"mode": "docker", "enabled": True, "requires_image": True},
                        {"mode": "k8s", "enabled": True, "requires_image": False},
                    ],
                    "supports_redeploy_locks": self.supports_locks,
                },
            )
        if req.method == "PUT" and "/redeploy-locks/" in path:
            if self.locked:
                return httpx.Response(409, json={"detail": "Redeploy already in progress"})
            self.locked = True
            self.lock_id = path.rsplit("/", 1)[1]
            return httpx.Response(204)
        if req.method == "PATCH" and "/redeploy-locks/" in path:
            self.renewed.set()
            return httpx.Response(204)
        if req.method == "DELETE" and "/redeploy-locks/" in path:
            self.locked = False
            return httpx.Response(204)
        if req.method in {"DELETE", "POST"} and path.startswith("/apis/agents/v2/"):
            assert req.url.params.get("redeploy_lock_id") == self.lock_id
        # GET /deployments (list, for auto-detect + live filter)
        if req.method == "GET" and path.endswith("/deployments"):
            return httpx.Response(200, json=_page(self.deployments))
        # GET /deployments/{name} (wait polling)
        if req.method == "GET" and "/deployments/" in path:
            status = next(self._poll, "running")
            if status is None:
                return httpx.Response(404, json={"detail": "Deployment not found"})
            return httpx.Response(200, json={"name": "agent-new", "status": status, "endpoint": "http://x"})
        # DELETE /deployments/{name} (undeploy)
        if req.method == "DELETE" and "/deployments/" in path:
            return httpx.Response(204)
        # DELETE /agents/{name} (delete entity)
        if req.method == "DELETE" and "/agents/" in path:
            return httpx.Response(204)
        # GET /agents/{name} (idempotent existence check) — match the entity
        # route by its trailing ``/agents/{name}``, not the ``/apis/agents/v2/``
        # service prefix that every route carries.
        if req.method == "GET" and re.search(r"/agents/[^/]+$", path):
            return httpx.Response(200, json={"name": "my-agent"})
        # POST /agents (recreate)
        if req.method == "POST" and path.endswith("/agents"):
            return httpx.Response(self._create_agent_status, json={"name": "my-agent"})
        # POST /deployments (deploy)
        if req.method == "POST" and path.endswith("/deployments"):
            self.deploy_bodies.append(json.loads(req.read()))
            return httpx.Response(201, json={"name": "agent-new", "status": "pending", "agent": "my-agent"})
        return httpx.Response(404)

    def methods_for(self, needle: str) -> list[str]:
        return [m for (m, p) in self.calls if needle in p]

    def ordered_ops(self) -> list[str]:
        """A compact op sequence for order assertions."""
        ops: list[str] = []
        for method, path in self.calls:
            if method == "DELETE" and "/deployments/" in path:
                ops.append("undeploy")
            elif method == "DELETE" and re.search(r"/agents/[^/]+$", path):
                ops.append("delete")
            elif method == "POST" and path.endswith("/agents"):
                ops.append("create")
            elif method == "POST" and path.endswith("/deployments"):
                ops.append("deploy")
        return ops


# ---------------------------------------------------------------------------
# Sequence order
# ---------------------------------------------------------------------------


def test_redeploy_runs_steps_in_order(tmp_path: Path, make_cli_state) -> None:
    """undeploy -> delete -> create -> deploy, in that order."""
    rec = _Recorder(deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running"}])
    app = AgentsCLI().get_cli()

    def confirm_after_renewal(*args, **kwargs):
        assert rec.renewed.wait(timeout=5)

    with (
        patch(f"{_PATCH_PREFIX}.sleep"),
        patch("nemo_agents_plugin.cli_redeploy_lock._RENEW_INTERVAL_SECONDS", 0.02),
        patch(f"{_PATCH_PREFIX}.confirm_destructive", side_effect=confirm_after_renewal),
    ):
        result = runner.invoke(
            app,
            [
                "redeploy",
                "--agent",
                "my-agent",
                "--agent-config",
                str(_write_config(tmp_path)),
                "--yes",
                "--timeout",
                "10",
            ],
            obj=make_cli_state(rec),
        )
    assert result.exit_code == 0, result.output
    assert rec.ordered_ops() == ["undeploy", "delete", "create", "deploy"]
    assert rec.methods_for("/deployments/dep-1") == ["DELETE"]
    lock_path = next(path for method, path in rec.calls if method == "PUT")
    assert rec.calls[-1] == ("DELETE", lock_path)
    assert not rec.locked


def test_redeploy_conflict_stops_before_teardown(tmp_path: Path, make_cli_state) -> None:
    rec = _Recorder(deployments=[])
    rec.locked = True
    result = _redeploy(tmp_path, make_cli_state, rec)
    assert result.exit_code == 1
    assert "already in progress" in result.output
    assert rec.ordered_ops() == []
    assert rec.locked


@pytest.mark.parametrize("taken_over", [False, True])
def test_redeploy_lost_lease_prevents_upload_rollback(tmp_path: Path, make_cli_state, taken_over: bool) -> None:
    previous_context = click.get_current_context(silent=True)
    rec = _Recorder(deployments=[])

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "DELETE" and "/redeploy-locks/" in req.url.path:
            assert req.url.path.endswith(f"/{rec.lock_id}")
            if taken_over:
                rec.calls.append((req.method, req.url.path))
                return httpx.Response(409, json={"detail": "A different redeploy holds this lock."})
        return rec(req)

    with (
        patch(
            f"{_PATCH_PREFIX}._validate_agent_config_for_register",
            return_value=(RegisterAgentRequest(name="my-agent"), []),
        ),
        patch("nemo_agents_plugin.cli_redeploy_lock.monotonic") as clock,
    ):
        clock.return_value = 0

        def failed_upload(**kwargs):
            clock.return_value = float("inf")
            raise OSError("connection lost during upload")

        with patch(f"{_PATCH_PREFIX}._upload_ethos_fileset", side_effect=failed_upload):
            result = _redeploy(tmp_path, make_cli_state, handler)

    assert result.exit_code == 1, result.output
    assert "ownership of the redeploy lock" in result.output
    assert "Check whether another redeploy finished" in result.output
    assert "agents redeploy --agent my-agent" in result.output
    assert rec.ordered_ops() == ["delete", "create"]
    assert rec.methods_for("/redeploy-locks") == ["PUT", "DELETE"]
    assert rec.locked is taken_over
    assert click.get_current_context(silent=True) is previous_context


def test_redeploy_warns_on_older_server(tmp_path: Path, make_cli_state) -> None:
    rec = _Recorder(deployments=[])
    rec.supports_locks = False
    result = _redeploy(tmp_path, make_cli_state, rec)
    assert result.exit_code == 0, result.output
    assert "one redeploy per agent" in result.output
    assert rec.methods_for("/redeploy-locks") == []


@pytest.mark.parametrize(
    ("status", "methods"), [("running", ["GET", "DELETE", "GET", "GET"]), ("deleting", ["GET", "GET"])]
)
def test_redeploy_waits_for_reused_name(tmp_path: Path, make_cli_state, status: str, methods: list[str]) -> None:
    rec = _Recorder(
        deployments=[{"name": "dep-1", "agent": "my-agent", "status": status}],
        poll_statuses=(["running"] if status == "running" else []) + ["deleting", None],
    )
    result = _redeploy(tmp_path, make_cli_state, rec, "--name", "dep-1", "--no-wait")

    assert result.exit_code == 0, result.output
    delete_agent = rec.calls.index(("DELETE", "/apis/agents/v2/workspaces/default/agents/my-agent"))
    assert [method for method, path in rec.calls[:delete_agent] if path.endswith("/deployments/dep-1")] == methods
    assert rec.deploy_bodies[0]["name"] == "dep-1"


def test_redeploy_deletion_timeout_preserves_agent(tmp_path: Path, make_cli_state) -> None:
    runtime = {
        "deployment_mode": "docker",
        "image": "img:1",
        "environment": {"environment_spec": {"env": {"MESSAGE": "it's ready"}}},
        "use_image_entrypoint": True,
        "gateway_read_timeout_seconds": 850,
    }
    rec = _Recorder(deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running", **runtime}])
    result = _redeploy(tmp_path, make_cli_state, rec, "--name", "dep-1", "--timeout", "0", "--no-wait")

    assert result.exit_code == 1
    assert "Timed out" in result.output and "dep-1" in result.output
    assert rec.ordered_ops() == ["undeploy"]
    assert rec.methods_for("/deployments/dep-1") == ["GET", "DELETE"]

    rec.deployments.clear()
    command = next(shlex.split(line) for line in result.output.splitlines() if line.lstrip().startswith("nemo "))
    assert command[:4] == ["nemo", "--base-url", "http://test", "agents"]
    retry = runner.invoke(AgentsCLI().get_cli(), [*command[4:], "--yes"], obj=make_cli_state(rec))
    assert retry.exit_code == 0, retry.output
    posted = rec.deploy_bodies[0]
    assert posted["name"] == "dep-1"
    assert posted["environment"]["environment_spec"]["env"] == {"MESSAGE": "it's ready"}
    for field in ("deployment_mode", "image", "use_image_entrypoint", "gateway_read_timeout_seconds"):
        assert posted[field] == runtime[field]


def test_redeploy_rejects_late_deletion_confirmation(tmp_path: Path, make_cli_state) -> None:
    rec = _Recorder(deployments=[{"name": "dep-1", "agent": "my-agent", "status": "deleting"}], poll_statuses=[None])
    with patch(f"{_PATCH_PREFIX}.monotonic", side_effect=[0, 0, 3]):
        result = _redeploy(tmp_path, make_cli_state, rec, "--name", "dep-1", "--timeout", "1")
    assert result.exit_code == 1
    assert "Timed out" in result.output
    assert rec.ordered_ops() == []


def test_redeploy_interrupted_during_deletion_releases_lock(tmp_path: Path, make_cli_state) -> None:
    rec = _Recorder(deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running"}])
    with patch(f"{_PATCH_PREFIX}.AsyncAgentsClient.get_deployment", side_effect=KeyboardInterrupt):
        result = _redeploy(tmp_path, make_cli_state, rec, "--name", "dep-1")

    assert result.exit_code != 0
    assert rec.ordered_ops() == ["undeploy"]
    assert not rec.locked


@pytest.mark.parametrize(("status", "expected_ops"), [("failed", []), ("running", ["undeploy"])])
def test_redeploy_stops_on_failed_named_deployment(tmp_path: Path, make_cli_state, status, expected_ops) -> None:
    rec = _Recorder(
        deployments=[{"name": "dep-1", "agent": "my-agent", "status": status}], poll_statuses=[status, "failed"]
    )
    root = click.Context(click.Command("nemo"))
    root.params["context_name"] = "team a"
    result = _redeploy(tmp_path, make_cli_state, rec, "--name", "dep-1", "--no-wait", parent=root)

    assert result.exit_code == 1
    prefix = "nemo --context 'team a' --base-url http://test agents"
    assert f"{prefix} undeploy dep-1 --workspace default" in result.output
    assert f"{prefix} redeploy --agent my-agent" in result.output
    assert rec.ordered_ops() == expected_ops


@pytest.mark.parametrize(("method", "status"), [("GET", 403), ("DELETE", 500)])
def test_redeploy_stops_before_agent_deletion(tmp_path: Path, make_cli_state, method: str, status: int) -> None:
    rec = _Recorder(
        deployments=[
            {"name": "other", "agent": "my-agent", "status": "running"},
            {"name": "dep-1", "agent": "my-agent", "status": "running"},
        ]
    )

    def handler(req: httpx.Request) -> httpx.Response:
        response = rec(req)
        if req.method == method and req.url.path.endswith("/deployments/dep-1"):
            return httpx.Response(status, json={"detail": "request failed"}, headers={"x-should-retry": "false"})
        return response

    result = _redeploy(tmp_path, make_cli_state, handler, "--name", "dep-1", "--no-wait")
    assert result.exit_code == 1
    assert rec.ordered_ops() == ([] if method == "GET" else ["undeploy", "undeploy"])
    assert "agents redeploy --agent my-agent" in result.output
    assert not rec.locked


def test_redeploy_rejects_name_owned_by_another_agent(tmp_path: Path, make_cli_state) -> None:
    rec = _Recorder(
        deployments=[
            {"name": "dep-1", "agent": "my-agent", "status": "running"},
            {"name": "taken", "agent": "other-agent", "status": "running"},
        ]
    )
    result = _redeploy(tmp_path, make_cli_state, rec, "--name", "taken")

    assert result.exit_code == 1
    assert "other-agent" in result.output
    assert rec.ordered_ops() == []


# ---------------------------------------------------------------------------
# Fail-fast: bad config aborts before any teardown
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fileset", "fileset_workspace", "status"),
    [
        ("source", "team-a", 200),
        ("other/source", "other", 200),
        ("source", "team-a", 403),
        ("source", "team-a", 404),
    ],
)
def test_redeploy_checks_fileset_before_teardown(
    tmp_path: Path, make_cli_state, fileset: str, fileset_workspace: str, status: int
) -> None:
    config = _write_config(tmp_path)
    config.write_text(config.read_text() + f"helix_registration:\n  reference:\n    fileset: {fileset}\n")
    rec = _Recorder(deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running"}])
    fileset_path = f"/apis/files/v2/workspaces/{fileset_workspace}/filesets/source"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == fileset_path:
            rec.calls.append((req.method, req.url.path))
            return httpx.Response(
                status,
                json={
                    "id": "id-source",
                    "name": "source",
                    "workspace": fileset_workspace,
                    "description": "",
                    "purpose": "generic",
                    "storage": {"type": "local", "path": "/data/source"},
                    "metadata": {},
                    "custom_fields": {},
                    "project": "",
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:00:00Z",
                },
            )
        if req.method == "POST" and req.url.path.endswith("/agents"):
            assert json.loads(req.read())["reference"]["fileset"] == f"{fileset_workspace}/source"
        return rec(req)

    result = runner.invoke(
        AgentsCLI().get_cli(),
        [
            "redeploy",
            "--agent",
            "my-agent",
            "--agent-config",
            str(config),
            "--workspace",
            "team-a",
            "--yes",
            "--no-wait",
        ],
        obj=make_cli_state(handler),
    )

    assert rec.calls[0] == ("GET", fileset_path)
    if status == 200:
        assert result.exit_code == 0, result.output
        assert rec.ordered_ops() == ["undeploy", "delete", "create", "deploy"]
    else:
        assert result.exit_code == 1, result.output
        assert rec.calls == [("GET", fileset_path)]


def test_redeploy_rejects_conflicting_format_before_teardown(tmp_path: Path, make_cli_state) -> None:
    rec = _Recorder(deployments=[])
    result = _redeploy(tmp_path, make_cli_state, rec, "--config-format", "nemo-agents-spec-v1")
    assert result.exit_code == 1
    assert "--config-format must match config_format in the agent file" in result.output
    assert rec.calls == []


def test_redeploy_bad_config_aborts_before_teardown(tmp_path: Path, make_cli_state) -> None:
    """An unsupported config_format aborts with zero destructive calls."""
    rec = _Recorder(deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running"}])
    bad = _write_config(tmp_path, config_format="totally_bogus")
    app = AgentsCLI().get_cli()
    result = runner.invoke(
        app,
        ["redeploy", "--agent", "my-agent", "--agent-config", str(bad), "--yes"],
        obj=make_cli_state(rec),
    )
    assert result.exit_code != 0
    # No teardown or rebuild calls at all — validation is a pre-flight gate.
    assert rec.ordered_ops() == []
    assert "unsupported config_format" in result.output


# ---------------------------------------------------------------------------
# Confirmation prompt
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("interactive_stdin")
def test_redeploy_prompts_and_proceeds_on_yes(tmp_path: Path, make_cli_state) -> None:
    """Without --yes, the user is prompted; 'y' proceeds through all steps."""
    rec = _Recorder(deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running"}])
    app = AgentsCLI().get_cli()
    with patch(f"{_PATCH_PREFIX}.sleep"):
        result = runner.invoke(
            app,
            [
                "redeploy",
                "--agent",
                "my-agent",
                "--agent-config",
                str(_write_config(tmp_path)),
                "--timeout",
                "10",
            ],
            input="y\n",
            obj=make_cli_state(rec),
        )
    assert result.exit_code == 0, result.output
    assert rec.ordered_ops() == ["undeploy", "delete", "create", "deploy"]


@pytest.mark.usefixtures("interactive_stdin")
def test_redeploy_aborts_on_decline(tmp_path: Path, make_cli_state) -> None:
    """Declining the prompt performs no destructive calls."""
    rec = _Recorder(deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running"}])
    app = AgentsCLI().get_cli()
    result = runner.invoke(
        app,
        [
            "redeploy",
            "--agent",
            "my-agent",
            "--agent-config",
            str(_write_config(tmp_path)),
        ],
        input="n\n",
        obj=make_cli_state(rec),
    )
    assert result.exit_code != 0
    assert rec.ordered_ops() == []
    assert not rec.locked


# ---------------------------------------------------------------------------
# Idempotent skips
# ---------------------------------------------------------------------------


def test_redeploy_skips_undeploy_when_no_live_deployments(tmp_path: Path, make_cli_state) -> None:
    """No live deployments -> no deployment DELETE, still deletes + recreates."""
    rec = _Recorder(deployments=[{"name": "dep-1", "agent": "my-agent", "status": "failed"}])
    app = AgentsCLI().get_cli()
    with patch(f"{_PATCH_PREFIX}.sleep"):
        result = runner.invoke(
            app,
            [
                "redeploy",
                "--agent",
                "my-agent",
                "--agent-config",
                str(_write_config(tmp_path)),
                "--yes",
                "--timeout",
                "10",
            ],
            obj=make_cli_state(rec),
        )
    assert result.exit_code == 0, result.output
    assert rec.ordered_ops() == ["delete", "create", "deploy"]
    assert "No live deployments" in result.output


def test_redeploy_skips_delete_when_agent_absent(tmp_path: Path, make_cli_state) -> None:
    """Agent entity already gone: the DELETE 404s, which is caught as idempotent
    'already absent', and redeploy still proceeds to create+deploy."""

    class _AbsentRecorder(_Recorder):
        def __call__(self, req: httpx.Request) -> httpx.Response:
            # The agent-entity DELETE (``.../agents/{name}``) 404s (already gone).
            # Match the entity route by its trailing ``/agents/{name}`` so the
            # ``/apis/agents/v2/`` service prefix on every route is not caught.
            path = req.url.path
            if req.method == "DELETE" and re.search(r"/agents/[^/]+$", path):
                self.calls.append((req.method, path))
                return httpx.Response(404, json={"detail": "not found"})
            return super().__call__(req)

    rec = _AbsentRecorder(deployments=[])
    app = AgentsCLI().get_cli()
    with patch(f"{_PATCH_PREFIX}.sleep"):
        result = runner.invoke(
            app,
            [
                "redeploy",
                "--agent",
                "my-agent",
                "--agent-config",
                str(_write_config(tmp_path)),
                "--yes",
                "--timeout",
                "10",
            ],
            obj=make_cli_state(rec),
        )
    assert result.exit_code == 0, result.output
    # The DELETE was attempted (and 404'd -> treated as already-absent), then
    # redeploy proceeded to create+deploy.
    assert rec.ordered_ops() == ["delete", "create", "deploy"]
    assert "already absent" in result.output


def test_redeploy_without_existing_deployment_uses_the_platform_default_mode(tmp_path: Path, make_cli_state) -> None:
    rec = _Recorder(deployments=[], subprocess_enabled=False)
    with patch(f"{_PATCH_PREFIX}.sleep"):
        result = runner.invoke(
            AgentsCLI().get_cli(),
            ["redeploy", "--agent", "my-agent", "--agent-config", str(_write_config(tmp_path)), "--yes"],
            obj=make_cli_state(rec),
        )

    assert result.exit_code == 0, result.output
    assert [body["deployment_mode"] for body in rec.deploy_bodies] == ["k8s"]


@pytest.mark.parametrize("mode_args", [[], ["--mode", "subprocess"]])
def test_redeploy_refuses_disabled_mode_before_teardown(tmp_path: Path, make_cli_state, mode_args: list[str]) -> None:
    rec = _Recorder(
        deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running", "deployment_mode": "subprocess"}],
        subprocess_enabled=False,
    )
    result = runner.invoke(
        AgentsCLI().get_cli(),
        ["redeploy", "--agent", "my-agent", "--agent-config", str(_write_config(tmp_path)), "--yes", *mode_args],
        obj=make_cli_state(rec),
    )

    assert result.exit_code == 2, result.output
    assert "'subprocess' is disabled" in result.output
    assert rec.ordered_ops() == []


def test_redeploy_rejects_timeout_overflow_before_teardown(tmp_path: Path, make_cli_state) -> None:
    rec = _Recorder(deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running"}])
    result = _redeploy(tmp_path, make_cli_state, rec, "--gateway-read-timeout-seconds", str(10**309))
    assert result.exit_code == 2, result.output
    assert "gateway_read_timeout_seconds" in result.output
    assert rec.ordered_ops() == []


def test_redeploy_refuses_image_required_mode_without_image_before_teardown(tmp_path: Path, make_cli_state) -> None:
    rec = _Recorder(
        deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running", "deployment_mode": "subprocess"}],
        subprocess_enabled=False,
    )
    result = runner.invoke(
        AgentsCLI().get_cli(),
        [
            "redeploy",
            "--agent",
            "my-agent",
            "--agent-config",
            str(_write_config(tmp_path)),
            "--yes",
            "--mode",
            "docker",
        ],
        obj=make_cli_state(rec),
    )

    assert result.exit_code == 2, result.output
    assert "'docker' has no default image" in result.output
    assert rec.ordered_ops() == []


# ---------------------------------------------------------------------------
# --wait exit codes
# ---------------------------------------------------------------------------


def test_redeploy_wait_exits_1_on_failed(tmp_path: Path, make_cli_state) -> None:
    """When the new deployment fails readiness, redeploy exits 1."""
    rec = _Recorder(
        deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running"}],
        poll_statuses=["pending", "failed"],
    )
    app = AgentsCLI().get_cli()
    with patch(f"{_PATCH_PREFIX}.sleep"):
        result = runner.invoke(
            app,
            [
                "redeploy",
                "--agent",
                "my-agent",
                "--agent-config",
                str(_write_config(tmp_path)),
                "--yes",
                "--timeout",
                "10",
            ],
            obj=make_cli_state(rec),
        )
    assert result.exit_code == 1, result.output
    assert rec.ordered_ops() == ["undeploy", "delete", "create", "deploy"]


def test_redeploy_no_wait_returns_pending_json(tmp_path: Path, make_cli_state) -> None:
    """--no-wait returns the pending deployment without polling."""
    rec = _Recorder(deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running"}])
    app = AgentsCLI().get_cli()
    result = runner.invoke(
        app,
        [
            "redeploy",
            "--agent",
            "my-agent",
            "--agent-config",
            str(_write_config(tmp_path)),
            "--yes",
            "--no-wait",
        ],
        obj=make_cli_state(rec),
    )
    assert result.exit_code == 0, result.output
    # No GET /deployments/{name} poll happened.
    assert not any(m == "GET" and "/deployments/" in p for (m, p) in rec.calls)


# ---------------------------------------------------------------------------
# Hybrid arg detection
# ---------------------------------------------------------------------------


def test_redeploy_autodetects_mode_from_existing_deployment(tmp_path: Path, make_cli_state) -> None:
    """Omitted --mode is reused from the existing deployment (docker)."""
    posted: dict[str, Any] = {}

    class _CapturingRecorder(_Recorder):
        def __call__(self, req: httpx.Request) -> httpx.Response:
            if req.method == "POST" and req.url.path.endswith("/deployments"):
                import json as _json

                posted.update(_json.loads(req.content))
            return super().__call__(req)

    rec = _CapturingRecorder(
        deployments=[
            {
                "name": "dep-1",
                "agent": "my-agent",
                "status": "running",
                "deployment_mode": "docker",
                "image": "img:1",
                "gateway_read_timeout_seconds": 900,
            }
        ]
    )
    app = AgentsCLI().get_cli()
    with patch(f"{_PATCH_PREFIX}.sleep"):
        result = runner.invoke(
            app,
            [
                "redeploy",
                "--agent",
                "my-agent",
                "--agent-config",
                str(_write_config(tmp_path)),
                "--yes",
                "--timeout",
                "10",
            ],
            obj=make_cli_state(rec),
        )
    assert result.exit_code == 0, result.output
    assert posted.get("deployment_mode") == "docker"
    assert posted.get("image") == "img:1"
    assert posted["gateway_read_timeout_seconds"] == 900


def test_redeploy_explicit_flag_overrides_detection(tmp_path: Path, make_cli_state) -> None:
    """An explicit --mode wins over the existing deployment's mode."""
    posted: dict[str, Any] = {}

    class _CapturingRecorder(_Recorder):
        def __call__(self, req: httpx.Request) -> httpx.Response:
            if req.method == "POST" and req.url.path.endswith("/deployments"):
                import json as _json

                posted.update(_json.loads(req.content))
            return super().__call__(req)

    rec = _CapturingRecorder(
        deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running", "deployment_mode": "docker"}]
    )
    app = AgentsCLI().get_cli()
    with patch(f"{_PATCH_PREFIX}.sleep"):
        result = runner.invoke(
            app,
            [
                "redeploy",
                "--agent",
                "my-agent",
                "--agent-config",
                str(_write_config(tmp_path)),
                "--mode",
                "subprocess",
                "--yes",
                "--timeout",
                "10",
            ],
            obj=make_cli_state(rec),
        )
    assert result.exit_code == 0, result.output
    assert posted.get("deployment_mode") == "subprocess"


def test_redeploy_errors_when_deployments_disagree(tmp_path: Path, make_cli_state) -> None:
    """Multiple deployments disagreeing on an omitted field errors."""
    rec = _Recorder(
        deployments=[
            {"name": "dep-1", "agent": "my-agent", "status": "running", "deployment_mode": "docker"},
            {"name": "dep-2", "agent": "my-agent", "status": "running", "deployment_mode": "subprocess"},
        ]
    )
    app = AgentsCLI().get_cli()
    result = runner.invoke(
        app,
        [
            "redeploy",
            "--agent",
            "my-agent",
            "--agent-config",
            str(_write_config(tmp_path)),
            "--yes",
        ],
        obj=make_cli_state(rec),
    )
    assert result.exit_code == 2, result.output
    assert "disagree" in result.output
    # Errored during arg resolution, before any teardown.
    assert rec.ordered_ops() == []


# ---------------------------------------------------------------------------
# Recovery hint on post-delete failure
# ---------------------------------------------------------------------------


def test_redeploy_recovery_hint_on_recreate_failure(tmp_path: Path, make_cli_state) -> None:
    """If recreate fails after delete, print a re-run recovery hint."""
    rec = _Recorder(
        deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running", "gateway_read_timeout_seconds": 900}],
        create_agent_status=500,
    )
    result = _redeploy(tmp_path, make_cli_state, rec, "--config-format", "nat-workflow-v1")
    assert result.exit_code != 0
    assert "agents redeploy --agent my-agent" in result.output
    assert "--config-format nat-workflow-v1" in result.output
    assert "--gateway-read-timeout-seconds 900" in result.output
    # It got as far as delete but recreate failed (no deploy).
    assert rec.ordered_ops() == ["undeploy", "delete", "create"]


# ---------------------------------------------------------------------------
# Review-hardening: inline (dict) environment auto-detect must not crash
# ---------------------------------------------------------------------------


def test_redeploy_autodetects_inline_dict_environment(tmp_path: Path, make_cli_state) -> None:
    """An existing deployment with an inline (dict) environment auto-detects
    without a TypeError (the value is unhashable; dedupe must not use a set)."""
    posted: dict[str, Any] = {}

    class _CapturingRecorder(_Recorder):
        def __call__(self, req: httpx.Request) -> httpx.Response:
            if req.method == "POST" and req.url.path.endswith("/deployments"):
                import json as _json

                posted.update(_json.loads(req.content))
            return super().__call__(req)

    inline_env = {"spec": {"image": "img:1"}}
    rec = _CapturingRecorder(
        deployments=[
            {
                "name": "dep-1",
                "agent": "my-agent",
                "status": "running",
                "deployment_mode": "docker",
                "image": "img:1",
                "environment": inline_env,
            }
        ]
    )
    app = AgentsCLI().get_cli()
    with patch(f"{_PATCH_PREFIX}.sleep"):
        result = runner.invoke(
            app,
            [
                "redeploy",
                "--agent",
                "my-agent",
                "--agent-config",
                str(_write_config(tmp_path)),
                "--yes",
                "--timeout",
                "10",
            ],
            obj=make_cli_state(rec),
        )
    assert result.exit_code == 0, result.output
    assert rec.ordered_ops() == ["undeploy", "delete", "create", "deploy"]
    # The key regression this guards: an inline (dict) environment is unhashable,
    # so the old set-based dedupe crashed with TypeError before ever deploying.
    # Reaching the deploy POST with a non-null environment proves the fix.
    assert "environment" in posted and posted["environment"] is not None


# ---------------------------------------------------------------------------
# Review-hardening: a real (non-404) delete failure must surface, not be
# silently swallowed as "already absent"
# ---------------------------------------------------------------------------


def test_redeploy_surfaces_real_delete_failure(tmp_path: Path, make_cli_state) -> None:
    """A 500 on the agent-entity delete must fail the command (not be masked
    as 'already absent' and then march on to a misleading recreate)."""

    class _DeleteFailsRecorder(_Recorder):
        def __call__(self, req: httpx.Request) -> httpx.Response:
            if req.method == "DELETE" and re.search(r"/agents/[^/]+$", req.url.path):
                self.calls.append((req.method, req.url.path))
                return httpx.Response(500, json={"detail": "boom"})
            return super().__call__(req)

    rec = _DeleteFailsRecorder(
        deployments=[{"name": "dep-1", "agent": "my-agent", "status": "running"}], poll_statuses=["running", None]
    )
    result = _redeploy(tmp_path, make_cli_state, rec, "--name", "dep-1")
    assert result.exit_code != 0
    # It undeployed and attempted the delete, but did NOT proceed to recreate.
    assert rec.ordered_ops() == ["undeploy", "delete"]
    assert "already absent" not in result.output
    assert "failed during delete" in result.output
    assert "agents redeploy --agent my-agent" in result.output


# ---------------------------------------------------------------------------
# Labels: kept unless --label replaces them
# ---------------------------------------------------------------------------


class _LabelsRecorder(_Recorder):
    """Serves the existing agent's labels (or a 404) and captures the recreate body."""

    def __init__(self, *, existing_labels: dict[str, str] | None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.existing_labels = existing_labels
        self.created: dict[str, Any] | None = None

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if req.method == "GET" and re.search(r"/agents/[^/]+$", path):
            self.calls.append((req.method, path))
            if self.existing_labels is None:
                return httpx.Response(404, json={"detail": "not found"})
            return httpx.Response(200, json={"name": "my-agent", "labels": self.existing_labels})
        if req.method == "POST" and path.endswith("/agents"):
            self.created = json.loads(req.content)
        return super().__call__(req)


def _redeploy(
    tmp_path: Path,
    make_cli_state,
    rec: Callable[[httpx.Request], httpx.Response],
    *extra: str,
    parent: click.Context | None = None,
) -> Any:
    with patch(f"{_PATCH_PREFIX}.sleep"):
        return runner.invoke(
            AgentsCLI().get_cli(),
            [
                "redeploy",
                "--agent",
                "my-agent",
                "--agent-config",
                str(_write_config(tmp_path)),
                "--yes",
                "--timeout",
                "10",
                *extra,
            ],
            obj=make_cli_state(rec),
            parent=parent,
        )


def test_redeploy_keeps_existing_labels_when_label_omitted(tmp_path: Path, make_cli_state) -> None:
    rec = _LabelsRecorder(existing_labels={"team": "support", "acme/owner": "compass"}, deployments=[])
    result = _redeploy(tmp_path, make_cli_state, rec)
    assert result.exit_code == 0, result.output
    assert rec.created is not None
    assert rec.created["labels"] == {"team": "support", "acme/owner": "compass"}


def test_redeploy_label_replaces_existing_labels(tmp_path: Path, make_cli_state) -> None:
    rec = _LabelsRecorder(existing_labels={"team": "support", "tier": "1"}, deployments=[])
    result = _redeploy(tmp_path, make_cli_state, rec, "--label", "team=billing")
    assert result.exit_code == 0, result.output
    assert rec.created is not None
    assert rec.created["labels"] == {"team": "billing"}
    # An explicit --label needs nothing from the old agent.
    assert ("GET", "/apis/agents/v2/workspaces/default/agents/my-agent") not in rec.calls


def test_redeploy_absent_agent_recreates_without_labels(tmp_path: Path, make_cli_state) -> None:
    rec = _LabelsRecorder(existing_labels=None, deployments=[])
    result = _redeploy(tmp_path, make_cli_state, rec)
    assert result.exit_code == 0, result.output
    assert rec.created is not None
    assert "labels" not in rec.created


def test_redeploy_recovery_hint_carries_labels(tmp_path: Path, make_cli_state) -> None:
    """After teardown a re-run can't read the old labels, so the hint must pass them explicitly."""
    rec = _LabelsRecorder(existing_labels={"team": "support"}, deployments=[], create_agent_status=500)
    result = _redeploy(tmp_path, make_cli_state, rec)
    assert result.exit_code != 0
    assert "--label team=support" in result.output


def test_redeploy_clear_labels_recreates_without_labels(tmp_path: Path, make_cli_state) -> None:
    rec = _LabelsRecorder(existing_labels={"team": "support"}, deployments=[])
    result = _redeploy(tmp_path, make_cli_state, rec, "--clear-labels")
    assert result.exit_code == 0, result.output
    assert rec.created is not None
    assert "labels" not in rec.created
    assert ("GET", "/apis/agents/v2/workspaces/default/agents/my-agent") not in rec.calls


def test_redeploy_clear_labels_conflicts_with_label(tmp_path: Path, make_cli_state) -> None:
    rec = _LabelsRecorder(existing_labels={"team": "support"}, deployments=[])
    result = _redeploy(tmp_path, make_cli_state, rec, "--clear-labels", "--label", "team=billing")
    assert result.exit_code == 2
    assert "--clear-labels cannot be combined with --label" in result.output
    assert rec.calls == []
