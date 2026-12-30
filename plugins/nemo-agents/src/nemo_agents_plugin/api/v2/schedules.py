# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""CRUD routes for AgentSchedule, mounted at ``/apis/agents/v2/workspaces/{workspace}/schedules``."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from nemo_agents_plugin.api.v2._perms import SchedulePerms
from nemo_agents_plugin.api.v2.dependencies import get_entity_client
from nemo_agents_plugin.api.v2.environments import _create_entity, _delete_entity, _get_entity
from nemo_agents_plugin.authz import scope
from nemo_agents_plugin.cron import CronSchedule
from nemo_agents_plugin.entities import AgentSchedule
from nemo_agents_plugin.jobs.execute import ExecuteAgentJob, ExecuteAgentJobConfig
from nemo_agents_plugin.schedule_runs import execute_job_request, execute_job_spec, manual_job_name
from nemo_agents_plugin.schema import CreateScheduleRequest, ScheduleFilter, SchedulePage
from nemo_helix_plugin.agents.client import AsyncAgentsClient
from nemo_helix_plugin.agents.types import ScheduleRun
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.api.parsed_filter import ParsedFilter, make_filter_dep
from nemo_helix_plugin.api.response_policy import PolicyRoutes
from nemo_helix_plugin.auth import current_auth_context
from nemo_helix_plugin.auth.access import AuthContextResponsePolicy
from nemo_helix_plugin.authz import CallerKind, path_rule
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import HTTPClientError
from nemo_helix_plugin.dependencies import get_nemo_client
from nemo_helix_plugin.entities import CLIENT_ERRORS
from nemo_helix_plugin.entities.base import ID_PATTERN
from nemo_helix_plugin.entity_client import NemoEntitiesClient, NemoEntityConflictError, NemoEntityNotFoundError
from nemo_helix_plugin.jobs.openapi_utils import generate_openapi_extra_params
from nemo_helix_plugin.refs import parse_entity_ref
from nemo_helix_plugin.schema import PaginationData

logger = logging.getLogger(__name__)

router = APIRouter()
schedule_routes = PolicyRoutes(router, AuthContextResponsePolicy(dto_type=AgentSchedule, field="auth_context"))

_schedule_filter_dep = make_filter_dep(ScheduleFilter)


@schedule_routes.post("/schedules", status_code=201, tags=["Agent Schedules"])
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[SchedulePerms.CREATE])
async def create_schedule(
    workspace: Annotated[str, Path(pattern=ID_PATTERN)],
    body: CreateScheduleRequest,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    client: AsyncNemoClient = Depends(get_nemo_client),
) -> AgentSchedule:
    """Create a schedule that runs an agent as its creator. Refuses one whose run would be refused today."""
    try:
        agent = parse_entity_ref(body.agent, default_workspace=workspace)
        schedule = AgentSchedule(
            **body.model_dump(exclude={"name", "agent"}),
            name=body.name,
            workspace=workspace,
            agent=f"{agent.workspace}/{agent.name}",
            next_run_at=CronSchedule.parse(body.cron).next_after(datetime.now(UTC)),
        )
        await ExecuteAgentJob.to_spec(
            ExecuteAgentJobConfig.model_validate(execute_job_spec(schedule)),
            workspace=workspace,
            entity_client=entity_client,
            async_sdk=client,
            is_local=False,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await _create_entity(
        entity_client,
        schedule.with_auth_context(current_auth_context()),
        kind="schedule",
        name=body.name,
        workspace=workspace,
    )


@schedule_routes.get(
    "/schedules",
    tags=["Agent Schedules"],
    openapi_extra=generate_openapi_extra_params(
        filter_schema=ScheduleFilter,
        filter_description=(
            "Filter by name, agent, paused, created_at, next_run_at and last_run_at, e.g. "
            "`filter[name][$like]=report`, `filter[agent]=<workspace>/<name>`, `filter[paused]=true` or "
            "`filter[next_run_at][$lte]=2026-01-31T00:00:00Z`."
        ),
    ),
)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[SchedulePerms.LIST])
async def list_schedules(
    workspace: str,
    page_params: PageParams = Depends(make_page_dep(default_size=20, max_size=100)),
    sort: str = Query(default="-created_at"),
    parsed_filter: ParsedFilter = Depends(_schedule_filter_dep),
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> SchedulePage:
    """List schedules in the workspace."""
    try:
        result = await entity_client.list(
            AgentSchedule,
            workspace=workspace,
            page=page_params.page,
            page_size=page_params.page_size,
            sort=sort,
            filter_operation=parsed_filter.operation,
        )
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to list agent schedules in workspace '%s'", workspace)
        raise HTTPException(status_code=500, detail="Failed to list agent schedules.") from exc

    pagination = PaginationData.model_validate(result.pagination.model_dump()) if result.pagination else None
    return SchedulePage(data=result.data, pagination=pagination, sort=sort, filter=parsed_filter.to_response())


@schedule_routes.get("/schedules/{name}", tags=["Agent Schedules"])
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[SchedulePerms.READ])
async def get_schedule(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> AgentSchedule:
    """Get a schedule by name."""
    return await _get_entity(entity_client, AgentSchedule, name=name, workspace=workspace, kind="schedule")


@router.delete("/schedules/{name}", status_code=204, tags=["Agent Schedules"])
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[SchedulePerms.DELETE])
async def delete_schedule(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> None:
    """Delete a schedule by name. Jobs it already submitted are left as they are."""
    await _delete_entity(entity_client, AgentSchedule, name=name, workspace=workspace, kind="schedule")


@router.post("/schedules/{name}/run", status_code=201, tags=["Agent Schedules"])
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[SchedulePerms.RUN])
async def run_schedule(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    client: AsyncNemoClient = Depends(get_nemo_client),
) -> ScheduleRun:
    """Run a schedule's agent now, as the caller. Its next scheduled run stays as it is."""
    schedule = await _get_entity(entity_client, AgentSchedule, name=name, workspace=workspace, kind="schedule")
    job = manual_job_name(schedule)
    try:
        await AsyncAgentsClient.from_client(client).create_execute_job(
            workspace=workspace, body=execute_job_request(schedule, job, trigger="manual")
        )
    except HTTPClientError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return ScheduleRun(job=job)


@schedule_routes.post("/schedules/{name}/pause", tags=["Agent Schedules"])
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[SchedulePerms.UPDATE])
async def pause_schedule(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> AgentSchedule:
    """Stop a schedule's runs until it is resumed. Jobs it already submitted are left as they are."""
    schedule = await _get_entity(entity_client, AgentSchedule, name=name, workspace=workspace, kind="schedule")
    if schedule.paused:
        return schedule
    schedule.paused = True
    return await _update_schedule(entity_client, schedule)


@schedule_routes.post("/schedules/{name}/resume", tags=["Agent Schedules"])
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[SchedulePerms.UPDATE])
async def resume_schedule(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> AgentSchedule:
    """Resume a paused schedule from its next due time. Runs missed while it was paused are skipped."""
    schedule = await _get_entity(entity_client, AgentSchedule, name=name, workspace=workspace, kind="schedule")
    if not schedule.paused:
        return schedule
    schedule.paused = False
    schedule.next_run_at = CronSchedule.parse(schedule.cron).next_after(datetime.now(UTC))
    return await _update_schedule(entity_client, schedule)


async def _update_schedule(entity_client: NemoEntitiesClient, schedule: AgentSchedule) -> AgentSchedule:
    try:
        return await entity_client.update(schedule)
    except NemoEntityNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=f"Agent schedule '{schedule.name}' not found in workspace '{schedule.workspace}'.",
        ) from exc
    except NemoEntityConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Agent schedule '{schedule.name}' was modified by another request. Try again.",
        ) from exc
