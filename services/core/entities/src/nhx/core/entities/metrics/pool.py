# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""OpenTelemetry metrics for Entities connection checkout and pool capacity."""

from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import suppress
from functools import partial
from sys import version_info
from threading import Lock
from time import perf_counter
from typing import Any
from weakref import WeakKeyDictionary, WeakSet

from nhx.common.observability.otel import settings
from opentelemetry.metrics import CallbackOptions, Meter, Observation, get_meter
from sqlalchemy import exc, make_url
from sqlalchemy.engine import Dialect, Engine
from sqlalchemy.engine.default import DefaultDialect
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.pool import AsyncAdaptedQueuePool, ConnectionPoolEntry, PoolProxiedConnection
from sqlalchemy.util import concurrency
from sqlalchemy.util.queue import AsyncAdaptedQueue

# Preserve the exported instrumentation scope across module moves.
_meter = get_meter("nhx.core.entities.app.pool_metrics")
_engines_by_meter: WeakKeyDictionary[Meter, WeakSet[Engine]] = WeakKeyDictionary()
_engines_lock = Lock()
_WAIT_FOR_RUNS_IN_CURRENT_TASK = version_info >= (3, 12)
_in_greenlet = getattr(concurrency, "in_greenlet", lambda: False)


class _WaitObservedQueue(AsyncAdaptedQueue[ConnectionPoolEntry]):
    record_wait: Callable[[float], None]

    def get(self, block: bool = True, timeout: float | None = None) -> ConnectionPoolEntry:
        if not block:
            return self.get_nowait()

        if not self.empty():
            # Python 3.11 schedules a task for a timed wait, even if the item is ready.
            # Preserve that path as well as immediate deadlines and invalid sync calls.
            if (timeout is None or (_WAIT_FOR_RUNS_IN_CURRENT_TASK and timeout > 0)) and _in_greenlet():
                return self.get_nowait()
            return super().get(block, timeout)

        started = perf_counter()
        entry = super().get(block, timeout)
        with suppress(Exception):
            self.record_wait(perf_counter() - started)
        return entry


class _MeasuredPool(AsyncAdaptedQueuePool):
    # Keep existing SQLAlchemy pool log filters and levels.
    _sqla_logger_namespace = f"{AsyncAdaptedQueuePool.__module__}.{AsyncAdaptedQueuePool.__name__}"
    _queue_class = _WaitObservedQueue

    def __init__(
        self,
        creator: Callable[..., DBAPIConnection],
        *,
        dialect: Dialect,
        max_overflow: int = 10,
        **kwargs: Any,
    ) -> None:
        super().__init__(creator, dialect=dialect, max_overflow=max_overflow, **kwargs)
        self.limit = self.size() + max_overflow if self.size() > 0 and max_overflow >= 0 else None
        self.db_system = dialect.name if dialect.name in ("postgresql", "sqlite") else "other_sql"
        self._metric_attributes = _pool_attributes(self.db_system)
        wait_time = _meter.create_histogram(
            "db.client.connection.wait_time",
            unit="s",
            description="Time waiting for an available connection in the Entities pool queue",
            explicit_bucket_boundaries_advisory=(0.0001, 0.0005, 0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1, 5, 10, 30),
        )
        if isinstance(self._pool, _WaitObservedQueue):
            wait_attributes = {**self._metric_attributes, "nhx.db.pool.contended": True}
            self._pool.record_wait = partial(wait_time.record, attributes=wait_attributes)
        self._timeouts = _meter.create_counter(
            "db.client.connection.timeouts",
            unit="{timeout}",
            description="Timeouts waiting for an Entities pool connection",
        )
        with suppress(Exception):
            self._timeouts.add(0, self._metric_attributes)

    def connect(self) -> PoolProxiedConnection:
        try:
            return super().connect()
        except exc.TimeoutError as error:
            if error.code == "3o7r":  # SQLAlchemy QueuePool exhaustion.
                with suppress(Exception):
                    self._timeouts.add(1, self._metric_attributes)
            raise


def _pool_attributes(db_system: str) -> dict[str, str]:
    return {"db.client.connection.pool.name": "entities", "db.system.name": db_system}


def configure_pool_metrics(database_url: str, options: dict[str, Any]) -> None:
    if settings.otel_sdk_disabled or settings.otel_metrics_exporter not in ("prometheus", "otlp"):
        return
    if options.get("pool") is not None or options.get("poolclass") is not None:
        return
    url = make_url(database_url)
    if url.query.get("plugin") or options.get("plugins"):
        return
    dialect = url.get_dialect(_is_async=True)
    if (
        issubclass(dialect, DefaultDialect)
        and dialect.get_dialect_pool_class is DefaultDialect.get_dialect_pool_class
        and dialect.get_pool_class(url) is AsyncAdaptedQueuePool
    ):
        options["poolclass"] = _MeasuredPool


def _observe_capacity(_options: CallbackOptions, *, engines: WeakSet[Engine], available: bool) -> Iterator[Observation]:
    capacity: dict[str, int] = defaultdict(int)
    with _engines_lock:
        current_engines = tuple(engines)
    for engine in current_engines:
        pool = engine.pool
        if isinstance(pool, _MeasuredPool) and pool.limit is not None:
            capacity[pool.db_system] += max(0, pool.limit - max(0, pool.checkedout())) if available else pool.limit
    for db_system, count in capacity.items():
        yield Observation(count, _pool_attributes(db_system))


def observe_pool_capacity(engine: Engine) -> None:
    if not isinstance(engine.pool, _MeasuredPool):
        return
    # Use the current pool at collection time. SQLAlchemy can recreate it on dispose,
    # and each event loop can own an engine within the same workload.
    with _engines_lock:
        engines = _engines_by_meter.setdefault(_meter, WeakSet())
        engines.add(engine)
    _meter.create_observable_up_down_counter(
        "db.client.connection.limit",
        unit="{connection}",
        description="Maximum open connections across bounded Entities pools",
        callbacks=[partial(_observe_capacity, engines=engines, available=False)],
    )
    _meter.create_observable_up_down_counter(
        "nhx.entities.db.pool.available",
        unit="{connection}",
        description="Connections that can be checked out before bounded Entities pools are full",
        callbacks=[partial(_observe_capacity, engines=engines, available=True)],
    )
