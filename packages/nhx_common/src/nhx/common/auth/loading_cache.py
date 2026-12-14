# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import itertools
import time
from collections.abc import Awaitable, Callable, Coroutine, Hashable
from typing import Any, Generic, TypeVar

KeyT = TypeVar("KeyT", bound=Hashable)
ValueT = TypeVar("ValueT")

_LOOP_CACHE_ID = itertools.count()


class _InFlightLoad(Generic[ValueT]):
    def __init__(self, task: asyncio.Future[ValueT], generation: int) -> None:
        self.task = task
        self.generation = generation


class _LoopLoadingCacheState(Generic[KeyT, ValueT]):
    def __init__(self) -> None:
        self.values: dict[KeyT, ValueT] = {}
        self.loads: dict[KeyT, _InFlightLoad[ValueT]] = {}
        self.generation = 0


class AsyncLoadingCache(Generic[KeyT, ValueT]):
    """Async cache with state scoped to the current event loop.

    The per-loop generation counter makes ``clear()`` a true invalidation
    boundary. A caller may clear auth key material while another coroutine is
    still loading an old value from disk; without a generation snapshot, that
    stale in-flight load could finish later and repopulate the cache after it
    had been invalidated. Each load records the generation it started in, and
    completion only stores the value if no clear happened meanwhile.
    """

    def __init__(self) -> None:
        self._loop_state_attribute = f"_nhx_async_loading_cache_{next(_LOOP_CACHE_ID)}"

    async def clear(self) -> None:
        state = self._state_for_current_loop()
        state.generation += 1
        state.values.clear()
        state.loads.clear()

    async def get_or_load(self, key: KeyT, loader: Callable[[], Awaitable[ValueT]]) -> ValueT:
        state = self._state_for_current_loop()
        if key in state.values:
            return state.values[key]

        load = state.loads.get(key)
        if load is None:
            task = asyncio.ensure_future(loader())
            load = _InFlightLoad(task, state.generation)
            state.loads[key] = load
            task.add_done_callback(lambda _: self._complete_load(state, key, load))

        value = await asyncio.shield(load.task)
        self._complete_load(state, key, load)
        return value

    def _state_for_current_loop(self) -> _LoopLoadingCacheState[KeyT, ValueT]:
        loop = asyncio.get_running_loop()
        # asyncio has no typed loop-local storage; keep tasks and cached values on
        # the loop so they never cross event-loop ownership boundaries.
        state: _LoopLoadingCacheState[KeyT, ValueT] | None = getattr(loop, self._loop_state_attribute, None)
        if state is None:
            state = _LoopLoadingCacheState()
            setattr(loop, self._loop_state_attribute, state)
        return state

    def _complete_load(
        self,
        state: _LoopLoadingCacheState[KeyT, ValueT],
        key: KeyT,
        load: _InFlightLoad[ValueT],
    ) -> None:
        if state.loads.get(key) is not load:
            _discard_task_exception(load.task)
            return
        if not load.task.done():
            return

        del state.loads[key]
        if load.task.cancelled():
            return

        try:
            value = load.task.result()
        except BaseException:
            return
        # Only publish values loaded in the active generation. Loads from an
        # older generation may still complete, but clear() has already declared
        # their result stale.
        if load.generation == state.generation:
            state.values[key] = value


def _discard_task_exception(task: asyncio.Future[ValueT]) -> None:
    if task.done() and not task.cancelled():
        task.exception()


class AsyncCoalescingLoader(Generic[ValueT]):
    """Share one in-flight async load among concurrent callers."""

    def __init__(self, *, min_interval_seconds: float = 0.0) -> None:
        self._min_interval_seconds = min_interval_seconds
        self._last_load_time = 0.0
        self._task: asyncio.Task[ValueT] | None = None
        self._lock = asyncio.Lock()
        self._forget_tasks: set[asyncio.Task[None]] = set()

    @property
    def is_busy(self) -> bool:
        """True while a load is in flight; a new caller would join it rather than start one."""
        task = self._task
        return task is not None and not task.done()

    @property
    def can_evict(self) -> bool:
        """True when no load is in flight and the rate-limit window has passed.

        Dropping such a loader loses nothing: its next call would start a load anyway.
        """
        if self.is_busy:
            return False
        if self._min_interval_seconds <= 0 or self._last_load_time <= 0:
            return True
        return time.monotonic() - self._last_load_time >= self._min_interval_seconds

    async def clear(self) -> None:
        async with self._lock:
            self._last_load_time = 0.0
            self._task = None

    async def load(
        self,
        loader: Callable[[], Coroutine[Any, Any, ValueT]],
        *,
        rate_limited_value: Callable[[], ValueT] | None = None,
    ) -> ValueT:
        async with self._lock:
            task = self._task
            if task is None:
                now = time.monotonic()
                if (
                    rate_limited_value is not None
                    and self._min_interval_seconds > 0
                    and self._last_load_time > 0
                    and now - self._last_load_time < self._min_interval_seconds
                ):
                    return rate_limited_value()

                self._last_load_time = now
                task = asyncio.create_task(loader())
                task.add_done_callback(self._schedule_forget_task)
                self._task = task

        return await asyncio.shield(task)

    def _schedule_forget_task(self, task: asyncio.Task[ValueT]) -> None:
        forget_task = asyncio.create_task(self._forget_task(task))
        self._forget_tasks.add(forget_task)
        forget_task.add_done_callback(self._forget_tasks.discard)

    async def _forget_task(self, task: asyncio.Task[ValueT]) -> None:
        async with self._lock:
            if self._task is task:
                self._task = None
        if not task.cancelled():
            task.exception()
