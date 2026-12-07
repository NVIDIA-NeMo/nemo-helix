# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
import sys

import pytest

HEAVY_MODULES = ["data_designer.interface.data_designer", "data_designer_retrieval_sdg.chunking", "nltk"]


@pytest.mark.parametrize(
    "module",
    [
        "nemo_data_designer_plugin.functions.preview",
        "nemo_data_designer_plugin.jobs.create",
        "nemo_data_designer_plugin.jobs.run",
        "nemo_data_designer_plugin.sdk.resources",
    ],
)
def test_startup_module_skips_heavy_imports(module: str) -> None:
    probe = f"import sys, {module}; print(','.join(m for m in {HEAVY_MODULES!r} if m in sys.modules))"
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_service_routers_skip_heavy_imports() -> None:
    probe = (
        "import sys\n"
        "from nemo_data_designer_plugin.service import DataDesignerService\n"
        "DataDesignerService().get_routers()\n"
        f"print(','.join(m for m in {HEAVY_MODULES!r} if m in sys.modules))"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""
