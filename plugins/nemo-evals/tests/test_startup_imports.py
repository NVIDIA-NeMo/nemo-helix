# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
import sys
from importlib.metadata import EntryPoint, distribution

import pytest

HEAVY_MODULES = ["harbor"]

# The `nemo evals` CLI reads Harbor registries itself and never loads with the platform.
PLATFORM_ENTRY_POINTS = [
    entry_point
    for entry_point in distribution("nemo-evals-plugin").entry_points
    if entry_point.group.startswith("nemo.") and entry_point.group != "nemo.cli"
]


def _loaded_heavy_modules(setup: str) -> str:
    probe = f"import sys\n{setup}\nprint(','.join(m for m in {HEAVY_MODULES!r} if m in sys.modules))"
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_plugin_registers_platform_entry_points() -> None:
    assert {entry_point.group for entry_point in PLATFORM_ENTRY_POINTS} >= {
        "nemo.services",
        "nemo.jobs",
        "nemo.controllers",
        "nemo.inference_middleware",
    }


@pytest.mark.parametrize(
    "entry_point",
    PLATFORM_ENTRY_POINTS,
    ids=lambda entry_point: f"{entry_point.group}:{entry_point.name}",
)
def test_loading_entry_point_skips_heavy_imports(entry_point: EntryPoint) -> None:
    setup = f"from importlib.metadata import EntryPoint\nEntryPoint({entry_point.name!r}, {entry_point.value!r}, {entry_point.group!r}).load()"
    assert _loaded_heavy_modules(setup) == ""


def test_service_routers_skip_heavy_imports() -> None:
    setup = "from nemo_evals.service import EvaluatorPluginService\nEvaluatorPluginService().get_routers()"
    assert _loaded_heavy_modules(setup) == ""
