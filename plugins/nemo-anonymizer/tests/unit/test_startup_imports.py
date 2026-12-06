# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
import sys

import pytest

HEAVY_MODULES = ["anonymizer.interface.anonymizer", "anonymizer.notebooks", "nltk", "pandas", "litellm"]


@pytest.mark.parametrize("module", ["nemo_anonymizer_plugin.jobs.run", "nemo_anonymizer_plugin.functions.preview"])
def test_startup_module_skips_heavy_imports(module: str) -> None:
    probe = f"import sys, {module}; print(','.join(m for m in {HEAVY_MODULES!r} if m in sys.modules))"
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == ""
