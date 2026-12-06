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


@pytest.mark.parametrize("existing_hooks", [False, True])
def test_file_tasks_prepare_without_installing_git_hooks(tmp_path: Path, existing_hooks: bool) -> None:
    mise = shutil.which("mise")
    if not mise or not shutil.which("git"):
        pytest.skip("mise and git are required for task integration tests")
    project = tmp_path / "checkout with spaces"
    project.mkdir()
    shutil.copytree(REPO_ROOT / ".mise" / "tasks", project / ".mise" / "tasks")
    shutil.copy2(REPO_ROOT / ".miserc.toml", project)
    (project / "mise.toml").write_text("[settings]\nauto_install = false\n")
    scripts = project / "script"
    scripts.mkdir()
    uv = scripts / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> task.log\n')
    uv.chmod(0o755)
    subprocess.run(["git", "init", "-q", str(project)], check=True, capture_output=True, timeout=10)
    hook_paths = [project / ".git" / "hooks" / name for name in ["pre-commit", "pre-push", "commit-msg"]]
    if existing_hooks:
        for hook in hook_paths:
            hook.write_text("#!/bin/sh\n# Existing shared hook\n")
            hook.chmod(0o755)
    result = subprocess.run(
        [mise, "-C", str(project), "run", "prepare-dev"],
        cwd=tmp_path,
        env=mise_test_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert (project / "task.log").read_text().splitlines() == ["sync --frozen --all-packages --inexact"]
    for hook in hook_paths:
        if existing_hooks:
            assert hook.read_text() == "#!/bin/sh\n# Existing shared hook\n"
            assert os.access(hook, os.X_OK)
        else:
            assert not hook.exists()
    assert "NeMo Helix" in result.stdout
    assert "[prepare-dev]" not in result.stderr
    assert "[sync-python]" not in result.stderr


def test_nested_commands_use_pinned_tools_ahead_of_host_path(tmp_path: Path) -> None:
    mise = shutil.which("mise")
    bash = shutil.which("bash")
    if not mise or not bash:
        pytest.skip("mise and bash are required for shell integration tests")
    config = tomllib.loads((REPO_ROOT / "mise.toml").read_text())
    version = config["tools"]["node"]
    aggressive = str(config["settings"]["activate_aggressive"]).lower()
    (tmp_path / "mise.toml").write_text(
        f'[tools]\nnode = "{version}"\n[settings]\nauto_install = false\nactivate_aggressive = {aggressive}\n'
    )
    shutil.copy2(REPO_ROOT / ".miserc.toml", tmp_path)
    pinned_bin = tmp_path / "data" / "installs" / "node" / version / "bin"
    host_bin = tmp_path / "host-bin"
    shims = tmp_path / "data" / "shims"
    for bin_dir, output in [(pinned_bin, "pinned"), (host_bin, "host")]:
        bin_dir.mkdir(parents=True)
        node = bin_dir / "node"
        node.write_text(f"#!/bin/sh\necho {output}\n")
        node.chmod(0o755)
    shims.mkdir(parents=True)
    env = mise_test_env(tmp_path)
    env["PATH"] = os.pathsep.join([str(host_bin), str(shims), env["PATH"]])
    result = subprocess.run(
        [mise, "exec", "--", bash, "--noprofile", "--norc", "-c", "node"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "pinned", result.stderr


@pytest.mark.parametrize("shell", ["fish", "bash", "zsh"])
@pytest.mark.parametrize("interactive", [False, True])
def test_entry_prepares_only_interactive_shells(tmp_path: Path, shell: str, interactive: bool) -> None:
    mise = shutil.which("mise")
    shell_bin = shutil.which(shell)
    if not mise or not shell_bin:
        pytest.skip(f"mise and {shell} are required for shell integration tests")

    project = tmp_path / "checkout with spaces"
    project.mkdir()
    shutil.copytree(REPO_ROOT / "tools" / "dev", project / "tools" / "dev")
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


@pytest.mark.parametrize(
    ("shell", "startup_activation"),
    [("bash", False), ("zsh", False), ("zsh", True), ("fish", False), ("fish", True)],
)
def test_make_dev_shell_syncs_on_entry_only(tmp_path: Path, shell: str, startup_activation: bool) -> None:
    shell_bin = shutil.which(shell)
    make = shutil.which("gmake") or shutil.which("make")
    if not shutil.which("mise") or not shell_bin or not make:
        pytest.skip(f"mise, make, and {shell} are required for shell integration tests")

    project = tmp_path / "checkout with spaces"
    project.mkdir()
    shutil.copytree(REPO_ROOT / "tools" / "dev", project / "tools" / "dev")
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
        + "".join(
            f"\n[[watch_files]]\npatterns = {json.dumps(watch['patterns'])}\ntask = {json.dumps(watch['task'])}\n"
            for watch in config.get("watch_files", [])
        )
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
    if shell == "fish":
        fish_config = tmp_path / "config-home" / "fish"
        fish_config.mkdir(parents=True)
        (fish_config / "config.fish").write_text(
            ("mise activate fish | source\n" if startup_activation else "")
            + 'function fish_prompt\n  printf "USER_PROMPT> "\nend\n'
        )
        env["XDG_CONFIG_HOME"] = str(fish_config.parent)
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
    outside_checks = (
        "set -q NHX_SHELL_TEST; or echo OUTSIDE=unset\nset -q VIRTUAL_ENV; or echo OUTSIDE_VENV=unset\n"
        if shell == "fish"
        else 'echo OUTSIDE="${NHX_SHELL_TEST-unset}"\necho OUTSIDE_VENV="${VIRTUAL_ENV-unset}"\n'
    )
    # Fish does not render prompts for piped input, even with --interactive.
    prompt_hook = "emit fish_prompt >/dev/null\n" if shell == "fish" else ""
    show_prompt = "fish_prompt\necho\n" if shell == "fish" else ""
    result = subprocess.run(
        [make, "--no-print-directory", "dev-shell"],
        cwd=project,
        env=env,
        input="".join(
            [
                "echo INITIAL=$NHX_SHELL_TEST\n",
                'echo INITIAL_VENV="$VIRTUAL_ENV"\n',
                'echo STARTUP="$NHX_TEST_ZSHENV:$NHX_TEST_ZSHRC:$ZDOTDIR"\n',
                prompt_hook,
                show_prompt,
                "sleep 1\necho changed >> uv.lock\n",
                prompt_hook,
                "cd ..\n",
                outside_checks,
                'cd "checkout with spaces"\n',
                prompt_hook,
                show_prompt,
                "echo REENTER=$NHX_SHELL_TEST\nexit\n",
            ]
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
    assert (project / "sync.log").read_text().splitlines() == ["sync", "sync"], result.stderr
    assert not list(tmp_path.glob("nemo-dev-shell.*"))
    if shell == "fish":
        assert result.stdout.count("(NeMo Helix) USER_PROMPT> ") == 2, result.stdout
    if shell == "zsh":
        assert f"STARTUP=loaded:loaded:{redirected}" in result.stdout, result.stderr


@pytest.mark.parametrize("shell", ["fish", "bash", "zsh"])
@pytest.mark.parametrize("parent_venv_missing", [False, True])
def test_returning_from_nested_worktree_prepares_parent_once(
    tmp_path: Path, shell: str, parent_venv_missing: bool
) -> None:
    mise = shutil.which("mise")
    shell_bin = shutil.which(shell)
    if not mise or not shell_bin or not shutil.which("git"):
        pytest.skip(f"mise, git and {shell} are required")
    parent = tmp_path / "parent checkout"
    parent.mkdir()
    shutil.copytree(REPO_ROOT / "tools" / "dev", parent / "tools" / "dev")
    shutil.copy2(REPO_ROOT / ".miserc.toml", parent)
    config = tomllib.loads((REPO_ROOT / "mise.toml").read_text())
    hooks = "\n".join(
        f"[[hooks.{event}]]\nshell = {json.dumps(hook['shell'])}\nscript = "
        + json.dumps(f'printf "%s %s\\n" "{event}" "$MISE_PROJECT_ROOT" >> "$NHX_HOOK_LOG"\n' + hook["script"])
        + "\n"
        for event, items in config["hooks"].items()
        for hook in items
    )
    (parent / "mise.toml").write_text(
        '[settings]\npython.uv_venv_auto = "source"\n[tasks.prepare-dev]\nrun = "sh prepare.sh"\n' + hooks
    )
    (parent / "prepare.sh").write_text(
        "mkdir -p .venv/bin\n"
        "printf '#!/bin/sh\\necho project-python\\n' > .venv/bin/python\n"
        "chmod +x .venv/bin/python\n"
        "echo prepared >> prepared.log\n"
    )
    env = mise_test_env(tmp_path)
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, NHX_HOOK_LOG=str(tmp_path / "hooks.log"))
    (parent / "uv.lock").touch()
    child = parent / "worktrees" / "child checkout"
    for args in [
        ["init", "-q"],
        ["add", "."],
        [
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            f"core.hooksPath={os.devnull}",
            "commit",
            "-s",
            "-qm",
            "Test fixture",
        ],
        ["worktree", "add", "--detach", str(child), "HEAD"],
    ]:
        subprocess.run(["git", *args], cwd=parent, env=env, check=True, capture_output=True, timeout=10)
    (parent / "ordinary").mkdir()
    (child / "ordinary").mkdir()
    activate = f"{mise} activate fish | source" if shell == "fish" else f'eval "$("{mise}" activate {shell})"'
    command = "\n".join(
        [
            activate,
            'printf "PARENT_VENV=%s\\n" "$VIRTUAL_ENV"',
            "cd ordinary",
            "cd ..",
            'cd "worktrees/child checkout"',
            'printf "CHILD_VENV=%s\\n" "$VIRTUAL_ENV"',
            "cd ordinary",
            "cd ..",
            "printf changed >> ../../uv.lock",
            "rm ../../.venv/bin/python" if parent_venv_missing else "true",
            "cd ../..",
            'printf "RETURN_VENV=%s\\n" "$VIRTUAL_ENV"',
            "cd ordinary",
            "cd ..",
            "cd ..",
            'printf "EXIT_VENV=%s\\n" "$VIRTUAL_ENV"',
        ]
    )
    flags = {"fish": ["--no-config"], "bash": ["--noprofile", "--norc"], "zsh": ["-f"]}[shell]
    result = subprocess.run(
        [shell_bin, *flags, "-i", "-c", command],
        cwd=parent,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=25,
    )
    trace = (tmp_path / "hooks.log").read_text()
    details = result.stderr + result.stdout + trace
    assert result.returncode == 0, details
    assert f"PARENT_VENV={parent}/.venv\n" in result.stdout, details
    assert f"CHILD_VENV={child}/.venv\n" in result.stdout, details
    assert f"RETURN_VENV={parent}/.venv\n" in result.stdout, details
    assert "EXIT_VENV=\n" in result.stdout, details
    assert (parent / "prepared.log").read_text().splitlines() == ["prepared", "prepared"], details
    assert (child / "prepared.log").read_text().splitlines() == ["prepared"], details
    assert (parent / ".venv" / "bin" / "python").is_file(), details


@pytest.mark.skipif(sys.platform != "darwin", reason="Exercises macOS system Zsh history and Terminal session setup")
@pytest.mark.parametrize("apple_terminal", [False, True])
@pytest.mark.parametrize("redirected", [False, True])
@pytest.mark.parametrize("history_mode", ["system", "user", "no_global_rcs"])
def test_zsh_dev_shell_preserves_macos_history(
    tmp_path: Path, apple_terminal: bool, redirected: bool, history_mode: str
) -> None:
    zsh = shutil.which("zsh")
    bash = shutil.which("bash")
    if not zsh or not bash:
        pytest.skip("zsh and bash are required")
    startup = tmp_path / "zsh startup"
    startup.mkdir()
    config_dir = tmp_path / "zsh redirected" if redirected else startup
    config_dir.mkdir(exist_ok=True)
    custom_history = history_mode != "system"
    (startup / ".zshenv").write_text(
        ('export ZDOTDIR="$NHX_TEST_CONFIG_DIR"\n' if redirected else "")
        + ("unsetopt globalrcs\n" if history_mode == "no_global_rcs" else "")
    )
    history = tmp_path / "custom-history" if custom_history else config_dir / ".zsh_history"
    history.write_text("echo previous-history-marker\n")
    (config_dir / ".zshrc").write_text(
        "setopt APPEND_HISTORY\n"
        + ('HISTFILE="$NHX_TEST_HISTORY"\n' if custom_history else "")
        + ("HISTSIZE=2000\nSAVEHIST=1000\n" if history_mode == "no_global_rcs" else "")
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    mise = bin_dir / "mise"
    mise.write_text('#!/bin/sh\nprintf "%s\\n" "export NHX_TEST_ACTIVATED=1"\n')
    mise.chmod(0o755)
    env = {
        key: value
        for key, value in mise_test_env(tmp_path).items()
        if not key.startswith("SHELL_SESSION_") and key not in {"HISTFILE", "HISTSIZE", "SAVEHIST"}
    }
    env.update(
        SHELL=zsh,
        TOOLCHAIN="mise",
        PATH=str(bin_dir) + os.pathsep + env["PATH"],
        ZDOTDIR=str(startup),
        NHX_TEST_CONFIG_DIR=str(config_dir),
        NHX_TEST_HISTORY=str(history),
        TERM_PROGRAM="Apple_Terminal" if apple_terminal else "",
        TERM_SESSION_ID="helix-history-test",
        TMPDIR=str(tmp_path),
    )
    result = subprocess.run(
        [bash, str(REPO_ROOT / "tools" / "dev" / "dev-shell.sh"), str(tmp_path)],
        cwd=tmp_path,
        env=env,
        input=(
            'print -r -- "ACTIVATED=$NHX_TEST_ACTIVATED"\n'
            'print -r -- "GLOBAL_RCS=$options[globalrcs]"\n'
            'print -r -- "SHARED_HISTORY=${SHELL_SESSION_HISTFILE_SHARED:-$HISTFILE}"\n'
            "fc -l 1\n"
            "print -r -- new-history-marker\n"
            "exit\n"
        ),
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "ACTIVATED=1" in result.stdout, result.stderr
    assert f"GLOBAL_RCS={'off' if history_mode == 'no_global_rcs' else 'on'}\n" in result.stdout, result.stderr
    # Apple Terminal captures its shared path before the user's .zshrc can
    # override HISTFILE. Both that path and a user override must stay durable.
    session_history = apple_terminal and history_mode != "no_global_rcs"
    shared = config_dir / ".zsh_history" if session_history else history
    assert f"SHARED_HISTORY={shared}\n" in result.stdout, result.stderr + result.stdout
    assert "previous-history-marker" in result.stdout, result.stderr + result.stdout
    saved_history = shared.read_text() if session_history else history.read_text()
    assert "new-history-marker" in saved_history, result.stderr
    assert "previous-history-marker" in history.read_text(), result.stderr
    if session_history:
        assert (config_dir / ".zsh_sessions" / "helix-history-test.session").exists()
    else:
        assert not (config_dir / ".zsh_sessions").exists()
    assert not list(tmp_path.glob("nemo-dev-shell.*"))


@pytest.mark.parametrize("entry", ["activate", "cd"])
@pytest.mark.parametrize("shell", ["fish", "bash", "zsh"])
def test_first_entry_and_exit_with_venv_created_by_prepare(tmp_path: Path, entry: str, shell: str) -> None:
    mise = shutil.which("mise")
    shell_bin = shutil.which(shell)
    if not mise or not shell_bin:
        pytest.skip(f"mise and {shell} are required for shell integration tests")
    project = tmp_path / "fresh worktree"
    project.mkdir()
    shutil.copytree(REPO_ROOT / "tools" / "dev", project / "tools" / "dev")
    config = tomllib.loads((REPO_ROOT / "mise.toml").read_text())
    hooks = "\n".join(
        f"[[hooks.{event}]]\nshell = {json.dumps(hook['shell'])}\nscript = {json.dumps(hook['script'])}\n"
        for event, items in config["hooks"].items()
        for hook in items
        if hook["shell"] == shell
    )
    (project / "mise.toml").write_text(
        '[settings]\npython.uv_venv_auto = "source"\n[tasks.prepare-dev]\nrun = "sh prepare.sh"\n' + hooks
    )
    shutil.copy2(REPO_ROOT / ".miserc.toml", project)
    (project / "uv.lock").touch()
    (project / "prepare.sh").write_text(
        "mkdir -p .venv/bin\n"
        "printf '#!/bin/sh\\necho project-python\\n' > .venv/bin/python\n"
        "chmod +x .venv/bin/python\n"
        "echo prepared >> prepared.log\n"
    )
    path_value = "(string join : $PATH)" if shell == "fish" else '"$PATH"'
    command = f"printf 'BEFORE_PATH=%s\\n' {path_value}\n"
    if shell != "fish":
        command += "PS1='USER_PROMPT> '\n"
    command += f"{mise} activate fish | source\n" if shell == "fish" else f'eval "$("{mise}" activate {shell})"\n'
    if entry == "cd":
        command += 'cd "fresh worktree"\n'
    # Check the first command, before any prompt can refresh the environment.
    command += 'printf "VENV=%s\\n" "$VIRTUAL_ENV"\n'
    command += "command -s python\npython\n" if shell == "fish" else "command -v python\npython\n"
    if shell != "fish":
        command += 'printf "ENTRY_PROMPT=%s\\n" "$PS1"\n'
        command += 'mkdir nested\ncd nested\nprintf "NESTED_PROMPT=%s\\n" "$PS1"\ncd ..\n'
    command += 'cd ..\nprintf "AFTER_EXIT_VENV=%s\\n" "$VIRTUAL_ENV"\n'
    if shell != "fish":
        command += 'printf "EXIT_PROMPT=%s\\n" "$PS1"\n'
    command += f"printf 'AFTER_EXIT_PATH=%s\\n' {path_value}\n"
    flags = {"fish": ["--no-config"], "bash": ["--noprofile", "--norc"], "zsh": ["-f"]}[shell]
    result = subprocess.run(
        [shell_bin, *flags, "-i", "-c", command],
        cwd=project if entry == "activate" else tmp_path,
        env=mise_test_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert f"VENV={project}/.venv" in result.stdout, result.stderr + result.stdout
    assert f"{project}/.venv/bin/python" in result.stdout, result.stderr + result.stdout
    assert "project-python" in result.stdout, result.stderr + result.stdout
    if shell != "fish":
        assert "ENTRY_PROMPT=(NeMo Helix) USER_PROMPT> \n" in result.stdout, result.stderr + result.stdout
        assert "NESTED_PROMPT=(NeMo Helix) USER_PROMPT> \n" in result.stdout, result.stderr + result.stdout
        assert "EXIT_PROMPT=USER_PROMPT> \n" in result.stdout, result.stderr + result.stdout
    values = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if line.startswith(("BEFORE_PATH=", "AFTER_EXIT_"))
    )
    assert values["AFTER_EXIT_VENV"] == "", result.stderr + result.stdout
    after_path = values["AFTER_EXIT_PATH"].split(os.pathsep)
    assert str(project / ".venv" / "bin") not in after_path
    # Mise's shell integration keeps its own shims active outside the project.
    shims = str(tmp_path / "data" / "shims")
    assert [path for path in after_path if path != shims] == [
        path for path in values["BEFORE_PATH"].split(os.pathsep) if path != shims
    ], result.stderr + result.stdout
    assert (project / "prepared.log").read_text().splitlines() == ["prepared"]
