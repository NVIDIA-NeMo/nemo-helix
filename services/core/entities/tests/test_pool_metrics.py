# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest
from nhx.common.config.base import DatabaseConfig
from nhx.common.observability.otel import OTELSettings
from nhx.core.entities.app import database
from nhx.core.entities.config import EntitiesConfig
from nhx.core.entities.metrics import pool as pool_metrics
from opentelemetry.metrics import Meter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import Histogram, HistogramDataPoint, InMemoryMetricReader, Metric, Sum
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncEngine

POOL_ATTRIBUTES = {"db.client.connection.pool.name": "entities", "db.system.name": "sqlite"}
WAIT_TIME = "db.client.connection.wait_time"
TIMEOUTS = "db.client.connection.timeouts"
LIMIT = "db.client.connection.limit"
AVAILABLE = "nhx.entities.db.pool.available"
OPERATION_DURATION = "db.client.operation.duration"


@pytest.fixture
def metric_reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(
        pool_metrics, "settings", OTELSettings(otel_sdk_disabled=False, otel_metrics_exporter="prometheus")
    )
    monkeypatch.setattr(pool_metrics, "_meter", provider.get_meter("nhx.core.entities.app.pool_metrics"))
    monkeypatch.setattr(database, "get_meter", provider.get_meter)
    try:
        yield reader
    finally:
        provider.shutdown()


def _config(file: Path | str) -> EntitiesConfig:
    return EntitiesConfig(database_config=DatabaseConfig(url=f"sqlite:///{file}"))


def _metrics(reader: InMemoryMetricReader) -> dict[str, Metric]:
    snapshot = reader.get_metrics_data()
    assert snapshot is not None
    return {
        metric.name: metric
        for resource in snapshot.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


def _checkout_wait(reader: InMemoryMetricReader) -> HistogramDataPoint:
    metric = _metrics(reader)[WAIT_TIME]
    assert metric.unit == "s"
    assert isinstance(metric.data, Histogram)
    (point,) = metric.data.data_points
    assert point.attributes == {**POOL_ATTRIBUTES, "nhx.db.pool.contended": True}
    return point


def _sum_value(reader: InMemoryMetricReader, name: str) -> int | float:
    metric = _metrics(reader)[name]
    assert isinstance(metric.data, Sum)
    (point,) = metric.data.data_points
    assert point.attributes == POOL_ATTRIBUTES
    return point.value


def _query_count(reader: InMemoryMetricReader) -> int:
    data = _metrics(reader)[OPERATION_DURATION].data
    assert isinstance(data, Histogram)
    return sum(point.count for point in data.data_points)


@pytest.mark.asyncio
async def test_observes_checkout_wait_and_recovers_headroom(
    tmp_path: Path, metric_reader: InMemoryMetricReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = database.create_async_engine_for_entities(
        _config(tmp_path / "entities.db"), pool_size=1, max_overflow=0, pool_timeout=2
    )
    requested = asyncio.Event()
    clock = 100.0
    monkeypatch.setattr(pool_metrics, "perf_counter", lambda: clock)

    async def read_with_wait() -> int:
        requested.set()
        async with engine.connect() as connection:
            return (await connection.exec_driver_sql("SELECT 42")).scalar_one()

    try:
        assert _sum_value(metric_reader, LIMIT) == _sum_value(metric_reader, AVAILABLE) == 1
        async with asyncio.TaskGroup() as tasks:
            async with engine.connect():
                assert _sum_value(metric_reader, AVAILABLE) == 0

                abandoned = tasks.create_task(read_with_wait())
                await requested.wait()
                abandoned.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await abandoned

                requested.clear()
                waiting = tasks.create_task(read_with_wait())
                await requested.wait()
                assert not waiting.done()
                assert WAIT_TIME not in _metrics(metric_reader)
                clock += 0.04

        assert waiting.result() == 42
        completed = _checkout_wait(metric_reader)
        assert completed.count == 1
        assert completed.sum == pytest.approx(0.04)
        assert _query_count(metric_reader) == 1
        assert _sum_value(metric_reader, TIMEOUTS) == 0
        assert _sum_value(metric_reader, AVAILABLE) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pool_timeout_preserves_error_and_connection_reuse(
    tmp_path: Path, metric_reader: InMemoryMetricReader
) -> None:
    engine = database.create_async_engine_for_entities(
        _config(tmp_path / "entities.db"), pool_size=1, max_overflow=0, pool_timeout=0.03
    )
    try:
        async with engine.connect() as held:
            assert (await held.exec_driver_sql("SELECT 41")).scalar_one() == 41
            assert _sum_value(metric_reader, TIMEOUTS) == 0
            with pytest.raises(PoolTimeoutError, match="QueuePool limit"):
                async with engine.connect():
                    pytest.fail("An exhausted pool unexpectedly supplied another connection")
            assert _sum_value(metric_reader, TIMEOUTS) == 1
            assert WAIT_TIME not in _metrics(metric_reader)
            assert _query_count(metric_reader) == 1
            assert _sum_value(metric_reader, AVAILABLE) == 0

        async with engine.connect() as recovered:
            assert (await recovered.exec_driver_sql("SELECT 42")).scalar_one() == 42
        assert _sum_value(metric_reader, TIMEOUTS) == 1
        assert WAIT_TIME not in _metrics(metric_reader)
        assert _query_count(metric_reader) == 2
        assert _sum_value(metric_reader, AVAILABLE) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_zero_pool_timeout_matches_uninstrumented_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metric_reader: InMemoryMetricReader
) -> None:
    def create_engine(path: Path) -> AsyncEngine:
        return database.create_async_engine_for_entities(_config(path), pool_size=1, max_overflow=0, pool_timeout=0)

    async def checkout_results(engine: AsyncEngine) -> tuple[str, int | str]:
        async with engine.connect() as held:
            assert (await held.exec_driver_sql("SELECT 41")).scalar_one() == 41
            with pytest.raises(PoolTimeoutError, match="QueuePool limit") as saturated:
                async with engine.connect():
                    pytest.fail("An exhausted pool unexpectedly supplied another connection")
        try:
            async with engine.connect() as returned:
                return str(saturated.value), (await returned.exec_driver_sql("SELECT 42")).scalar_one()
        except PoolTimeoutError as immediate_timeout:
            return str(saturated.value), str(immediate_timeout)

    with monkeypatch.context() as setup:
        setup.setattr(pool_metrics, "settings", OTELSettings(otel_sdk_disabled=False, otel_metrics_exporter="none"))
        baseline = create_engine(tmp_path / "baseline.db")
    instrumented = create_engine(tmp_path / "entities.db")
    try:
        expected = await checkout_results(baseline)
        assert await checkout_results(instrumented) == expected
        assert _sum_value(metric_reader, TIMEOUTS) == (2 if isinstance(expected[1], str) else 1)
    finally:
        await baseline.dispose()
        await instrumented.dispose()


@pytest.mark.asyncio
async def test_connection_open_failure_is_distinct_from_pool_timeout(
    tmp_path: Path, metric_reader: InMemoryMetricReader
) -> None:
    parent = tmp_path / "not-created"
    engine = database.create_async_engine_for_entities(_config(parent / "entities.db"), pool_size=1, max_overflow=0)
    try:
        with pytest.raises(OperationalError, match="unable to open database file"):
            async with engine.connect():
                pytest.fail("An invalid database path unexpectedly produced a connection")
        observed = _metrics(metric_reader)
        assert not {WAIT_TIME, OPERATION_DURATION}.intersection(observed)
        assert _sum_value(metric_reader, TIMEOUTS) == 0
        assert _sum_value(metric_reader, AVAILABLE) == 1

        await asyncio.to_thread(parent.mkdir)
        async with engine.connect() as recovered:
            assert (await recovered.exec_driver_sql("SELECT 42")).scalar_one() == 42
        assert WAIT_TIME not in _metrics(metric_reader)
        assert _query_count(metric_reader) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_capacity_includes_overflow_across_live_pools(
    tmp_path: Path, metric_reader: InMemoryMetricReader
) -> None:
    first = database.create_async_engine_for_entities(_config(tmp_path / "first.db"), pool_size=1, max_overflow=1)
    second = database.create_async_engine_for_entities(_config(tmp_path / "second.db"), pool_size=1, max_overflow=0)
    try:
        async with first.connect(), first.connect(), second.connect():
            assert _sum_value(metric_reader, LIMIT) == 3
            assert _sum_value(metric_reader, AVAILABLE) == 0
        assert _sum_value(metric_reader, AVAILABLE) == 3

        await first.dispose()
        async with first.connect() as reopened:
            assert (await reopened.exec_driver_sql("SELECT 42")).scalar_one() == 42
            assert WAIT_TIME not in _metrics(metric_reader)
            assert _sum_value(metric_reader, LIMIT) == 3
            assert _sum_value(metric_reader, AVAILABLE) == 2
    finally:
        await first.dispose()
        await second.dispose()


@pytest.mark.asyncio
async def test_metric_write_failures_preserve_checkout_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meter = Mock(spec=Meter)
    record_wait = meter.create_histogram.return_value.record
    record_wait.side_effect = RuntimeError("Wait metric unavailable")
    add_timeout = meter.create_counter.return_value.add
    monkeypatch.setattr(
        pool_metrics, "settings", OTELSettings(otel_sdk_disabled=False, otel_metrics_exporter="prometheus")
    )
    monkeypatch.setattr(pool_metrics, "_meter", meter)
    config = _config(tmp_path / "entities.db")
    engine = database.create_async_engine_for_entities(config, pool_size=1, max_overflow=0, pool_timeout=2)
    timeout_engine = database.create_async_engine_for_entities(config, pool_size=1, max_overflow=0, pool_timeout=0)
    # Inject timeout recording failures after the counters have been initialized.
    add_timeout.side_effect = RuntimeError("Timeout metric unavailable")
    requested = asyncio.Event()

    async def read_with_wait() -> int:
        requested.set()
        async with engine.connect() as connection:
            return (await connection.exec_driver_sql("SELECT 42")).scalar_one()

    try:
        async with timeout_engine.connect():
            add_timeout.reset_mock()
            with pytest.raises(PoolTimeoutError, match="QueuePool limit"):
                async with timeout_engine.connect():
                    pytest.fail("An exhausted pool unexpectedly supplied another connection")
            add_timeout.assert_called()

        async with asyncio.TaskGroup() as tasks:
            async with engine.connect():
                waiting = tasks.create_task(read_with_wait())
                await requested.wait()
                assert not waiting.done()

        assert waiting.result() == 42
        record_wait.assert_called()
    finally:
        await timeout_engine.dispose()
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("use_memory", "sdk_disabled", "exporter"),
    [(True, False, "prometheus"), (False, False, "none"), (False, True, "prometheus")],
)
async def test_preserves_database_behavior_without_pool_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    metric_reader: InMemoryMetricReader,
    use_memory: bool,
    sdk_disabled: bool,
    exporter: str,
) -> None:
    monkeypatch.setattr(
        pool_metrics, "settings", OTELSettings(otel_sdk_disabled=sdk_disabled, otel_metrics_exporter=exporter)
    )
    engine = database.create_async_engine_for_entities(_config(":memory:" if use_memory else tmp_path / "entities.db"))
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql("CREATE TABLE example (value INTEGER)")
            await connection.exec_driver_sql("INSERT INTO example VALUES (42)")
        async with engine.connect() as connection:
            assert (await connection.exec_driver_sql("SELECT value FROM example")).scalar_one() == 42
        assert not {WAIT_TIME, TIMEOUTS, LIMIT, AVAILABLE}.intersection(_metrics(metric_reader))
    finally:
        await engine.dispose()
