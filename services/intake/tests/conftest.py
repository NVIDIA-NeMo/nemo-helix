# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pytest configuration and fixtures for Intake tests using MockEntityClient."""

from concurrent.futures import ProcessPoolExecutor
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from nhx.intake.api.v2.experiments.dependencies import get_evaluation_rollup_repository
from nhx.intake.config import ClickHouseConfig, IntakeConfig
from nhx.intake.service import IntakeService
from nhx.testing import create_test_client

_WARM_ATIF_INGEST_EXECUTOR = IntakeService._warm_atif_ingest_executor


@pytest.fixture(autouse=True)
def no_atif_ingest_prewarm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start Intake with a cold ATIF ingest pool unless a test opts into ``atif_ingest_prewarm``.

    Startup pre-warms the pool by spawning every worker interpreter, and shutdown
    waits for them to boot and exit: about 2-8 s per test. ``ProcessPoolExecutor``
    spawns workers only on its first ``submit``, so skipping the warm-up leaves a
    real pool that costs nothing until a test ingests ATIF through it. Autouse keeps
    new tests fast without each one having to remember this.
    """

    def _skip_warm_up(self: IntakeService, executor: ProcessPoolExecutor, workers: int) -> None:
        return None

    monkeypatch.setattr(IntakeService, "_warm_atif_ingest_executor", _skip_warm_up)


@pytest.fixture
def atif_ingest_prewarm(monkeypatch: pytest.MonkeyPatch, no_atif_ingest_prewarm: None) -> None:
    """Restore the production warm-up for a test that exercises it."""
    monkeypatch.setattr(IntakeService, "_warm_atif_ingest_executor", _WARM_ATIF_INGEST_EXECUTOR)


@pytest.fixture
def intake_service() -> IntakeService:
    return IntakeService()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, intake_service: IntakeService):
    """Create an entity-focused test client without requiring a live ClickHouse."""
    monkeypatch.setattr(IntakeService, "is_ready", AsyncMock(return_value=True))
    intake_config = IntakeConfig(
        clickhouse_config=ClickHouseConfig(url="http://127.0.0.1:1"),
    )
    with create_test_client(
        lambda: intake_service,
        client_type=TestClient,
        dependency_overrides={get_evaluation_rollup_repository: lambda: None},
        service_configs={IntakeService: intake_config},
    ) as tc:
        yield tc
