# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Iterator
from pathlib import Path

import pytest
from nhx.common.api.filter import ComparisonOperation, FilterOperator
from nhx.common.config.base import DatabaseConfig
from nhx.common.entities import ALL_WORKSPACES
from nhx.core.entities.app import database
from nhx.core.entities.app.repository.sqlalchemy.base import Base
from nhx.core.entities.app.repository.sqlalchemy.entity import SQLAlchemyEntityRepository
from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity, DBWorkspace
from nhx.core.entities.app.repository.sqlalchemy.workspace import SQLAlchemyWorkspaceRepository
from nhx.core.entities.config import EntitiesConfig
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import Histogram, InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy import column, func, insert, literal, select, table
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext import asyncio as sqlalchemy_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker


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


@pytest.mark.asyncio
async def test_repository_queries_record_stable_summaries(tmp_path: Path, metric_reader: InMemoryMetricReader) -> None:
    engine = database.create_async_engine_for_entities(_config(tmp_path / "entities.db"))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        sessions = async_sessionmaker(engine)
        entities = SQLAlchemyEntityRepository(sessions)
        workspaces = SQLAlchemyWorkspaceRepository(sessions)
        for page, name in enumerate(("first-input", "second-input"), start=1):
            assert await entities.get_entity_by_id(entity_id=name) is None
            assert (
                await entities.get_entity_by_name(
                    workspace=name, entity_type="example", name=name, parent=name if page == 2 else None
                )
                is None
            )
            assert await entities.list_entities(
                workspace=name, entity_type="example" if page == 2 else None, page=page
            ) == ([], 0)
            assert await workspaces.get_workspace_by_name(name=name) is None
            assert await workspaces.list_workspaces(page=page) == ([], 0)

        points = [
            point
            for point in _operation_duration(metric_reader).data_points
            if (point.attributes or {}).get("db.operation.name") == "SELECT"
        ]
        summaries = (
            "SELECT entities by ID",
            "SELECT entities by name",
            "SELECT entities page",
            "SELECT entities count",
            "SELECT workspaces by name",
            "SELECT workspaces page",
            "SELECT workspaces count",
        )
        assert {tuple(sorted((point.attributes or {}).items())): point.count for point in points} == {
            (("db.operation.name", "SELECT"), ("db.query.summary", summary), ("db.system.name", "sqlite")): 2
            for summary in summaries
        }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_summarizes_unannotated_lookups(tmp_path: Path, metric_reader: InMemoryMetricReader) -> None:
    engine = database.create_async_engine_for_entities(_config(tmp_path / "entities.db"))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(insert(DBWorkspace).values(id="example-id", name="example-workspace"))

        by_id = select(DBEntity).where(DBEntity.id == "example-id")
        by_name = select(DBEntity).where(
            DBEntity.workspace == "example-workspace",
            DBEntity.entity_type == "example-type",
            DBEntity.name == "example-name",
        )
        sessions = async_sessionmaker(engine)
        async with sessions() as session:
            await session.execute(by_id)
            await session.execute(by_name.where(DBEntity.parent.is_(None)))
            await session.execute(by_name.where(DBEntity.parent == "example-parent"))
            await session.execute(by_id.limit(1))
            await session.execute(by_name.where(DBEntity.parent.is_not(None)))
            workspace = await session.scalar(select(DBWorkspace).where(DBWorkspace.name == "example-workspace"))
            assert workspace is not None and workspace.id == "example-id"

        points = {
            tuple(sorted(point.attributes.items())): point.count
            for point in _operation_duration(metric_reader).data_points
            if point.attributes and point.attributes.get("db.operation.name") == "SELECT"
        }
        assert points == {
            (
                ("db.operation.name", "SELECT"),
                ("db.query.summary", "SELECT entities by ID"),
                ("db.system.name", "sqlite"),
            ): 1,
            (
                ("db.operation.name", "SELECT"),
                ("db.query.summary", "SELECT entities by name"),
                ("db.system.name", "sqlite"),
            ): 2,
            (
                ("db.operation.name", "SELECT"),
                ("db.query.summary", "SELECT workspaces by name"),
                ("db.system.name", "sqlite"),
            ): 1,
            (("db.operation.name", "SELECT"), ("db.system.name", "sqlite")): 2,
        }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_summarizes_filtered_and_unfiltered_grouped_counts(
    tmp_path: Path, metric_reader: InMemoryMetricReader
) -> None:
    engine = database.create_async_engine_for_entities(_config(tmp_path / "entities.db"))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        sessions = async_sessionmaker(engine)
        entities = SQLAlchemyEntityRepository(sessions)
        workspaces = SQLAlchemyWorkspaceRepository(sessions)
        await workspaces.create_workspace(name="first-workspace")
        await workspaces.create_workspace(name="second-workspace")
        for workspace, name, state in (
            ("first-workspace", "included", "active"),
            ("first-workspace", "excluded", "inactive"),
            ("second-workspace", "included-other", "active"),
        ):
            await entities.create_entity(
                workspace=workspace,
                entity_type="example",
                name=name,
                data={"state": state, "category": "shared"},
            )

        filtered = await entities.count_entities_by(
            workspace="first-workspace",
            entity_type="example",
            group_by="data.state",
            filter_op=ComparisonOperation(field="name", operator=FilterOperator.STARTS_WITH, value="included"),
        )
        unfiltered = await entities.count_entities_by(
            workspace=ALL_WORKSPACES, entity_type="example", group_by="data.category"
        )
        assert filtered == {"active": 1}
        assert unfiltered == {"shared": 3}

        async with sessions() as session:
            result = await session.execute(select(DBEntity.name, func.count()).group_by(DBEntity.name))
            assert dict(result.tuples().all()) == {"included": 1, "excluded": 1, "included-other": 1}

        (point,) = (
            point
            for point in _operation_duration(metric_reader).data_points
            if point.attributes and point.attributes.get("db.query.summary") == "SELECT entities grouped count"
        )
        assert point.count == 2
        assert point.attributes == {
            "db.operation.name": "SELECT",
            "db.query.summary": "SELECT entities grouped count",
            "db.system.name": "sqlite",
        }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_filtered_pages_preserve_totals_and_label_the_count_and_page_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metric_reader: InMemoryMetricReader
) -> None:
    engine = database.create_async_engine_for_entities(_config(tmp_path / "entities.db"))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        sessions = async_sessionmaker(engine)
        entities = SQLAlchemyEntityRepository(sessions)
        workspaces = SQLAlchemyWorkspaceRepository(sessions)
        names = ("match-c", "excluded", "match-a", "match-b")
        for name in names:
            await workspaces.create_workspace(name=name)
        for name in names:
            await entities.create_entity(workspace="match-a", entity_type="example", name=name, data={})
        await entities.create_entity(workspace="match-c", entity_type="example", name="match-other", data={})

        filter_op = ComparisonOperation(operator=FilterOperator.STARTS_WITH, field="name", value="match-")
        clock = iter((1.0, 1.125, 2.0, 2.25, 3.0, 3.5, 4.0, 5.0))
        monkeypatch.setattr(database, "perf_counter", clock.__next__)
        entity_page, entity_total = await entities.list_entities(
            workspace="match-a", filter_op=filter_op, sort="name", page=2, page_size=1
        )
        workspace_page, workspace_total = await workspaces.list_workspaces(
            filter_op=filter_op, sort="name", page=2, page_size=1
        )

        assert ([entity.name for entity in entity_page], entity_total) == (["match-b"], 3)
        assert ([workspace.name for workspace in workspace_page], workspace_total) == (["match-b"], 3)

        expected = {
            "SELECT entities count": (1, 0.125),
            "SELECT entities page": (1, 0.25),
            "SELECT workspaces count": (1, 0.5),
            "SELECT workspaces page": (1, 1.0),
        }
        points = {
            point.attributes["db.query.summary"]: (point.count, point.sum)
            for point in _operation_duration(metric_reader).data_points
            if point.attributes and point.attributes.get("db.query.summary") in expected
        }
        assert points == expected
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_records_summary_for_failed_repository_query_and_ignores_arbitrary_option(
    tmp_path: Path, metric_reader: InMemoryMetricReader
) -> None:
    engine = database.create_async_engine_for_entities(_config(tmp_path / "entities.db"))
    try:
        entities = SQLAlchemyEntityRepository(async_sessionmaker(engine))
        with pytest.raises(OperationalError, match="no such table"):
            await entities.get_entity_by_id(entity_id="private-input")

        async with engine.connect() as connection:
            query = select(literal(1)).execution_options(entities_query_summary="private-input")
            assert (await connection.execute(query)).scalar_one() == 1

        points = {
            tuple(sorted((point.attributes or {}).items())): point.count
            for point in _operation_duration(metric_reader).data_points
        }
        assert points == {
            (("db.operation.name", "SELECT"), ("db.system.name", "sqlite")): 1,
            (
                ("db.operation.name", "SELECT"),
                ("db.query.summary", "SELECT entities by ID"),
                ("db.system.name", "sqlite"),
                ("error.type", "sqlalchemy.exc.OperationalError"),
            ): 1,
        }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_classifies_the_existing_sql_span_for_entities_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metric_reader: InMemoryMetricReader
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer(__name__)
    instrumentor = SQLAlchemyInstrumentor()
    instrumentor.instrument(tracer_provider=provider)
    try:
        # The platform instruments SQLAlchemy before importing the Entities engine factory.
        monkeypatch.setattr(database, "create_async_engine", sqlalchemy_asyncio.create_async_engine)
        entities_engine = database.create_async_engine_for_entities(_config(tmp_path / "entities.db"))
        other_engine = sqlalchemy_asyncio.create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'other.db'}")
        try:
            for operation, engine in (("entities request", entities_engine), ("other request", other_engine)):
                with tracer.start_as_current_span(operation):
                    async with engine.connect() as connection:
                        with pytest.raises(OperationalError, match="no such table"):
                            await connection.exec_driver_sql("SELECT name FROM missing_table")
        finally:
            await entities_engine.dispose()
            await other_engine.dispose()

        spans = exporter.get_finished_spans()
        parents = {span.name: span for span in spans if span.kind == SpanKind.INTERNAL}
        errors = {}
        for name, parent in parents.items():
            (sql_span,) = (
                span
                for span in spans
                if span.parent == parent.context
                and span.kind == SpanKind.CLIENT
                and span.status.status_code == StatusCode.ERROR
            )
            assert "error.type" not in (parent.attributes or {})
            errors[name] = (sql_span.attributes or {}).get("error.type")
        assert errors == {"entities request": "sqlalchemy.exc.OperationalError", "other request": None}
        (point,) = _operation_duration(metric_reader).data_points
        assert (point.count, (point.attributes or {}).get("error.type")) == (1, errors["entities request"])
    finally:
        instrumentor.uninstrument()
        provider.shutdown()
