# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.auth import current_auth_context, platform_auth_enabled
from nemo_helix_plugin.client.errors import NemoClientError
from nemo_helix_plugin.entities import CLIENT_ERRORS
from nemo_helix_plugin.entities.types import EntityWriteValidationErrorResponse
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.jobs.api_factory import (
    ContainerSpec,
    CPUExecutionProviderSpec,
    EnvironmentVariable,
    HelixJobSpec,
    HelixJobStep,
    ResourcesLimitsSpec,
    ResourcesRequestsSpec,
    ResourcesSpec,
)
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.image import get_qualified_image
from nemo_helix_plugin.jobs.spec import HelixJobSpec as HelixJobSpecModel
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest
from nemo_helix_plugin.models.types import UpdateModelMetadataRequest
from nhx.common.api.common import ErrorResponse, Page, PaginationData
from nhx.common.api.parsed_filter import ParsedFilter, make_filter_dep
from nhx.common.api.utils import generate_openapi_extra_params
from nhx.common.auth import AuthClient, Principal, get_auth_client
from nhx.common.auth.target import workspace_scoped_access
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.entities import ALL_WORKSPACES
from nhx.common.entities.client import EntityConflictError, EntityNotFoundError, EntityValidationError
from nhx.core.models.api.dependencies import (
    get_adapter_entity_service,
    get_files_client,
    get_metadata_resolver,
    get_model_entity_service,
)
from nhx.core.models.api.permissions import check_fileset_access
from nhx.core.models.api.service.adapter_entity_service import AdapterEntityService
from nhx.core.models.api.service.model_entity_service import (
    FilesetValidationError,
    InvalidFilterError,
    ModelEntityService,
    _has_tool_call_plugin,
    _model_to_model_entity,
    fileset_has_tool_call_plugin,
    is_trusted_repo_id,
    validate_tool_call_plugin_allowed,
)
from nhx.core.models.config import config as models_config
from nhx.core.models.entities import Model
from nhx.core.models.metadata.controller import (
    MetadataLookupResponse,
    ModelMetadataController,
)
from nhx.core.models.schemas import (
    Adapter,
    CreateModelAdapterRequest,
    CreateModelEntityRequest,
    ModelEntity,
    ModelEntityFilter,
    ModelEntitySortField,
    UpdateAdapterRequest,
    UpdateModelEntityRequest,
)
from nhx.core.models.tasks.model_spec.schemas import (
    DEFAULT_TASK_STORAGE_PATH,
    EPHEMERAL_TASK_STORAGE_PATH_ENVVAR,
    ModelSpecTaskConfig,
)

logger = logging.getLogger(__name__)

router = APIRouter()

_ENTITY_WRITE_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    422: {
        "description": "Request validation error, or a referenced resource such as the workspace does not exist",
        "model": EntityWriteValidationErrorResponse,
    },
}


async def _check_tool_call_plugin_permission(
    request,
    auth_client: AuthClient,
    workspace: str,
    fileset=None,
) -> None:
    """Enforce the tool_call_plugin permission gate for a model create/update.

    Checks two sources for tool_call_plugin usage:
    1. The request body itself (spec.tool_call_config.tool_call_plugin or
       model_spec.tool_call_config.tool_call_plugin).
    2. The already-retrieved fileset's metadata
       (metadata.model.tool_calling.tool_call_plugin), if provided.

    If either source specifies a plugin, validates that the platform-level flag
    is enabled and the caller holds the models.tool-call-plugin.set permission.
    Raises PermissionError on failure.
    """
    needs_perm = _has_tool_call_plugin(request)
    if not needs_perm and fileset is not None:
        needs_perm = fileset_has_tool_call_plugin(fileset)

    if needs_perm:
        await validate_tool_call_plugin_allowed(auth_client, workspace)


@router.post(
    "/v2/workspaces/{workspace}/models",
    responses=_ENTITY_WRITE_ERROR_RESPONSES,
    summary="Create Model",
    response_description="Create a new model entity",
    status_code=status.HTTP_201_CREATED,
    response_model=ModelEntity,
)
async def create_model(
    workspace: str,
    model_input: CreateModelEntityRequest,
    service: ModelEntityService = Depends(get_model_entity_service),
    files: AsyncFilesClient = Depends(get_files_client),
    auth_client: AuthClient = Depends(get_auth_client),
) -> ModelEntity:
    """
    Create a new model entity.

    This endpoint creates a new Model Entity in the Models service database.
    The Model Entity will be registered for use within the platform.
    """
    logger.debug(f"Creating model entity: {workspace}/{model_input.name}")

    try:
        fs = None
        if model_input.fileset:
            fs = await check_fileset_access(files, model_input.fileset, workspace)

        await _check_tool_call_plugin_permission(model_input, auth_client, workspace, fileset=fs)

        model_input.trust_remote_code = await set_trust_remote_code(
            files,
            model_input.trust_remote_code,
            model_input.fileset,
            auth_client,
            workspace,
        )

        # Create the model using service
        created_model = await service.create_model_entity(model_input, workspace)

    except PermissionError as e:
        logger.warning(f"Permission denied during model creation: {e}")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except FilesetValidationError as e:
        logger.warning(f"Fileset validation error: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except EntityValidationError as e:
        # Re-raised so the shared handler returns the 422 with the entity store's
        # ``code`` intact (for example workspace_not_found).
        logger.warning(f"Entity store validation error during model creation: {e}")
        raise
    except ValueError as e:
        if "already exists" in str(e).lower():
            logger.warning(f"Model already exists: {workspace}/{model_input.name}")
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Model with workspace '{workspace}' and name '{model_input.name}' already exists",
            )
        logger.warning(f"Model creation validation error: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except CLIENT_ERRORS:
        raise
    except Exception as e:
        logger.exception(f"Failed to create model entity - {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create model entity")

    # add job creation here for checkpoint metadata
    if created_model.fileset:
        await start_update_model_spec_job(created_model)
    return created_model


async def _with_models_list(auth_client: AuthClient, workspaces: list[str]) -> list[str]:
    if auth_client.principal.on_behalf_of:
        permitted = await auth_client.filter_workspaces(set(workspaces), actor=[], subject=["models.list"])
    else:
        permitted = await auth_client.filter_workspaces(set(workspaces), actor=["models.list"])
    return [workspace for workspace in workspaces if workspace in permitted]


@router.get(
    "/v2/workspaces/{workspace}/models",
    summary="List Models",
    response_description="Return a list of models",
    status_code=status.HTTP_200_OK,
    response_model=Page[ModelEntity],
    response_model_exclude_none=True,
    dependencies=[workspace_scoped_access()],
    openapi_extra=generate_openapi_extra_params(
        filter_schema=ModelEntityFilter,
        filter_description=(
            "Filter models by name, project, workspace, base_model, adapters, "
            "finetuning_type, prompt, lora_enabled, family, model_providers, description, "
            "metadata fields (display_name, capabilities, input_modalities, output_modalities, "
            "context_length, max_output_tokens, parameter_count), created_at, and updated_at."
        ),
    ),
)
async def list_models(
    workspace: str,
    page_params: PageParams = Depends(make_page_dep()),
    sort: ModelEntitySortField = Query(
        default="created_at",
        description="The field to sort by. To sort in decreasing order, use `-` in front of the field name.",
    ),
    parsed_filter: ParsedFilter = Depends(make_filter_dep(ModelEntityFilter)),
    verbose: bool = Query(
        default=False,
        description="Whether to include full spec details",
    ),
    workspaces: str | None = Query(
        default=None,
        description=(
            f"With workspace '{ALL_WORKSPACES}', list only these comma-separated workspaces, in order of precedence. "
            "Workspaces without `models.list` are left out."
        ),
        examples=["my-workspace,default"],
    ),
    distinct_on: Literal["name"] | None = Query(
        default=None,
        description=(
            "Return one model per name, from the earliest of `workspaces` that has a match. "
            "Requires `workspaces`. Filters apply before deduplication."
        ),
    ),
    service: ModelEntityService = Depends(get_model_entity_service),
    auth_client: AuthClient = Depends(get_auth_client),
) -> Page[ModelEntity]:
    """
    List Models endpoint with filtering, pagination, and sorting.

    Supports filter parameters for various criteria (including peft, custom fields),
    pagination (page, page_size), sorting, and workspace filtering via query parameter.
    """
    try:
        # Extract workspace — inject from path param if not in filter
        filter_workspace = parsed_filter.remove("workspace") or workspace
        workspace_only = auth_client.scoped_workspace_id() is not None
        if workspace_only and filter_workspace != workspace:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access key workspace restriction")
        if workspace_only and parsed_filter.has("adapters"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Workspace-restricted keys cannot filter on adapter relationships",
            )
        listed = workspaces.split(",") if workspaces is not None else None
        if distinct_on is not None and listed is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="distinct_on requires workspaces")
        if listed is not None:
            if workspace != ALL_WORKSPACES or filter_workspace != workspace or ALL_WORKSPACES in listed:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"workspaces only applies when listing all workspaces ('{ALL_WORKSPACES}'), "
                        "without filter[workspace]"
                    ),
                )
            listed = await _with_models_list(auth_client, listed)
            if not listed:
                return Page(
                    data=[],
                    pagination=PaginationData(
                        page=page_params.page,
                        page_size=page_params.page_size,
                        current_page_size=0,
                        total_pages=0,
                        total_results=0,
                    ),
                    sort=sort,
                )

        result = await service.list_model_entities(
            workspace=filter_workspace,
            parsed_filter=parsed_filter,
            page=page_params.page,
            page_size=page_params.page_size,
            sort=sort,
            verbose=verbose,
            workspace_only=workspace_only,
            workspaces=listed,
            distinct_on=distinct_on,
        )

        return result

    except HTTPException:
        raise
    except InvalidFilterError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except CLIENT_ERRORS:
        raise
    except Exception:
        logger.exception("Failed to list model entities")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to list model entities")


@router.get(
    "/v2/workspaces/{workspace}/models/{name}",
    dependencies=[workspace_scoped_access()],
    summary="Get Model by Workspace and Name",
    response_description="Return model details",
    responses={404: {"model": ErrorResponse, "description": "Model not found"}},
    status_code=status.HTTP_200_OK,
    response_model=ModelEntity,
)
async def get_model(
    workspace: str,
    name: str,
    verbose: bool = Query(
        default=False,
        description="Whether to include full spec details",
    ),
    service: ModelEntityService = Depends(get_model_entity_service),
    auth_client: AuthClient = Depends(get_auth_client),
) -> ModelEntity:
    """
    Get Model by Workspace and Name.

    Returns the details of a specific model entity identified by its workspace and name.
    """
    model_name = name
    logger.debug(f"Getting model entity: {workspace}/{model_name}")

    try:
        model_entity = await service.get_model_entity(
            workspace, model_name, verbose=verbose, workspace_only=auth_client.scoped_workspace_id() is not None
        )

        if model_entity is None:
            logger.debug(f"Model not found: {workspace}/{model_name}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model with workspace '{workspace}' and name '{model_name}' not found",
            )

    except HTTPException:
        raise
    except CLIENT_ERRORS:
        raise
    except Exception as e:
        logger.exception(f"Failed to get model entity - {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to get model entity")

    return model_entity


def _model_spec_job_on_behalf_of() -> Principal | None:
    """The principal the model-spec Job should run on behalf of.

    The Job carries the identity of whoever triggered the model write rather than the
    ``models`` service itself, so that under workload token exchange its exchanged token
    is scoped to that requester's permissions instead of the service's own, matching how
    other services submit work on behalf of their caller.

    Returns the full request principal (not just its id) so the delegated identity carries
    the requester's groups, email, and aliases; ``delegated_principal_headers`` resolves
    its ``effective_principal`` — the on-behalf-of user when the caller is itself delegated,
    otherwise the caller. Dropping the groups would make a fileset read that depends on
    group membership fail where the requester's own read succeeds.

    Returns ``None`` when platform auth is disabled (trusted-header/dev mode, where there
    is no exchange and no principal to carry).
    """
    if not platform_auth_enabled():
        return None
    context = current_auth_context()
    if context is None:
        return None
    # Mirror of ``AuthContext.to_principal`` with the concrete ``Principal`` return type the
    # client factory expects, carrying both the actor's and the on-behalf-of identity so
    # ``delegated_principal_headers`` can resolve the effective requester with their groups.
    return Principal(
        id=context.principal_id,
        account_id=context.principal_account_id,
        email=context.principal_email,
        groups=context.principal_groups,
        authz_aliases=context.principal_authz_aliases,
        on_behalf_of=context.principal_on_behalf_of,
        on_behalf_of_groups=context.principal_on_behalf_of_groups,
        on_behalf_of_email=context.principal_on_behalf_of_email,
        on_behalf_of_account_id=context.principal_on_behalf_of_account_id,
        on_behalf_of_authz_aliases=context.principal_on_behalf_of_authz_aliases,
    )


async def start_update_model_spec_job(model_entity: ModelEntity):
    client = get_async_nemo_client(as_service="models", internal=True, on_behalf_of=_model_spec_job_on_behalf_of())
    model_spec_task_config = ModelSpecTaskConfig(workspace=model_entity.workspace, name=model_entity.name)
    task_spec = HelixJobSpec(
        steps=[
            # Step 1: Download model and dataset files from Files service
            HelixJobStep(
                name="model-spec-analysis",
                executor=CPUExecutionProviderSpec(
                    provider="cpu",
                    # Customizer uses the ``gpu`` profile for both CPU preparation
                    # and GPU training steps. The provider selects CPU resources here.
                    profile="gpu",
                    container=ContainerSpec(
                        image=get_qualified_image("nhx-customizer-tasks"),
                        entrypoint=["/opt/venv/bin/python"],
                        command=["-m", "nhx.core.models.tasks.model_spec"],
                    ),
                    resources=ResourcesSpec(
                        requests=ResourcesRequestsSpec(
                            cpu="1",
                            memory="8Gi",
                        ),
                        limits=ResourcesLimitsSpec(
                            cpu="4",
                            memory="32Gi",
                        ),
                    ),
                ),
                environment=[
                    EnvironmentVariable(
                        name=EPHEMERAL_TASK_STORAGE_PATH_ENVVAR,
                        value=DEFAULT_TASK_STORAGE_PATH,
                    ),
                    EnvironmentVariable(
                        name="GPU_MEM_GB",
                        value=str(models_config.parallelism.gpu_memory_gb_default),
                    ),
                ],
                config=model_spec_task_config.model_dump(mode="json"),
            ),
        ]
    )
    try:
        jobs = AsyncJobsClient.from_client(client)
        job_resp = (
            await jobs.create_job(
                workspace=model_entity.workspace,
                body=CreateHelixJobRequest(
                    source="models-system",
                    # ``task_spec`` is built from the api_factory ``*Param`` TypedDict
                    # aliases; validate it into the plugin pydantic
                    # ``HelixJobSpec`` the request model expects.
                    platform_spec=HelixJobSpecModel.model_validate(task_spec),
                    spec={},
                    description=f"Model Spec Analyzer for model {model_entity.workspace}/{model_entity.name}",
                    ownership=model_entity.ownership,
                    project=model_entity.project,
                ),
            )
        ).data()
        logger.info("Job Created - %s", job_resp.name)
    except NemoClientError as err:
        logger.warning(f"Failed to create model spec job. {err}")
    finally:
        await client.close()


@router.post(
    "/v2/workspaces/{workspace}/models/{model_id}/metadata/lookup",
    include_in_schema=False,
)
async def lookup_model_metadata(
    workspace: str,
    model_id: str,
    service: ModelEntityService = Depends(get_model_entity_service),
    resolver: ModelMetadataController = Depends(get_metadata_resolver),
) -> MetadataLookupResponse:
    """Fetch metadata through the Models service without returning provider credentials."""
    model = await service.get_model_by_id(workspace, model_id)
    result = await resolver.lookup_registered_model(_model_to_model_entity(model, verbose=False))
    return MetadataLookupResponse(metadata=result.metadata, provider_failed=result.failure is not None)


@router.patch(
    "/v2/workspaces/{workspace}/models/{name}",
    responses={
        **_ENTITY_WRITE_ERROR_RESPONSES,
        404: {"model": ErrorResponse, "description": "Model not found"},
    },
    summary="Update Model",
    response_description="Update model metadata",
    status_code=status.HTTP_200_OK,
    response_model=ModelEntity,
)
async def update_model(
    workspace: str,
    name: str,
    model_update: UpdateModelEntityRequest,
    verbose: bool = Query(
        default=False,
        description="Whether to include full spec details",
    ),
    service: ModelEntityService = Depends(get_model_entity_service),
    files: AsyncFilesClient = Depends(get_files_client),
    auth_client: AuthClient = Depends(get_auth_client),
) -> ModelEntity:
    """
    Update Model metadata.

    Updates the metadata of an existing model entity. If the request body has an empty field,
    the old value is kept.
    """
    model_name = name
    logger.info(f"Updating model entity: {workspace}/{model_name}")

    try:
        # Get existing model
        model: Model = await service.entity_client.get(Model, workspace=workspace, name=name)
    except EntityNotFoundError:
        logger.warning(f"Model entity not found for update: {workspace}/{name}")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Model with workspace '{workspace}' and name '{model_name}' not found",
        )

    try:
        fs = None
        if model_update.fileset:
            fs = await check_fileset_access(files, model_update.fileset, workspace)

        await _check_tool_call_plugin_permission(model_update, auth_client, workspace, fileset=fs)

        if model_update.trust_remote_code or model_update.fileset:
            model_update.trust_remote_code = await set_trust_remote_code(
                files,
                model_update.trust_remote_code or model.trust_remote_code,
                model_update.fileset or model.fileset,
                auth_client,
                workspace,
            )
        # Update the model using service
        model_entity = await service.get_model_entity(workspace, model_name, verbose=False)

        if model_entity is None:
            logger.warning(f"Model not found: {workspace}/{model_name}")

        original_fileset = model_entity.fileset

        updated_model = await service.update_model_entity(model, workspace, model_name, model_update, verbose=verbose)

        if updated_model is None:
            logger.warning(f"Model not found for update: {workspace}/{model_name}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model with workspace '{workspace}' and name '{model_name}' not found",
            )
    except EntityValidationError as e:
        # Re-raised so the shared handler returns the 422 with the entity store's
        # ``code`` intact (for example workspace_not_found).
        logger.warning(f"Entity store validation error during model update: {e}")
        raise
    except PermissionError as e:
        logger.warning(f"Permission denied during model update: {e}")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except FilesetValidationError as e:
        logger.warning(f"Fileset validation error: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except ValueError as e:
        logger.warning(f"Model update validation error: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except HTTPException:
        raise
    except CLIENT_ERRORS:
        raise
    except Exception as e:
        logger.exception(f"Failed to update model entity - {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to update model entity")

    if updated_model.fileset and (updated_model.fileset != original_fileset or not updated_model.spec):
        await start_update_model_spec_job(updated_model)

    return updated_model


@router.get(
    "/v2/workspaces/{workspace}/models/{model_id}/metadata",
    include_in_schema=False,
    response_model_include={
        "id": True,
        "workspace": True,
        "name": True,
        "db_version": True,
        "model_providers": True,
        "metadata": True,
        "api_endpoint": {"model_id"},
    },
)
async def get_model_metadata_snapshot(
    workspace: str,
    model_id: str,
    service: ModelEntityService = Depends(get_model_entity_service),
) -> Model:
    return await service.get_model_by_id(workspace, model_id)


@router.patch(
    "/v2/workspaces/{workspace}/models/{model_id}/metadata",
    status_code=status.HTTP_204_NO_CONTENT,
    include_in_schema=False,
)
async def update_model_metadata(
    workspace: str,
    model_id: str,
    request: UpdateModelMetadataRequest,
    service: ModelEntityService = Depends(get_model_entity_service),
) -> None:
    await service.update_model_metadata(workspace, model_id, request)


@router.delete(
    "/v2/workspaces/{workspace}/models/{name}",
    responses={404: {"model": ErrorResponse, "description": "Model not found"}},
    summary="Delete Model",
    response_description="Delete model entity",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_model(
    workspace: str,
    name: str,
    service: ModelEntityService = Depends(get_model_entity_service),
):
    """
    Delete Model entity.

    Permanently deletes a model entity from the platform.
    """
    model_name = name
    logger.info(f"Deleting model entity: {workspace}/{model_name}")

    try:
        # Delete the model using service
        deleted = await service.delete_model_entity(workspace, model_name)

        if not deleted:
            logger.warning(f"Model not found for deletion: {workspace}/{model_name}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model with workspace '{workspace}' and name '{model_name}' not found",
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
    except Exception:
        logger.exception("Failed to delete model entity")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to delete model entity")


@router.post(
    "/v2/workspaces/{workspace}/models/{model_name}/adapters",
    responses=_ENTITY_WRITE_ERROR_RESPONSES,
    summary="Add Model Adapter",
    response_description="Register a new adapter to the model",
    status_code=status.HTTP_201_CREATED,
    response_model=Adapter,
)
async def create_model_adapter(
    workspace: str,
    model_name: str,
    adapter_create: CreateModelAdapterRequest,
    adapter_service: AdapterEntityService = Depends(get_adapter_entity_service),
    files: AsyncFilesClient = Depends(get_files_client),
) -> Adapter:
    """
    Adds an Adapter to the Model
    """
    logger.info(f"Creating model adapter entity: {workspace}/{model_name}")

    try:
        await check_fileset_access(files, adapter_create.fileset, workspace)
        # create the adapter using service
        created_adapter = await adapter_service.create_adapter(
            workspace,
            adapter_create,
            base_model=model_name,
        )

        if created_adapter is None:
            logger.warning(f"Model not found for update: {workspace}/{model_name}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model with workspace '{workspace}' and name '{model_name}' not found",
            )
    except EntityValidationError as e:
        # Re-raised so the shared handler returns the 422 with the entity store's
        # ``code`` intact (for example workspace_not_found).
        logger.warning(f"Entity store validation error during adapter creation: {e}")
        raise
    except PermissionError as e:
        logger.warning(f"Permission denied during adapter creation: {e}")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except FilesetValidationError as e:
        logger.warning(f"Fileset validation error: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except ValueError as err:
        if "already exists" in str(err).lower():
            logger.warning(f"Model adapter exists: {workspace}/{model_name}/{adapter_create.name} - {err}")
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Model adapter already exists: {workspace}/{model_name}/{adapter_create.name}",
            )
        logger.warning(f"Model adapter creation validation error: {err}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err))
    except HTTPException:
        raise
    except CLIENT_ERRORS:
        raise
    except Exception as e:
        logger.exception(f"Failed to create model adapter - {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create model adapter")

    return created_adapter


@router.delete(
    "/v2/workspaces/{workspace}/models/{model_name}/adapters/{adapter}",
    summary="Delete Model Adapter",
    response_description="Delete model adapter by name",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_model_adapter(
    workspace: str,
    model_name: str,
    adapter: str,
    adapter_service: AdapterEntityService = Depends(get_adapter_entity_service),
):
    """
    Delete Adapter from Model entity.

    Permanently deletes an adapter from a model entity, if it was deployed, it will be cleaned up automatically.
    """
    logger.info(f"Deleting model adapter: {workspace}/{model_name}/{adapter}")

    try:
        # Delete the model using service
        deleted = await adapter_service.delete_adapter(workspace, model_name, adapter)

        if deleted == -1:
            logger.warning(f"Model not found for adapter deletion: {workspace}/{model_name}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model with workspace '{workspace}' and model name '{model_name}' not found",
            )

        if deleted == -2:
            logger.warning(f"Adapter not found for deletion: {workspace}/{model_name}/{adapter}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Adapter {adapter} with workspace '{workspace}' and model name '{model_name}' not found",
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
        logger.exception(f"Failed to delete model entity - {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to delete model entity")


@router.patch(
    "/v2/workspaces/{workspace}/models/{model_name}/adapters/{adapter}",
    responses=_ENTITY_WRITE_ERROR_RESPONSES,
    summary="Update Adapter",
    response_description="Update adapter metadata",
    status_code=status.HTTP_200_OK,
    response_model=Adapter,
)
async def update_model_adapter(
    workspace: str,
    model_name: str,
    adapter: str,
    adapter_update: UpdateAdapterRequest,
    adapter_service: AdapterEntityService = Depends(get_adapter_entity_service),
    files: AsyncFilesClient = Depends(get_files_client),
) -> Adapter:
    """
    Update Adapter deployment or description.
    """
    logger.info(f"Updating model adapter entity: {workspace}/{model_name}")

    try:
        if adapter_update.fileset:
            await check_fileset_access(files, adapter_update.fileset, workspace)
        # Update the model using service
        updated_adapter = await adapter_service.update_adapter(workspace, model_name, adapter, adapter_update)

        if updated_adapter == -1:
            logger.warning(f"Model not found for adapter modification: {workspace}/{model_name}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model with workspace '{workspace}' and model name '{model_name}' not found",
            )

        if updated_adapter == -2:
            logger.warning(f"Adapter not found for modification: {workspace}/{model_name}/{adapter}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Adapter {adapter} with workspace '{workspace}' and model name '{model_name}' not found",
            )

        return updated_adapter

    except EntityValidationError as e:
        # Re-raised so the shared handler returns the 422 with the entity store's
        # ``code`` intact (for example workspace_not_found).
        logger.warning(f"Entity store validation error during adapter update: {e}")
        raise
    except PermissionError as e:
        logger.warning(f"Permission denied during adapter update: {e}")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except FilesetValidationError as e:
        logger.warning(f"Fileset validation error: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except ValueError as e:
        logger.warning(f"Adapter update validation error: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except HTTPException:
        raise
    except CLIENT_ERRORS:
        raise
    except Exception as e:
        logger.exception(f"Failed to update model adapter entity - {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to update model adapter entity"
        )


async def set_trust_remote_code(
    files: AsyncFilesClient,
    desired_trust_remote_code: bool | None,
    fileset: str | None,
    auth_client: AuthClient,
    workspace: str,
) -> bool:
    if not desired_trust_remote_code:
        return False

    is_trusted_repo = await is_trusted_repo_id(files, workspace, fileset)
    if is_trusted_repo:
        return True

    if await auth_client.has_permissions(workspace, ["models.trust-remote-code.set"]):
        return True

    raise PermissionError("Insufficient permissions to set the trust_remote_code field") from None
