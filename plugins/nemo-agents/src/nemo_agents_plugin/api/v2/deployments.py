# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deployment lifecycle routes — create/list/get/delete AgentDeployment entities.

Creating a deployment:
1. Validates the referenced Agent exists.
2. Deep-copies the agent config and injects the inference-gateway URL.
3. Creates an ``AgentDeployment`` entity with ``status: "pending"``.
4. Returns immediately — the :class:`~nemo_agents_plugin.runner.controller.AgentDeploymentController`
   picks up the pending deployment on the next reconcile cycle.

Deleting a deployment marks it ``deleting``; the controller terminates the
process and removes the entity.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from typing import Any, get_args

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from nemo_agents_plugin.agent_config import AgentConfig
from nemo_agents_plugin.agent_config_formats import AgentConfigFormatError, resolve_agent_config_for_deployment
from nemo_agents_plugin.api.v2._perms import DeploymentPerms
from nemo_agents_plugin.api.v2.dependencies import get_entity_client, get_files_client
from nemo_agents_plugin.authz import scope
from nemo_agents_plugin.config import AgentsConfig
from nemo_agents_plugin.entities import (
    NEMO_AGENTS_SPEC_CONFIG_FORMAT,
    Agent,
    AgentDeployment,
    AgentEnvironmentInline,
    DeploymentMode,
    EnvironmentSpecInline,
    is_container_deployment_mode,
    supports_image_entrypoint,
)
from nemo_agents_plugin.environment_resolution import (
    EnvironmentResolutionError,
    MergedEnvironment,
    ResolvedEnvironment,
    authorize_secret_references,
    merge_environment_spec_into_agent_config,
    resolve_layered_environment,
)
from nemo_agents_plugin.fabric.adapters import CUSTOM_IMAGE_HINT, UnknownAdapterError, validate_harness_kinds
from nemo_agents_plugin.plugin_managed_agents import derive_agent
from nemo_agents_plugin.runner.deployments_backend import (
    image_entrypoint_unsupported_message,
    require_deployment_mode_available,
)
from nemo_agents_plugin.schema import (
    CreateDeploymentRequest,
    DeploymentFilter,
    DeploymentModeAvailability,
    DeploymentModeList,
    DeploymentPage,
)
from nemo_agents_plugin.spec_revision import SpecRevision, read_spec_revision
from nemo_deployments_plugin.entities import Deployment
from nemo_helix_plugin.agents.validation import resolve_agent_fileset
from nemo_helix_plugin.api.filters import make_filter_obj_dep
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.api.response_policy import PolicyRoutes
from nemo_helix_plugin.auth import current_auth_context
from nemo_helix_plugin.auth.access import AuthContextResponsePolicy
from nemo_helix_plugin.authz import CallerKind, path_rule
from nemo_helix_plugin.client.errors import NotFoundError, PermissionDeniedError
from nemo_helix_plugin.entities import CLIENT_ERRORS
from nemo_helix_plugin.entities.base import parse_qualified_name
from nemo_helix_plugin.entity_client import (
    NemoEntitiesClient,
    NemoEntityConflictError,
    NemoEntityNotFoundError,
    NemoEntityValidationError,
)
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.openshell.authorization import authorize_provider_references
from nemo_helix_plugin.schema import PaginationData
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from pydantic import ValidationError

logger = logging.getLogger(__name__)

router = APIRouter()
deployment_policy = AuthContextResponsePolicy(dto_type=AgentDeployment, field="auth_context")
deployment_routes = PolicyRoutes(router, deployment_policy)

_deployment_filter_dep = make_filter_obj_dep(DeploymentFilter)
_DELETE_MARK_ATTEMPTS = 3


@deployment_routes.post("/deployments", status_code=201, tags=["Agent Deployments"])
@scope.write
@path_rule(
    callers=[CallerKind.PRINCIPAL],
    permissions=[DeploymentPerms.CREATE],
)
async def create_deployment(
    workspace: str,
    body: CreateDeploymentRequest,
    request: Request,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
    files_client: AsyncFilesClient = Depends(get_files_client),
) -> AgentDeployment:
    """Create a new deployment for an existing agent.

    The deployment starts in ``pending`` state and is picked up by the
    deployment controller on its next reconcile cycle.
    """
    # 1. Validate the referenced agent exists
    try:
        agent = await entity_client.get(Agent, name=body.agent, workspace=workspace)
    except NemoEntityNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=f"Agent '{body.agent}' not found in workspace '{workspace}'.",
        ) from exc
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to look up agent '%s'", body.agent)
        raise HTTPException(status_code=500, detail="Failed to look up agent.") from exc

    # 2. Build deployment name (auto-generate if not provided)
    deployment_name = body.name or f"{body.agent}-{secrets.token_hex(4)}"

    if body.use_image_entrypoint and not is_container_deployment_mode(body.deployment_mode):
        raise HTTPException(
            status_code=400,
            detail="use_image_entrypoint requires deployment_mode 'docker' or 'k8s'.",
        )
    if body.use_image_entrypoint and not supports_image_entrypoint(body.deployment_mode):
        raise HTTPException(status_code=400, detail=image_entrypoint_unsupported_message(body.deployment_mode))

    # Stricter than the controller's reconcile-time check, which runs after a pending deployment exists.
    try:
        await asyncio.to_thread(require_deployment_mode_available, AgentsConfig.get(), body.deployment_mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    image = body.image.strip()
    if not image and is_container_deployment_mode(body.deployment_mode) and agent.reference is not None:
        image = agent.reference.container_image or ""

    # The runner fails the deployment for this; the answer is already available here.
    if is_container_deployment_mode(body.deployment_mode) and not (
        image or AgentsConfig.get().deployments.default_image
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"deployment_mode '{body.deployment_mode}' requires a container image. "
                "Set 'image' on the request, register 'reference.container_image' on the agent, "
                "or configure 'deployments.default_image'."
            ),
        )

    # 3. Resolve deployment-time config. NAT workflows need legacy injection;
    # Platform-owned agent configs stay strict and are translated by the runner.
    # Off the event loop: a plugin-managed agent's config comes from loading its type.
    resolved_config = await asyncio.to_thread(_resolve_deployment_config, agent, workspace=workspace)

    # 4. Resolve and snapshot the agent's default AgentEnvironment with the
    # requested one layered on top. The environment spec is merged into the
    # resolved config; the compute spec and secret-env references are
    # snapshotted for the runner backend. Once created, a deployment is not kept
    # in sync with the underlying environment entities.
    resolved_environment = await _resolve_deployment_environment(
        agent, body.environment, workspace=workspace, entity_client=entity_client
    )
    merged = _merge_environment(
        resolved_config, resolved_environment.environment_spec, workspace=workspace, backend=body.deployment_mode
    )
    if merged.providers:
        try:
            await authorize_provider_references(
                merged.providers, workspace=workspace, secrets_client=AsyncSecretsClient.from_client(files_client)
            )
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail="A provider secret was not found.") from exc
        except PermissionDeniedError as exc:
            raise HTTPException(status_code=403, detail="Access to a provider secret was denied.") from exc
    if merged.secrets:
        # Docker and k8s resolve these as a service, so the creator's access is checked here.
        await _authorize_secret_env(
            merged.secrets, workspace=workspace, secrets_client=AsyncSecretsClient.from_client(files_client)
        )
    # An agent image may install adapters this server can't see; the container checks them itself.
    if agent.config_format == NEMO_AGENTS_SPEC_CONFIG_FORMAT and not (
        image and is_container_deployment_mode(body.deployment_mode)
    ):
        # Off the event loop: the first check scans installed manifests and may run ADAPTER_PYTHON.
        await asyncio.to_thread(_validate_harness_kinds, merged.config)

    # 5. Snapshot the source reference and revision for agents that stage files.
    source_fileset = None
    spec = SpecRevision()
    if agent.config_format == NEMO_AGENTS_SPEC_CONFIG_FORMAT:
        if agent.reference is not None and agent.reference.fileset is not None:
            try:
                source_fileset = await resolve_agent_fileset(
                    agent.reference.fileset, workspace=workspace, files_client=files_client
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
        spec = await read_spec_revision(
            files_client, workspace=workspace, agent_name=body.agent, source_fileset=source_fileset
        )

    # 6. Create the entity with status "pending"
    deployment = AgentDeployment(
        name=deployment_name,
        workspace=workspace,
        agent=body.agent,
        config=merged.config,
        environment=body.environment,
        compute=resolved_environment.compute_spec,
        secrets=merged.secrets,
        providers=merged.providers,
        spec_revision=spec.revision,
        source_fileset=source_fileset,
        spec_tracked_revision=spec.tracked_revision,
        status="pending",
        deployment_mode=body.deployment_mode,
        image=image,
        use_image_entrypoint=body.use_image_entrypoint,
        plugin_deployment=deployment_name if is_container_deployment_mode(body.deployment_mode) else "",
    ).with_auth_context(current_auth_context())
    try:
        saved = await entity_client.create(deployment)
    except NemoEntityConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Deployment '{deployment_name}' already exists in workspace '{workspace}'.",
        ) from exc
    except NemoEntityValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to create deployment for agent '%s'", body.agent)
        raise HTTPException(status_code=500, detail="Failed to create deployment.") from exc

    return saved


def _resolve_deployment_config(agent: Agent, *, workspace: str) -> dict[str, Any]:
    # A plugin-managed agent stores no config: deploy the one its type supplies,
    # exactly as reads and execute jobs see it.
    agent = derive_agent(agent)
    try:
        return resolve_agent_config_for_deployment(
            agent.config_format,
            agent.config,
            workspace=workspace,
            agent_name=agent.name,
        )
    except AgentConfigFormatError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _validate_harness_kinds(config: dict[str, Any]) -> None:
    try:
        validate_harness_kinds(AgentConfig.model_validate(config))
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid agent config: {exc}") from exc
    except UnknownAdapterError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid agent config: {exc} {CUSTOM_IMAGE_HINT}") from exc


async def _resolve_deployment_environment(
    agent: Agent,
    environment: str | AgentEnvironmentInline | None,
    *,
    workspace: str,
    entity_client: NemoEntitiesClient,
) -> ResolvedEnvironment:
    try:
        return await resolve_layered_environment(
            agent.environment,
            environment,
            agent_workspace=agent.workspace,
            workspace=workspace,
            entity_client=entity_client,
        )
    except EnvironmentResolutionError as exc:
        # 422: the request is syntactically valid but references an environment
        # (or one of its specs) that cannot be resolved (e.g. a missing entity).
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _authorize_secret_env(secrets: dict[str, str], *, workspace: str, secrets_client: AsyncSecretsClient) -> None:
    refs = {parse_qualified_name(ref, default_workspace=workspace) for ref in secrets.values()}
    try:
        await authorize_secret_references(refs, secrets_client=secrets_client)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail="A secret bound in the agent environment was not found.") from exc
    except PermissionDeniedError as exc:
        raise HTTPException(
            status_code=403, detail="Access to a secret bound in the agent environment was denied."
        ) from exc


def _merge_environment(
    config: dict[str, Any], env_spec: EnvironmentSpecInline | None, *, workspace: str, backend: str = ""
) -> MergedEnvironment:
    try:
        merged = merge_environment_spec_into_agent_config(config, env_spec, workspace=workspace)
        merged.require_runtime_support(backend)
        return merged
    except EnvironmentResolutionError as exc:
        # 422: e.g. a secret env var bound to conflicting references.
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/deployment-modes", response_model=DeploymentModeList, tags=["Agent Deployments"])
@scope.read
@path_rule(
    callers=[CallerKind.PRINCIPAL],
    permissions=[DeploymentPerms.LIST],
)
async def list_deployment_modes(workspace: str) -> DeploymentModeList:
    """List every deployment mode and whether this platform can run it."""
    return await asyncio.to_thread(deployment_modes, AgentsConfig.get())


def deployment_modes(agents_config: AgentsConfig) -> DeploymentModeList:
    return DeploymentModeList(data=[_mode_availability(agents_config, mode) for mode in get_args(DeploymentMode)])


def _mode_availability(agents_config: AgentsConfig, mode: DeploymentMode) -> DeploymentModeAvailability:
    try:
        require_deployment_mode_available(agents_config, mode)
        enabled = True
    except ValueError:
        enabled = False
    return DeploymentModeAvailability(
        mode=mode,
        enabled=enabled,
        requires_image=is_container_deployment_mode(mode) and not agents_config.deployments.default_image,
    )


@deployment_routes.get("/deployments", tags=["Agent Deployments"])
@scope.read
@path_rule(
    callers=[CallerKind.PRINCIPAL],
    permissions=[DeploymentPerms.LIST],
)
async def list_deployments(
    workspace: str,
    page_params: PageParams = Depends(make_page_dep(default_size=20, max_size=100)),
    sort: str = Query(default="-created_at"),
    filter: DeploymentFilter = Depends(_deployment_filter_dep),
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> DeploymentPage:
    """List all deployments in the workspace with pagination and filter support."""
    filter_dict = filter if isinstance(filter, dict) else filter.model_dump(exclude_none=True)
    try:
        result = await entity_client.list(
            AgentDeployment,
            workspace=workspace,
            page=page_params.page,
            page_size=page_params.page_size,
            sort=sort,
            filter_obj=filter_dict or None,
        )
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to list deployments in workspace '%s'", workspace)
        raise HTTPException(status_code=500, detail="Failed to list deployments.") from exc

    pagination = PaginationData.model_validate(result.pagination.model_dump()) if result.pagination else None
    # Startup diagnostics may include child-process log content. Keep them on
    # the READ-protected detail endpoint rather than exposing them to callers
    # that only have permission to list deployments.
    deployments = [deployment.model_copy(update={"error": ""}) for deployment in result.data]
    return DeploymentPage(
        data=deployments,
        pagination=pagination,
        sort=sort,
        filter=filter,
    )


@deployment_routes.get("/deployments/{name}", tags=["Agent Deployments"])
@scope.read
@path_rule(
    callers=[CallerKind.PRINCIPAL],
    permissions=[DeploymentPerms.READ],
)
async def get_deployment(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> AgentDeployment:
    """Get a deployment by name."""
    try:
        dep = await entity_client.get(AgentDeployment, name=name, workspace=workspace)
    except NemoEntityNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=f"Deployment '{name}' not found in workspace '{workspace}'.",
        ) from exc
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to get deployment '%s'", name)
        raise HTTPException(status_code=500, detail="Failed to get deployment.") from exc
    return dep


@router.delete("/deployments/{name}", status_code=204, tags=["Agent Deployments"])
@scope.write
@path_rule(
    callers=[CallerKind.PRINCIPAL],
    permissions=[DeploymentPerms.DELETE],
)
async def delete_deployment(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> None:
    """Stop and remove a deployment.

    Marks the deployment as ``deleting``.  The controller terminates the
    subprocess and removes the entity on the next reconcile cycle.
    """
    for attempt in range(_DELETE_MARK_ATTEMPTS):
        try:
            await _mark_deployment_deleting_once(
                entity_client,
                workspace=workspace,
                name=name,
                retrying=attempt > 0,
            )
            return
        except HTTPException:
            raise
        except NemoEntityConflictError as exc:
            if attempt + 1 >= _DELETE_MARK_ATTEMPTS:
                raise HTTPException(
                    status_code=409,
                    detail=f"Deployment '{name}' is being modified concurrently.",
                ) from exc
            logger.info("Retrying delete for deployment '%s' after concurrent update", name)
        except CLIENT_ERRORS:
            raise
        except Exception as exc:
            logger.exception("Failed to mark deployment '%s' as deleting", name)
            raise HTTPException(status_code=500, detail="Failed to update deployment.") from exc


async def _mark_deployment_deleting_once(
    entity_client: NemoEntitiesClient,
    *,
    workspace: str,
    name: str,
    retrying: bool,
) -> None:
    try:
        dep = await entity_client.get(AgentDeployment, name=name, workspace=workspace)
    except NemoEntityNotFoundError as exc:
        if retrying:
            logger.info("Deployment '%s' already deleted during delete retry", name)
            return
        raise HTTPException(
            status_code=404,
            detail=f"Deployment '{name}' not found in workspace '{workspace}'.",
        ) from exc
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to look up deployment '%s' before delete", name)
        raise HTTPException(status_code=500, detail="Failed to look up deployment.") from exc

    if is_container_deployment_mode(dep.deployment_mode):
        await _reopen_timed_out_backend_delete(entity_client, workspace=workspace, name=name)
    if dep.status == "deleting":
        return

    dep.status = "deleting"
    try:
        await entity_client.update(dep)
    except NemoEntityNotFoundError:
        logger.info("Deployment '%s' already deleted before status update", name)
        return


async def _reopen_timed_out_backend_delete(entity_client: NemoEntitiesClient, *, workspace: str, name: str) -> None:
    """Retry a backend teardown that timed out; the runner leaves it FAILED until the user deletes again."""
    try:
        backend_dep = await entity_client.get(Deployment, name=name, workspace=workspace)
    except NemoEntityNotFoundError:
        return
    if backend_dep.delete_timed_out():
        backend_dep.status = "DELETING"
        await entity_client.update(backend_dep)
