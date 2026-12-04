# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The run-progress measurement script's guards: what it may write on a platform, and what it refuses to run.

The script itself is run by hand against a live platform. These cover the parts that decide whether it leaves
that platform as it found it.
"""

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType

import pytest
from nemo_evals.config import RunControllerConfig

STARTED = datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc)
FINISHED = STARTED + timedelta(seconds=7)


@pytest.fixture(scope="module")
def script() -> ModuleType:
    """The script, loaded by path: it sits beside the integration tests and is not an importable module."""
    path = Path(__file__).parents[1] / "integration" / "measure_run_progress.py"
    spec = importlib.util.spec_from_file_location("measure_run_progress", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("records_cycles", [False, True])
async def test_only_a_controller_told_to_writes_the_platforms_cycle_record(script, store, records_cycles):
    """The measurement's controller reads one workspace; the cycle record speaks for every run on the platform."""
    jobs = script.SlowJobs("default", 0.0)
    reconciler = script.controller_over(
        store, "default", {}, jobs, RunControllerConfig(), records_cycles=records_cycles
    )

    await reconciler.reconcile()

    assert (await store.find_controller() is not None) is records_cycles


async def test_a_cycle_record_written_meanwhile_is_removed_when_there_was_none(script, store):
    async with script.cycle_record_restored(store):
        await store.record_cycle(None, started_at=STARTED, finished_at=FINISHED, interval_seconds=20.0)
        assert await store.find_controller() is not None

    assert await store.find_controller() is None


async def test_the_cycle_record_found_is_put_back_even_when_the_measurement_fails(script, store):
    await store.record_cycle(None, started_at=STARTED, finished_at=FINISHED, interval_seconds=7.5)

    with pytest.raises(RuntimeError, match="measurement failed"):
        async with script.cycle_record_restored(store):
            later = FINISHED + timedelta(hours=1)
            await store.record_cycle(None, started_at=later, finished_at=later, interval_seconds=20.0)
            raise RuntimeError("measurement failed")

    record = await store.find_controller()
    assert record is not None
    assert (record.cycle_started_at, record.cycle_finished_at, record.interval_seconds) == (STARTED, FINISHED, 7.5)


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
