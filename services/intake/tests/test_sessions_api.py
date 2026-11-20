# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Session detail API tests."""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from nhx.common.auth.client import AuthClient
from nhx.intake.repository.session import SessionRepository, TraceIndexCollisionError
from nhx.intake.spans.api.sessions import delete_session, get_session, get_session_deletion_permission
from nhx.intake.spans.domain import IntakeSession, SpanStatus
from nhx.intake.spans.service import IntakeSpansService, SessionInEvaluationError, SessionNotFoundError
from nhx.intake.spans.write_coordination import IntakeWriteCoordinator


def _coordinator() -> IntakeWriteCoordinator:
    client = AsyncMock()
    client.list.return_value = SimpleNamespace(data=[])
    return IntakeWriteCoordinator(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [False, True])
async def test_session_deletion_permission_does_not_require_stored_session(allowed: bool) -> None:
    auth_client = SimpleNamespace(has_permissions=AsyncMock(return_value=allowed))
    response = await get_session_deletion_permission("workspace-a", "missing-session", cast(AuthClient, auth_client))
    assert response.allowed is allowed
    auth_client.has_permissions.assert_awaited_once_with("workspace-a", ["intake.sessions.delete"])


@pytest.mark.asyncio
async def test_get_session_returns_aggregate_schema_without_children() -> None:
    domain = IntakeSession(
        id="session-a",
        workspace="workspace-a",
        started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        status=SpanStatus.SUCCESS,
        trace_count=2,
        span_count=5,
        total_tokens=123,
    )
    service = SimpleNamespace(get_session=AsyncMock(return_value=domain))

    response = await get_session("workspace-a", "session-a", cast(IntakeSpansService, service))

    assert response.id == "session-a"
    assert response.trace_count == 2
    assert response.span_count == 5
    assert response.total_tokens == 123
    fields = type(response).model_fields
    assert "traces" not in fields
    assert "spans" not in fields
    assert "input" not in fields
    assert "output" not in fields


@pytest.mark.asyncio
async def test_get_session_returns_404_when_missing() -> None:
    service = SimpleNamespace(get_session=AsyncMock(side_effect=SessionNotFoundError("workspace-a", "missing")))

    with pytest.raises(HTTPException) as error:
        await get_session("workspace-a", "missing", cast(IntakeSpansService, service))

    assert error.value.status_code == 404
    assert error.value.detail == "Session workspace-a/missing not found"


@pytest.mark.asyncio
async def test_delete_session_delegates_to_service() -> None:
    service = SimpleNamespace(delete_session=AsyncMock())

    assert await delete_session("workspace-a", "session-a", cast(IntakeSpansService, service)) is None

    service.delete_session.assert_awaited_once_with(workspace="workspace-a", session_id="session-a")


@pytest.mark.asyncio
async def test_delete_session_returns_404_when_missing() -> None:
    service = SimpleNamespace(delete_session=AsyncMock(side_effect=SessionNotFoundError("workspace-a", "missing")))

    with pytest.raises(HTTPException) as error:
        await delete_session("workspace-a", "missing", cast(IntakeSpansService, service))

    assert error.value.status_code == 404
    assert error.value.detail == "Session workspace-a/missing not found"


@pytest.mark.asyncio
@pytest.mark.parametrize(("exists", "has_evaluation"), [(False, False), (True, False), (True, True)])
async def test_delete_session_service_checks_existence_and_evaluation(exists: bool, has_evaluation: bool) -> None:
    repository = SimpleNamespace(
        get_session=AsyncMock(return_value=object() if exists else None),
        has_live_trace_index=AsyncMock(return_value=False),
        get_evaluation_names=AsyncMock(return_value=["evaluation-a"] if has_evaluation else []),
        delete_session=AsyncMock(),
    )
    service = IntakeSpansService(
        span_repository=AsyncMock(),
        trace_repository=AsyncMock(),
        session_repository=cast(SessionRepository, repository),
        evaluator_results_repository=AsyncMock(),
        annotations_repository=AsyncMock(),
        write_coordinator=_coordinator(),
    )

    if exists and not has_evaluation:
        await service.delete_session(workspace="workspace-a", session_id="session-a")
        repository.delete_session.assert_awaited_once_with(workspace="workspace-a", session_id="session-a")
    else:
        with pytest.raises(SessionInEvaluationError if exists else SessionNotFoundError):
            await service.delete_session(workspace="workspace-a", session_id="session-a")
        repository.delete_session.assert_not_awaited()
    if exists:
        repository.get_evaluation_names.assert_awaited_once_with(
            workspace="workspace-a", session_id="session-a", include_deleted=False
        )
    else:
        repository.get_evaluation_names.assert_not_awaited()


@pytest.mark.asyncio
async def test_evaluation_reference_on_remaining_index_still_blocks_deletion() -> None:
    repository = AsyncMock()
    repository.get_session.return_value = None
    repository.has_live_trace_index.return_value = True
    repository.get_evaluation_names.return_value = ["evaluation-that-no-longer-exists"]
    service = IntakeSpansService(
        AsyncMock(),
        AsyncMock(),
        repository,
        AsyncMock(),
        AsyncMock(),
        write_coordinator=_coordinator(),
    )
    with pytest.raises(SessionInEvaluationError):
        await service.delete_session(workspace="workspace-a", session_id="session-a")
    repository.delete_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_session_returns_409_when_part_of_evaluation() -> None:
    service = SimpleNamespace(
        delete_session=AsyncMock(side_effect=SessionInEvaluationError("workspace-a", "session-a"))
    )

    with pytest.raises(HTTPException) as error:
        await delete_session("workspace-a", "session-a", cast(IntakeSpansService, service))

    assert error.value.status_code == 409
    assert error.value.detail == (
        "Session workspace-a/session-a is associated with an evaluation and cannot be deleted"
    )


@pytest.mark.asyncio
async def test_delete_session_returns_409_when_trace_index_key_has_conflicting_owners() -> None:
    service = SimpleNamespace(
        delete_session=AsyncMock(side_effect=TraceIndexCollisionError("workspace-a", "session-a"))
    )
    with pytest.raises(HTTPException) as error:
        await delete_session("workspace-a", "session-a", cast(IntakeSpansService, service))

    assert error.value.status_code == 409
    assert error.value.detail == (
        "Session workspace-a/session-a cannot be deleted because its root spans have conflicting trace-index ownership"
    )
