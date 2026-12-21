# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise the shell examples without connecting to a platform."""

import re
import subprocess
from pathlib import Path

import pytest

SKILLS = Path(__file__).resolve().parents[2] / "src/nemo_helix_ext/skills"


def _example(path: str, marker: str) -> str:
    blocks = re.findall(r"```bash\n(.*?)\n```", (SKILLS / path).read_text(), re.DOTALL)
    (block,) = [block for block in blocks if marker in block]
    return block


@pytest.mark.parametrize("skill", ["nemo-intake", "nemo-experiments-upload"])
@pytest.mark.parametrize(("workspace", "expected"), [("chosen", "chosen"), ("", "cli-env")])
def test_preflight_exports_selected_target(skill: str, workspace: str, expected: str) -> None:
    block = _example(f"{skill}/SKILL.md", "nhx_authority=")
    result = subprocess.run(
        ["bash", "-eu", "-c", f"curl() {{ :; }}\n{block}\nbash -c 'echo $NHX_BASE_URL/$WORKSPACE'"],
        env={"WORKSPACE": workspace, "NHX_WORKSPACE": "cli-env", "NHX_BASE_URL": "https://helix.example"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines()[-1] == f"https://helix.example/{expected}"


def test_create_experiment_reports_error_detail() -> None:
    block = _example("nemo-experiments-upload/SKILL.md", "# Create the experiment.")
    result = subprocess.run(
        ["bash", "-c", "curl() { printf '%s\\n%s' '{\"detail\":\"invalid name\"}' 422; }\n" + block],
        env={"NHX_BASE_URL": "https://helix.example", "WORKSPACE": "chosen"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "422" in result.stderr and "invalid name" in result.stderr


@pytest.mark.parametrize(
    ("reply", "status", "error"),
    [
        ('{"errors":[]}', 0, ""),
        ('{"errors":["span abc: rejected"]}', 0, "span abc: rejected"),
        ('{"detail":"bad protobuf"}', 22, "bad protobuf"),
    ],
)
def test_direct_otlp_response(reply: str, status: int, error: str) -> None:
    block = _example("nemo-intake/references/ingest-formats.md", "--data-binary @traces.pb")
    result = subprocess.run(
        ["bash", "-c", 'curl() { printf "%s" "$REPLY"; return "$STATUS"; }\n' + block],
        env={"REPLY": reply, "STATUS": str(status), "NHX_BASE_URL": "https://helix.example", "WORKSPACE": "chosen"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode != 0) == bool(error)
    if error:
        assert error in result.stderr
