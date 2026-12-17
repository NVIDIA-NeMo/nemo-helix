# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Standalone contributor tooling reads local workspace role definitions, not principal grants."""

import subprocess
import sys
from pathlib import Path

import yaml


def test_generate_helm_roles_prints_local_workspace_overrides(tmp_path: Path, repo_root: Path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text(
        "auth:\n  roles:\n    Editor:\n      permissions: [jobs.read]\n      preserve_plugin_grants: false\n"
    )
    monkeypatch.setenv("NHX_CONFIG_FILE_PATH", str(config))
    monkeypatch.setenv("NEMO_PLUGIN_SERVICES_ALLOWLIST", "")

    command = [sys.executable, str(repo_root / "services/core/auth/scripts/auth-tools.py"), "generate-helm-roles"]
    result = subprocess.run([*command, "--configured"], check=True, capture_output=True, text=True, timeout=30)
    document = yaml.safe_load(result.stdout)
    assert set(document) == {"platformConfig"}
    assert set(document["platformConfig"]) == {"auth"}
    assert set(document["platformConfig"]["auth"]) == {"roles"}
    roles = document["platformConfig"]["auth"]["roles"]
    assert set(roles) == {"Viewer", "Editor", "Admin"}
    assert roles["Editor"]["permissions"] == ["jobs.read"]

    # No file/network fetch is attempted through the retired archive option.
    invalid = subprocess.run(
        [*command, "--bundle", str(tmp_path / "absent")], capture_output=True, text=True, timeout=30
    )
    assert invalid.returncode == 2
    assert "No such option" in invalid.stderr
