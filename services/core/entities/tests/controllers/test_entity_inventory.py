# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import cast

import pytest
from nhx.common.config.base import DatabaseConfig
from nhx.core.entities.app.repository.sqlalchemy.base import Base
from nhx.core.entities.app.repository.sqlalchemy.entity import SQLAlchemyEntityRepository
from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity
from nhx.core.entities.app.repository.sqlalchemy.workspace import SQLAlchemyWorkspaceRepository
from nhx.core.entities.config import EntitiesConfig
from nhx.core.entities.entities import WorkspaceDeletionStage
from nhx.core.entities.metrics import inventory as inventory_metrics
from nhx.core.entities.metrics.inventory import EntityInventory, run_entity_inventory
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import Gauge, InMemoryMetricReader, NumberDataPoint
from sqlalchemy import Table
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

COUNT = "nhx.entities.inventory.count"
BY_TYPE = "nhx.entities.inventory.count.by_type"
TIMESTAMP = "nhx.entities.inventory.snapshot_timestamp"


@pytest.fixture
async def inventory_store(
    tmp_path: Path,
) -> AsyncIterator[tuple[EntityInventory, InMemoryMetricReader, AsyncEngine, async_sessionmaker[AsyncSession]]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'entities.db'}")
    sessions = async_sessionmaker(engine)
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield EntityInventory(sessions, meter=provider.get_meter(__name__)), reader, engine, sessions
    finally:
        provider.shutdown()
        await engine.dispose()


def _samples(reader: InMemoryMetricReader) -> dict[str, tuple[NumberDataPoint, ...]]:
    data = reader.get_metrics_data()
    if data is None:
        return {}
    samples = {}
    for resource in data.resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                assert isinstance(metric.data, Gauge)
                samples[metric.name] = tuple(metric.data.data_points)
    return samples


@pytest.mark.asyncio
async def test_inventory_counts_live_entities_and_reports_zero_after_deletion(inventory_store):
    inventory, reader, _, sessions = inventory_store
    entities = SQLAlchemyEntityRepository(sessions)
    workspaces = SQLAlchemyWorkspaceRepository(sessions)
    for name in ("workspace-a", "workspace-b", "being-deleted"):
        await workspaces.create_workspace(name=name)

    first = await entities.create_entity(workspace="workspace-a", entity_type="platform_job", name="first", data={})
    second = await entities.create_entity(workspace="workspace-b", entity_type="platform_job", name="second", data={})
    child = await entities.create_entity(
        workspace="workspace-a", entity_type="platform_job_step", parent=first.id, name="child", data={}
    )
    custom = [
        await entities.create_entity(workspace="workspace-b", entity_type=kind, name=f"item-{index}", data={})
        for index, kind in enumerate(("customer_specific_type", "different_custom_type"))
    ]
    await entities.create_entity(workspace="being-deleted", entity_type="platform_job", name="excluded", data={})
    assert await workspaces.mark_workspace_for_deletion(
        name="being-deleted", deletion_stage=WorkspaceDeletionStage.PENDING
    )

    assert _samples(reader) == {}
    await inventory.refresh()
    snapshot = _samples(reader)
    (total,) = snapshot[COUNT]
    assert not total.attributes
    assert total.value == 5
    (timestamp,) = snapshot[TIMESTAMP]
    assert not timestamp.attributes
    assert timestamp.value > 0
    by_type = {}
    for point in snapshot[BY_TYPE]:
        assert point.attributes is not None
        assert set(point.attributes) == {"entity_type"}
        by_type[point.attributes["entity_type"]] = point.value
    workspace_totals = [
        (await entities.list_entities(workspace=workspace, entity_type="platform_job"))[1]
        for workspace in ("workspace-a", "workspace-b")
    ]
    assert by_type["platform_job"] == sum(workspace_totals) == 2
    assert by_type["platform_job_step"] == 1
    assert by_type["other"] == 2
    assert "customer_specific_type" not in by_type
    assert "different_custom_type" not in by_type

    for entity in (child, first, second, *custom):
        assert await entities.delete_entity(entity_id=entity.id) == 1
    await inventory.refresh()
    snapshot = _samples(reader)
    assert snapshot[COUNT][0].value == 0
    assert len(snapshot[BY_TYPE]) == len(by_type)
    assert all(point.value == 0 for point in snapshot[BY_TYPE])


@pytest.mark.asyncio
async def test_inventory_preserves_last_snapshot_until_a_successful_refresh(inventory_store, monkeypatch):
    inventory, reader, engine, sessions = inventory_store
    entities = SQLAlchemyEntityRepository(sessions)
    await SQLAlchemyWorkspaceRepository(sessions).create_workspace(name="workspace-a")
    now = 1000.0
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(inventory_metrics, "time", clock)

    await inventory.refresh()
    assert _samples(reader)[COUNT][0].value == 0
    await entities.create_entity(workspace="workspace-a", entity_type="fileset", name="example", data={})

    now = 1060.0
    await inventory.refresh()
    assert _samples(reader)[COUNT][0].value == 1
    assert _samples(reader)[TIMESTAMP][0].value == 1060

    entity_table = cast(Table, DBEntity.__table__)
    async with engine.begin() as connection:
        await connection.run_sync(entity_table.drop)
    now = 1120.0
    await inventory.refresh()
    snapshot = _samples(reader)
    assert snapshot[COUNT][0].value == 1
    assert snapshot[TIMESTAMP][0].value == 1060

    async with engine.begin() as connection:
        await connection.run_sync(entity_table.create)
    now = 1180.0
    await inventory.refresh()
    recovered = _samples(reader)
    assert recovered[COUNT][0].value == 0
    assert recovered[TIMESTAMP][0].value == 1180


@pytest.mark.asyncio
async def test_inventory_worker_reads_shared_database_and_stops_at_next_wait(inventory_store, monkeypatch):
    _, _, engine, sessions = inventory_store
    await SQLAlchemyWorkspaceRepository(sessions).create_workspace(name="workspace-a")
    await SQLAlchemyEntityRepository(sessions).create_entity(
        workspace="workspace-a", entity_type="fileset", name="example", data={}
    )
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(inventory_metrics, "metrics", SimpleNamespace(get_meter=provider.get_meter))
    config = EntitiesConfig(database_config=DatabaseConfig(url=str(engine.url)))

    class StopAtNextWait(Event):
        timeout: float | None = None

        def wait(self, timeout: float | None = None) -> bool:
            self.timeout = timeout
            self.set()
            return super().wait(timeout)

    stopped = StopAtNextWait()
    try:
        await asyncio.wait_for(asyncio.to_thread(run_entity_inventory, config, stopped), timeout=10)
        assert _samples(reader)[COUNT][0].value == 1
        data = reader.get_metrics_data()
        assert data is not None
        (resource,) = data.resource_metrics
        (scope,) = resource.scope_metrics
        assert scope.scope.name == "nhx.core.entities.controllers.entity_inventory"
        assert stopped.is_set()
        assert stopped.timeout == 60
    finally:
        stopped.set()
        provider.shutdown()
