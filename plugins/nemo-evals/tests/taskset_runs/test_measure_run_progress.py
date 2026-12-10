# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The run-progress measurement script's guards: what it may write on a platform, and what it refuses to run.

The script itself is run by hand against a live platform.
"""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest
from nemo_evals.config import RunControllerConfig


@pytest.fixture(scope="module")
def script() -> ModuleType:
    """The script, loaded by path: it sits beside the integration tests and is not an importable module."""
    path = Path(__file__).parents[1] / "integration" / "measure_run_progress.py"
    spec = importlib.util.spec_from_file_location("measure_run_progress", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_measurements_controller_never_writes_the_platforms_cycle_record(script, store):
    """The measurement's controller reads one workspace; the cycle record speaks for every run on the platform."""
    jobs = script.SlowJobs("default", 0.0)
    reconciler = script.controller_over(store, "default", {}, jobs, RunControllerConfig())

    await reconciler.reconcile()

    assert await store.find_controller() is None


async def test_more_runs_than_one_page_holds_are_refused_before_the_platform_is_touched(script, monkeypatch, capsys):
    """Every poll asks for one page of runs, so a larger seed could never be listed whole."""

    async def touched(base_url: str) -> None:
        raise AssertionError("the platform was read")

    monkeypatch.setattr(script, "check_platform", touched)
    monkeypatch.setattr(sys, "argv", ["measure_run_progress.py", "--base-url", "http://x", "--runs", "20", "101"])

    with pytest.raises(SystemExit) as refused:
        await script.main()

    assert refused.value.code == 2
    assert f"--runs takes at most {script.RUN_PAGE}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("flags", "refusal"),
    [
        (["--polling", "--polls", "0"], "--polls takes 1 or more"),
        (["--freshness", "--tasks", "0"], "--tasks takes 1 or more"),
        (["--load", "--load-runs", "1001", "--members", "1"], "--load-runs takes at most 1000"),
        (["--load", "--load-runs", "1"], "no cycle would be a steady one"),
    ],
)
async def test_settings_that_can_measure_nothing_are_refused_before_the_platform_is_touched(
    script, monkeypatch, capsys, flags: list[str], refusal: str
):
    """A count of zero leaves nothing to measure, a load seed past the controller's page leaves runs out, and
    one too small to fill the cluster never reaches a steady cycle. None may create fixtures first."""

    async def touched(base_url: str) -> None:
        raise AssertionError("the platform was read")

    monkeypatch.setattr(script, "check_platform", touched)
    monkeypatch.setattr(sys, "argv", ["measure_run_progress.py", "--base-url", "http://x", *flags])

    with pytest.raises(SystemExit) as refused:
        await script.main()

    assert refused.value.code == 2
    assert refusal in capsys.readouterr().err
