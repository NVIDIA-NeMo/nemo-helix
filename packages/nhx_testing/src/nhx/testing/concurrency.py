# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Coordinate test doubles by observing progress instead of guessing how long work takes."""

import asyncio
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager


async def wait_until(predicate: Callable[[], bool], *, timeout: float = 10) -> None:
    """Yield until a local condition holds. Prefer an event when the producer can signal directly."""
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0)


class ConcurrencyProbe:
    """Measure overlap without limiting admission.

    In async fakes, use `async with probe.overlap(n)` to hold the first calls
    until n have entered. In thread workers use `with probe.track()` around
    a threading.Barrier or another blocking operation. Check peak after all
    workers finish, so excess concurrency remains visible.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self.peak = 0

    @contextmanager
    def track(self) -> Iterator[None]:
        """Count a call until it returns, raises, or is cancelled."""
        with self._lock:
            self._active += 1
            self.peak = max(self.peak, self._active)
        try:
            yield
        finally:
            with self._lock:
                self._active -= 1

    @asynccontextmanager
    async def overlap(self, expected: int, *, timeout: float = 10) -> AsyncIterator[None]:
        """Wait for the first wave only, allowing a smaller final batch."""
        with self.track():
            try:
                await wait_until(lambda: self.peak >= expected, timeout=timeout)
            except TimeoutError as exc:
                raise AssertionError(f"Expected {expected} concurrent calls, saw at most {self.peak}") from exc
            # Let other ready callers enter even after the target has been reached.
            await asyncio.sleep(0)
            yield
