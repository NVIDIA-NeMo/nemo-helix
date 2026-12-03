# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise uv and worktree-scoped Mise dispatch without installing tools."""

import json
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SHIM = REPO_ROOT / "script/uv"
UV_LOCK_SCRIPT = REPO_ROOT / "script/uv-lock.sh"

MISE_STUB = """\
#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["RECORD"], "a") as handle:
    print(json.dumps([os.getcwd(), args]), file=handle)
if args[0] == "which":
    if "MISSING_PIN" in os.environ:
        sys.exit(1)
    print(os.path.join(os.path.dirname(sys.argv[0]), "managed-uv"))
elif args[0] == "exec":
    os.execvp(args[2], args[2:])
"""

UV_STUB = """\
#!/usr/bin/env python3
import json
import os
import sys

name = os.path.basename(sys.argv[0])
if sys.argv[1:] == ["--version"]:
    print("uv 0.13.4" if name == "managed-uv" else "uv 0.0.0")
else:
    print(json.dumps([name, os.getcwd(), sys.argv[1:]]))
"""


@pytest.fixture
def stub_path(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for host_tool in ("awk", "bash", "dirname", "python3"):
        found = shutil.which(host_tool)
        assert found
        (bin_dir / host_tool).symlink_to(found)
    for name, source in (("mise", MISE_STUB), ("uv", UV_STUB), ("managed-uv", UV_STUB)):
        stub = bin_dir / name
        stub.write_text(source)
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return {"PATH": str(bin_dir), "RECORD": str(tmp_path / "mise.jsonl")}


def run(env: dict[str, str], *command: str, cwd: Path = REPO_ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, env=env, cwd=cwd, capture_output=True, text=True, check=False)


def test_system_uv_bypasses_mise(stub_path: dict[str, str]) -> None:
    result = run({**stub_path, "TOOLCHAIN": "system"}, str(SHIM), "--version")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "uv 0.0.0"
    assert not Path(stub_path["RECORD"]).exists()


def test_worktree_toolchain_uses_own_root_and_preserves_cwd(stub_path: dict[str, str], tmp_path: Path) -> None:
    parent_checkout = tmp_path / "main"
    worktree = parent_checkout / "worktrees" / "pilot"
    scripts = worktree / "script"
    scripts.mkdir(parents=True)
    cwd = worktree / "web"
    cwd.mkdir()
    shutil.copy2(SHIM, scripts)
    (worktree / "mise.toml").touch()
    (parent_checkout / "mise.toml").touch()
    result = run(
        stub_path,
        str(scripts / "uv"),
        "lock",
        "--check",
        cwd=cwd,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ["managed-uv", str(cwd.resolve()), ["lock", "--check"]]
    calls = [json.loads(line) for line in Path(stub_path["RECORD"]).read_text().splitlines()]
    assert calls[0] == [str(worktree.resolve()), ["which", "uv"]]
    assert calls[1][0] == str(worktree.resolve())
    assert calls[1][1][:2] == ["exec", "--"]


def test_missing_pin_does_not_use_system_uv(stub_path: dict[str, str]) -> None:
    result = run({**stub_path, "MISSING_PIN": "1"}, str(SHIM), "--version")
    assert result.returncode != 0
    assert "mise install --locked uv" in result.stderr
    assert result.stdout == ""


def test_missing_worktree_config_does_not_load_parent(stub_path: dict[str, str], tmp_path: Path) -> None:
    parent_checkout = tmp_path / "main"
    scripts = parent_checkout / "worktree" / "script"
    scripts.mkdir(parents=True)
    (parent_checkout / "mise.toml").touch()
    shim = shutil.copy2(SHIM, scripts)
    result = run(stub_path, str(shim), "--version")
    assert result.returncode != 0
    assert "Missing mise.toml" in result.stderr
    assert not Path(stub_path["RECORD"]).exists()


def test_uv_lock_requires_exact_uv(stub_path: dict[str, str]) -> None:
    result = run({**stub_path, "TOOLCHAIN": "system"}, "bash", str(UV_LOCK_SCRIPT))
    assert result.returncode != 0
    assert "uv 0.13.4" in result.stderr

    result = run(stub_path, "bash", str(UV_LOCK_SCRIPT))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[:3] == ["managed-uv", str(REPO_ROOT), ["lock"]]


def test_existing_venv_stays_synchronized_with_a_different_python_store(
    stub_path: dict[str, str], tmp_path: Path
) -> None:
    mise = shutil.which("mise")
    if not mise:
        pytest.skip("mise with the pinned uv installed is required")
    resolved = subprocess.run([mise, "which", "uv"], cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    if resolved.returncode:
        pytest.skip("the pinned uv is not installed")
    uv = resolved.stdout.strip()
    managed_uv = Path(stub_path["PATH"]) / "managed-uv"
    managed_uv.unlink()
    managed_uv.symlink_to(uv)
    project = tmp_path / "checkout"
    scripts = project / "script"
    scripts.mkdir(parents=True)
    shutil.copy2(SHIM, scripts)
    (project / "mise.toml").touch()
    python_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    (project / "pyproject.toml").write_text(
        f'[project]\nname = "sync-probe"\nversion = "0.1.0"\nrequires-python = ">={python_version}"\n'
    )
    env = {
        **stub_path,
        "UV_PYTHON": python_version,
        "UV_PYTHON_INSTALL_DIR": str(tmp_path / "empty-python-store"),
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_NO_CONFIG": "1",
    }
    for args in [("lock", "--offline", "--python", sys.executable), ("venv", "--python", sys.executable)]:
        result = run(env, uv, *args, cwd=project)
        assert result.returncode == 0, result.stderr
    pyvenv = project / ".venv" / "pyvenv.cfg"
    original = pyvenv.stat().st_mtime_ns
    check = [str(scripts / "uv"), "sync", "--frozen", "--all-packages", "--inexact", "--offline", "--check"]
    sync_task = tomllib.loads((REPO_ROOT / "mise.toml").read_text())["tasks"]["sync-python"]["run"]
    for command in [check, ["bash", "-c", sync_task], check]:
        result = run(env, *command, cwd=project)
        assert result.returncode == 0, result.stderr
        assert "Synchronizing" not in result.stdout
        assert pyvenv.stat().st_mtime_ns == original
