# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Competing writers use the real entity store's atomic unique constraint."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import cast
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nhx.common.entities.client import EntityClient
from nhx.intake.repository.session import TraceIndexCollisionError
from nhx.intake.spans.api.dependencies import get_spans_service
from nhx.intake.spans.domain import IntakeSpan, TraceBatch
from nhx.intake.spans.service import IntakeSpansService
from nhx.intake.spans.write_coordination import (
    IntakeWriteCoordinator,
    IntakeWriteLock,
    IntakeWriteUnavailableError,
)
from nhx.testing import create_test_client


def test_contention_returns_retryable_http_503(client: TestClient) -> None:
    service = AsyncMock(spec=IntakeSpansService)
    service.delete_session.side_effect = IntakeWriteUnavailableError()
    cast(FastAPI, client.app).dependency_overrides[get_spans_service] = lambda: service
    response = client.delete("/apis/intake/v2/workspaces/default/sessions/target")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"


@pytest.fixture
def entity_client() -> Iterator[EntityClient]:
    with create_test_client(client_type=EntityClient) as client:
        yield client


def _service(client: EntityClient, repository: AsyncMock, spans: AsyncMock) -> IntakeSpansService:
    return IntakeSpansService(
        spans,
        AsyncMock(),
        repository,
        AsyncMock(),
        AsyncMock(),
        write_coordinator=IntakeWriteCoordinator(client.as_service("intake", internal=True), wait_seconds=0),
    )


def _batch(workspace: str = "default") -> TraceBatch:
    now = datetime.now(UTC)
    return TraceBatch(
        spans=[
            IntakeSpan(
                workspace=workspace,
                session_id="other-session",
                trace_id="shared-root-key",
                source_format="test",
                external_span_id="root",
                start_time=now,
                event_ts=now,
            )
        ]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize("pause_at", ["evaluation-check", "root-check"])
async def test_ingestion_cannot_commit_between_checks_and_tombstones(
    entity_client: EntityClient,
    prepared: bool,
    pause_at: str,
) -> None:
    checked, resume = asyncio.Event(), asyncio.Event()
    repository, spans = AsyncMock(), AsyncMock()
    repository.get_evaluation_names.return_value = []

    async def pause(**kwargs):
        checked.set()
        await resume.wait()
        return []

    if pause_at == "evaluation-check":
        repository.get_evaluation_names.side_effect = pause
    else:
        # The repository checks physical root ownership before inserting tombstones.
        repository.delete_session.side_effect = pause
    deleting = _service(entity_client, repository, AsyncMock())
    ingesting = _service(entity_client, AsyncMock(), spans)
    deletion = asyncio.create_task(deleting.delete_session(workspace="default", session_id="target"))
    await asyncio.wait_for(checked.wait(), timeout=5)

    async def ingest() -> None:
        if prepared:
            await ingesting.ingest_prepared_batch(span_rows=[["default"]], evaluator_result_rows=[])
        else:
            await ingesting.ingest_batch(_batch())

    try:
        with pytest.raises(IntakeWriteUnavailableError):
            await ingest()
        spans.save_spans.assert_not_awaited()
        spans.insert_span_rows.assert_not_awaited()
        # Another workspace does not share the lock.
        await ingesting.ingest_batch(_batch("another"))
    finally:
        resume.set()
        await deletion
    # Successful deletion releases the claim and permits later ingestion.
    await ingest()


@pytest.mark.asyncio
async def test_deletion_cannot_check_while_ingestion_is_committing(entity_client: EntityClient) -> None:
    writing, resume = asyncio.Event(), asyncio.Event()
    spans, repository = AsyncMock(), AsyncMock()

    async def pause(spans):
        writing.set()
        await resume.wait()

    spans.save_spans.side_effect = pause
    ingestion = asyncio.create_task(_service(entity_client, AsyncMock(), spans).ingest_batch(_batch()))
    await asyncio.wait_for(writing.wait(), timeout=5)
    try:
        with pytest.raises(IntakeWriteUnavailableError):
            await _service(entity_client, repository, AsyncMock()).delete_session(
                workspace="default", session_id="target"
            )
        repository.get_session.assert_not_awaited()
        repository.delete_session.assert_not_awaited()
    finally:
        resume.set()
        await ingestion


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("uncertain write"), asyncio.CancelledError()])
async def test_failed_or_cancelled_write_retains_nonexpiring_claim(
    entity_client: EntityClient,
    failure: BaseException,
) -> None:
    coordinator = IntakeWriteCoordinator(entity_client, wait_seconds=0)
    with pytest.raises(type(failure)):
        async with coordinator.hold(["default"]) as claim:
            claim.start_writes()
            raise failure
    locks = (await entity_client.list(IntakeWriteLock, workspace="system")).data
    assert len(locks) == 1
    assert locks[0].target_workspace == "default"
    # Advancing time does not authorize takeover of an unfenced ClickHouse writer.
    locks[0].acquired_at = datetime(2000, 1, 1, tzinfo=UTC)
    await entity_client.update(locks[0])
    with pytest.raises(IntakeWriteUnavailableError):
        async with IntakeWriteCoordinator(entity_client, wait_seconds=0).hold(["default"]):
            pytest.fail("An uncertain writer must not be taken over")


@pytest.mark.asyncio
async def test_read_failure_and_collision_release_claim_without_writes(entity_client: EntityClient) -> None:
    repository = AsyncMock()
    repository.get_session.side_effect = RuntimeError("read failed")
    service = _service(entity_client, repository, AsyncMock())
    with pytest.raises(RuntimeError, match="read failed"):
        await service.delete_session(workspace="default", session_id="target")
    assert not (await entity_client.list(IntakeWriteLock, workspace="system")).data
    repository.get_session.side_effect = None
    repository.get_evaluation_names.return_value = []
    repository.delete_session.side_effect = TraceIndexCollisionError("default", "target")
    with pytest.raises(TraceIndexCollisionError):
        await service.delete_session(workspace="default", session_id="target")
    assert not (await entity_client.list(IntakeWriteLock, workspace="system")).data


@pytest.mark.asyncio
async def test_partial_multi_workspace_acquisition_releases_earlier_claims(entity_client: EntityClient) -> None:
    coordinator = IntakeWriteCoordinator(entity_client, wait_seconds=0)
    async with coordinator.hold(["z"]):
        with pytest.raises(IntakeWriteUnavailableError):
            async with IntakeWriteCoordinator(entity_client, wait_seconds=0).hold(["z", "a", "a"]):
                pytest.fail("The competing batch must not enter")
        locks = (await entity_client.list(IntakeWriteLock, workspace="system")).data
        assert [lock.target_workspace for lock in locks] == ["z"]
