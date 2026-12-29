# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""AgentScheduleController — submits an ``agents.execute`` job for every due AgentSchedule."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import ClassVar, cast

from nemo_agents_plugin.cron import CronSchedule
from nemo_agents_plugin.entities import AgentSchedule
from nemo_agents_plugin.schedule_runs import execute_job_name, execute_job_request
from nemo_helix_plugin.agents.client import AsyncAgentsClient
from nemo_helix_plugin.auth import platform_auth_enabled
from nemo_helix_plugin.client.errors import (
    ConflictError,
    HTTPClientError,
    NemoClientError,
    RateLimitError,
)
from nemo_helix_plugin.controller import NemoController
from nemo_helix_plugin.entity_client import (
    NemoEntitiesClient,
    NemoEntityConflictError,
    NemoEntityNotFoundError,
)

logger = logging.getLogger(__name__)

_LIST_PAGE_SIZE = 100


class AgentScheduleController(NemoController):
    """Submits each due schedule's job through the Agents API, on behalf of the schedule's creator.

    Runs missed while the controller was down collapse into one. A refused run is recorded on the
    schedule and skipped; one that fails for a transient reason is retried on the next cycle.
    """

    name = "agents-schedule"
    dependencies: ClassVar[list[str]] = ["entities", "agents", "jobs"]

    def __init__(self) -> None:
        self._entities: NemoEntitiesClient | None = None

    @property
    def entities(self) -> NemoEntitiesClient:
        if self._entities is None:
            raise RuntimeError("AgentScheduleController.entities accessed before on_startup()")
        return self._entities

    async def on_startup(self) -> None:
        from nemo_helix_plugin.client_provider import get_async_nemo_client
        from nemo_helix_plugin.entities import EntityClient
        from nemo_helix_plugin.entities.client import AsyncEntitiesClient

        client = get_async_nemo_client(as_service="agents", internal=True)
        self._entities = EntityClient(AsyncEntitiesClient.from_client(client))
        logger.info("AgentScheduleController started.")

    async def list_objects(self) -> list[AgentSchedule]:
        """List every due schedule across workspaces, except paused ones."""
        schedules: list[AgentSchedule] = []
        page = 1
        try:
            while True:
                result = await self.entities.list(AgentSchedule, workspace="-", page=page, page_size=_LIST_PAGE_SIZE)
                schedules.extend(result.data)
                if result.pagination is None or page >= result.pagination.total_pages:
                    break
                page += 1
        except Exception:
            logger.exception("Failed to list agent schedules across all workspaces")
            return []
        now = datetime.now(UTC)
        return [schedule for schedule in schedules if not schedule.paused and schedule.next_run_at <= now]

    async def reconcile_one(self, obj: object) -> None:
        schedule = cast(AgentSchedule, obj)
        job_name = execute_job_name(schedule)
        now = datetime.now(UTC)
        try:
            await self._submit(schedule, job_name)
        except (HTTPClientError, PermissionError) as exc:
            if isinstance(exc, RateLimitError):
                logger.warning("Rate limited submitting job '%s'; retrying next cycle.", job_name)
                return
            logger.warning("Job '%s' was refused: %s", job_name, exc)
            schedule.last_error = str(exc)
        except NemoClientError as exc:
            logger.warning("Could not submit job '%s'; retrying next cycle: %s", job_name, exc)
            return
        else:
            schedule.last_run_at = now
            schedule.last_job = job_name
            schedule.last_error = ""
        schedule.next_run_at = CronSchedule.parse(schedule.cron).next_after(now)
        try:
            await self.entities.update(schedule)
        except (NemoEntityConflictError, NemoEntityNotFoundError):
            logger.debug("Schedule '%s' changed while its run was submitted.", schedule.name)

    async def _submit(self, schedule: AgentSchedule, job_name: str) -> None:
        from nemo_helix_plugin.client_provider import get_async_nemo_client

        creator = schedule.auth_context
        if creator is None and platform_auth_enabled():
            raise PermissionError("The schedule has no creator identity to run as. Delete and recreate it.")
        async with get_async_nemo_client(
            as_service="agents",
            internal=True,
            on_behalf_of=creator.to_principal() if creator else None,
        ) as client:
            try:
                await AsyncAgentsClient.from_client(client).create_execute_job(
                    workspace=schedule.workspace,
                    body=execute_job_request(schedule, job_name, trigger="scheduled"),
                )
            except ConflictError:
                logger.info("Job '%s' was already submitted.", job_name)
