# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Generic Entity API Endpoints v2.

Name-Based Operations (Primary):
- POST   /apis/entities/v2/workspaces/{workspace}/entities/{entity_type}               - Create entity
- GET    /apis/entities/v2/workspaces/{workspace}/entities/{entity_type}               - List entities
- GET    /apis/entities/v2/workspaces/{workspace}/entities/{entity_type}/{name}        - Get entity by name
- PUT    /apis/entities/v2/workspaces/{workspace}/entities/{entity_type}/{name}        - Update entity by name
- DELETE /apis/entities/v2/workspaces/{workspace}/entities/{entity_type}/{name}        - Delete entity by name

ID-Based Operations:
- GET    /apis/entities/v2/entities/{entity_id}                                        - Get entity by ID
- PUT    /apis/entities/v2/workspaces/{workspace}/entities/{entity_type}/by-id/{entity_id} - Update entity by ID
- DELETE /apis/entities/v2/workspaces/{workspace}/entities/{entity_type}/by-id/{entity_id} - Delete entity by ID

Cross-Workspace Queries:
- GET    /apis/entities/v2/workspaces/-/entities/{entity_type}                         - List entities across all accessible workspaces
"""

import logging
import textwrap
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.entities.types import WORKSPACE_NOT_FOUND_CODE, EntityWriteValidationErrorResponse
from nhx.common.api.common import DeleteResponse, ErrorResponse, Page, PaginationData
from nhx.common.auth import ALL_WORKSPACES
from nhx.common.auth.client import AuthClient
from nhx.common.auth.target import AuthorizationTarget, AuthorizationTargetRoute
from nhx.common.entities.client import EntityValidationError
from nhx.core.entities.api.dependencies import (
    AuthClientDep,
    EntityRepository,
    WorkspaceRepository,
)
from nhx.core.entities.api.v2.entities.schemas import EntityCreateInput, EntityUpdate
from nhx.core.entities.api.v2.entity_access import (
    get_control_entity_list_workspaces,
    require_control_entity_access,
    require_entity_read_access,
    require_relationship_access,
)
from nhx.core.entities.api.v2.utils import (
    ROLE_BINDING_ENTITY_TYPE,
    add_workspace_filtering,
    bindings_cache_delete,
    get_accessible_workspaces,
    require_workspace_access,
)
from nhx.core.entities.app.repository import EntityRepositoryInterface, WorkspaceRepositoryInterface
from nhx.core.entities.app.repository.exceptions import EntityNotFoundError, EntityVersionConflictError
from nhx.core.entities.entities import Entity
from nhx.core.entities.utils.filter import FilterDep
from nhx.core.entities.utils.identifiers import generate_entity_name
from sqlalchemy.exc import IntegrityError


class EntitiesPage(Page[Entity]):
    group_counts: dict[str, int] | None = None


class EntityRoute(AuthorizationTargetRoute):
    def pdp_target(self, path_params: Mapping[str, object]) -> AuthorizationTarget | None:
        entity_type = path_params.get("entity_type")
        if isinstance(entity_type, str):
            return AuthorizationTarget(service="entities", entity_type=entity_type)
        return None


router = APIRouter(route_class=EntityRoute)
API_TAG = "Entity Store"
MAX_LISTED_WORKSPACES = 20
logger = logging.getLogger(__name__)

_ENTITY_WRITE_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    422: {
        "description": "Request validation error, or a referenced resource such as the workspace does not exist",
        "model": EntityWriteValidationErrorResponse,
    },
}

PROJECT_ENTITY_TYPE = "project"

_ENTITY_CREATE_OPENAPI_EXAMPLES = {
    "entity": {
        "summary": "Create an entity with required data",
        "value": {
            "name": "my-config",
            "data": {
                "target_id": "llama-2-7b",
                "training_options": {"learning_rate": 0.01},
            },
        },
    }
}

_ENTITY_UPDATE_OPENAPI_EXAMPLES = {
    "entity": {
        "summary": "Update an entity with required data",
        "value": {
            "data": {
                "target_id": "llama-2-7b",
                "training_options": {"learning_rate": 0.02},
            },
        },
    }
}


async def validate_project_exists(repository: EntityRepository, workspace: str, project: str | None) -> None:
    """Validate that the specified project exists in the workspace.

    Args:
        repository: Entity repository for database access
        workspace: Workspace identifier
        project: Project name to validate (if None, no validation is performed)

    Raises:
        HTTPException: 422 if project does not exist in workspace
    """
    if project is None:
        return

    project_entity = await repository.get_entity_by_name(
        workspace=workspace,
        entity_type=PROJECT_ENTITY_TYPE,
        name=project,
    )
    if project_entity is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Project '{project}' does not exist in workspace '{workspace}'. Please create the project first.",
        )


async def _validate_parent_access(
    accessible: set[str] | None,
    repository: EntityRepository,
    parent_id: str,
    auth_client: AuthClient,
) -> None:
    """Ensure the parent exists and the caller may reference it (parent may live in another workspace).

    The new row is always created in the path ``workspace``; that is already authorized for this
    request. Here we only ensure the **parent row's** workspace is in
    ``get_accessible_workspaces`` (same role-binding / OBO logic as list filters), so a child in W1
    cannot point at a parent in W2 unless the effective user has access to W2.
    """

    parent = await repository.get_entity_by_id(entity_id=parent_id)
    if not parent or (accessible is not None and parent.workspace not in accessible):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Parent entity '{parent_id}' not found or not in accessible workspaces",
        )
    await require_control_entity_access(auth_client, parent.workspace, parent.entity_type, "read")


def _workspace_does_not_exist(workspace: str) -> EntityValidationError:
    """Build the 422 for a write into a workspace that does not exist.

    The shared entity-store error handler renders it with ``code`` set, so
    callers can tell this case from other validation failures without parsing
    the message.
    """
    return EntityValidationError(
        f"Workspace '{workspace}' does not exist. Please create the workspace first.",
        code=WORKSPACE_NOT_FOUND_CODE,
    )


async def validate_workspace_not_deleting(
    workspace_repository: WorkspaceRepositoryInterface,
    auth_client: AuthClient,
    workspace: str,
    *,
    missing_workspace_status: int = status.HTTP_404_NOT_FOUND,
) -> None:
    """Validate that a workspace exists and is not being deleted.

    Always checks workspace existence. For the deletion-stage check, service
    principals are allowed through (for cleanup), but all other requests
    receive 404 as if the workspace doesn't exist.

    Args:
        missing_workspace_status: HTTP status code to return when the workspace
            does not exist. Use 422 for write operations (POST/PUT) where the
            workspace is input being validated, and 404 for read/delete
            operations (GET/DELETE) where a missing workspace means "not found".
    """
    ws = await workspace_repository.get_workspace_by_name(name=workspace)
    if ws is None:
        if missing_workspace_status == status.HTTP_422_UNPROCESSABLE_CONTENT:
            raise _workspace_does_not_exist(workspace)
        raise HTTPException(status_code=missing_workspace_status, detail=f"Workspace '{workspace}' not found")

    # Service principals can access workspaces being deleted (for cleanup)
    if ws._deletion_stage is not None and auth_client.principal.caller_kind != "service_principal":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace '{workspace}' not found",
        )


@router.post(
    "/v2/workspaces/{workspace}/entities/{entity_type}",
    response_model=Entity,
    tags=[API_TAG],
    status_code=201,
    summary="Create a new entity",
    responses={
        403: {"description": "Not allowed to create entities in the requested workspace."},
        **_ENTITY_WRITE_ERROR_RESPONSES,
    },
    description=textwrap.dedent("""
        Create a new entity of the specified type in the given workspace.

        If name is not provided, it will be auto-generated based on the entity type.

        Example:
        ```
        POST /apis/entities/v2/workspaces/default/entities/customization_config
        {
            "name": "my-config",
            "data": {
                "target_id": "llama-2-7b",
                "training_options": {"learning_rate": 0.01}
            }
        }
        ```
    """),
)
async def create_entity(
    workspace: str,
    entity_type: str,
    entity: Annotated[EntityCreateInput, Body(openapi_examples=_ENTITY_CREATE_OPENAPI_EXAMPLES)],
    repository: EntityRepository,
    workspace_repository: WorkspaceRepository,
    auth_client: AuthClientDep,
) -> Entity:
    """Create a new entity."""
    await require_control_entity_access(auth_client, workspace, entity_type, "create")
    # Check if workspace is being deleted (404 for user requests)
    await validate_workspace_not_deleting(
        workspace_repository,
        auth_client,
        workspace,
        missing_workspace_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
    )

    # Auto-generate name if not provided (treat empty string as not provided)
    name = entity.name
    if not name:
        name = generate_entity_name(entity_type)

    # Validate project exists if specified
    await validate_project_exists(repository, workspace, entity.project)

    accessible = await require_workspace_access(
        repository,
        workspace,
        detail=f"Not allowed to create entities in workspace '{workspace}'",
    )

    if entity.parent is not None:
        await _validate_parent_access(accessible, repository, entity.parent, auth_client)
    try:
        new_entity = await repository.create_entity(
            workspace=workspace,
            entity_type=entity_type,
            name=name,
            data=entity.data,
            parent=entity.parent,
            project=entity.project,
            created_by=auth_client.principal.effective_id,
        )
        if entity_type == ROLE_BINDING_ENTITY_TYPE:
            principal = entity.data.get("principal")
            if principal is not None:
                await bindings_cache_delete(str(principal))
        return new_entity
    except IntegrityError as e:
        error_msg = str(e.orig) if hasattr(e, "orig") else str(e)
        error_msg_lower = error_msg.lower()

        is_unique_violation = (
            "duplicate key" in error_msg_lower
            or "unique constraint" in error_msg_lower
            or "unique constraint failed" in error_msg_lower  # SQLite format
        )

        # Idempotent reconcilers (e.g. ModelProviderReconciler.ensure_passthrough_virtual_model)
        # rely on the 409 response and intentionally swallow ConflictError.  Logging those
        # at WARNING drowns the platform log in repetitive noise every reconcile cycle, so
        # demote the expected case to DEBUG.  Genuine integrity errors stay at WARNING.
        if is_unique_violation:
            logger.debug(
                "Entity %s/%s of type %s already exists (idempotent create): %s",
                workspace,
                name,
                entity_type,
                error_msg,
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Entity '{name}' of type '{entity_type}' already exists in workspace '{workspace}'.",
            ) from e

        logger.warning(f"Integrity error creating entity: {error_msg}")

        if "foreign key" in error_msg_lower:
            if "fk_entities_workspace" in error_msg or "workspace" in error_msg:
                raise _workspace_does_not_exist(workspace) from e
            # SQLite FK errors don't include constraint names — check workspace explicitly
            ws = await workspace_repository.get_workspace_by_name(name=workspace)
            if ws is None:
                raise _workspace_does_not_exist(workspace) from e
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Referenced resource does not exist.",
            ) from e
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid data provided. Please check your input.",
            ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )


async def _require_listed_workspaces_access(
    repository: EntityRepositoryInterface,
    workspace_repository: WorkspaceRepositoryInterface,
    auth_client: AuthClient,
    entity_type: str,
    workspaces: list[str],
) -> set[str] | None:
    if len(workspaces) > MAX_LISTED_WORKSPACES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"'workspaces' can contain at most {MAX_LISTED_WORKSPACES} workspaces",
        )
    accessible_workspaces = None
    for listed in dict.fromkeys(workspaces):
        await require_control_entity_access(auth_client, listed, entity_type, "list")
        # Every call returns the caller's full accessible set, not just this workspace.
        accessible_workspaces = await require_workspace_access(
            repository,
            listed,
            detail=f"Not allowed to list entities in workspace '{listed}'",
        )
        await validate_workspace_not_deleting(workspace_repository, auth_client, listed)
    return accessible_workspaces


@router.get(
    "/v2/workspaces/{workspace}/entities/{entity_type}",
    response_model=EntitiesPage,
    tags=[API_TAG],
    summary="List entities",
    responses={403: {"description": "Not allowed to list entities in the requested workspace."}},
    description=textwrap.dedent("""
        List all entities of a specific type in the given workspace.

        Use workspace="-" to list entities across all workspaces the principal has
        access to.

        Query Parameters:
        - sort: Sort field
        - page, page_size: Pagination
        - filter: Advanced filters (JSON, text, or bracket notation)
        - workspaces: With workspace="-", list only these comma-separated workspaces. Each must be accessible.
        - unique_by=name: With workspaces, return one entity per name, taken from the earliest
          listed workspace that has a match. Counts and pages cover the deduplicated list.

        Examples:
        ```
        GET /apis/entities/v2/workspaces/default/entities/customization_config?sort=-created_at
        GET /apis/entities/v2/workspaces/-/entities/customization_config  # Cross-workspace query
        GET /apis/entities/v2/workspaces/-/entities/model?workspaces=my-ws,default&unique_by=name
        ```
    """),
)
async def list_entities(
    workspace: str,
    entity_type: str,
    repository: EntityRepository,
    workspace_repository: WorkspaceRepository,
    filter: FilterDep,
    auth_client: AuthClientDep,
    page_params: PageParams = Depends(make_page_dep()),
    sort: str = Query(
        "-created_at",
        description=(
            "Sort by id, workspace, entity_type, name, parent, project, created_at, updated_at, "
            "created_by, updated_by, or db_version; or by a dotted JSON path such as data.priority "
            "or data.owner.name. JSON path components must be nonempty; missing paths are allowed "
            "and use the database's native null ordering. Prefix with a single '-' for descending "
            "order. Invalid sort fields return HTTP 400. Equal values are ordered by id ascending. "
            "Pagination uses offsets, not a snapshot: concurrent writes can cause rows to be "
            "repeated or skipped between pages."
        ),
        examples=["-created_at", "created_at", "-updated_at", "updated_at", "-name", "name"],
    ),
    count_by: str | None = Query(
        default=None,
        description="Optional direct string data field whose matching values should be counted.",
    ),
    workspaces: Annotated[
        str | None,
        Query(
            description=(
                f"With workspace '{ALL_WORKSPACES}', list only these comma-separated workspaces, in order of "
                f"precedence (at most {MAX_LISTED_WORKSPACES}). Returns 403 if any of them is not accessible."
            ),
            examples=["my-workspace,default"],
        ),
    ] = None,
    unique_by: Annotated[
        Literal["name"] | None,
        Query(
            description=(
                "Return one entity per name, from the earliest of `workspaces` that has a match. "
                "Requires `workspaces`. Filters apply before deduplication."
            ),
        ),
    ] = None,
) -> EntitiesPage:
    """List entities with filtering, supporting cross-workspace queries."""
    if workspace != ALL_WORKSPACES:
        await require_control_entity_access(auth_client, workspace, entity_type, "list")
    await require_relationship_access(auth_client, filter)
    listed_workspaces = workspaces.split(",") if workspaces is not None else None
    if workspace == ALL_WORKSPACES and listed_workspaces is not None:
        accessible_workspaces = await _require_listed_workspaces_access(
            repository, workspace_repository, auth_client, entity_type, listed_workspaces
        )
        query_workspace = ALL_WORKSPACES
        effective_filter = filter
    elif workspace == ALL_WORKSPACES:
        accessible_workspaces = await get_accessible_workspaces(repository)
        accessible_workspaces = await get_control_entity_list_workspaces(
            auth_client, workspace_repository, entity_type, accessible_workspaces
        )
        # Build combined filter for workspace access and user's filter
        query_workspace = ALL_WORKSPACES
        effective_filter = add_workspace_filtering(accessible_workspaces, filter, field="workspace")
    else:
        accessible_workspaces = await require_workspace_access(
            repository,
            workspace,
            detail=f"Not allowed to list entities in workspace '{workspace}'",
        )
        # Check if workspace is being deleted (404 for user requests)
        await validate_workspace_not_deleting(workspace_repository, auth_client, workspace)

        query_workspace = workspace
        effective_filter = filter

    try:
        entities, total = await repository.list_entities(
            workspace=query_workspace,
            entity_type=entity_type,
            page=page_params.page,
            page_size=page_params.page_size,
            sort=sort,
            filter_op=effective_filter,
            relationship_child_workspaces=accessible_workspaces,
            workspaces=listed_workspaces,
            unique_by=unique_by,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    group_counts = None
    if count_by is not None:
        try:
            group_counts = await repository.count_entities_by(
                workspace=query_workspace,
                entity_type=entity_type,
                group_by=count_by,
                filter_op=effective_filter,
                relationship_child_workspaces=accessible_workspaces,
                workspaces=listed_workspaces,
                unique_by=unique_by,
            )
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e

    return EntitiesPage(
        data=entities,
        pagination=PaginationData(
            page=page_params.page,
            page_size=page_params.page_size,
            current_page_size=len(entities),
            total_results=total,
            total_pages=(total + page_params.page_size - 1) // page_params.page_size,
        ),
        sort=sort,
        filter=filter.to_dict() if filter else None,
        group_counts=group_counts,
    )


@router.get(
    "/v2/workspaces/{workspace}/entities/{entity_type}/{name}",
    response_model=Entity,
    tags=[API_TAG],
    summary="Get entity by name",
    responses={
        403: {"description": "Not allowed to read entities in the requested workspace."},
        409: {"description": "Task image build Job binding is pending."},
        404: {"model": ErrorResponse, "description": "Entity or workspace not found"},
    },
    description=textwrap.dedent("""
        Get a specific entity by its workspace, type, and name.

        Example:
        ```
        GET /apis/entities/v2/workspaces/default/entities/customization_config/my-config
        ```
    """),
)
async def get_entity_by_name(
    workspace: str,
    entity_type: str,
    name: str,
    repository: EntityRepository,
    workspace_repository: WorkspaceRepository,
    auth_client: AuthClientDep,
    parent: str | None = Query(default=None, description="Parent entity ID for nested entities"),
) -> Entity:
    """Get entity by name."""
    await require_control_entity_access(auth_client, workspace, entity_type, "read")
    # Check if workspace is being deleted (404 for user requests)
    await validate_workspace_not_deleting(workspace_repository, auth_client, workspace)

    await require_workspace_access(
        repository,
        workspace,
        detail=f"Not allowed to read entities in workspace '{workspace}'",
    )

    entity = await repository.get_entity_by_name(
        workspace=workspace,
        entity_type=entity_type,
        name=name,
        parent=parent,
    )
    if entity is None:
        raise HTTPException(status_code=404, detail="Entity not found")
    resolved = auth_client.resolved_bearer_token
    if (
        entity.entity_type == "task_image_build"
        and auth_client.auth_enabled
        and resolved is not None
        and resolved.token_kind == "workload_access_token"
        and auth_client.principal.id.startswith("system:serviceaccount:")
        and not await auth_client.check_permissions(
            entity.workspace,
            actor=["entities.read"],
            subject=[] if auth_client.principal.on_behalf_of else None,
        )
    ):
        claims = resolved.claims.raw_claims
        job_id = claims.get("nhx_workload_job_id")
        if (
            not isinstance(job_id, str)
            or not job_id
            or claims.get("nhx_workload_job") != entity.data.get("job")
            or claims.get("nhx_workload_workspace") != entity.workspace
        ):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Workload does not own this task image build")
        if entity.data.get("job_id") is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail={"code": "task_image_build_binding_pending", "message": "Task image build binding pending"},
                headers={"Retry-After": "1"},
            )
        if job_id != entity.data["job_id"]:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Workload does not own this task image build")
    return entity


@router.put(
    "/v2/workspaces/{workspace}/entities/{entity_type}/{name}",
    response_model=Entity,
    tags=[API_TAG],
    summary="Update entity by name",
    responses={
        403: {"description": "Not allowed to update entities in the requested workspace."},
        404: {"model": ErrorResponse, "description": "Entity not found or workspace being deleted"},
        **_ENTITY_WRITE_ERROR_RESPONSES,
    },
    description=textwrap.dedent("""
        Update an entity by its name. Optionally change the entity's name.

        Example:
        ```
        PUT /apis/entities/v2/workspaces/default/entities/customization_config/my-config
        {
            "data": {
                "target_id": "llama-2-7b",
                "training_options": {"learning_rate": 0.02}
            }
        }
        ```
    """),
)
async def update_entity_by_name(
    workspace: str,
    entity_type: str,
    name: str,
    entity_data: Annotated[EntityUpdate, Body(openapi_examples=_ENTITY_UPDATE_OPENAPI_EXAMPLES)],
    repository: EntityRepository,
    workspace_repository: WorkspaceRepository,
    auth_client: AuthClientDep,
    parent: str | None = Query(default=None, description="Parent entity ID for nested entities"),
) -> Entity:
    await _require_mutation_access(workspace, entity_type, "update", repository, workspace_repository, auth_client)
    target = await repository.get_entity_by_name(workspace=workspace, entity_type=entity_type, name=name, parent=parent)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Entity not found")
    return await _update_entity_target(target, entity_data, repository, workspace_repository, auth_client)


async def _invalidate_target_bindings(target: Entity) -> None:
    """Evict cached authorization for the selected role binding."""
    if target.entity_type == ROLE_BINDING_ENTITY_TYPE:
        principal = target.data.get("principal")
        if principal is not None:
            await bindings_cache_delete(principal)


async def _update_entity_target(
    target: Entity,
    entity_data: EntityUpdate,
    repository: EntityRepository,
    workspace_repository: WorkspaceRepository,
    auth_client: AuthClientDep,
) -> Entity:
    """Apply the existing update policy to an immutable target."""
    workspace, entity_type, name = target.workspace, target.entity_type, target.name
    resolved = auth_client.resolved_bearer_token
    if (
        entity_type == "task_image_build"
        and auth_client.auth_enabled
        and resolved is not None
        and resolved.token_kind == "workload_access_token"
        and auth_client.principal.id.startswith("system:serviceaccount:")
        and not await auth_client.check_permissions(
            workspace,
            actor=["entities.update"],
            subject=[] if auth_client.principal.on_behalf_of else None,
        )
    ):
        # With only the builder grant, a worker may report its own build's
        # progress, but cannot change its task, revision, project, or owning job.
        claims = resolved.claims.raw_claims
        job = claims.get("nhx_workload_job")
        job_id = claims.get("nhx_workload_job_id")
        if (
            not isinstance(job, str)
            or job != target.data.get("job")
            or not isinstance(job_id, str)
            or not job_id
            or job_id != target.data.get("job_id")
            or claims.get("nhx_workload_workspace") != workspace
        ):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Workload does not own this task image build")
        if entity_data.expected_db_version is not None and entity_data.expected_db_version != target.db_version:
            raise HTTPException(status.HTTP_409_CONFLICT, f"Entity {target.id!r} was modified by another request.")
        progress_fields = {"status", "images", "error"}
        if (
            any(
                key not in progress_fields and (key not in target.data or value != target.data[key])
                for key, value in entity_data.data.items()
            )
            or (entity_data.new_name is not None and entity_data.new_name != target.name)
            or (entity_data.project is not None and entity_data.project != target.project)
        ):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Workload cannot change protected task image build fields")
        progress = {key: value for key, value in entity_data.data.items() if key in progress_fields}
        entity_data = entity_data.model_copy(
            update={
                "data": {**target.data, **progress},
                "new_name": None,
                "project": target.project,
                # The ownership check and preserved fields came from this snapshot.
                "expected_db_version": target.db_version,
            }
        )
    await _invalidate_target_bindings(target)

    # Validate project exists if specified
    await validate_project_exists(repository, workspace, entity_data.project)

    try:
        entity = await repository.update_entity(
            entity_id=target.id,
            data=entity_data.data,
            name=entity_data.new_name,
            project=entity_data.project,
            updated_by=auth_client.principal.effective_id,
            expected_db_version=entity_data.expected_db_version,
        )
        return entity
    except EntityVersionConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e
    except EntityNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except IntegrityError as e:
        error_msg = str(e.orig) if hasattr(e, "orig") else str(e)
        error_msg_lower = error_msg.lower()

        is_unique_violation = (
            "duplicate key" in error_msg_lower
            or "unique constraint" in error_msg_lower
            or "unique constraint failed" in error_msg_lower  # SQLite format
        )

        if is_unique_violation:
            logger.debug(
                "Conflict updating entity %s/%s of type %s: %s",
                workspace,
                name,
                entity_type,
                error_msg,
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A conflicting entity already exists.",
            ) from e

        logger.warning(f"Integrity error updating entity: {error_msg}")

        if "foreign key" in error_msg_lower:
            if "fk_entities_workspace" in error_msg or "workspace" in error_msg:
                raise _workspace_does_not_exist(workspace) from e
            # SQLite FK errors don't include constraint names — check workspace explicitly
            ws = await workspace_repository.get_workspace_by_name(name=workspace)
            if ws is None:
                raise _workspace_does_not_exist(workspace) from e
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Referenced resource does not exist.",
            ) from e
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid data provided.",
            ) from e


@router.delete(
    "/v2/workspaces/{workspace}/entities/{entity_type}/{name}",
    response_model=DeleteResponse,
    tags=[API_TAG],
    summary="Delete entity by name",
    responses={
        403: {"description": "Not allowed to delete entities in the requested workspace."},
        404: {"model": ErrorResponse, "description": "Entity or workspace not found"},
    },
    description=textwrap.dedent("""
        Delete an entity by its name.

        Example:
        ```
        DELETE /apis/entities/v2/workspaces/default/entities/customization_config/my-config
        ```
    """),
)
async def delete_entity_by_name(
    workspace: str,
    entity_type: str,
    name: str,
    repository: EntityRepository,
    workspace_repository: WorkspaceRepository,
    auth_client: AuthClientDep,
    parent: str | None = Query(default=None, description="Parent entity ID for nested entities"),
    expected_db_version: int | None = Query(
        default=None,
        description="Optional database version for optimistic locking. Delete only succeeds if the entity still has this version.",
    ),
) -> DeleteResponse:
    await _require_mutation_access(workspace, entity_type, "delete", repository, workspace_repository, auth_client)
    target = await repository.get_entity_by_name(workspace=workspace, entity_type=entity_type, name=name, parent=parent)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Entity not found")
    await _delete_entity_target(target, expected_db_version, repository)
    return DeleteResponse(id=f"{workspace}/{entity_type}/{name}")


async def _delete_entity_target(
    target: Entity,
    expected_db_version: int | None,
    repository: EntityRepository,
) -> DeleteResponse:
    """Apply the existing delete policy to an immutable target."""
    await _invalidate_target_bindings(target)

    try:
        deleted_count = await repository.delete_entity(
            entity_id=target.id,
            expected_db_version=expected_db_version,
        )
    except EntityVersionConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e
    if deleted_count == 0:
        raise HTTPException(status_code=404, detail="Entity not found")
    return DeleteResponse(id=target.id)


@router.get(
    "/v2/entities/{id}",
    response_model=Entity,
    tags=[API_TAG],
    summary="Get entity by ID",
    responses={404: {"model": ErrorResponse, "description": "Entity not found"}},
    description=textwrap.dedent("""
        Get a specific entity by its unique identifier.

        Example:
        ```
        GET /apis/entities/v2/entities/customization-config-5Q2LoF8z8M9JZxZsHwJKNn
        ```
    """),
)
async def get_entity_by_id(
    id: str,
    repository: EntityRepository,
    workspace_repository: WorkspaceRepository,
    auth_client: AuthClientDep,
) -> Entity:
    """Get an entity by its immutable ID."""

    entity = await repository.get_entity_by_id(entity_id=id)

    if entity is None:
        raise HTTPException(status_code=404, detail="Entity not found")

    await require_entity_read_access(auth_client, entity.workspace, entity.entity_type)
    await validate_workspace_not_deleting(workspace_repository, auth_client, entity.workspace)

    return entity


async def _require_mutation_access(
    workspace: str,
    entity_type: str,
    operation: Literal["update", "delete"],
    repository: EntityRepository,
    workspace_repository: WorkspaceRepository,
    auth_client: AuthClientDep,
) -> None:
    """Apply mutation access checks and workspace lifecycle restrictions."""
    await require_control_entity_access(auth_client, workspace, entity_type, operation)
    await validate_workspace_not_deleting(
        workspace_repository,
        auth_client,
        workspace,
        missing_workspace_status=status.HTTP_422_UNPROCESSABLE_CONTENT
        if operation == "update"
        else status.HTTP_404_NOT_FOUND,
    )
    await require_workspace_access(
        repository, workspace, detail=f"Not allowed to {operation} entities in workspace '{workspace}'"
    )


async def _get_mutation_target(
    workspace: str, entity_type: str, entity_id: str, repository: EntityRepository, parent: str | None
) -> Entity:
    """Resolve an immutable ID within the requested workspace, type and parent."""
    target = await repository.get_entity_by_id(entity_id=entity_id)
    if (
        target is None
        or target.workspace != workspace
        or target.entity_type != entity_type
        or (parent is not None and target.parent != parent)
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Entity not found")
    return target


@router.put(
    "/v2/workspaces/{workspace}/entities/{entity_type}/by-id/{entity_id}",
    response_model=Entity,
    tags=[API_TAG],
    summary="Update entity by ID",
    responses=_ENTITY_WRITE_ERROR_RESPONSES,
)
async def update_entity_by_id(
    workspace: str,
    entity_type: str,
    entity_id: str,
    entity_data: EntityUpdate,
    repository: EntityRepository,
    workspace_repository: WorkspaceRepository,
    auth_client: AuthClientDep,
    parent: str | None = Query(default=None, description="Optional parent scope for the selected ID."),
) -> Entity:
    await _require_mutation_access(workspace, entity_type, "update", repository, workspace_repository, auth_client)
    target = await _get_mutation_target(workspace, entity_type, entity_id, repository, parent)
    return await _update_entity_target(target, entity_data, repository, workspace_repository, auth_client)


@router.delete(
    "/v2/workspaces/{workspace}/entities/{entity_type}/by-id/{entity_id}",
    response_model=DeleteResponse,
    tags=[API_TAG],
    summary="Delete entity by ID",
    responses={
        403: {"description": "Not allowed to delete entities in the requested workspace."},
        404: {"description": "Entity not found in the requested scope."},
        409: {"description": "Entity version conflict."},
    },
)
async def delete_entity_by_id(
    workspace: str,
    entity_type: str,
    entity_id: str,
    repository: EntityRepository,
    workspace_repository: WorkspaceRepository,
    auth_client: AuthClientDep,
    parent: str | None = Query(default=None, description="Optional parent scope for the selected ID."),
    expected_db_version: int | None = Query(default=None, description="Delete only this entity version."),
) -> DeleteResponse:
    """Delete the selected ID while preserving scope and optional version checks."""
    await _require_mutation_access(workspace, entity_type, "delete", repository, workspace_repository, auth_client)
    target = await _get_mutation_target(workspace, entity_type, entity_id, repository, parent)
    return await _delete_entity_target(target, expected_db_version, repository)
