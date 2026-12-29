# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from nemo_agents_plugin.entities import AgentSchedule
from nemo_agents_plugin.runner import schedule_controller
from nemo_agents_plugin.runner.schedule_controller import AgentScheduleController
from nemo_helix_plugin.agents.types import PostRunActionConfig
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.entity_client import NemoEntityConflictError

_DUE = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
_CREATOR = AuthContext(principal_id="user:alice", principal_groups=["analysts"])


def _schedule(**overrides: Any) -> AgentSchedule:
    fields: dict[str, Any] = {
        "name": "daily-report",
        "workspace": "team",
        "agent": "shared/reporter",
        "cron": "0 9 * * *",
        "input": "Summarize yesterday.",
        "next_run_at": _DUE,
        **overrides,
    }
    return AgentSchedule(**fields)


class _Platform:
    def __init__(self, status: int = 201, *, auth_enabled: bool = False) -> None:
        self.status = status
        self.auth_enabled = auth_enabled
        self.requests: list[httpx.Request] = []
        self.client_kwargs: dict[str, Any] = {}

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = {"name": "job"} if self.status < 400 else {"detail": "Agent 'shared/reporter' not found."}
        return httpx.Response(self.status, json=body)

    def _client(self, **kwargs: Any) -> AsyncNemoClient:
        self.client_kwargs = kwargs
        return AsyncNemoClient(
            base_url="http://platform.test",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self._handle)),
            retry=RetryPolicy(max_retries=0),
        )

    @contextmanager
    def installed(self) -> Generator[None]:
        with (
            patch("nemo_helix_plugin.client_provider.get_async_nemo_client", self._client),
            patch.object(schedule_controller, "platform_auth_enabled", lambda: self.auth_enabled),
        ):
            yield


def _controller() -> tuple[AgentScheduleController, AsyncMock]:
    controller = AgentScheduleController()
    entities = AsyncMock()
    controller._entities = entities
    return controller, entities


async def _reconcile(schedule: AgentSchedule, platform: _Platform) -> AsyncMock:
    controller, entities = _controller()
    with platform.installed():
        await controller.reconcile_one(schedule)
    return entities


async def test_a_due_schedule_submits_its_job_as_its_creator() -> None:
    schedule = _schedule(
        environment="team/prod",
        post_run_action=PostRunActionConfig(kind="agents.webhook", config={"url_env": "HOOK"}),
    ).with_auth_context(_CREATOR)
    platform = _Platform(auth_enabled=True)

    entities = await _reconcile(schedule, platform)

    [request] = platform.requests
    assert request.url.path == "/apis/agents/v2/workspaces/team/jobs/execute"
    body = httpx.Response(200, content=request.content).json()
    assert body["name"] == "daily-report-202612280900"
    assert body["spec"] == {
        "agent": "shared/reporter",
        "input": "Summarize yesterday.",
        "environment": "team/prod",
        "image": "",
        "post_run_action": {"kind": "agents.webhook", "config": {"url_env": "HOOK"}},
        "schedule": {"name": "daily-report", "trigger": "scheduled"},
    }
    assert platform.client_kwargs["as_service"] == "agents"
    assert platform.client_kwargs["on_behalf_of"].effective_principal.id == "user:alice"
    entities.update.assert_awaited_once_with(schedule)
    assert schedule.last_job == "daily-report-202612280900"
    assert schedule.last_run_at is not None
    assert schedule.next_run_at > datetime.now(UTC)


async def test_a_run_submitted_by_an_interrupted_cycle_is_not_submitted_again() -> None:
    schedule = _schedule()

    entities = await _reconcile(schedule, _Platform(409))

    entities.update.assert_awaited_once()
    assert schedule.last_job == "daily-report-202612280900"
    assert schedule.last_error == ""


@pytest.mark.parametrize("status", [403, 404, 422])
async def test_a_refused_run_is_recorded_and_skipped(status: int) -> None:
    schedule = _schedule(last_job="daily-report-202612270900")

    entities = await _reconcile(schedule, _Platform(status))

    entities.update.assert_awaited_once()
    assert "not found" in schedule.last_error
    assert schedule.last_job == "daily-report-202612270900"
    assert schedule.last_run_at is None
    assert schedule.next_run_at > datetime.now(UTC)


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_a_transient_failure_is_retried_as_the_same_job(status: int) -> None:
    schedule = _schedule()

    entities = await _reconcile(schedule, _Platform(status))

    entities.update.assert_not_awaited()
    assert schedule.next_run_at == _DUE


async def test_a_run_never_falls_back_to_the_service_identity() -> None:
    schedule = _schedule()
    platform = _Platform(auth_enabled=True)

    entities = await _reconcile(schedule, platform)

    assert platform.requests == []
    entities.update.assert_awaited_once()
    assert "no creator identity" in schedule.last_error


async def test_a_concurrent_change_does_not_raise() -> None:
    controller, entities = _controller()
    entities.update.side_effect = NemoEntityConflictError("changed")
    with _Platform().installed():
        await controller.reconcile_one(_schedule())


async def test_only_active_due_schedules_are_listed_across_pages() -> None:
    controller, entities = _controller()
    later = _schedule(name="later", next_run_at=datetime.now(UTC) + timedelta(hours=1))
    paused = _schedule(name="paused", paused=True)
    pages = {1: [_schedule(name="first"), later], 2: [paused, _schedule(name="second")]}
    entities.list.side_effect = lambda *args, page, **kwargs: SimpleNamespace(
        data=pages[page], pagination=SimpleNamespace(total_pages=2)
    )

    assert [schedule.name for schedule in await controller.list_objects()] == ["first", "second"]


async def test_a_failed_listing_skips_the_cycle() -> None:
    controller, entities = _controller()
    entities.list.side_effect = RuntimeError("entity store is down")

    assert await controller.list_objects() == []
