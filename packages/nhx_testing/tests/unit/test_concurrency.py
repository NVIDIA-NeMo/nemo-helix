# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from nhx.testing.concurrency import ConcurrencyProbe, wait_until


async def test_excess_callers_are_counted_and_a_partial_final_wave_can_finish():
    probe = ConcurrencyProbe()

    async def call():
        async with probe.overlap(2):
            return "done"

    assert await asyncio.gather(call(), call(), call()) == ["done"] * 3
    assert probe.peak == 3
    assert await call() == "done"


async def test_missing_overlap_fails_with_the_observed_peak():
    probe = ConcurrencyProbe()
    with pytest.raises(AssertionError, match="Expected 2 concurrent calls, saw at most 1"):
        async with probe.overlap(2, timeout=0):
            pytest.fail("a single call cannot satisfy the rendezvous")


async def test_cancelled_waiter_is_no_longer_active():
    probe = ConcurrencyProbe()

    async def blocked():
        async with probe.overlap(2):
            pytest.fail("unexpected second caller")

    task = asyncio.create_task(blocked())
    await wait_until(lambda: probe.peak == 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with probe.track():
        assert probe.peak == 1


def test_threads_can_enter_together_and_unwind_on_error():
    probe = ConcurrencyProbe()
    barrier = threading.Barrier(2, timeout=10)

    def worker():
        with probe.track():
            barrier.wait()
            raise ValueError("worker failed")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker) for _ in range(2)]
        for future in futures:
            with pytest.raises(ValueError, match="worker failed"):
                future.result()
    with probe.track():
        assert probe.peak == 2
