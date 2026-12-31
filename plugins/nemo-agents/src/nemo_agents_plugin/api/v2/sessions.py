# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Agent session CRUD and lifecycle routes.

Sessions are addressed by name in the API, matching the existing Agent and
AgentDeployment resource conventions. Each session stores the immutable entity
ID of its deployment; creation validates that relationship within the route's
workspace before persisting the session.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from secrets import token_hex
from typing import Any, cast

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from nemo_agents_plugin.api.v2._perms import SessionPerms
from nemo_agents_plugin.api.v2.dependencies import get_entity_client
from nemo_agents_plugin.api.v2.session_access import get_owned_session, session_not_found
from nemo_agents_plugin.authz import scope
from nemo_agents_plugin.entities import AgentDeployment, AgentSession, SessionStatus
from nemo_agents_plugin.schema import CreateSessionRequest, SessionFilter, SessionPage
from nemo_agents_plugin.session_lifecycle import cleanup_fabric_runtime as _cleanup_fabric_runtime
from nemo_helix_plugin.api.filters import make_filter_obj_dep
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.api.parsed_filter import ENTITY_BASE_FIELDS
from nemo_helix_plugin.authz import CallerKind, path_rule
from nemo_helix_plugin.dependencies import get_effective_principal_id
from nemo_helix_plugin.entities import CLIENT_ERRORS
from nemo_helix_plugin.entity_client import (
    NemoEntitiesClient,
    NemoEntityConflictError,
    NemoEntityNotFoundError,
    NemoEntityValidationError,
)
from nemo_helix_plugin.filter_ops import ComparisonOperation, FilterOperation, FilterOperator, LogicalOperation
from nemo_helix_plugin.jobs.openapi_utils import generate_openapi_extra_params
from nemo_helix_plugin.schema import PaginationData
from pydantic import ValidationError
from starlette.requests import Request

logger = logging.getLogger(__name__)

_DEPLOYMENT_LIST_PAGE_SIZE = 100

router = APIRouter()

_raw_session_filter_dep = make_filter_obj_dep(SessionFilter)


async def _session_filter_dep(request: Request) -> SessionFilter | dict[str, object]:
    """Parse session filters and expose schema errors as HTTP 422 responses."""
    try:
        return await cast(Awaitable[SessionFilter | dict[str, object]], _raw_session_filter_dep(request))
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_url=False)) from exc


@router.post("/sessions", response_model=AgentSession, status_code=201, tags=["Agent Sessions"])
@scope.write
@path_rule(
    callers=[CallerKind.PRINCIPAL],
    permissions=[SessionPerms.CREATE],
)
async def create_session(
    workspace: str,
    body: CreateSessionRequest,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> AgentSession:
    """Create a logical conversation for an existing deployment."""
    deployment = await _get_deployment_for_session(
        entity_client,
        workspace=workspace,
        deployment_id=body.deployment_id,
    )
    session_name = body.name or f"{deployment.name}-{token_hex(4)}"
    session = AgentSession(
        name=session_name,
        workspace=workspace,
        deployment_id=body.deployment_id,
        agent=deployment.agent,
    )

    try:
        return await entity_client.create(session)
    except NemoEntityConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Session '{session_name}' already exists in workspace '{workspace}'.",
        ) from exc
    except NemoEntityValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to create session for deployment '%s'", body.deployment_id)
        raise HTTPException(status_code=500, detail="Failed to create session.") from exc


@router.get(
    "/sessions",
    response_model=SessionPage,
    tags=["Agent Sessions"],
    openapi_extra=generate_openapi_extra_params(filter_schema=SessionFilter),
)
@scope.read
@path_rule(
    callers=[CallerKind.PRINCIPAL],
    permissions=[SessionPerms.LIST],
)
async def list_sessions(
    workspace: str,
    page_params: PageParams = Depends(make_page_dep(default_size=20, max_size=100)),
    sort: str = Query(default="-created_at"),
    filter: SessionFilter | dict[str, object] = Depends(_session_filter_dep),
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    effective_principal_id: str = Depends(get_effective_principal_id),
) -> SessionPage:
    """List the current principal's sessions, optionally filtered by agent or deployment ID."""
    filter_dict = dict(filter) if isinstance(filter, dict) else filter.model_dump(exclude_none=True)
    if effective_principal_id:
        filter_dict["created_by"] = effective_principal_id
    try:
        filter_operation = await _agent_filter_operation(entity_client, workspace=workspace, filter_dict=filter_dict)
        result = await entity_client.list(
            AgentSession,
            workspace=workspace,
            page=page_params.page,
            page_size=page_params.page_size,
            sort=sort,
            filter_operation=filter_operation,
            filter_obj=filter_dict or None,
        )
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to list sessions in workspace '%s'", workspace)
        raise HTTPException(status_code=500, detail="Failed to list sessions.") from exc

    pagination = PaginationData.model_validate(result.pagination.model_dump()) if result.pagination else None
    return SessionPage(
        data=result.data,
        pagination=pagination,
        sort=sort,
        filter=filter,
    )


@router.get("/sessions/{name}", response_model=AgentSession, tags=["Agent Sessions"])
@scope.read
@path_rule(
    callers=[CallerKind.PRINCIPAL],
    permissions=[SessionPerms.READ],
)
async def get_session(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    effective_principal_id: str = Depends(get_effective_principal_id),
) -> AgentSession:
    """Get a session by name."""
    return await get_owned_session(
        entity_client,
        workspace=workspace,
        name=name,
        effective_principal_id=effective_principal_id,
    )


@router.post("/sessions/{name}/close", response_model=AgentSession, tags=["Agent Sessions"])
@scope.write
@path_rule(
    callers=[CallerKind.PRINCIPAL],
    permissions=[SessionPerms.CLOSE],
)
async def close_session(
    workspace: str,
    name: str,
    background_tasks: BackgroundTasks,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    effective_principal_id: str = Depends(get_effective_principal_id),
) -> AgentSession:
    """Close a session. Closing an already-closed session is idempotent."""
    session = await get_owned_session(
        entity_client,
        workspace=workspace,
        name=name,
        effective_principal_id=effective_principal_id,
    )

    session_to_update = session
    for attempt in range(2):
        if session_to_update.status is SessionStatus.CLOSED:
            background_tasks.add_task(_cleanup_fabric_runtime, entity_client, session_to_update)
            return session_to_update

        if not session_to_update.status.can_transition_to(SessionStatus.CLOSED):
            raise HTTPException(
                status_code=409,
                detail=f"Session '{name}' cannot transition from '{session_to_update.status}' to 'closed'.",
            )

        session_to_update.status = SessionStatus.CLOSED
        try:
            updated_session = await entity_client.update(session_to_update)
        except NemoEntityNotFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail=f"Session '{name}' not found in workspace '{workspace}'.",
            ) from exc
        except NemoEntityConflictError as exc:
            if attempt == 1:
                raise HTTPException(
                    status_code=409,
                    detail=f"Session '{name}' is being modified concurrently.",
                ) from exc
            session_to_update = await get_owned_session(
                entity_client,
                workspace=workspace,
                name=name,
                effective_principal_id=effective_principal_id,
            )
            continue
        except CLIENT_ERRORS:
            raise
        except Exception as exc:
            logger.exception("Failed to close session '%s'", name)
            raise HTTPException(status_code=500, detail="Failed to close session.") from exc

        background_tasks.add_task(_cleanup_fabric_runtime, entity_client, updated_session)
        return updated_session

    raise RuntimeError("Session close retry loop exited unexpectedly.")  # pragma: no cover


@router.delete("/sessions/{name}", status_code=204, tags=["Agent Sessions"])
@scope.write
@path_rule(
    callers=[CallerKind.PRINCIPAL],
    permissions=[SessionPerms.DELETE],
)
async def delete_session(
    workspace: str,
    name: str,
    background_tasks: BackgroundTasks,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    effective_principal_id: str = Depends(get_effective_principal_id),
) -> None:
    """Permanently delete a session by name."""
    session = await get_owned_session(
        entity_client,
        workspace=workspace,
        name=name,
        effective_principal_id=effective_principal_id,
    )

    try:
        await entity_client.delete_by_id(AgentSession, session.id, expected_db_version=session.db_version)
    except NemoEntityNotFoundError as exc:
        raise session_not_found(workspace, name) from exc
    except NemoEntityConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Session '{name}' is being modified concurrently.",
        ) from exc
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to delete session '%s'", name)
        raise HTTPException(status_code=500, detail="Failed to delete session.") from exc

    background_tasks.add_task(_cleanup_fabric_runtime, entity_client, session)


async def _agent_filter_operation(
    entity_client: NemoEntitiesClient,
    *,
    workspace: str,
    filter_dict: dict[str, Any],
) -> FilterOperation | None:
    """Widen an agent filter to sessions stored before ``agent`` existed, matched by deployment ID.

    Returns ``None`` when the plain filter is sufficient. All conditions sit under one ``$and``
    because the entity store ignores keys beside a top-level ``$or``, including ``created_by``.
    """
    agent = filter_dict.get("agent")
    if not isinstance(agent, str):
        return None
    deployment_ids = await _list_deployment_ids(entity_client, workspace=workspace, agent=agent)
    if not deployment_ids:
        return None

    matches_agent = LogicalOperation(
        operator=FilterOperator.OR,
        operations=[
            ComparisonOperation(operator=FilterOperator.EQ, field="data.agent", value=agent),
            ComparisonOperation(operator=FilterOperator.IN, field="data.deployment_id", value=deployment_ids),
        ],
    )
    others = [
        ComparisonOperation(
            operator=FilterOperator.EQ,
            field=field if field in ENTITY_BASE_FIELDS else f"data.{field}",
            value=value,
        )
        for field, value in filter_dict.items()
        if field != "agent"
    ]
    return LogicalOperation(operator=FilterOperator.AND, operations=[matches_agent, *others])


async def _list_deployment_ids(entity_client: NemoEntitiesClient, *, workspace: str, agent: str) -> list[str]:
    """List the IDs of every deployment of an agent, following pagination."""
    deployment_ids: list[str] = []
    page = 1
    while True:
        result = await entity_client.list(
            AgentDeployment,
            workspace=workspace,
            filter_obj={"agent": agent},
            page=page,
            page_size=_DEPLOYMENT_LIST_PAGE_SIZE,
        )
        deployment_ids.extend(deployment.id for deployment in result.data)
        if result.pagination is None or page >= result.pagination.total_pages:
            return deployment_ids
        page += 1


async def _get_deployment_for_session(
    entity_client: NemoEntitiesClient,
    *,
    workspace: str,
    deployment_id: str,
) -> AgentDeployment:
    """Resolve a deployment entity ID within the requested workspace."""
    try:
        deployment = await entity_client.find_one(
            AgentDeployment,
            workspace=workspace,
            filter_obj={"id": deployment_id},
        )
    except NemoEntityNotFoundError as exc:
        raise _deployment_not_found(workspace, deployment_id) from exc
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to look up deployment ID '%s'", deployment_id)
        raise HTTPException(status_code=500, detail="Failed to look up deployment.") from exc

    if deployment.id != deployment_id or deployment.workspace != workspace:
        raise _deployment_not_found(workspace, deployment_id)
    return deployment


def _deployment_not_found(workspace: str, deployment_id: str) -> HTTPException:
    return HTTPException(
        status_code=404,
        detail=f"Deployment ID '{deployment_id}' not found in workspace '{workspace}'.",
    )
