# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Iterator
from pathlib import Path

import pytest
from nhx.common.config.base import DatabaseConfig
from nhx.core.entities.app import database
from nhx.core.entities.config import EntitiesConfig
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import Histogram, InMemoryMetricReader
from sqlalchemy import column, literal, select, table
from sqlalchemy.exc import OperationalError


@pytest.fixture
def metric_reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(database, "get_meter", provider.get_meter)
    try:
        yield reader
    finally:
        provider.shutdown()


def _config(db_path: Path) -> EntitiesConfig:
    return EntitiesConfig(database_config=DatabaseConfig(url=f"sqlite:///{db_path}"))


def _operation_duration(reader: InMemoryMetricReader) -> Histogram:
    snapshot = reader.get_metrics_data()
    assert snapshot is not None
    (metric,) = (
        metric for resource in snapshot.resource_metrics for scope in resource.scope_metrics for metric in scope.metrics
    )
    assert metric.name == "db.client.operation.duration"
    assert metric.unit == "s"
    assert isinstance(metric.data, Histogram)
    return metric.data


@pytest.mark.asyncio
async def test_records_statement_execution_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metric_reader: InMemoryMetricReader
) -> None:
    clock = iter((1.0, 1.075))
    monkeypatch.setattr(database, "perf_counter", clock.__next__)
    engine = database.create_async_engine_for_entities(_config(tmp_path / "entities.db"))
    try:
        async with engine.connect() as connection:
            result = await connection.execute(select(literal("test payload")))
            assert result.scalar_one() == "test payload"

        (point,) = _operation_duration(metric_reader).data_points
        assert point.attributes == {"db.system.name": "sqlite", "db.operation.name": "SELECT"}
        assert point.count == 1
        assert point.sum == pytest.approx(0.075)
        assert point.explicit_bounds == (0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1, 5, 10)
        assert point.bucket_counts == (0, 0, 0, 0, 1, 0, 0, 0, 0, 0)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_records_one_driver_failure_and_separate_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metric_reader: InMemoryMetricReader
) -> None:
    clock = iter((1.0, 1.5, 2.0, 2.025))
    monkeypatch.setattr(database, "perf_counter", clock.__next__)
    engine = database.create_async_engine_for_entities(_config(tmp_path / "entities.db"))
    try:
        async with engine.connect() as connection:
            with pytest.raises(OperationalError, match="no such table"):
                await connection.exec_driver_sql("SELECT name FROM missing_table")
            assert (await connection.exec_driver_sql("SELECT 1")).scalar_one() == 1

        points = {
            tuple(sorted((point.attributes or {}).items())): point
            for point in _operation_duration(metric_reader).data_points
        }
        success = (("db.system.name", "sqlite"),)
        failure = (*success, ("error.type", "sqlalchemy.exc.OperationalError"))
        assert set(points) == {success, failure}
        assert (points[success].count, points[success].sum) == (1, pytest.approx(0.025))
        assert (points[failure].count, points[failure].sum) == (1, pytest.approx(0.5))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_connection_failure_does_not_record_a_statement(
    tmp_path: Path, metric_reader: InMemoryMetricReader
) -> None:
    engine = database.create_async_engine_for_entities(_config(tmp_path / "missing" / "entities.db"))
    try:
        with pytest.raises(OperationalError, match="unable to open database file"):
            async with engine.connect():
                pytest.fail("Database connection unexpectedly succeeded")
        assert metric_reader.get_metrics_data() is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_batch_execution_records_one_operation(tmp_path: Path, metric_reader: InMemoryMetricReader) -> None:
    engine = database.create_async_engine_for_entities(_config(tmp_path / "entities.db"))
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql("CREATE TABLE example (value INTEGER)")
            example = table("example", column("value"))

            await connection.execute(example.insert(), [{"value": 1}, {"value": 2}])
            (batch,) = [
                point
                for point in _operation_duration(metric_reader).data_points
                if point.attributes == {"db.system.name": "sqlite", "db.operation.name": "INSERT"}
            ]
            assert batch.count == 1
            assert (await connection.exec_driver_sql("SELECT count(*) FROM example")).scalar_one() == 2
    finally:
        await engine.dispose()
