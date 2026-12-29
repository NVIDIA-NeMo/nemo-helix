# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deployment-wide gauges for stored Entity counts and snapshot freshness."""

import asyncio
import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass
from threading import Event

from nhx.core.entities.app.repository.sqlalchemy.models import DBEntity, DBWorkspace
from nhx.core.entities.config import EntitiesConfig
from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Meter, Observation
from sqlalchemy import case, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# Preserve the existing instrumentation scope and logger name.
_INSTRUMENTATION_SCOPE = "nhx.core.entities.controllers.entity_inventory"
logger = logging.getLogger(_INSTRUMENTATION_SCOPE)

_REFRESH_INTERVAL_SECONDS = 60
_QUERY_TIMEOUT_SECONDS = 5

# Entity Store accepts arbitrary type names. Keep metrics labels fixed and
# include all remaining records in a single bucket.
_ENTITY_TYPES = (
    "agent",
    "agent_deployment",
    "agent_session",
    "adapter",
    "customization_config",
    "deployment",
    "fileset",
    "guardrail_config",
    "model",
    "model_deployment",
    "model_provider",
    "platform_job",
    "platform_job_attempt",
    "platform_job_result",
    "platform_job_step",
    "platform_job_task",
    "prompt",
    "task",
    "taskset",
)
_OTHER_TYPE = "other"


@dataclass(frozen=True)
class _InventorySnapshot:
    count: int
    counts_by_type: tuple[tuple[str, int], ...]
    timestamp: float


class EntityInventory:
    """Collect one deployment-wide snapshot in the Entities controller."""

    def __init__(self, session_maker: async_sessionmaker[AsyncSession], *, meter: Meter) -> None:
        self._session_maker = session_maker
        self._snapshot: _InventorySnapshot | None = None
        meter.create_observable_gauge(
            "nhx.entities.inventory.count",
            callbacks=[self._observe_count],
            description="Entity records in live workspaces at the last successful inventory",
        )
        meter.create_observable_gauge(
            "nhx.entities.inventory.count.by_type",
            callbacks=[self._observe_type_counts],
            description="Entity records in live workspaces by bounded entity type at the last successful inventory",
        )
        meter.create_observable_gauge(
            "nhx.entities.inventory.snapshot_timestamp",
            callbacks=[self._observe_timestamp],
            unit="s",
            description="Unix timestamp of the last successful Entity Store inventory",
        )

    def _observe_count(self, options: CallbackOptions) -> Iterator[Observation]:
        if (snapshot := self._snapshot) is not None:
            yield Observation(snapshot.count)

    def _observe_type_counts(self, options: CallbackOptions) -> Iterator[Observation]:
        if (snapshot := self._snapshot) is not None:
            for entity_type, count in snapshot.counts_by_type:
                yield Observation(count, {"entity_type": entity_type})

    def _observe_timestamp(self, options: CallbackOptions) -> Iterator[Observation]:
        if (snapshot := self._snapshot) is not None:
            yield Observation(snapshot.timestamp)

    async def refresh(self) -> None:
        # Match the live workspace inventory visible to the list API. Count
        # rows directly so the query includes child entities without loading data.
        type_bucket = case((DBEntity.entity_type.in_(_ENTITY_TYPES), DBEntity.entity_type), else_=_OTHER_TYPE)
        query = (
            select(type_bucket, func.count())
            .select_from(DBEntity)
            .join(DBWorkspace, DBEntity.workspace == DBWorkspace.name)
            .where(DBWorkspace.deletion_stage.is_(None))
            .group_by(type_bucket)
        )
        try:
            async with asyncio.timeout(_QUERY_TIMEOUT_SECONDS), self._session_maker() as session:
                rows = (await session.execute(query)).all()
        except (SQLAlchemyError, TimeoutError) as error:
            logger.warning("Entity inventory refresh failed", extra={"error_type": type(error).__name__})
            return

        counts = dict.fromkeys((*_ENTITY_TYPES, _OTHER_TYPE), 0)
        counts.update((str(entity_type), int(count)) for entity_type, count in rows)
        self._snapshot = _InventorySnapshot(sum(counts.values()), tuple(counts.items()), time.time())


def run_entity_inventory(config: EntitiesConfig, stop_signal: Event) -> None:
    """Refresh using a short-lived connection in a loop separate from workspace cleanup."""
    try:
        with asyncio.Runner() as runner:
            engine = create_async_engine(config.get_async_sqlalchemy_url(), poolclass=NullPool)
            try:
                inventory = EntityInventory(async_sessionmaker(engine), meter=metrics.get_meter(_INSTRUMENTATION_SCOPE))
                while not stop_signal.is_set():
                    runner.run(inventory.refresh())
                    stop_signal.wait(_REFRESH_INTERVAL_SECONDS)
            finally:
                runner.run(engine.dispose())
    except Exception as error:
        logger.warning("Entity inventory worker failed", extra={"error_type": type(error).__name__})
