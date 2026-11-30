# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Short-stall diagnostics for tests that measure event-loop responsiveness."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import os
import platform
import sys
import threading
import time
from collections import deque
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from traceback import format_stack
from typing import Any

logger = logging.getLogger(__name__)


class LoopResponsivenessDiagnostics:
    """Buffer measurements; avoid logging I/O on the loop during the measured interval.

    A Python watchdog can sample a loop blocked in Python or a GIL-releasing native call. It
    cannot run while another thread holds the GIL or the whole process is descheduled. Watchdog
    wake intervals and process CPU deltas help investigate those cases, but do not prove a cause.
    """

    def __init__(self, stall_threshold: float) -> None:
        self.stall_threshold = stall_threshold
        self.events: deque[dict[str, Any]] = deque(maxlen=4096)
        self.stacks: list[str] = []
        self.last_ping = time.monotonic()
        self.stopped = threading.Event()

    def record(self, phase: str, **details: Any) -> None:
        self.events.append(
            {
                "phase": phase,
                "monotonic": time.monotonic(),
                "unix": time.time(),
                "process_cpu": time.process_time(),
                "thread": threading.get_ident(),
                **details,
            }
        )

    def ping(self) -> None:
        self.last_ping = time.monotonic()
        self.record("ping")

    def _gc(self, phase: str, info: dict[str, Any]) -> None:
        self.record(f"gc_{phase}", **info)

    def _watch(self) -> None:
        previous = time.monotonic()
        while not self.stopped.wait(0.05):
            now = time.monotonic()
            gap = now - self.last_ping
            self.record("watchdog", ping_gap=gap, wake_gap=now - previous)
            previous = now
            # Bound the diagnostic work even if a test hangs. Capture before the assertion's
            # threshold so shorter flakes can leave a contemporaneous stack too.
            if gap < self.stall_threshold or len(self.stacks) >= 10:
                continue
            lines = [f"--- stall sample monotonic={now:.9f} ping_gap={gap:.6f}s"]
            names = {thread.ident: thread.name for thread in threading.enumerate()}
            for ident, frame in sys._current_frames().items():
                if ident != threading.get_ident():
                    lines.append(f"Thread {ident} ({names.get(ident, 'unknown')}):")
                    lines.extend(format_stack(frame))
            self.stacks.append("\n".join(lines))


@contextmanager
def diagnose_loop_responsiveness(label: str, *, stall_threshold: float) -> Generator[LoopResponsivenessDiagnostics]:
    """Enable scoped diagnostics, preserved by pytest capture and the CI crash artifact.

    The caller must call ``ping()`` on every measured heartbeat. All timestamps use host-wide
    monotonic and Unix clocks to correlate with other xdist workers. CPU time is process-wide,
    including worker threads, rather than machine-wide utilization.
    """
    loop = asyncio.get_running_loop()
    original_debug, original_slow = loop.get_debug(), loop.slow_callback_duration
    diagnostics = LoopResponsivenessDiagnostics(stall_threshold)
    watchdog = threading.Thread(target=diagnostics._watch, name="loop-stall-watchdog", daemon=True)
    worker = os.environ.get("PYTEST_XDIST_WORKER", "controller")
    diagnostics.record(
        "start",
        label=label,
        pid=os.getpid(),
        worker=worker,
        python=sys.version,
        platform=f"{platform.system()}-{platform.machine()}",
        cpu_count=os.cpu_count(),
        loop_thread=threading.get_ident(),
        stall_threshold=stall_threshold,
    )
    loop.set_debug(True)
    loop.slow_callback_duration = stall_threshold
    gc.callbacks.append(diagnostics._gc)
    watchdog.start()
    try:
        yield diagnostics
    finally:
        diagnostics.stopped.set()
        watchdog.join(timeout=2)
        gc.callbacks.remove(diagnostics._gc)
        loop.set_debug(original_debug)
        loop.slow_callback_duration = original_slow
        diagnostics.record("stop", watchdog_stopped=not watchdog.is_alive())
        # Render only after sampling stops; concurrent deque mutation would invalidate iteration.
        report = (
            f"Loop responsiveness diagnostics: {label}\n"
            + "\n".join(json.dumps(event, sort_keys=True) for event in list(diagnostics.events))
            + "\n"
            + "\n".join(diagnostics.stacks)
        )
        logger.warning("%s", report)
        if directory := os.environ.get("PYTEST_CRASH_DUMP_DIR"):
            try:
                destination = Path(directory) / f"loop-responsiveness-{worker}-{os.getpid()}-{time.time_ns()}.log"
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(report + "\n")
            except OSError:
                logger.exception("Could not persist loop responsiveness diagnostics")
