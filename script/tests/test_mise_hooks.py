# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keep shell activation used by SSH separate from interactive preparation."""

import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("shell", ["fish", "bash", "zsh"])
@pytest.mark.parametrize("interactive", [False, True])
def test_entry_prepares_only_interactive_shells(tmp_path: Path, shell: str, interactive: bool) -> None:
    mise = shutil.which("mise")
    shell_bin = shutil.which(shell)
    if not mise or not shell_bin:
        pytest.skip(f"mise and {shell} are required for shell integration tests")

    project = tmp_path / "checkout with spaces"
    project.mkdir()
    config = tomllib.loads((REPO_ROOT / "mise.toml").read_text())
    hooks = "\n".join(
        f"[[hooks.enter]]\nshell = {json.dumps(hook['shell'])}\nscript = {json.dumps(hook['script'])}\n"
        for hook in config["hooks"]["enter"]
    )
    (project / "mise.toml").write_text('[tasks.prepare-dev]\nrun = "echo prepared >> prepared.log"\n' + hooks)
    shutil.copy2(REPO_ROOT / ".miserc.toml", project)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("MISE_", "__MISE_")) and key != "VIRTUAL_ENV"
    }
    env.update(
        MISE_CONFIG_DIR=str(tmp_path / "config"),
        MISE_DATA_DIR=str(tmp_path / "data"),
        MISE_CACHE_DIR=str(tmp_path / "cache"),
        MISE_STATE_DIR=str(tmp_path / "state"),
        MISE_TRUSTED_CONFIG_PATHS=str(project),
        MISE_FISH_AUTO_ACTIVATE="0",
    )
    flags = {"fish": ["--no-config"], "bash": ["--noprofile", "--norc"], "zsh": ["-f"]}[shell]
    if interactive:
        flags.append("-i")
    activate = f"{mise} activate fish | source" if shell == "fish" else f'eval "$("{mise}" activate {shell})"'
    result = subprocess.run(
        [shell_bin, *flags, "-c", activate],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    marker = project / "prepared.log"
    if interactive:
        assert marker.read_text().splitlines() == ["prepared"], result.stderr
    else:
        assert not marker.exists(), result.stderr
