# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import subprocess
import sys

import pytest
from nhx.common.config.base import DatabaseConfig
from nhx.core.entities.app.database import create_async_engine_for_entities
from nhx.core.entities.config import EntitiesConfig
from opentelemetry.exporter.prometheus import PrometheusMetricReader
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from prometheus_client import CollectorRegistry


@pytest.mark.integration
def test_entities_imported_before_instrumentation_exports_pool_usage() -> None:
    # SQLAlchemy instrumentation installs process-wide listeners.
    subprocess.run([sys.executable, __file__], check=True, timeout=30)


async def _check_pool_usage() -> None:
    registry = CollectorRegistry()
    reader = PrometheusMetricReader(registry=registry, scope_info_enabled=False)
    SQLAlchemyInstrumentor().instrument(meter_provider=MeterProvider(metric_readers=[reader]))
    config = EntitiesConfig(database_config=DatabaseConfig(url="sqlite:///:memory:"))
    engine = create_async_engine_for_entities(config, pool_logging_name="entities")
    try:
        async with engine.connect():
            used = registry.get_sample_value(
                "db_client_connections_usage_connections", {"pool_name": "entities", "state": "used"}
            )
            assert used == 1, f"Expected one checked-out Entities connection, got {used}"
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_check_pool_usage())
