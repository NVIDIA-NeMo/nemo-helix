# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reject retained model puller settings before Helm changes any resources."""

import shutil
import subprocess
from pathlib import Path

import pytest

CHART = Path(__file__).resolve().parents[2] / "k8s" / "helm"
KEY = "platformConfig.models.huggingface_model_puller"


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is required to render the chart")
@pytest.mark.parametrize("override", [[], ["--set-string", f"{KEY}=legacy-image"], ["--set-json", f"{KEY}=null"]])
def test_model_puller_migration(override: list[str]) -> None:
    result = subprocess.run(
        ["helm", "template", "test", str(CHART), *override], capture_output=True, text=True, timeout=120, check=False
    )
    if override:
        assert result.returncode != 0
        assert (
            "models.huggingface_model_puller was removed. Delete it to use the platform's nhx-api image."
            in result.stderr
        )
    else:
        assert result.returncode == 0, result.stderr
