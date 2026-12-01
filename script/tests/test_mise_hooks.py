# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keep shell activation used by SSH separate from interactive preparation."""

import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def mise_test_env(tmp_path: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("MISE_", "__MISE_")) and key not in {"VIRTUAL_ENV", "ZDOTDIR", "TOOLCHAIN"}
    }
    env.update(
        MISE_CONFIG_DIR=str(tmp_path / "config"),
        MISE_DATA_DIR=str(tmp_path / "data"),
        MISE_CACHE_DIR=str(tmp_path / "cache"),
        MISE_STATE_DIR=str(tmp_path / "state"),
        MISE_TRUSTED_CONFIG_PATHS=str(tmp_path),
        MISE_FISH_AUTO_ACTIVATE="0",
    )
    return env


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
    env = mise_test_env(tmp_path)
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


@pytest.mark.parametrize(("shell", "startup_activation"), [("bash", False), ("zsh", False), ("zsh", True)])
def test_make_dev_shell_keeps_directory_and_dependency_hooks(
    tmp_path: Path, shell: str, startup_activation: bool
) -> None:
    shell_bin = shutil.which(shell)
    make = shutil.which("gmake") or shutil.which("make")
    if not shutil.which("mise") or not shell_bin or not make:
        pytest.skip(f"mise, make, and {shell} are required for shell integration tests")

    project = tmp_path / "checkout with spaces"
    project.mkdir()
    shutil.copy2(REPO_ROOT / "Makefile", project)
    shutil.copy2(REPO_ROOT / ".miserc.toml", project)
    config = tomllib.loads((REPO_ROOT / "mise.toml").read_text())
    hooks = "\n".join(
        f"[[hooks.{event}]]\nshell = {json.dumps(hook['shell'])}\nscript = {json.dumps(hook['script'])}\n"
        for event, items in config["hooks"].items()
        for hook in items
    )
    (project / "mise.toml").write_text(
        '[settings]\npython.uv_venv_auto = "source"\n'
        '[env]\nNHX_SHELL_TEST = "active"\n'
        '[tasks.sync-python]\nrun = "echo sync >> sync.log"\n'
        '[tasks.prepare-dev]\ndepends = ["sync-python"]\nrun = "echo prepared >> prepared.log"\n'
        + hooks
        + '\n[[watch_files]]\npatterns = ["uv.lock"]\ntask = "sync-python"\n'
    )
    venv_bin = project / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").symlink_to(sys.executable)
    (project / "uv.lock").touch()
    env = mise_test_env(tmp_path)
    env["SHELL"] = shell_bin
    env["TOOLCHAIN"] = "mise"
    env["MISE_SHELL"] = "fish"
    env["TMPDIR"] = str(tmp_path)
    if shell == "zsh":
        startup = tmp_path / "zsh startup"
        redirected = tmp_path / "zsh redirected"
        startup.mkdir()
        redirected.mkdir()
        (startup / ".zshenv").write_text('export NHX_TEST_ZSHENV=loaded\nexport ZDOTDIR="$NHX_TEST_ZSHRC_DIR"\n')
        (redirected / ".zshrc").write_text(
            "export NHX_TEST_ZSHRC=loaded\n" + ('eval "$(mise activate)"\n' if startup_activation else "")
        )
        env["ZDOTDIR"] = str(startup)
        env["NHX_TEST_ZSHRC_DIR"] = str(redirected)
    result = subprocess.run(
        [make, "--no-print-directory", "dev-shell"],
        cwd=project,
        env=env,
        input=(
            "echo INITIAL=$NHX_SHELL_TEST\n"
            'echo INITIAL_VENV="$VIRTUAL_ENV"\n'
            'echo STARTUP="$NHX_TEST_ZSHENV:$NHX_TEST_ZSHRC:$ZDOTDIR"\n'
            "sleep 1\n"
            "echo changed >> uv.lock\n"
            "cd ..\n"
            'echo OUTSIDE="${NHX_SHELL_TEST-unset}"\n'
            'echo OUTSIDE_VENV="${VIRTUAL_ENV-unset}"\n'
            'cd "checkout with spaces"\n'
            "echo REENTER=$NHX_SHELL_TEST\n"
            "exit\n"
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "INITIAL=active" in result.stdout, result.stderr
    assert f"INITIAL_VENV={project}/.venv" in result.stdout, result.stderr
    assert "OUTSIDE=unset" in result.stdout, result.stderr
    assert "OUTSIDE_VENV=unset" in result.stdout, result.stderr
    assert "REENTER=active" in result.stdout, result.stderr
    assert (project / "prepared.log").read_text().splitlines() == ["prepared", "prepared"], result.stderr
    assert len((project / "sync.log").read_text().splitlines()) >= 3, result.stderr
    assert not list(tmp_path.glob("nemo-dev-shell.*"))
    if shell == "zsh":
        assert f"STARTUP=loaded:loaded:{redirected}" in result.stdout, result.stderr
