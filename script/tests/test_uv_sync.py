# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for script/uv-sync, which retries `uv sync` when a wheel download fails.

A uv stub on an isolated PATH fails a set number of times, then succeeds, so uv itself is not required.
"""

import json
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "script" / "uv-sync"

# Host tools the script and the python3 stub need.
HOST_TOOLS = ("bash", "python3", "sleep")

UV_STUB = """\
#!/usr/bin/env python3
import json
import os
import sys

calls_file = os.path.join(os.environ["RECORD_DIR"], "calls.json")
calls = json.load(open(calls_file)) if os.path.exists(calls_file) else []
calls.append(sys.argv[1:])
json.dump(calls, open(calls_file, "w"))
if len(calls) <= int(os.environ["UV_FAILURES"]):
    print("error: Failed to download `pkg==1.0`", file=sys.stderr)
    sys.exit(int(os.environ.get("UV_EXIT", "1")))
"""


def run(tmp_path: Path, failures: int, **extra: str) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    """Run uv-sync with a uv that fails ``failures`` times; return the result and uv's calls."""
    bin_dir, record_dir = tmp_path / "bin", tmp_path / "records"
    bin_dir.mkdir()
    record_dir.mkdir()
    for host_tool in HOST_TOOLS:
        found = shutil.which(host_tool)
        assert found, f"{host_tool} is required to run these tests"
        (bin_dir / host_tool).symlink_to(found)
    stub = bin_dir / "uv"
    stub.write_text(UV_STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    env = {
        "PATH": str(bin_dir),
        "RECORD_DIR": str(record_dir),
        "UV_FAILURES": str(failures),
        "UV_SYNC_RETRY_DELAY": "0",
        **extra,
    }
    result = subprocess.run(
        [str(SCRIPT), "--frozen", "--all-packages"], env=env, capture_output=True, text=True, check=False
    )
    calls_file = record_dir / "calls.json"
    return result, json.loads(calls_file.read_text()) if calls_file.exists() else []


def test_a_sync_that_succeeds_runs_once(tmp_path: Path) -> None:
    result, calls = run(tmp_path, failures=0)

    assert result.returncode == 0, result.stderr
    assert calls == [["sync", "--frozen", "--all-packages"]]
    assert result.stderr == ""


def test_a_failed_sync_is_retried_until_it_succeeds(tmp_path: Path) -> None:
    result, calls = run(tmp_path, failures=2)

    assert result.returncode == 0, result.stderr
    assert calls == [["sync", "--frozen", "--all-packages"]] * 3
    assert "attempt 1 of 3, exit 1" in result.stderr
    assert "attempt 2 of 3, exit 1" in result.stderr


def test_it_gives_up_after_the_last_attempt_with_uv_s_exit_code(tmp_path: Path) -> None:
    result, calls = run(tmp_path, failures=5, UV_EXIT="3", UV_SYNC_ATTEMPTS="2")

    assert result.returncode == 3
    assert len(calls) == 2
    assert "uv sync failed 2 times; giving up" in result.stderr


@pytest.mark.parametrize("extra", [{"UV_SYNC_ATTEMPTS": "0"}, {"UV_SYNC_ATTEMPTS": "x"}, {"UV_SYNC_RETRY_DELAY": "-1"}])
def test_it_rejects_bad_settings_without_running_uv(tmp_path: Path, extra: dict[str, str]) -> None:
    result, calls = run(tmp_path, failures=0, **extra)

    assert result.returncode == 2
    assert calls == []
