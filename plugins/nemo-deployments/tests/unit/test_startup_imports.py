# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
import sys

HEAVY_MODULES = ["kubernetes", "grpc"]


def test_registry_skips_backend_imports() -> None:
    probe = (
        "import sys, nemo_deployments_plugin.backends.registry; "
        f"print(','.join(m for m in {HEAVY_MODULES!r} if m in sys.modules))"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == ""


def test_k8s_backend_takes_root_import_lock_first() -> None:
    # A cold interpreter is essential: a cached client masks the startup race.
    probe = """
import sys
from nemo_deployments_plugin.backends.registry import load_backend_class
imports = []
sys.addaudithook(lambda event, args: imports.append(args[0]) if event == 'import' else None)
load_backend_class('k8s')
print(next(name for name in imports if name.split('.')[0] == 'kubernetes'))
"""
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "kubernetes"
