# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, status
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.api.response_policy import PolicyRoutes
from nemo_helix_plugin.auth.access import AuthContextResponsePolicy
from nemo_helix_plugin.entities import CLIENT_ERRORS
from nemo_helix_plugin.models.backends import GenericHTTPBackendConfig, ModelProviderBackendConfig
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nhx.common.api.common import ErrorResponse, Page
from nhx.common.api.parsed_filter import ParsedFilter, make_filter_dep
from nhx.common.api.utils import generate_openapi_extra_params
from nhx.common.auth import AuthClient, AuthContext, get_auth_client
from nhx.common.config import get_auth_config
from nhx.common.entities.client import EntityConflictError, EntityNotFoundError, EntityValidationError
from nhx.common.entities.constants import MAX_LENGTH_255, REGEX_WORD_CHARACTER_DOT_DASH
from nhx.core.models.api.dependencies import get_model_provider_service, get_secrets_client
from nhx.core.models.api.permissions import check_deployment_access, check_secret_access
from nhx.core.models.api.service.model_provider_service import (
    ModelProviderConnectionError,
    ModelProviderService,
    ModelProviderValidationError,
)
from nhx.core.models.constants import RESOURCE_LOOKUP_NAME_PATTERN
from nhx.core.models.schemas import (
    CreateModelProviderRequest,
    DeleteModelProviderRequest,
    GetModelProviderRequest,
    ModelProvider,
    ModelProviderFilter,
    ModelProviderSort,
    PatchModelProviderRequest,
    UpdateModelProviderStatusRequest,
    UpsertModelProviderRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter()
provider_policy = AuthContextResponsePolicy(dto_type=ModelProvider, field="auth_context")
provider_routes = PolicyRoutes(router, provider_policy, auth_dependency=get_auth_client)


@provider_routes.get(
    "/v2/workspaces/{workspace}/providers",
    summary="List ModelProviders By Workspace",
    response_description="Return model providers for a workspace",
    status_code=status.HTTP_200_OK,
    response_model_exclude_none=True,
    openapi_extra=generate_openapi_extra_params(
        filter_schema=ModelProviderFilter,
        filter_description=(
            "Filter model providers by workspace, project, status, model_deployment_id, "
            "name, description, host_url, created_at, and updated_at."
        ),
    ),
)
async def list_providers(
    workspace: Annotated[str, Path(pattern=RESOURCE_LOOKUP_NAME_PATTERN, max_length=MAX_LENGTH_255)],
    page_params: PageParams = Depends(make_page_dep()),
    sort: ModelProviderSort = Query(
        default=ModelProviderSort.CREATED_AT_ASC,
        description="The field to sort by. To sort in decreasing order, use `-` in front of the field name.",
    ),
    parsed_filter: ParsedFilter = Depends(make_filter_dep(ModelProviderFilter)),
    service: ModelProviderService = Depends(get_model_provider_service),
) -> Page[ModelProvider]:
    """
    List model providers for a specific workspace.
    """
    # Canonical workspace names may contain +/@ even when no provider DTO exists in an empty page.
    # Extract workspace — inject from path param if not in filter
    filter_workspace = parsed_filter.remove("workspace") or workspace
    try:
        result = await service.list_model_providers(
            workspace=filter_workspace,
            page=page_params.page,
            page_size=page_params.page_size,
            sort=sort,
            filter_operation=parsed_filter.operation,
        )
        return result
    except CLIENT_ERRORS:
        raise
    except Exception as e:
        logger.exception(f"Failed to list model providers for workspace {workspace}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@provider_routes.post(
    "/v2/workspaces/{workspace}/providers",
    summary="Create ModelProvider",
    response_description="Create a new model provider",
    status_code=status.HTTP_201_CREATED,
)
async def create_provider(
    workspace: Annotated[str, Path(pattern=REGEX_WORD_CHARACTER_DOT_DASH, max_length=MAX_LENGTH_255)],
    request: Annotated[
        CreateModelProviderRequest,
        Body(
            openapi_examples={
                "provider": {
                    "summary": "NVIDIA API provider (create the API-key secret first)",
                    "value": {
                        "name": "my-provider",
                        "host_url": "https://integrate.api.nvidia.com/v1",
                        "api_key_secret_name": "my-provider-api-key",
                    },
                }
            }
        ),
    ],
    service: ModelProviderService = Depends(get_model_provider_service),
    auth_client: AuthClient = Depends(get_auth_client),
    secrets: AsyncSecretsClient = Depends(get_secrets_client),
) -> ModelProvider:
    """
    Create a new model provider.

    The NVIDIA API example requires the named API-key secret to exist first.
    """
    logger.info(f"Creating model provider: {workspace}/{request.name}")
    auth_context = AuthContext.from_principal(auth_client.principal)

    try:
        if request.model_deployment_uid and get_auth_config().enabled:
            principal = auth_client.principal
            if principal.id != "service:models" or principal.caller_kind != "service_principal":
                raise PermissionError("Only the Models controller can set the deployment UID")
        connection = request.connection_config
        secret_name = connection.api_key_secret_name if isinstance(connection, GenericHTTPBackendConfig) else None
        if secret_name:
            await check_secret_access(secrets, secret_name, workspace)
        if request.model_deployment_id:
            await check_deployment_access(auth_client, request.model_deployment_id, workspace)
        provider = await service.create_model_provider(request, workspace, auth_context=auth_context)
        return provider
    except EntityValidationError as e:
        logger.warning(f"Entity store validation error during model provider creation: {e}")
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(e),
        )
    except ModelProviderValidationError as e:
        logger.warning(f"Model provider validation failed: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except PermissionError as e:
        logger.warning(f"Permission denied during model provider creation: {e}")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        if "already exists" in str(e).lower():
            logger.warning(f"Model provider already exists: {workspace}/{request.name}")
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Model provider with workspace '{workspace}' and name '{request.name}' already exists",
            )
        logger.warning(f"Model provider creation validation error: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except CLIENT_ERRORS:
        raise
    except Exception as e:
        logger.exception("Failed to create model provider")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@provider_routes.put(
    "/v2/workspaces/{workspace}/providers/{name}",
    summary="Upsert ModelProvider",
    response_description="Create or update a model provider",
    status_code=status.HTTP_200_OK,
)
async def upsert_provider(
    workspace: Annotated[str, Path(pattern=REGEX_WORD_CHARACTER_DOT_DASH, max_length=MAX_LENGTH_255)],
    name: str,
    request: Annotated[
        UpsertModelProviderRequest,
        Body(
            description="The complete provider configuration. The example needs its API key secret to exist first.",
            openapi_examples={
                "provider": {
                    "value": {
                        "host_url": "https://integrate.api.nvidia.com/v1",
                        "api_key_secret_name": "my-provider-api-key",
                        "description": "NVIDIA API provider",
                    }
                }
            },
        ),
    ],
    service: ModelProviderService = Depends(get_model_provider_service),
    auth_client: AuthClient = Depends(get_auth_client),
    secrets: AsyncSecretsClient = Depends(get_secrets_client),
) -> ModelProvider:
    """
    Create or replace a model provider.

    PUT replaces the whole configuration. Settings you leave out, including the API key secret,
    go back to their defaults, so send everything you want to keep. Only calls_back_as_caller and
    status keep their current value when left out. To change only some settings, use PATCH.

    Send an HTTP connection in backend_config. The older top-level fields (host_url,
    api_key_secret_name and auth_header_format) still work. If you send both, they must match,
    otherwise the request fails with 422.

    Changing the connection resets the status to CREATED, so the provider is checked again.
    """
    logger.debug(f"Upserting model provider: {workspace}/{name}")
    auth_context = AuthContext.from_principal(auth_client.principal)

    async def authorize_connection(connection: ModelProviderBackendConfig) -> None:
        if isinstance(connection, GenericHTTPBackendConfig) and connection.api_key_secret_name:
            await check_secret_access(secrets, connection.api_key_secret_name, workspace)

    try:
        if request.model_deployment_id:
            await check_deployment_access(auth_client, request.model_deployment_id, workspace)
        provider = await service.upsert_model_provider(
            workspace, name, request, auth_context=auth_context, authorize_connection=authorize_connection
        )
        return provider
    except ModelProviderConnectionError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)) from e
    except EntityValidationError as e:
        logger.warning(f"Entity store validation error during model provider upsert: {e}")
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(e),
        )
    except ModelProviderValidationError as e:
        logger.warning(f"Model provider validation failed: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except PermissionError as e:
        logger.warning(f"Permission denied during model provider upsert: {e}")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        logger.warning(f"Model provider upsert validation error: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except CLIENT_ERRORS:
        raise
    except Exception as e:
        logger.exception("Failed to upsert model provider")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@provider_routes.get(
    "/v2/workspaces/{workspace}/providers/by-id/{provider_id}",
    summary="Get ModelProvider by ID",
)
async def get_provider_by_id(
    workspace: Annotated[str, Path(pattern=REGEX_WORD_CHARACTER_DOT_DASH, max_length=MAX_LENGTH_255)],
    provider_id: Annotated[str, Path(min_length=1, max_length=MAX_LENGTH_255)],
    service: ModelProviderService = Depends(get_model_provider_service),
) -> ModelProvider:
    try:
        return await service.get_model_provider_by_id(workspace, provider_id)
    except EntityNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete(
    "/v2/workspaces/{workspace}/providers/by-id/{provider_id}",
    summary="Delete ModelProvider by ID",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_provider_by_id(
    workspace: Annotated[str, Path(pattern=REGEX_WORD_CHARACTER_DOT_DASH, max_length=MAX_LENGTH_255)],
    provider_id: Annotated[str, Path(min_length=1, max_length=MAX_LENGTH_255)],
    expected_db_version: Annotated[int, Query(ge=1, description="Revision observed when reading the provider.")],
    service: ModelProviderService = Depends(get_model_provider_service),
) -> None:
    try:
        await service.delete_model_provider_by_id(workspace, provider_id, expected_db_version)
    except EntityNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except EntityConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@provider_routes.patch(
    "/v2/workspaces/{workspace}/providers/by-id/{provider_id}",
    summary="Patch ModelProvider",
    response_description="Update only supplied fields of an existing model provider",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Provider not found"}, 409: {"description": "Concurrent provider update"}},
)
async def patch_provider(
    workspace: Annotated[str, Path(pattern=REGEX_WORD_CHARACTER_DOT_DASH, max_length=MAX_LENGTH_255)],
    provider_id: Annotated[str, Path(min_length=1, max_length=MAX_LENGTH_255)],
    expected_db_version: Annotated[int, Query(ge=1, description="Revision observed when reading the provider.")],
    request: PatchModelProviderRequest,
    service: ModelProviderService = Depends(get_model_provider_service),
    auth_client: AuthClient = Depends(get_auth_client),
    secrets: AsyncSecretsClient = Depends(get_secrets_client),
) -> ModelProvider:
    """
    Change only the settings you send on an existing model provider.

    Settings you leave out keep their value, and null clears a setting that can be empty.
    backend_config, and model_discovery inside it, are merged with the stored settings. To change
    any other list or object, send its complete new value. To change backend_type, send a complete
    backend_config for the new type; nothing is carried over from the old connection.

    If the provider will still use an API key secret after the change, you need access to that
    secret, even if the request does not mention it.

    Changing the connection resets the status to CREATED, so the provider is checked again.
    """
    auth_context = AuthContext.from_principal(auth_client.principal)

    async def authorize_connection(connection: ModelProviderBackendConfig) -> None:
        if isinstance(connection, GenericHTTPBackendConfig) and connection.api_key_secret_name:
            await check_secret_access(secrets, connection.api_key_secret_name, workspace)

    try:
        if request.model_deployment_id:
            await check_deployment_access(auth_client, request.model_deployment_id, workspace)
        return await service.patch_model_provider(
            workspace,
            provider_id,
            request,
            expected_db_version=expected_db_version,
            auth_context=auth_context,
            authorize_connection=authorize_connection,
        )
    except (ModelProviderConnectionError, EntityValidationError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ModelProviderValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except CLIENT_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Failed to patch model provider")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc


@provider_routes.put(
    "/v2/workspaces/{workspace}/providers/{name}/status",
    summary="Update ModelProvider Status Fields",
    response_description="Update status-related fields of a model provider",
    status_code=status.HTTP_200_OK,
)
async def update_provider_status(
    workspace: Annotated[str, Path(pattern=REGEX_WORD_CHARACTER_DOT_DASH, max_length=MAX_LENGTH_255)],
    name: str,
    request: UpdateModelProviderStatusRequest,
    service: ModelProviderService = Depends(get_model_provider_service),
) -> ModelProvider:
    """
    Update status-related fields of a model provider.

    This endpoint supports partial updates for fields managed by Models Controller:
    - model_deployment_id
    - served_models
    - status
    - status_message

    If status is provided without status_message, status_message will be set to empty string.
    """
    logger.debug(f"Updating model provider status fields: {workspace}/{name}")

    try:
        provider = await service.update_model_provider_status(workspace, name, request)
        if not provider:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model provider {workspace}/{name} not found",
            )
        return provider
    except EntityValidationError as e:
        logger.warning(f"Entity store validation error during model provider status update: {e}")
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(e),
        )
    except HTTPException:
        raise
    except CLIENT_ERRORS:
        raise
    except Exception as e:
        logger.exception("Failed to update model provider status fields")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@provider_routes.get(
    "/v2/workspaces/{workspace}/providers/{name}",
    summary="Get ModelProvider",
    responses={404: {"model": ErrorResponse, "description": "Model provider not found"}},
    response_description="Return model provider details",
    status_code=status.HTTP_200_OK,
)
async def get_provider(
    workspace: Annotated[str, Path(pattern=REGEX_WORD_CHARACTER_DOT_DASH, max_length=MAX_LENGTH_255)],
    name: Annotated[str, Path(pattern=RESOURCE_LOOKUP_NAME_PATTERN, max_length=MAX_LENGTH_255)],
    service: ModelProviderService = Depends(get_model_provider_service),
) -> ModelProvider:
    """
    Get a model provider by workspace and name.
    """
    logger.debug(f"Getting model provider: {workspace}/{name}")

    try:
        request = GetModelProviderRequest(workspace=workspace, name=name)
        provider = await service.get_model_provider(request)

        if not provider:
            logger.warning(f"Model provider not found: {workspace}/{name}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model provider not found: {workspace}/{name}",
            )

        return provider
    except HTTPException:
        raise
    except CLIENT_ERRORS:
        raise
    except Exception as e:
        logger.exception(f"Failed to get model provider {workspace}/{name}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.delete(
    "/v2/workspaces/{workspace}/providers/{name}",
    responses={404: {"model": ErrorResponse, "description": "Model provider not found"}},
    summary="Delete ModelProvider",
    response_description="Delete a model provider",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_provider(
    workspace: Annotated[str, Path(pattern=REGEX_WORD_CHARACTER_DOT_DASH, max_length=MAX_LENGTH_255)],
    name: Annotated[str, Path(pattern=RESOURCE_LOOKUP_NAME_PATTERN, max_length=MAX_LENGTH_255)],
    service: ModelProviderService = Depends(get_model_provider_service),
):
    """
    Delete a model provider by workspace and name.
    """
    logger.info(f"Deleting model provider: {workspace}/{name}")

    try:
        request = DeleteModelProviderRequest(workspace=workspace, name=name)
        deleted = await service.delete_model_provider(request)

        if not deleted:
            logger.warning(f"Model provider not found for deletion: {workspace}/{name}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model provider not found: {workspace}/{name}",
            )

        return None
    except HTTPException:
        raise
    except EntityConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Concurrent modification - please retry."
        ) from e
    except CLIENT_ERRORS:
        raise
    except Exception as e:
        logger.exception(f"Failed to delete model provider {workspace}/{name}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))
