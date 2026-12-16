# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check toolchain prerequisites and preparation before bootstrap and shell entry."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("existing_venv", [False, True])
@pytest.mark.parametrize("sync_fails", [False, True])
def test_system_dev_shell_syncs_before_launch(tmp_path: Path, existing_venv: bool, sync_fails: bool) -> None:
    make = shutil.which("gmake") or shutil.which("make")
    assert make
    shutil.copy2(REPO_ROOT / "Makefile", tmp_path)
    shutil.copytree(REPO_ROOT / "tools" / "dev", tmp_path / "tools" / "dev")
    scripts = tmp_path / "script"
    scripts.mkdir()
    for filename in ["uv", "verify-system-toolchain.sh"]:
        shutil.copy2(REPO_ROOT / "script" / filename, scripts)
    (tmp_path / "pyproject.toml").write_text('[tool.uv]\nrequired-version = ">=0.13.4"\n')
    if existing_venv:
        (tmp_path / ".venv" / "bin").mkdir(parents=True)
        (tmp_path / ".venv" / "bin" / "python").touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {
        "cc": "#!/bin/sh\nexit 0\n",
        "uv": (
            "#!/bin/sh\n"
            'if [ "$1" = --version ]; then echo "uv 0.13.4"; exit 0; fi\n'
            'if [ "$1" = python ]; then exit 0; fi\n'
            'printf "%s\\n" "$*" >> "$CALL_LOG"\n'
            'if [ "$SYNC_FAILS" = True ]; then exit 1; fi\n'
            "mkdir -p .venv/bin\n"
        ),
        "test-shell": '#!/bin/sh\nprintf "shell %s\\n" "$VIRTUAL_ENV" >> "$CALL_LOG"\n',
    }
    for name, source in stubs.items():
        stub = bin_dir / name
        stub.write_text(source)
        stub.chmod(0o755)
    call_log = tmp_path / "calls.log"
    env = dict(
        os.environ,
        PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
        SHELL=str(bin_dir / "test-shell"),
        CALL_LOG=str(call_log),
        SYNC_FAILS=str(sync_fails),
    )
    result = subprocess.run(
        [make, "--no-print-directory", "TOOLCHAIN=system", "BOOTSTRAP_LOCAL_PLUGIN_DIRS=", "dev-shell"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    calls = call_log.read_text().splitlines()
    assert calls[0] == "sync --python 3.13 --frozen --all-packages", result.stderr
    if sync_fails:
        assert result.returncode != 0
        assert len(calls) == 1
    else:
        assert result.returncode == 0, result.stderr
        assert calls == [calls[0], f"shell {tmp_path}/.venv"], result.stderr


@pytest.mark.parametrize(
    ("version", "config_loaded", "trusted", "accepted"),
    [
        ("2026.2.20", True, True, False),
        ("2026.11.14", True, True, False),
        ("unknown", True, True, False),
        ("2026.11.15", True, True, True),
        ("2026.12.0", True, True, True),
        ("2027.1.1", True, True, True),
        ("2026.12.0", False, True, False),
        ("2026.12.0", True, False, False),
    ],
)
def test_bootstrap_checks_mise_version_and_config_before_install(
    tmp_path: Path, version: str, config_loaded: bool, trusted: bool, accepted: bool
) -> None:
    make = shutil.which("gmake") or shutil.which("make")
    assert make
    shutil.copy2(REPO_ROOT / "Makefile", tmp_path)
    shutil.copytree(REPO_ROOT / "tools" / "dev", tmp_path / "tools" / "dev")
    shutil.copy2(REPO_ROOT / "mise.toml", tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    mise = bin_dir / "mise"
    mise.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = --version ]; then\n'
        '  echo "mise banner"\n'
        '  echo "$MISE_TEST_VERSION macos-arm64 (1980-01-01)"\n'
        'elif [ "$1" = trust ] && [ "$2" = --show ]; then\n'
        '  echo "parent: trusted"\n'
        '  if [ "$MISE_TEST_TRUSTED" = True ]; then echo "checkout: trusted"; else echo "checkout: untrusted"; fi\n'
        'elif [ "$1" = config ]; then\n'
        '  if [ "$MISE_TEST_TRUSTED" = False ]; then exit 1; fi\n'
        '  if [ "$MISE_TEST_CONFIG_LOADED" = True ]; then\n'
        '    printf \'[{"path": "%s/mise.toml"}]\\n\' "$(pwd -P)"\n'
        "  else\n"
        '    echo "[]"\n'
        "  fi\n"
        "else\n"
        '  echo "$*" >> "$MISE_TEST_INSTALL_LOG"\n'
        "fi\n"
    )
    mise.chmod(0o755)
    install_log = tmp_path / "installs.log"
    env = dict(
        os.environ,
        PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
        MISE_TEST_VERSION=version,
        MISE_TEST_INSTALL_LOG=str(install_log),
        MISE_TEST_CONFIG_LOADED=str(config_loaded),
        MISE_TEST_TRUSTED=str(trusted),
    )
    result = subprocess.run(
        [make, "--no-print-directory", "TOOLCHAIN=mise", "bootstrap-tools"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if accepted:
        assert result.returncode == 0, result.stderr
        assert install_log.read_text().strip() == "install --locked"
    else:
        assert result.returncode != 0
        if not trusted:
            assert "not trusted" in result.stderr
            assert "Run mise trust from the checkout, then retry bootstrap." in result.stderr
            assert "Mise did not load" not in result.stderr
        elif config_loaded:
            assert "or newer is required" in result.stderr
            assert "Upgrade Mise before bootstrap" in result.stderr
        else:
            assert "Mise did not load" in result.stderr
            assert "Run mise doctor" in result.stderr
        assert not install_log.exists()


@pytest.mark.parametrize("ignored", [False, True])
def test_bootstrap_refuses_a_real_untrusted_or_ignored_project_config(tmp_path: Path, ignored: bool) -> None:
    mise = shutil.which("mise")
    make = shutil.which("gmake") or shutil.which("make")
    if not mise or not make:
        pytest.skip("mise and make are required for bootstrap integration tests")
    project = tmp_path / "checkout with spaces"
    project.mkdir()
    shutil.copytree(REPO_ROOT / "tools" / "dev", project / "tools" / "dev")
    for filename in ["Makefile", "mise.toml", ".miserc.toml"]:
        shutil.copy2(REPO_ROOT / filename, project)
    env = {key: value for key, value in os.environ.items() if not key.startswith(("MISE_", "__MISE_"))}
    # Mise automatically trusts configs in CI. Exercise the local trust flow.
    env.pop("CI", None)
    env.pop("GITHUB_ACTIONS", None)
    env.update(
        MISE_CONFIG_DIR=str(tmp_path / "config"),
        MISE_DATA_DIR=str(tmp_path / "data"),
        MISE_CACHE_DIR=str(tmp_path / "cache"),
        MISE_STATE_DIR=str(tmp_path / "state"),
    )
    if ignored:
        env["MISE_IGNORED_CONFIG_PATHS"] = str(project)
    trust_command = [mise, "trust", "--show"]
    before = subprocess.run(
        trust_command,
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    result = subprocess.run(
        [make, "--no-print-directory", "TOOLCHAIN=mise", "bootstrap"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode != 0
    if ignored:
        assert "Mise did not load" in result.stderr
        assert "not trusted" not in result.stderr
    else:
        assert ": untrusted" in before.stdout
        assert "not trusted" in result.stderr
        assert "Run mise trust from the checkout, then retry bootstrap." in result.stderr
        assert "Mise did not load" not in result.stderr
    after = subprocess.run(trust_command, cwd=project, env=env, capture_output=True, text=True, check=True, timeout=10)
    assert after.stdout == before.stdout
    assert not (tmp_path / "data" / "installs").exists()
