# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
import sys
from importlib.metadata import EntryPoint, distribution

import pytest

CLIENT_SIDE_GROUPS = {"nemo.cli", "nemo.sdk"}

PLATFORM_ENTRY_POINTS = [
    entry_point
    for entry_point in distribution("nemo-evals-plugin").entry_points
    if entry_point.group.startswith("nemo.") and entry_point.group not in CLIENT_SIDE_GROUPS
]


def _openai_loaded_after(setup: str) -> str:
    probe = f"import sys\n{setup}\nprint('openai' in sys.modules)"
    result = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip().splitlines()[-1]


@pytest.mark.parametrize(
    "entry_point",
    PLATFORM_ENTRY_POINTS,
    ids=lambda entry_point: f"{entry_point.group}:{entry_point.name}",
)
def test_loading_entry_point_skips_openai(entry_point: EntryPoint) -> None:
    setup = f"from importlib.metadata import EntryPoint\nEntryPoint({entry_point.name!r}, {entry_point.value!r}, {entry_point.group!r}).load()"
    assert _openai_loaded_after(setup) == "False"


def test_service_routers_skip_openai() -> None:
    setup = "from nemo_evals.service import EvaluatorPluginService\nEvaluatorPluginService().get_routers()"
    assert _openai_loaded_after(setup) == "False"
