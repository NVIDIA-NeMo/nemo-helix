# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run the teardown instructions against disposable files, not a platform."""

import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parents[2] / "src/nemo_helix_ext/skills/nemo-teardown/SKILL.md"


def _example(marker: str) -> str:
    blocks = re.findall(r"```bash\n(.*?)\n```", SKILL.read_text(), re.DOTALL)
    (command,) = [block for block in blocks if marker in block]
    return command


@pytest.mark.skipif(shutil.which("lsof") is None, reason="requires the host lsof")
def test_probe_with_host_lsof() -> None:
    # The wipe tests stub lsof for deterministic failures; only the real binary checks flag compatibility.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        script = _example("probe_listeners()") + '\nprobe_listeners "$1"'
        args = ["bash", "-c", script, "bash", str(sock.getsockname()[1])]
        # Keep the port reserved between probes, but not listening for the first one.
        assert subprocess.run(args, check=True, capture_output=True).stdout == b""
        sock.listen()
        assert b"LISTEN" in subprocess.run(args, check=True, capture_output=True).stdout


@pytest.mark.parametrize(
    ("option", "stop_status", "probe", "overlap", "success"),
    [
        (2, 0, "return 1", False, True),
        (3, 0, "return 1", False, True),
        (3, 1, "return 1", False, False),
        (3, 0, "return 2", False, False),
        (3, 0, ":", False, False),
        (3, 0, "echo warning >&2; return 1", False, False),
        (3, 0, "echo listener; return 1", False, False),
        (3, 0, "echo listener", False, False),
        (3, 0, "echo warning >&2", False, False),
        (3, 0, "return 1", True, False),
    ],
)
def test_wipe(tmp_path: Path, option: int, stop_status: int, probe: str, overlap: bool, success: bool) -> None:
    venv = tmp_path / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin/python").symlink_to(sys.executable)
    nemo = venv / "bin/nemo"
    nemo.write_text(f"#!/bin/sh\nexit {stop_status}\n")
    nemo.chmod(0o755)
    export = tmp_path / "agents/results/score"
    export.parent.mkdir(parents=True)
    export.write_text("saved")
    data = tmp_path / "data"
    if overlap:
        data.symlink_to(export.parent, target_is_directory=True)
    else:
        data.mkdir()
    marker = data / "marker"
    marker.touch()

    markers = ["probe_listeners()", ".venv/bin/nemo services stop", "CLICKHOUSE_DATA_DIR="]
    if option == 3:
        markers.append("rm -rf -- .venv")
    commands = [f"lsof() {{ {probe}; }}"]
    commands.extend(_example(marker_text) for marker_text in markers)
    result = subprocess.run(
        ["bash", "-c", "\n".join(commands)],
        cwd=tmp_path,
        env={"HOME": str(tmp_path / "home"), "NHX_DATA_DIR": str(data)},
        check=False,
    )
    assert (result.returncode == 0) == success
    assert marker.exists() == (not success)
    assert venv.exists() == (option == 2 or not success)
    assert export.read_text() == "saved"
