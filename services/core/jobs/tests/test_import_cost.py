# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "module",
    ["nhx.core.jobs.app.profiles", "nhx.core.jobs.service", "nhx.core.jobs.controllers.main"],
)
def test_importing_jobs_service_does_not_load_kubernetes_client(module: str) -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys, {module}; print('kubernetes' in sys.modules)"],
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip().splitlines()[-1] == "False"
