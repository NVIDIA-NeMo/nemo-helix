# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Service layer for ModelProvider operations using EntityClient."""

import logging
from collections.abc import Awaitable, Callable

from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.models.backends import (
    GenericHTTPBackendConfig,
    ModelProviderBackendConfig,
    is_aws_backend_type,
)
from nhx.common.api.common import Page, PaginationData
from nhx.common.api.filter import FilterOperation
from nhx.common.auth import AuthContext
from nhx.common.entities.client import EntityClient, EntityConflictError, EntityNotFoundError
from nhx.common.entities.utils import parse_entity_ref
from nhx.core.models.entities import Model
from nhx.core.models.entities import ModelProvider as ModelProviderEntity
from nhx.core.models.schemas import (
    CreateModelProviderRequest,
    DeleteModelProviderRequest,
    GetModelProviderRequest,
    ModelProvider,
    ModelProviderStatus,
    PatchModelProviderRequest,
    UpdateModelProviderStatusRequest,
    UpsertModelProviderRequest,
    _validate_auth_header_format,
    _validate_host_url,
)

logger = logging.getLogger(__name__)

# The models controller writes a provider's status once it discovers the provider, so a delete
# that lands just after creation can find the version it read already replaced. Re-reading and
# retrying covers that write; repeated conflicts mean a real concurrent edit, so give up then.
_DELETE_PROVIDER_ATTEMPTS = 3


class ModelProviderValidationError(Exception):
    """Raised when model provider validation fails."""

    pass


class ModelProviderConnectionError(ValueError):
    """A submitted connection cannot be resolved or validated for an update."""


# Mapping of rejected header names (lowercase) to their error messages.
# The {field_name} placeholder will be replaced with the actual field name.
REJECTED_HEADERS: dict[str, str] = {
    "authorization": "Authorization header is not allowed in {field_name}. Use api_key_secret_name for authentication.",
    "cookie": "Cookie header is not allowed in {field_name}.",
}


def _validate_extra_headers(headers: dict[str, str] | None, field_name: str) -> None:
    """Validate extra_headers doesn't contain reserved headers.

    Args:
        headers: The headers dict to validate
        field_name: Name of the field being validated (for error message)

    Raises:
        ModelProviderValidationError: If reserved headers are found
    """
    if headers is None:
        return

    for header_key in headers.keys():
        lowercase_key = header_key.lower()
        if lowercase_key in REJECTED_HEADERS:
            error_message = REJECTED_HEADERS[lowercase_key].format(field_name=field_name)
            raise ModelProviderValidationError(error_message)


def _entity_to_schema(entity: ModelProviderEntity) -> ModelProvider:
    """Convert an EntityBase ModelProvider to the API schema."""
    connection = entity.connection_config
    return ModelProvider(
        id=entity.id,
        db_version=entity.db_version,
        name=entity.name,
        workspace=entity.workspace,
        project=entity.project,
        description=entity.description,
        backend_type=entity.backend_type,
        backend_config=connection,
        request_path_rewrite_rules=entity.request_path_rewrite_rules,
        host_url=connection.host_url if isinstance(connection, GenericHTTPBackendConfig) else None,
        api_key_secret_name=connection.api_key_secret_name
        if isinstance(connection, GenericHTTPBackendConfig)
        else None,
        served_models=entity.served_models or [],
        enabled_models=entity.enabled_models,
        status=entity.status,
        status_message=entity.status_message or "",
        default_extra_body=entity.default_extra_body,
        default_extra_headers=entity.default_extra_headers,
        required_extra_body=entity.required_extra_body,
        required_extra_headers=entity.required_extra_headers,
        model_deployment_id=entity.model_deployment_id,
        model_deployment_uid=entity.model_deployment_uid,
        auth_context=entity.auth_context,
        auth_header_format=connection.auth_header_format if isinstance(connection, GenericHTTPBackendConfig) else None,
        calls_back_as_caller=entity.calls_back_as_caller,
        created_at=entity.created_at,
        updated_at=entity.updated_at,
    )


class ModelProviderService:
    """Service layer for ModelProvider operations."""

    def __init__(self, entity_client: EntityClient):
        self.entity_client = entity_client

    async def create_model_provider(
        self,
        request: CreateModelProviderRequest,
        workspace: str,
        auth_context: AuthContext | None = None,
    ) -> ModelProvider:
        """Create a new model provider."""
        logger.debug("Creating model provider", extra={"workspace": workspace, "provider_name": request.name})

        _validate_extra_headers(request.default_extra_headers, "default_extra_headers")
        _validate_extra_headers(request.required_extra_headers, "required_extra_headers")

        try:
            existing = await self.entity_client.get(ModelProviderEntity, name=request.name, workspace=workspace)
            if existing:
                logger.warning(
                    "Model provider already exists", extra={"workspace": workspace, "provider_name": request.name}
                )
                raise ValueError(f"Model provider with name '{request.name}' already exists in workspace '{workspace}'")
        except EntityNotFoundError:
            pass  # Expected - provider doesn't exist, proceed with creation

        # api_key_secret_name is a reference to a secret created by the user via the Secrets API
        entity = ModelProviderEntity(
            name=request.name,
            workspace=workspace,
            project=request.project,
            description=request.description,
            backend_type=request.backend_type,
            backend_config=request.connection_config,
            request_path_rewrite_rules=request.request_path_rewrite_rules,
            enabled_models=request.enabled_models,
            default_extra_body=request.default_extra_body,
            default_extra_headers=request.default_extra_headers,
            required_extra_body=request.required_extra_body,
            required_extra_headers=request.required_extra_headers,
            model_deployment_id=request.model_deployment_id,
            model_deployment_uid=request.model_deployment_uid,
            calls_back_as_caller=request.calls_back_as_caller,
            status=request.status if request.status is not None else ModelProviderStatus.CREATED,
            status_message=request.status_message if request.status_message is not None else "Model provider created",
        ).with_auth_context(auth_context)

        try:
            created = await self.entity_client.create(entity)
            logger.info("Model provider created", extra={"workspace": created.workspace, "provider_name": created.name})
            return _entity_to_schema(created)
        except EntityConflictError as e:
            logger.warning(
                "Model provider already exists (conflict)",
                extra={"workspace": workspace, "provider_name": request.name},
            )
            raise ValueError(
                f"Model provider with name '{request.name}' already exists in workspace '{workspace}'"
            ) from e

    async def get_model_provider(self, request: GetModelProviderRequest) -> ModelProvider | None:
        """Get a model provider by workspace and name."""
        logger.debug("Getting model provider", extra={"workspace": request.workspace, "provider_name": request.name})

        try:
            entity = await self.entity_client.get(
                ModelProviderEntity,
                workspace=request.workspace,
                name=request.name,
            )
            logger.debug("Found model provider", extra={"workspace": entity.workspace, "provider_name": entity.name})
            return _entity_to_schema(entity)
        except EntityNotFoundError:
            logger.debug(
                "Model provider not found", extra={"workspace": request.workspace, "provider_name": request.name}
            )
            return None

    async def get_provider_entity_by_id(self, workspace: str, provider_id: str) -> ModelProviderEntity:
        """Resolve the provider ID within the requested workspace."""
        try:
            entity = await self.entity_client.get_by_id(ModelProviderEntity, provider_id)
        except (EntityNotFoundError, PermissionDeniedError):
            raise EntityNotFoundError("Provider not found") from None
        if entity.workspace != workspace:
            raise EntityNotFoundError("Provider not found")
        return entity

    async def get_model_provider_by_id(self, workspace: str, provider_id: str) -> ModelProvider:
        return _entity_to_schema(await self.get_provider_entity_by_id(workspace, provider_id))

    async def delete_model_provider_by_id(self, workspace: str, provider_id: str, expected_db_version: int) -> None:
        entity = await self.get_provider_entity_by_id(workspace, provider_id)
        if entity.db_version != expected_db_version:
            raise EntityConflictError("Provider changed since it was read")
        await self.entity_client.delete_by_id(ModelProviderEntity, entity.id, expected_db_version=expected_db_version)
        await self._cleanup_model_entities(entity, f"{entity.workspace}/{entity.name}")

    async def list_model_providers(
        self,
        workspace: str,
        page: int = 1,
        page_size: int = 100,
        sort: str | None = None,
        filter_operation: FilterOperation | None = None,
    ) -> Page[ModelProvider]:
        """List model providers with filtering and pagination."""
        logger.debug("Listing model providers", extra={"page": page, "page_size": page_size, "sort": sort})

        result = await self.entity_client.list(
            ModelProviderEntity,
            workspace=workspace,
            filter_operation=filter_operation,
            sort=sort,
            page=page,
            page_size=page_size,
        )

        logger.debug("Listed model providers", extra={"count": len(result.data)})

        providers = [_entity_to_schema(entity) for entity in result.data]

        return Page(
            data=providers,
            pagination=PaginationData(
                page=result.pagination.page,
                page_size=result.pagination.page_size,
                current_page_size=len(providers),
                total_pages=result.pagination.total_pages,
                total_results=result.pagination.total_results,
            ),
            sort=sort,
            filter=None,
        )

    async def upsert_model_provider(
        self,
        workspace: str,
        name: str,
        request: UpsertModelProviderRequest,
        auth_context: AuthContext | None = None,
        authorize_connection: Callable[[ModelProviderBackendConfig], Awaitable[None]] | None = None,
    ) -> ModelProvider:
        """Create or update a model provider."""
        logger.debug("Upserting model provider", extra={"workspace": workspace, "provider_name": name})

        _validate_extra_headers(request.default_extra_headers, "default_extra_headers")
        _validate_extra_headers(request.required_extra_headers, "required_extra_headers")

        existing_entity: ModelProviderEntity | None = None
        try:
            existing_entity = await self.entity_client.get(
                ModelProviderEntity,
                workspace=workspace,
                name=name,
            )
        except EntityNotFoundError:
            pass

        try:
            connection = request.resolve_update_connection()
            if isinstance(connection, GenericHTTPBackendConfig):
                _validate_host_url(connection.host_url)
                _validate_auth_header_format(connection.auth_header_format)
            if is_aws_backend_type(request.backend_type) and (
                request.calls_back_as_caller
                if request.calls_back_as_caller is not None
                else existing_entity.calls_back_as_caller
                if existing_entity
                else False
            ):
                raise ValueError("AWS backends do not support calls_back_as_caller")
        except ValueError as exc:
            raise ModelProviderConnectionError(str(exc)) from exc
        if authorize_connection is not None:
            await authorize_connection(connection)

        if request.status is not None:
            status = request.status
            status_message = request.status_message if request.status_message is not None else ""
        elif existing_entity:
            status = existing_entity.status
            status_message = existing_entity.status_message
        else:
            status = ModelProviderStatus.CREATED
            status_message = "Model provider created"

        if existing_entity:
            return await self._update_existing_provider(existing_entity, request, connection, auth_context)
        else:
            entity = ModelProviderEntity(
                name=name,
                workspace=workspace,
                project=request.project,
                description=request.description,
                backend_type=request.backend_type,
                backend_config=connection,
                request_path_rewrite_rules=request.request_path_rewrite_rules,
                enabled_models=request.enabled_models,
                default_extra_body=request.default_extra_body,
                default_extra_headers=request.default_extra_headers,
                required_extra_body=request.required_extra_body,
                required_extra_headers=request.required_extra_headers,
                model_deployment_id=request.model_deployment_id,
                calls_back_as_caller=bool(request.calls_back_as_caller),
                status=status,
                status_message=status_message,
            ).with_auth_context(auth_context)

            created = await self.entity_client.create(entity)
            logger.info("Model provider created", extra={"workspace": created.workspace, "provider_name": created.name})
            return _entity_to_schema(created)

    async def patch_model_provider(
        self,
        workspace: str,
        provider_id: str,
        request: PatchModelProviderRequest,
        *,
        expected_db_version: int,
        auth_context: AuthContext | None = None,
        authorize_connection: Callable[[ModelProviderBackendConfig], Awaitable[None]] | None = None,
    ) -> ModelProvider:
        """Merge and authorize against one entity snapshot, then persist with its CAS version."""
        entity = await self.get_provider_entity_by_id(workspace, provider_id)
        if entity.db_version != expected_db_version:
            raise EntityConflictError("Provider changed since it was read")
        try:
            connection = request.resolve_connection(entity.backend_type, entity.connection_config)
            # The API model repeats the stored connection in these older top-level fields. Drop them
            # so that only the merged backend_config is validated. If both are present, a new HTTP
            # connection is not validated, and a switch to an AWS backend is rejected.
            fields = _entity_to_schema(entity).model_dump(include=set(UpsertModelProviderRequest.model_fields))
            for field in ("host_url", "api_key_secret_name", "auth_header_format"):
                fields.pop(field, None)
            changes = request.model_dump(exclude_unset=True)
            for field in ("backend_config", "host_url", "api_key_secret_name", "auth_header_format"):
                changes.pop(field, None)
            fields.update(changes)
            fields["backend_config"] = connection.model_dump()
            merged = UpsertModelProviderRequest.model_validate(fields)
        except ValueError as exc:
            raise ModelProviderConnectionError(str(exc)) from exc
        _validate_extra_headers(merged.default_extra_headers, "default_extra_headers")
        _validate_extra_headers(merged.required_extra_headers, "required_extra_headers")
        # The caller needs access to the secret the provider will use after this update, even if
        # the request does not mention it. Otherwise someone who cannot read the secret could point
        # host_url at their own web server and capture it from the auth header.
        if authorize_connection is not None:
            await authorize_connection(connection)
        return await self._update_existing_provider(entity, merged, connection, auth_context)

    async def _update_existing_provider(
        self,
        existing_entity: ModelProviderEntity,
        request: UpsertModelProviderRequest,
        connection: ModelProviderBackendConfig,
        auth_context: AuthContext | None,
    ) -> ModelProvider:
        status = request.status if request.status is not None else existing_entity.status
        status_message = request.status_message or "" if request.status is not None else existing_entity.status_message
        # If the connection changed, the previously-computed status no longer describes it: a
        # rotated key, a re-pointed host or a new auth header format must be re-evaluated by the
        # reconciler from scratch. Reset to CREATED and IGNORE any incoming status (Studio's edit
        # modal re-sends the old status verbatim, which would otherwise re-assert a stale READY
        # on a provider whose key was just rotated).
        if existing_entity.connection_config != connection:
            status = ModelProviderStatus.CREATED
            status_message = "Model provider connection changed; re-evaluating"

        existing_entity.project = request.project
        existing_entity.description = request.description
        existing_entity.backend_type = request.backend_type
        existing_entity.backend_config = connection
        existing_entity.request_path_rewrite_rules = request.request_path_rewrite_rules
        # The connection is stored only in backend_config, so clear the older top-level copies.
        existing_entity.host_url = None
        existing_entity.api_key_secret_name = None
        existing_entity.auth_header_format = None
        existing_entity.enabled_models = request.enabled_models
        existing_entity.default_extra_body = request.default_extra_body
        existing_entity.default_extra_headers = request.default_extra_headers
        existing_entity.required_extra_body = request.required_extra_body
        existing_entity.required_extra_headers = request.required_extra_headers
        if existing_entity.model_deployment_id != request.model_deployment_id:
            existing_entity.model_deployment_uid = None
        existing_entity.model_deployment_id = request.model_deployment_id
        if request.calls_back_as_caller is not None:
            existing_entity.calls_back_as_caller = request.calls_back_as_caller
        existing_entity.status = status
        existing_entity.status_message = status_message
        if auth_context:
            existing_entity.with_auth_context(auth_context)

        updated = await self.entity_client.update(existing_entity)
        logger.info("Model provider updated", extra={"workspace": updated.workspace, "provider_name": updated.name})
        return _entity_to_schema(updated)

    async def delete_model_provider(self, request: DeleteModelProviderRequest) -> bool:
        """Delete a provider and the models only it serves, unless it is a deployment's provider."""
        logger.debug("Deleting model provider", extra={"workspace": request.workspace, "provider_name": request.name})

        try:
            provider = await self.entity_client.get(
                ModelProviderEntity,
                workspace=request.workspace,
                name=request.name,
            )
        except EntityNotFoundError:
            logger.warning(
                "Model provider not found for deletion",
                extra={"workspace": request.workspace, "provider_name": request.name},
            )
            return False

        for attempt in range(1, _DELETE_PROVIDER_ATTEMPTS + 1):
            try:
                await self.entity_client.delete_by_id(
                    ModelProviderEntity, provider.id, expected_db_version=provider.db_version
                )
                break
            except EntityConflictError:
                if attempt == _DELETE_PROVIDER_ATTEMPTS:
                    raise
                logger.info(
                    "Model provider changed while deleting, retrying",
                    extra={"workspace": request.workspace, "provider_name": request.name, "attempt": attempt},
                )
                try:
                    provider = await self.entity_client.get_by_id(ModelProviderEntity, provider.id)
                except EntityNotFoundError:
                    return False

        provider_id = f"{request.workspace}/{request.name}"
        await self._cleanup_model_entities(provider, provider_id)
        logger.info("Model provider deleted", extra={"workspace": request.workspace, "provider_name": request.name})
        return True

    async def _cleanup_model_entities(self, provider: ModelProviderEntity, provider_id: str) -> None:
        """Unlink served models and delete the ones an external provider leaves without providers.

        A deployment provider never creates the models it serves: its base model is the
        deployment's input, so it outlives the deployment and is only unlinked.
        """
        if not provider.served_models:
            logger.debug("No served_models, skipping model entity cleanup", extra={"provider_id": provider_id})
            return

        for served_model in provider.served_models:
            try:
                try:
                    ref = parse_entity_ref(served_model.model_entity_id)
                except ValueError:
                    logger.warning(
                        "Invalid model_entity_id format, skipping cleanup",
                        extra={"model_entity_id": served_model.model_entity_id, "provider_id": provider_id},
                    )
                    continue
                model_workspace, model_name = ref.workspace, ref.name
                model = await self.entity_client.get(Model, workspace=model_workspace, name=model_name)

                remaining_providers = [p for p in model.model_providers if p != provider_id]
                if remaining_providers or provider.model_deployment_id is not None:
                    if provider_id in model.model_providers:
                        model.model_providers = remaining_providers
                        await self.entity_client.update(model)
                        logger.info(
                            "Removed provider from retained model entity",
                            extra={"provider_id": provider_id, "model_entity_id": served_model.model_entity_id},
                        )
                else:
                    await self.entity_client.delete_by_id(Model, model.id, expected_db_version=model.db_version)
                    logger.info(
                        "Deleted model entity with no remaining providers",
                        extra={"provider_id": provider_id, "model_entity_id": served_model.model_entity_id},
                    )
            except EntityNotFoundError:
                logger.debug(
                    "Model entity not found during provider cleanup",
                    extra={"model_entity_id": served_model.model_entity_id},
                )
            except Exception as e:
                logger.warning(
                    "Failed to clean up model entity for provider",
                    extra={
                        "model_entity_id": served_model.model_entity_id,
                        "provider_id": provider_id,
                        "error": str(e),
                    },
                )

    async def update_model_provider_status(
        self, workspace: str, name: str, request: UpdateModelProviderStatusRequest
    ) -> ModelProvider | None:
        """Update status-related fields of a model provider (partial update).

        Used by Models Controller to update served_models and status during autodiscovery.
        """
        logger.debug("Updating model provider status fields", extra={"workspace": workspace, "provider_name": name})

        try:
            entity = await self.entity_client.get(
                ModelProviderEntity,
                workspace=workspace,
                name=name,
            )
        except EntityNotFoundError:
            logger.warning(
                "Model provider not found for status update", extra={"workspace": workspace, "provider_name": name}
            )
            return None

        # Compare the discovery snapshot before mutation. EntityClient.update then
        # uses this read's db_version to protect against a change after this check.
        if request.expected_db_version is not None and request.expected_db_version != entity.db_version:
            raise EntityConflictError("Provider changed during discovery; discard the stale status update")

        if request.model_deployment_id is not None and entity.model_deployment_id != request.model_deployment_id:
            entity.model_deployment_uid = None
            entity.model_deployment_id = request.model_deployment_id
        if request.served_models is not None:
            entity.served_models = request.served_models
        if request.status is not None:
            entity.status = request.status
            entity.status_message = request.status_message if request.status_message is not None else ""

        updated = await self.entity_client.update(entity)
        logger.debug(
            "Model provider status fields updated",
            extra={"workspace": updated.workspace, "provider_name": updated.name},
        )
        return _entity_to_schema(updated)
