# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

HELM_DIR = Path(__file__).resolve().parents[2] / "k8s" / "helm"


def test_fix_volume_ownership_skips_read_only_nfs_snapshots() -> None:
    if shutil.which("helm") is None:
        pytest.skip("helm is not installed")
    rendered = subprocess.run(
        ["helm", "template", "nemo-helix", str(HELM_DIR), "--set", "api.fixVolumeOwnership=true"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    (api,) = [
        doc
        for doc in yaml.safe_load_all(rendered)
        if doc and doc["kind"] == "Deployment" and doc["metadata"]["name"].endswith("-api")
    ]
    (init,) = api["spec"]["template"]["spec"]["initContainers"]
    path = init["volumeMounts"][0]["mountPath"]

    assert init["name"] == "fix-volume-ownership"
    assert init["command"] == [
        "find",
        path,
        "-name",
        ".snapshot",
        "-prune",
        "-o",
        "-exec",
        "chown",
        "-h",
        "1000:1000",
        "{}",
        "+",
    ]
