# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise diagnostics with a real blocked loop, including failure cleanup and CI output."""

import asyncio
import gc
import json
import threading
import traceback
from pathlib import Path

import pytest
from nhx.testing import loop_responsiveness
from nhx.testing.loop_responsiveness import diagnose_loop_responsiveness


async def test_samples_blocked_loop_and_persists_timeline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog):
    monkeypatch.setenv("PYTEST_CRASH_DUMP_DIR", str(tmp_path))
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw-test")
    sampled = threading.Event()
    original_format_stack = traceback.format_stack

    def capture_stack(frame):
        result = original_format_stack(frame)
        if any("_block_loop_until_sampled" in line for line in result):
            sampled.set()
        return result

    monkeypatch.setattr(loop_responsiveness, "format_stack", capture_stack)

    def _block_loop_until_sampled():
        # Releases the GIL but pins the event-loop thread until the watchdog captures its stack.
        assert sampled.wait(5), "watchdog failed to capture the blocked loop"

    with diagnose_loop_responsiveness("intentional-stall", stall_threshold=0.01) as diagnostics:
        diagnostics.ping()
        diagnostics.record("inference_start")
        _block_loop_until_sampled()
        diagnostics.record("inference_end")
        gc.collect(0)
        diagnostics.ping()

    assert diagnostics.stopped.is_set()
    assert "_block_loop_until_sampled" in "\n".join(diagnostics.stacks)
    report = next(tmp_path.glob("loop-responsiveness-gw-test-*.log")).read_text()
    assert report.rstrip() in caplog.text
    events = [json.loads(line) for line in report.splitlines() if line.startswith("{")]
    phases = [event["phase"] for event in events]
    for phase in ("start", "ping", "inference_start", "inference_end", "gc_start", "gc_stop", "watchdog", "stop"):
        assert phase in phases
    assert events[-1]["watchdog_stopped"]
    assert all({"unix", "monotonic", "process_cpu", "thread"} <= event.keys() for event in events)
    assert any("wake_gap" in event and "ping_gap" in event for event in events)


async def test_restores_loop_and_gc_state_on_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("PYTEST_CRASH_DUMP_DIR", str(tmp_path))
    loop = asyncio.get_running_loop()
    original_debug, original_slow = loop.get_debug(), loop.slow_callback_duration
    original_callbacks = list(gc.callbacks)

    with pytest.raises(ValueError, match="intentional failure"):
        with diagnose_loop_responsiveness("failure-cleanup", stall_threshold=0.1) as diagnostics:
            assert loop.get_debug()
            assert loop.slow_callback_duration == 0.1
            raise ValueError("intentional failure")

    assert loop.get_debug() == original_debug
    assert loop.slow_callback_duration == original_slow
    assert gc.callbacks == original_callbacks
    assert diagnostics.stopped.is_set()
    assert diagnostics.events[-1]["watchdog_stopped"]
    assert list(tmp_path.glob("loop-responsiveness-*.log"))
