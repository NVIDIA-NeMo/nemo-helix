# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in check for prerelease Fabric/Relay wheels; not collected by the normal suite.

From a Helix test environment with uv and Docker available:
    uv run --no-sync pytest services/intake/tests/integration/spans/smoke_deepagents_failure.py -v

Only the exporter subprocess uses the fixture's temporary dependency override. Intake,
including the real ClickHouse repository and API, runs with Helix's dependencies.
"""

import json
import os
import re
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient
from pytest_httpserver import HTTPServer

_EXPORTER = Path(__file__).resolve().parents[2] / "fixtures" / "generate_deepagents_failure_atif.py"
_INTAKE = "/apis/intake/v2/workspaces/default"


def test_persisted_traces_distinguish_terminal_and_recovered_model_failure(
    client: TestClient, httpserver: HTTPServer, tmp_path: Path
) -> None:
    httpserver.expect_request(re.compile(r"/v1/.*"), method="POST").respond_with_json(
        {"error": {"message": "probe model not found"}}, status=404
    )
    subprocess.run(
        ["uv", "run", "--python", "3.13", "--script", str(_EXPORTER), str(tmp_path), httpserver.url_for("/v1")],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": "", "XDG_CONFIG_HOME": str(tmp_path / "config"), "LANGSMITH_TRACING": "false"},
        check=True,
        timeout=300,
    )
    sessions = {}
    for case in ("failed", "recovered"):
        (artifact,) = (tmp_path / case).rglob("*.atif.json")
        trajectory = json.loads(artifact.read_text())
        sessions[case] = trajectory["session_id"]
        response = client.post(f"{_INTAKE}/ingest/atif", json=trajectory)
        assert response.status_code == 201, response.text

    def listed(status: str) -> dict:
        response = client.get(f"{_INTAKE}/traces", params={"filter[status]": status})
        assert response.status_code == 200, response.text
        return {row["session_id"]: row for row in response.json()["data"]}

    failures = listed("error")
    assert failures.keys() == {sessions["failed"]}
    assert failures[sessions["failed"]]["error_count"] > 0
    successes = listed("success")
    assert successes.keys() == {sessions["recovered"]}
    assert successes[sessions["recovered"]]["error_count"] > 0  # The failed child is still recorded.

    root_id = failures[sessions["failed"]]["root_span_id"]
    response = client.get(f"{_INTAKE}/spans/{root_id}", params={"session_id": sessions["failed"]})
    assert response.status_code == 200, response.text
    root = response.json()
    assert root["status"] == "error"
    assert root["error_type"] in {"NotFoundError", "OpenAIModelNotFoundError"}
    assert "probe model not found" in root["error_message"]
