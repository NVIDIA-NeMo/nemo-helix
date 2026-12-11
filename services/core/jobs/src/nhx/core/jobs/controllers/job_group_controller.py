# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Synchronous control-loop adapter owning the group reconciler's asyncio loop."""

import asyncio
import threading

from nhx.common.controller import Controller, HeartbeatMixin
from nhx.core.jobs.config import config as jobs_config
from nhx.core.jobs.controllers.job_groups import JobGroupReconciler


class JobGroupController(HeartbeatMixin, Controller):
    def __init__(self, stop_signal: threading.Event) -> None:
        self._stop_signal = stop_signal
        self._reconciler = JobGroupReconciler(jobs_config.group_reconcile_budget_seconds)
        self._runner: asyncio.Runner | None = None
        self._is_healthy = False

    @property
    def is_healthy(self) -> bool:
        return self._is_healthy

    def step(self) -> None:
        if self._stop_signal.is_set():
            return
        # Construct and close the runner on the Loop thread, never the API thread.
        if self._runner is None:
            self._runner = asyncio.Runner()
        try:
            self._runner.run(self._step())
        except Exception:
            self._is_healthy = False
            raise
        else:
            self._is_healthy = not self._stop_signal.is_set()

    async def _step(self) -> None:
        work = asyncio.create_task(
            self._reconciler.step(stopped=self._stop_signal.is_set, on_progress=self.emit_heartbeat)
        )
        stopping = asyncio.create_task(self._wait_for_stop())
        try:
            await asyncio.wait((work, stopping), return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                await work
        finally:
            stopping.cancel()
            if not work.done():
                work.cancel()
            await asyncio.gather(work, stopping, return_exceptions=True)

    async def _wait_for_stop(self) -> None:
        while not self._stop_signal.is_set():
            await asyncio.sleep(0.1)

    def close(self) -> None:
        """Called by Loop's shutdown callback after the in-flight pass has drained."""
        self._is_healthy = False
        if self._runner is not None:
            self._runner.close()
            self._runner = None
