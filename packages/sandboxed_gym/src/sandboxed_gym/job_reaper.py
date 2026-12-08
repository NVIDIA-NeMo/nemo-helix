# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Destroy every sandbox for a job when the owning process is cancelled or exits.

The actor that created a sandbox cannot be relied on to destroy it. Ray kills that
worker on cancel without running its teardown, and a failure in the actor leaves the
BatchSandbox until ``ttl_s``. The orchestrator arms the sweep on the process the
container runtime signals, so this module only knows how to destroy the sandboxes.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
from collections.abc import Awaitable, Callable, Coroutine, Generator, Mapping
from typing import Any, TypeVar

from sandboxed_gym.host.provider import get_host_provider
from sandboxed_gym.run_sync import run_coro_sync

LOGGER = logging.getLogger(__name__)

DEFAULT_REAP_TIMEOUT_S = 30.0
SETTLE_POLL_S = 0.5

T = TypeVar("T")

Rollback = Callable[[], Awaitable[tuple[str, ...]]]

# No lock: a signal handler on the main thread reads these while the thread it interrupted may hold one.
_CREATES_IN_FLIGHT: dict[str, tuple[str | None, Rollback]] = {}
_REFUSED_JOBS: set[str] = set()


def refuse_creates(job_id: str) -> None:
    """Make every later create for ``job_id`` fail before it sends its request. For a job that is being torn down."""
    _REFUSED_JOBS.add(job_id)


@contextlib.contextmanager
def create_in_flight(job_id: str | None, attempt_id: str, rollback: Rollback) -> Generator[None]:
    """Let a reap of ``job_id`` destroy what this create makes, even if the server makes it after the reap.

    ``rollback`` destroys the sandboxes of this one create attempt and returns their ids, or none
    while the server has not made them yet. It runs on the reaper's own event loop.
    """
    _CREATES_IN_FLIGHT[attempt_id] = (job_id, rollback)
    # After registering, so a create is either seen by a reap that refused its job or refused here.
    if job_id in _REFUSED_JOBS:
        _CREATES_IN_FLIGHT.pop(attempt_id, None)
        raise RuntimeError(f"job {job_id} is being torn down; not creating another sandbox for it")
    try:
        yield
    except BaseException:
        if job_id not in _REFUSED_JOBS:
            _CREATES_IN_FLIGHT.pop(attempt_id, None)
        raise
    _CREATES_IN_FLIGHT.pop(attempt_id, None)


async def _roll_back(job_id: str, attempt_id: str, rollback: Rollback, timeout_s: float) -> tuple[str, ...]:
    """Run one attempt's rollback, treating a failure or timeout as nothing destroyed yet."""
    try:
        return await asyncio.wait_for(rollback(), timeout=timeout_s)
    except Exception:
        LOGGER.warning("failed to roll back sandbox create %s for job %s", attempt_id, job_id, exc_info=True)
        return ()


async def _destroy_creates_in_flight(job_id: str, timeout_s: float) -> list[str]:
    """Roll back each of the job's open creates until it has destroyed something, the create returned, or time ran out."""
    pending = {attempt: rollback for attempt, (job, rollback) in dict(_CREATES_IN_FLIGHT).items() if job == job_id}
    removed: list[str] = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        for attempt_id in [attempt for attempt in pending if attempt not in _CREATES_IN_FLIGHT]:
            del pending[attempt_id]
        remaining = deadline - loop.time()
        if not pending:
            return removed
        if remaining <= 0:
            LOGGER.warning(
                "sandbox create(s) %s for job %s still in flight when the reap gave up; the server may yet make them",
                ", ".join(pending),
                job_id,
            )
            return removed
        attempts = list(pending.items())
        results = await asyncio.gather(
            *(_roll_back(job_id, attempt_id, rollback, remaining) for attempt_id, rollback in attempts)
        )
        for (attempt_id, _), destroyed in zip(attempts, results, strict=True):
            if destroyed:
                removed.extend(destroyed)
                del pending[attempt_id]
        if pending:
            await asyncio.sleep(max(0.0, min(SETTLE_POLL_S, deadline - loop.time())))


class _InlineExecutor(concurrent.futures.ThreadPoolExecutor):
    """Run work on the calling thread.

    ``set_default_executor`` accepts only a ``ThreadPoolExecutor``, hence the subclass. Nothing
    bounds a call it runs, so a stalled hostname lookup outlasts ``asyncio.wait_for``.
    """

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> concurrent.futures.Future[Any]:
        """Run ``fn`` now and return a future already holding its result or exception."""
        future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as exc:
            future.set_exception(exc)
        return future


def _thread_pools_accept_work() -> bool:
    """Return False once interpreter shutdown has begun, which is before ``atexit`` hooks run."""
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(int).result()
    except RuntimeError:
        return False
    return True


def _run_without_threads(coro: Coroutine[Any, Any, T]) -> T:
    """Run ``coro`` on a new loop that never starts a thread.

    Thread pools refuse work during ``atexit``, and the loop's default pool is what resolves
    hostnames. ``asyncio.run`` is avoided because it shuts the default executor down on a new
    thread, which CPython 3.12.0 refuses to start during ``atexit``; ``loop.close`` does not.
    """
    loop = asyncio.new_event_loop()
    loop.set_default_executor(_InlineExecutor())
    try:
        return loop.run_until_complete(coro)
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            loop.close()


def reap_job_sandboxes(
    job_id: str,
    *,
    host_provider: str,
    host_provider_options: Mapping[str, Any] | None = None,
    timeout_s: float = DEFAULT_REAP_TIMEOUT_S,
) -> tuple[str, ...]:
    """Destroy every sandbox labeled with ``job_id``. Failures are logged, not raised.

    Raising from an ``atexit`` hook or a signal handler would skip the rest of
    process teardown. A sandbox that is already gone is not a failure of the exit.

    ``timeout_s`` bounds the sweep. A caller reaping inside a container's termination
    grace period passes less than the default so the rest of its own teardown still runs.
    """
    options = dict(host_provider_options or {})

    async def _destroy() -> tuple[str, ...]:
        """Destroy the job's sandboxes through the host provider, starting with any still being created."""
        provider = get_host_provider(host_provider, options)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        in_flight = await _destroy_creates_in_flight(job_id, timeout_s / 2)
        swept = await asyncio.wait_for(provider.destroy_job_sandboxes(job_id), timeout=deadline - loop.time())
        return tuple(dict.fromkeys((*in_flight, *swept)))

    try:
        # The inline path is only for shutdown: elsewhere a lookup must stay on a pool so the
        # timeout can fire inside a caller's termination grace period.
        removed = run_coro_sync(_destroy()) if _thread_pools_accept_work() else _run_without_threads(_destroy())
    except Exception:
        LOGGER.exception("failed to reap sandboxes for job %s", job_id)
        return ()
    if removed:
        LOGGER.warning(
            "reaped %d sandbox(es) for job %s: %s",
            len(removed),
            job_id,
            ", ".join(removed),
        )
    return removed
