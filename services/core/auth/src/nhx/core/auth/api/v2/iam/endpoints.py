# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""IAM endpoints for Auth Service."""

import hashlib
import logging
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, status
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.entity_naming import NAME_MAX_LENGTH, NAME_PATTERN
from nemo_helix_plugin.iam.types import WorkspaceGrantBoundary
from nhx.common.api.common import DeleteResponse, ErrorResponse, Page
from nhx.common.api.filter import ComparisonOperation, FilterOperation, FilterOperator, LogicalOperation
from nhx.common.api.parsed_filter import ParsedFilter, make_filter_dep
from nhx.common.api.utils import generate_openapi_extra_params
from nhx.common.auth import AuthClient, get_auth_client
from nhx.common.auth.token_resolver import ResolvedTokenKind
from nhx.common.entities import ALL_WORKSPACES, EntityClient, EntityConflictError, EntityNotFoundError
from nhx.common.service.dependencies import get_entity_client
from nhx.core.auth.app.embedded_pdp.cedar_request import SERVICE_ID
from nhx.core.auth.app.embedded_pdp.data import inspect_workspace_grant_boundary
from nhx.core.auth.entities import RoleBindingEntity

from .schemas import (
    RoleBinding,
    RoleBindingFilter,
    RoleBindingInput,
)

router = APIRouter(tags=["IAM"])
logger = logging.getLogger(__name__)


def require_service_principal_for_iam_role_bindings(auth_client: AuthClient) -> None:
    """Enforce access rules for IAM role-binding routes."""
    if not auth_client.auth_enabled:
        return
    if auth_client.principal.caller_kind == "service_principal":
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")


@router.get(
    "/v2/iam/workspace-grant-boundaries/{name}",
    response_model=WorkspaceGrantBoundary,
    summary="Inspect one workspace's direct grant boundary",
    description="Checks static and active dynamic role bindings, including concrete system HelixAdmin bindings. "
    "An empty workspace satisfies the boundary; this does not establish that the workspace exists or guarantee "
    "that its grants will not change. Requires a direct internal service workload access token and system iam.read.",
    responses={
        403: {"description": "Direct service workload required"},
        503: {"description": "Grant facts unavailable"},
    },
)
async def get_workspace_grant_boundary(
    response: Response,
    name: str = Path(min_length=2, max_length=NAME_MAX_LENGTH),
    auth_client: AuthClient = Depends(get_auth_client),
) -> WorkspaceGrantBoundary:
    principal = auth_client.principal
    token = auth_client.resolved_bearer_token
    # This sensitive read must not accept trusted headers, a human admin bypass,
    # scoped access keys or delegated service identities, even on a service-only route.
    if not auth_client.auth_enabled:
        raise HTTPException(status_code=503, detail="Authorization is not enabled")
    if (
        token is None
        or token.token_kind != ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN
        or token.claims.actor is not None
        or token.claims.subject != principal.id
        or principal.on_behalf_of is not None
        or principal.email not in (None, principal.id)
        or SERVICE_ID.fullmatch(principal.id) is None
    ):
        raise HTTPException(status_code=403, detail="Direct service workload required")
    if re.fullmatch(NAME_PATTERN, name) is None:
        raise HTTPException(status_code=422, detail="Invalid workspace name")
    try:
        limited = await inspect_workspace_grant_boundary(name, principal.id)
    except Exception:
        logger.exception("Could not inspect the grant boundary for workspace %r", name)
        raise HTTPException(status_code=503, detail="Workspace grant facts unavailable") from None
    response.headers["Cache-Control"] = "no-store"
    return WorkspaceGrantBoundary(workspace=name, only_service_or_platform_admin_grantees=limited)


def _generate_binding_name(principal: str, workspace: str, role: str) -> str:
    """Generate a deterministic short name for a role binding.

    Uses a hash of the composite key to ensure uniqueness while staying
    within the 32-character limit for entity names.
    """
    composite_key = f"{principal}:{workspace}:{role}"
    hash_digest = hashlib.sha256(composite_key.encode()).hexdigest()[:24]
    return f"rb-{hash_digest}"  # rb- prefix + 24 hex chars = 27 chars


async def _get_role_binding_by_name(
    entities_client: EntityClient,
    name: str,
) -> RoleBindingEntity:
    """Resolve a role binding by its deterministic name across workspaces."""
    try:
        return await entities_client.find_one(
            RoleBindingEntity,
            workspace=ALL_WORKSPACES,
            filter_obj={"name": name},
        )
    except EntityNotFoundError as e:
        raise HTTPException(status_code=404, detail="Role binding not found") from e
    except EntityConflictError as e:
        raise HTTPException(status_code=409, detail=f"Multiple role bindings found for name '{name}'") from e


def _translate_active_filter(operation: FilterOperation) -> FilterOperation:
    """Replace derived active status throughout the filter tree before querying storage."""
    if isinstance(operation, LogicalOperation):
        return LogicalOperation(
            operator=operation.operator,
            operations=[_translate_active_filter(child) for child in operation.operations],
        )
    if not isinstance(operation, ComparisonOperation) or operation.field != "data.is_active":
        return operation
    if operation.operator != FilterOperator.EQ:
        raise HTTPException(status_code=422, detail="is_active only supports equality with true or false")

    value = operation.value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        value = value.lower() == "true"
    if not isinstance(value, bool):
        raise HTTPException(status_code=422, detail="is_active must be true or false")

    active_condition = ComparisonOperation(field="data.revoked_at", operator=FilterOperator.EQ, value=None)
    if value:
        return active_condition
    return LogicalOperation(operator=FilterOperator.NOT, operations=[active_condition])


@router.get(
    "/v2/iam/role-bindings",
    response_model=Page[RoleBinding],
    summary="List role bindings",
    description="List all role bindings (Platform Admin only)",
    openapi_extra=generate_openapi_extra_params(
        filter_schema=RoleBindingFilter,
        filter_description="Filter role bindings by principal, workspace, role, granted_by, is_active, granted_at, and revoked_at.",
    ),
)
async def list_role_bindings(
    page_params: PageParams = Depends(make_page_dep(default_size=10)),
    # TODO(v2): Support sorting by granted_at once entities API supports custom sort fields
    sort: str = Query(
        default="created_at",
        description="The field to sort by. To sort in decreasing order, use `-` in front of the field name.",
    ),
    parsed: ParsedFilter = Depends(make_filter_dep(RoleBindingFilter)),
    auth_client: AuthClient = Depends(get_auth_client),
    entities_client: EntityClient = Depends(get_entity_client),
) -> Page[RoleBinding]:
    """List all role bindings.

    This endpoint requires Platform Admin permissions.
    """
    require_service_principal_for_iam_role_bindings(auth_client)

    if parsed.operation is not None:
        parsed.operation = _translate_active_filter(parsed.operation)

    res = await entities_client.list(
        RoleBindingEntity,
        workspace=ALL_WORKSPACES,
        page=page_params.page,
        page_size=page_params.page_size,
        sort=sort,
        filter_operation=parsed.operation,
    )

    return Page(  # type: ignore[return-value]
        data=[RoleBinding.model_validate(r.model_dump()) for r in res.data],
        pagination=res.pagination.model_dump(),
        sort=sort,
        filter=parsed.to_response(),
    )


@router.post(
    "/v2/iam/role-bindings",
    response_model=RoleBinding,
    summary="Create role binding",
    description="Create a new role binding (Platform Admin only)",
)
async def create_role_binding(
    role_binding: RoleBindingInput,
    auth_client: AuthClient = Depends(get_auth_client),
    entities_client: EntityClient = Depends(get_entity_client),
    wait_role_propagation: bool = Query(
        default=True,
        description="If true, wait for role to propagate before returning (default: true). Set to false for bulk operations.",
    ),
) -> RoleBinding:
    """Create a new role binding.

    This endpoint requires Platform Admin permissions.
    By default, this endpoint waits for the role to propagate before returning.
    Use `wait_role_propagation=false` to skip waiting (useful for bulk operations).
    """
    require_service_principal_for_iam_role_bindings(auth_client)
    # Get the principal ID of the user making the request
    granted_by = auth_client.principal.id if auth_client.principal.id else "system"

    # Check if there's already an active binding for this principal/workspace/role
    target_workspace = role_binding.workspace or "system"
    existing_all = await entities_client.list(
        RoleBindingEntity,
        workspace=ALL_WORKSPACES,
        filter_obj={
            "principal": role_binding.principal,
            "workspace": target_workspace,
            "role": role_binding.role,
        },
    )
    # Filter to only active bindings
    existing = [b for b in existing_all.data if b.revoked_at is None]

    if existing:
        raise HTTPException(
            status_code=409,
            detail="Active role binding already exists for this principal/workspace/role combination",
        )

    # The binding name is deterministic and revoke is a soft delete, so a previously revoked
    # binding still owns the name. Reactivate it instead of adding a row that would collide.
    binding_name = _generate_binding_name(role_binding.principal, target_workspace, role_binding.role)
    revoked = next((b for b in existing_all.data if b.name == binding_name), None)
    if revoked is not None:
        revoked.revoked_at = None
        revoked.granted_by = granted_by
        revoked.granted_at = datetime.now(timezone.utc)
        saved = await entities_client.update(revoked)
    else:
        # Name is a required field in EntityBase, so we generate a unique name from the binding fields
        # workspace is both the storage scope and the workspace this binding grants access to
        obj = RoleBindingEntity(
            name=binding_name,
            workspace=target_workspace,
            principal=role_binding.principal,
            role=role_binding.role,
            granted_by=granted_by,
            granted_at=datetime.now(timezone.utc),
        )
        saved = await entities_client.add(obj)

    # Wait for role to propagate if requested
    if wait_role_propagation and saved.workspace:
        if await auth_client.wait_role(saved.principal, saved.workspace, saved.role):
            logger.info(f"Role '{saved.role}' granted for {saved.principal} in workspace {saved.workspace}")
        else:
            logger.warning(f"Timeout waiting for role '{saved.role}' for {saved.principal}")

    return RoleBinding.model_validate(saved.model_dump())


@router.get(
    "/v2/iam/role-bindings/{name}",
    responses={404: {"model": ErrorResponse, "description": "Role binding not found"}},
    response_model=RoleBinding,
    summary="Get role binding",
    description="Get a specific role binding (Platform Admin only)",
)
async def get_role_binding(
    name: str,
    auth_client: AuthClient = Depends(get_auth_client),
    entities_client: EntityClient = Depends(get_entity_client),
) -> RoleBinding:
    """Get a specific role binding.

    This endpoint requires Platform Admin permissions.
    """
    require_service_principal_for_iam_role_bindings(auth_client)
    obj = await _get_role_binding_by_name(entities_client, name)

    return RoleBinding.model_validate(obj.model_dump())


@router.delete(
    "/v2/iam/role-bindings/{name}",
    responses={404: {"model": ErrorResponse, "description": "Role binding not found"}},
    response_model=DeleteResponse,
    summary="Revoke role binding",
    description="Revoke a role binding (Platform Admin only)",
)
async def revoke_role_binding(
    name: str,
    auth_client: AuthClient = Depends(get_auth_client),
    entities_client: EntityClient = Depends(get_entity_client),
    wait_role_propagation: bool = Query(
        default=True,
        description="If true, wait for role to propagate before returning (default: true). Set to false for bulk operations.",
    ),
) -> DeleteResponse:
    """Revoke a role binding.

    This endpoint requires Platform Admin permissions.
    Note: This performs a soft delete by setting revoked_at timestamp.
    By default, this endpoint waits for the role to be revoked before returning.
    Use `wait_role_propagation=false` to skip waiting (useful for bulk operations).
    """
    require_service_principal_for_iam_role_bindings(auth_client)
    obj = await _get_role_binding_by_name(entities_client, name)

    if obj.revoked_at is not None:
        raise HTTPException(status_code=409, detail="Role binding is already revoked")

    # Soft delete by setting revoked_at
    obj.revoked_at = datetime.now(timezone.utc)
    await entities_client.update(obj)

    # Wait for role to be revoked if requested
    if wait_role_propagation and obj.workspace:
        if await auth_client.wait_role(obj.principal, obj.workspace, obj.role, is_present=False):
            logger.info(f"Role '{obj.role}' revoked for {obj.principal} in workspace {obj.workspace}")
        else:
            logger.warning(f"Timeout waiting for role '{obj.role}' to be revoked for {obj.principal}")

    return DeleteResponse(id=obj.id)
