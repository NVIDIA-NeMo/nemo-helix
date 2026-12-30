# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Agent CRUD routes — POST/GET/LIST/PATCH/DELETE for Agent entities.

All routes are mounted at ``/apis/agents/v2/workspaces/{workspace}/agents``
by the platform (``/apis/agents`` prefix from the platform + ``/v2/workspaces/{workspace}``
prefix from the RouterSpec).
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from nemo_agents_plugin.agent_config import AgentConfig
from nemo_agents_plugin.agent_config_formats import AgentConfigFormatError, validate_agent_config
from nemo_agents_plugin.api.v2._perms import AgentPerms, DeploymentPerms
from nemo_agents_plugin.api.v2.dependencies import get_entity_client, get_files_client
from nemo_agents_plugin.api.v2.redeploy_lock import require_redeploy_lock
from nemo_agents_plugin.authz import scope
from nemo_agents_plugin.context_schema import check_context_schema
from nemo_agents_plugin.entities import (
    NEMO_AGENTS_SPEC_CONFIG_FORMAT,
    REDEPLOY_LOCK_TTL_SECONDS,
    Agent,
    AgentDeployment,
    AgentRedeployLock,
)
from nemo_agents_plugin.fabric.adapters import CONTEXT_UNAWARE_HINT, context_unaware_harness
from nemo_agents_plugin.jobs.post_run_actions import validate_post_run_action_kinds
from nemo_agents_plugin.plugin_managed_agents import (
    PluginManagedAgentTypeError,
    derive_agent,
    derive_agent_of_type,
    load_plugin_managed_agent_type,
)
from nemo_agents_plugin.schema import (
    AgentFilter,
    AgentPage,
    RegisterAgentRequest,
    UpdateAgentRequest,
)
from nemo_agents_plugin.utils import apply_merge_patch
from nemo_helix_plugin.agents.types import DERIVED_FROM_TYPE_FIELDS, ReferenceConfig
from nemo_helix_plugin.agents.validation import resolve_agent_fileset
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.api.parsed_filter import ParsedFilter, make_filter_dep
from nemo_helix_plugin.authz import CallerKind, path_rule
from nemo_helix_plugin.dependencies import RequestAuthorizer, get_request_authorizer
from nemo_helix_plugin.entities import CLIENT_ERRORS
from nemo_helix_plugin.entity_client import (
    NemoEntitiesClient,
    NemoEntityConflictError,
    NemoEntityNotFoundError,
    NemoEntityValidationError,
)
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.filter_ops import ComparisonOperation, FilterOperator
from nemo_helix_plugin.jobs.openapi_utils import generate_openapi_extra_params
from nemo_helix_plugin.log_utils import sanitize_for_log
from nemo_helix_plugin.schema import PaginationData

# Deployment statuses that block agent deletion.
# "failed" and "deleting" are excluded — they are terminal/in-cleanup and
# do not represent an actively running process the user needs to clean up first.
_BLOCKING_STATUSES = frozenset({"pending", "starting", "running"})

_FENCE_ATTEMPTS = 5

logger = logging.getLogger(__name__)

router = APIRouter()

_agent_filter_dep = make_filter_dep(AgentFilter)


@router.put("/agents/{name}/redeploy-locks/{lock_id}", status_code=204, tags=["Agents"])
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentPerms.DELETE, AgentPerms.CREATE, DeploymentPerms.DELETE])
async def acquire_redeploy_lock(
    workspace: str,
    name: str,
    lock_id: UUID,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> None:
    """Acquire the lock or take over an expired lease."""
    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=REDEPLOY_LOCK_TTL_SECONDS)
    lock = AgentRedeployLock(workspace=workspace, name=name, lock_id=lock_id, expires_at=expires_at)
    try:
        await entity_client.create(lock)
        return await _fence_agent_updates(entity_client, workspace, name, lock_id)
    except NemoEntityConflictError:
        pass
    except NemoEntityValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        current = await entity_client.get(AgentRedeployLock, name=name, workspace=workspace)
        expired = current.expired(now)
        if current.lock_id == lock_id and not expired:
            return await _fence_agent_updates(entity_client, workspace, name, lock_id)
        if current.lock_id != lock_id and expired:
            current.lock_id = lock_id
            current.expires_at = expires_at
            await entity_client.update(current)
            return await _fence_agent_updates(entity_client, workspace, name, lock_id)
    except (NemoEntityNotFoundError, NemoEntityConflictError):
        pass
    raise HTTPException(status_code=409, detail=f"A redeploy is already in progress for '{workspace}/{name}'.")


async def _fence_agent_updates(entity_client: NemoEntitiesClient, workspace: str, name: str, lock_id: UUID) -> None:
    """Advance the agent's version, so an update that checked the lock before it was acquired conflicts on save.

    Releases the lock on failure, so it does not block the next redeploy.
    """
    try:
        for _ in range(_FENCE_ATTEMPTS):
            try:
                await entity_client.update(await entity_client.get(Agent, name=name, workspace=workspace))
                return
            except NemoEntityNotFoundError:
                return
            except NemoEntityConflictError:
                continue
        raise HTTPException(status_code=409, detail=f"Agent '{workspace}/{name}' is being updated. Try again.")
    except Exception:
        with suppress(Exception):
            await release_redeploy_lock(workspace, name, lock_id, entity_client)
        raise


@router.patch("/agents/{name}/redeploy-locks/{lock_id}", status_code=204, tags=["Agents"])
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentPerms.DELETE, AgentPerms.CREATE, DeploymentPerms.DELETE])
async def renew_redeploy_lock(
    workspace: str, name: str, lock_id: UUID, entity_client: NemoEntitiesClient = Depends(get_entity_client)
) -> None:
    """Extend the current owner's unexpired lease."""
    try:
        lock = await entity_client.get(AgentRedeployLock, name=name, workspace=workspace)
        now = datetime.now(UTC)
        if lock.lock_id == lock_id and not lock.expired(now):
            lock.expires_at = now + timedelta(seconds=REDEPLOY_LOCK_TTL_SECONDS)
            await entity_client.update(lock)
            return
    except (NemoEntityNotFoundError, NemoEntityConflictError):
        pass
    raise HTTPException(status_code=409, detail="The redeploy lock is no longer held.")


@router.delete("/agents/{name}/redeploy-locks/{lock_id}", status_code=204, tags=["Agents"])
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AgentPerms.DELETE, AgentPerms.CREATE])
async def release_redeploy_lock(
    workspace: str, name: str, lock_id: UUID, entity_client: NemoEntitiesClient = Depends(get_entity_client)
) -> None:
    """Release only the lock held by this redeploy invocation."""
    try:
        lock = await entity_client.get(AgentRedeployLock, name=name, workspace=workspace)
        if lock.lock_id != lock_id:
            raise HTTPException(status_code=409, detail="A different redeploy holds this lock.")
        await entity_client.delete_by_id(AgentRedeployLock, lock.id, expected_db_version=lock.db_version)
    except NemoEntityNotFoundError:
        return
    except NemoEntityConflictError as exc:
        raise HTTPException(status_code=409, detail="The redeploy lock has changed.") from exc


@router.post("/agents", response_model=Agent, status_code=201, tags=["Agents"])
@scope.write
@path_rule(
    callers=[CallerKind.PRINCIPAL],
    permissions=[AgentPerms.CREATE],
)
async def register_agent(
    workspace: str,
    body: RegisterAgentRequest,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    files_client: AsyncFilesClient = Depends(get_files_client),
    redeploy_lock_id: UUID | None = None,
) -> Agent:
    """Register an agent: from a config, or of a plugin-managed agent type."""
    if body.plugin_managed_agent is not None:
        return await _register_plugin_managed_agent(workspace, body, entity_client, redeploy_lock_id)

    config = _validate_agent_config_for_register(body)
    _validate_run_declarations(body, config)
    reference = await _resolve_agent_reference(body.reference, workspace=workspace, files_client=files_client)

    agent = Agent(
        name=body.name,
        workspace=workspace,
        description=body.description,
        labels=body.labels,
        config=config,
        config_format=body.config_format,
        context_schema=body.context_schema,
        default_input=body.default_input,
        post_run_actions=body.post_run_actions,
        reference=reference,
    )
    return await _create_agent(agent, entity_client, redeploy_lock_id)


async def _register_plugin_managed_agent(
    workspace: str, body: RegisterAgentRequest, entity_client: NemoEntitiesClient, redeploy_lock_id: UUID | None
) -> Agent:
    """Store an agent of a plugin-managed type: its name and type, with no config of its own."""
    assert body.plugin_managed_agent is not None
    type_id = body.plugin_managed_agent.type
    try:
        # Off the event loop: the type's checks may scan installed adapter manifests.
        type_cls = await asyncio.to_thread(load_plugin_managed_agent_type, type_id)
    except PluginManagedAgentTypeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # We currently enforce only one agent per type per workspace.
    # This can change; if a future plugin-managed type warrants multiple agents in one workspace,
    # we can make that a ClassVar attribute of the type class and continue enforcing it here only for
    # one-per-workspace types.
    existing = await _find_agent_of_type(type_id, workspace=workspace, entity_client=entity_client)
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Workspace {workspace!r} already has an agent of type {type_id!r}: {existing.name!r}.",
        )

    agent = Agent(
        name=body.name,
        workspace=workspace,
        description=body.description,
        labels=body.labels,
        config={},
        config_format=NEMO_AGENTS_SPEC_CONFIG_FORMAT,
        plugin_managed_agent=body.plugin_managed_agent,
    )
    saved = await _create_agent(agent, entity_client, redeploy_lock_id)
    return derive_agent_of_type(saved, type_cls)


async def _find_agent_of_type(type_id: str, *, workspace: str, entity_client: NemoEntitiesClient) -> Agent | None:
    try:
        result = await entity_client.list(
            Agent,
            workspace=workspace,
            page=1,
            page_size=1,
            filter_operation=ComparisonOperation(
                operator=FilterOperator.EQ, field="data.plugin_managed_agent.type", value=type_id
            ),
        )
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception(
            "Failed to look up agents of type %r in workspace '%s'",
            sanitize_for_log(type_id),
            sanitize_for_log(workspace),
        )
        raise HTTPException(status_code=500, detail="Failed to register agent.") from exc
    return result.data[0] if result.data else None


async def _create_agent(agent: Agent, entity_client: NemoEntitiesClient, redeploy_lock_id: UUID | None) -> Agent:
    if redeploy_lock_id is not None:
        await require_redeploy_lock(entity_client, agent.workspace, agent.name, redeploy_lock_id)
    try:
        return await entity_client.create(agent)
    except NemoEntityConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Agent '{agent.name}' already exists in workspace '{agent.workspace}'.",
        ) from exc
    except NemoEntityValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to register agent '%s'", agent.name)
        raise HTTPException(status_code=500, detail="Failed to register agent.") from exc


@router.get(
    "/agents",
    response_model=AgentPage,
    tags=["Agents"],
    openapi_extra=generate_openapi_extra_params(
        filter_schema=AgentFilter,
        filter_description=(
            "Filter agents by config_format, labels and plugin-managed agent type, e.g. "
            "`filter[labels.<key>]=<value>` or `filter[plugin_managed_agent.type]=<type>`."
        ),
    ),
)
@scope.read
@path_rule(
    callers=[CallerKind.PRINCIPAL, CallerKind.SERVICE_PRINCIPAL],
    permissions=[AgentPerms.LIST],
)
async def list_agents(
    workspace: str,
    page_params: PageParams = Depends(make_page_dep(default_size=20, max_size=100)),
    sort: str = Query(default="-created_at"),
    parsed_filter: ParsedFilter = Depends(_agent_filter_dep),
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> AgentPage:
    """List all agents in the workspace with pagination and filter support.

    Filter on a label with ``filter[labels.<key>]=<value>``, and on a
    plugin-managed agent type with ``filter[plugin_managed_agent.type]=<type>``.
    """
    try:
        result = await entity_client.list(
            Agent,
            workspace=workspace,
            page=page_params.page,
            page_size=page_params.page_size,
            sort=sort,
            filter_operation=parsed_filter.operation,
        )
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to list agents in workspace '%s'", workspace)
        raise HTTPException(status_code=500, detail="Failed to list agents.") from exc

    pagination = PaginationData.model_validate(result.pagination.model_dump()) if result.pagination else None
    return AgentPage(
        data=await _derive_agents(result.data),
        pagination=pagination,
        sort=sort,
        filter=parsed_filter.to_response(),
    )


@router.get("/agents/{name}", response_model=Agent, tags=["Agents"])
@scope.read
@path_rule(
    callers=[CallerKind.PRINCIPAL, CallerKind.SERVICE_PRINCIPAL],
    permissions=[AgentPerms.READ],
)
async def get_agent(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> Agent:
    """Get a specific agent by name."""
    try:
        agent = await entity_client.get(Agent, name=name, workspace=workspace)
    except NemoEntityNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=f"Agent '{name}' not found in workspace '{workspace}'.",
        ) from exc
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to get agent '%s'", name)
        raise HTTPException(status_code=500, detail="Failed to get agent.") from exc
    return (await _derive_agents([agent]))[0]


async def _derive_agents(agents: list[Agent]) -> list[Agent]:
    """Fill in what each plugin-managed agent's type supplies; other agents pass through."""
    if not any(agent.plugin_managed_agent is not None for agent in agents):
        return agents
    # Off the event loop: loading a type may scan installed adapter manifests.
    return await asyncio.to_thread(lambda: [derive_agent(agent) for agent in agents])


@router.patch("/agents/{name}", response_model=Agent, tags=["Agents"])
@scope.write
@path_rule(
    callers=[CallerKind.PRINCIPAL],
    permissions=[AgentPerms.READ, AgentPerms.UPDATE],
)
async def update_agent(
    workspace: str,
    name: str,
    body: UpdateAgentRequest,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    files_client: AsyncFilesClient = Depends(get_files_client),
    authorize: RequestAuthorizer = Depends(get_request_authorizer),
) -> Agent:
    """Update an agent, keeping every field the request omits.

    ``config`` is a JSON merge patch: send only the keys to change, and null to
    remove one, which resets a key that has a default. Other fields are
    replaced. Existing deployments keep the config they were created with;
    create a new deployment to apply a change. Execute and package jobs also
    keep theirs, but optimize jobs read the agent when they start.

    The response is the full agent, so the caller's token must also allow reading it.
    """
    await authorize("GET", f"/apis/agents/v2/workspaces/{quote(workspace, safe='')}/agents/{quote(name, safe='')}")
    try:
        agent = await entity_client.get(Agent, name=name, workspace=workspace)
        updated = await asyncio.to_thread(_apply_update, agent, body)
        if "reference" in body.model_fields_set:
            updated.reference = await _resolve_agent_reference(
                body.reference, workspace=workspace, files_client=files_client
            )
        await require_redeploy_lock(entity_client, workspace, name, None)
        saved = await entity_client.update(updated)
    except NemoEntityNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=f"Agent '{name}' not found in workspace '{workspace}'.",
        ) from exc
    except NemoEntityConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Agent '{name}' was modified by another request in workspace '{workspace}'. "
                "Refresh the agent and try again."
            ),
        ) from exc
    except NemoEntityValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (HTTPException, *CLIENT_ERRORS):
        raise
    except Exception as exc:
        logger.exception("Failed to update agent '%s'", sanitize_for_log(name))
        raise HTTPException(status_code=500, detail="Failed to update agent.") from exc
    return (await _derive_agents([saved]))[0]


def _apply_update(agent: Agent, body: UpdateAgentRequest) -> Agent:
    """Return a copy of *agent* with the validated fields *body* sets, except ``reference``."""
    fields = body.model_fields_set
    if agent.plugin_managed_agent is not None and (derived := sorted(fields & DERIVED_FROM_TYPE_FIELDS)):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot update {', '.join(derived)}: agent '{agent.name}' is plugin-managed, "
                f"and its type {agent.plugin_managed_agent.type!r} supplies these fields."
            ),
        )
    updated = agent.model_copy()
    if "description" in fields:
        updated.description = body.description
    if "labels" in fields:
        updated.labels = body.labels
    if "default_input" in fields:
        updated.default_input = body.default_input
    try:
        if "config" in fields:
            updated.config = _patch_config(agent, body.config)
        if "post_run_actions" in fields:
            validate_post_run_action_kinds(body.post_run_actions)
            updated.post_run_actions = body.post_run_actions
        if "context_schema" in fields:
            if body.context_schema is not None:
                check_context_schema(body.context_schema)
            updated.context_schema = body.context_schema
        if updated.context_schema is not None and fields & {"config", "context_schema"}:
            _check_adapter_reads_context(updated.config_format, updated.config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return updated


def _patch_config(agent: Agent, patch: dict[str, Any]) -> dict[str, Any]:
    config = apply_merge_patch(agent.config, patch)
    if config.get("config_format", agent.config_format) != agent.config_format:
        raise ValueError(f"config_format cannot be changed from {agent.config_format!r}; register a new agent instead.")
    return validate_agent_config(agent.config_format, config)


@router.delete("/agents/{name}", status_code=204, tags=["Agents"])
@scope.write
@path_rule(
    callers=[CallerKind.PRINCIPAL],
    permissions=[AgentPerms.DELETE],
)
async def delete_agent(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    redeploy_lock_id: UUID | None = None,
) -> None:
    """Delete an agent by name.

    Returns 409 if any deployments in a live state (pending/starting/running)
    still reference this agent.  Delete or wait for those deployments to finish
    before deleting the agent.
    """
    try:
        target = await entity_client.get(Agent, name=name, workspace=workspace)
    except NemoEntityNotFoundError:
        target = None

    # Resolve the immutable target before checking ownership so takeover cannot redirect the delete.
    await require_redeploy_lock(entity_client, workspace, name, redeploy_lock_id)
    if target is None:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found in workspace '{workspace}'.")

    # Check for live deployments that would be orphaned by this deletion.
    try:
        result = await entity_client.list(AgentDeployment, workspace=workspace)
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to list deployments before deleting agent '%s'", name)
        raise HTTPException(status_code=500, detail="Failed to check deployments.") from exc

    blocking = [d for d in result.data if d.agent == name and d.status in _BLOCKING_STATUSES]
    if blocking:
        names = ", ".join(d.name for d in blocking)
        raise HTTPException(
            status_code=409,
            detail=(
                f"Agent '{name}' has active deployments that must be removed first: {names}. "
                f"Use DELETE /deployments/{{name}} to remove them."
            ),
        )

    try:
        await entity_client.delete_by_id(Agent, target.id, expected_db_version=target.db_version)
    except NemoEntityNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=f"Agent '{name}' not found in workspace '{workspace}'.",
        ) from exc
    except NemoEntityConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Agent '{name}' was modified by another request in workspace '{workspace}'. "
                "Refresh the agent and try again."
            ),
        ) from exc
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to delete agent '%s'", name)
        raise HTTPException(status_code=500, detail="Failed to delete agent.") from exc


async def _resolve_agent_reference(
    reference: ReferenceConfig | None, *, workspace: str, files_client: AsyncFilesClient
) -> ReferenceConfig | None:
    """Check fileset access as the caller and qualify the stored reference."""
    if reference is None or reference.fileset is None:
        return reference
    try:
        qualified = await resolve_agent_fileset(reference.fileset, workspace=workspace, files_client=files_client)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return reference.model_copy(update={"fileset": qualified})


def _validate_agent_config_for_register(body: RegisterAgentRequest) -> dict[str, Any]:
    try:
        return validate_agent_config(body.config_format, body.config)
    except AgentConfigFormatError as exc:
        detail = str(exc)
        if "config_format" not in body.model_fields_set and "config_format" not in body.config:
            detail += (
                " Registration defaults to Fabric. For a legacy NAT workflow, set config_format to nat-workflow-v1."
            )
        raise HTTPException(status_code=400, detail=detail) from exc


def _validate_run_declarations(body: RegisterAgentRequest, config: dict[str, Any]) -> None:
    """Check what the agent declares about its runs before it is stored.

    A bad schema or an uninstalled action kind would otherwise surface only
    when a job is created, against an agent that looked valid.
    """
    try:
        if body.context_schema is not None:
            check_context_schema(body.context_schema)
            _check_adapter_reads_context(body.config_format, config)
        validate_post_run_action_kinds(body.post_run_actions)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _check_adapter_reads_context(config_format: str, config: dict[str, Any]) -> None:
    """Reject a context_schema on an agent whose default harness's adapter never reads the context."""
    if config_format != NEMO_AGENTS_SPEC_CONFIG_FORMAT or not config:
        return
    unaware = context_unaware_harness(AgentConfig.model_validate(config))
    if unaware is None:
        return
    harness_name, adapter_id = unaware
    raise ValueError(
        f"context_schema is set, but default harness {harness_name!r} ({adapter_id}) does not read the "
        f"request context, so no job context would reach the agent. {CONTEXT_UNAWARE_HINT}"
    )
