# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import math
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Path, status
from fastapi.responses import JSONResponse
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.entities.base import ID_PATTERN
from nhx.common.api.common import ErrorResponse, Page, PaginationData
from nhx.common.auth import AuthClient, get_auth_client, is_service_principal
from nhx.common.config import HelixConfig, get_service_config
from nhx.common.entities.client import EntityClient, EntityConflictError, EntityNotFoundError
from nhx.common.observability import scoped_app_ctx
from nhx.common.secrets.encryption import envelope_decrypt, envelope_encrypt
from nhx.common.secrets.exceptions import EncryptionError
from nhx.common.service.dependencies import get_entity_client, get_platform_config
from nhx.core.secrets.api.v2.secrets import schemas
from nhx.core.secrets.api.v2.secrets.ngc_api_key import (
    get_default_ngc_api_key,
    is_default_ngc_api_key,
    is_default_ngc_api_key_configured,
)
from nhx.core.secrets.app.ctx import SecretsContext
from nhx.core.secrets.app.encryptor import (
    EncryptionProviderNotConfiguredError,
    get_current_encryptor,
    get_encryptor_by_name,
)
from nhx.core.secrets.config import SecretsServiceConfig
from nhx.core.secrets.entities import HelixSecret

router = APIRouter()

logger = logging.getLogger(__name__)

_UPDATE_SECRET_OPENAPI_EXAMPLES = {
    "secret": {
        "summary": "Update secret metadata and value",
        "value": {
            "description": "Updated secret description",
            "value": "new-secret-value",
        },
    }
}

ENCRYPTION_PROVIDER_NOT_CONFIGURED = "ENCRYPTION_PROVIDER_NOT_CONFIGURED"
ENCRYPTION_PROVIDER_NOT_CONFIGURED_MESSAGE = "Secret management requires a configured encryption provider."


def _require_default_ngc_api_key(platform_config: HelixConfig, workspace: str, name: str) -> HelixSecret:
    """Return the default NGC API key secret, or raise 404 when its environment variable is unset."""
    if not is_default_ngc_api_key_configured(platform_config):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Secret {workspace}/{name} not found: environment variable "
                f"{platform_config.ngc_api_key_env_var} is not set"
            ),
        )
    return get_default_ngc_api_key(platform_config)


## CRUD Endpoints for Platform Secrets ##


@router.post(
    "/v2/workspaces/{workspace}/secrets",
    status_code=status.HTTP_201_CREATED,
    response_model=schemas.HelixSecretResponse,
)
async def create_secret(
    workspace: Annotated[str, Path(pattern=ID_PATTERN)],
    create_request: schemas.HelixSecretCreateRequest,
    entity_store: EntityClient = Depends(get_entity_client),
    platform_config: HelixConfig = Depends(get_platform_config),
) -> schemas.HelixSecretResponse | JSONResponse:
    """Create a new secret."""
    with scoped_app_ctx(SecretsContext(name=create_request.name, namespace=workspace)):
        # Disallow creation of the default NGC API key secret
        if is_default_ngc_api_key(platform_config, workspace, create_request.name):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot overwrite the default NGC API key secret",
            )

        # Check for existing secret
        try:
            await entity_store.get(HelixSecret, workspace=workspace, name=create_request.name)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Secret '{workspace}/{create_request.name}' already exists",
            )
        except EntityNotFoundError:
            pass
        secret = HelixSecret(
            workspace=workspace,
            name=create_request.name,
            description=create_request.description,
        )
        # Data is attached to stored entity as private attribute, not returned in API responses
        try:
            # Get the current secret provider.
            encryptor = get_current_encryptor()
            secret._data, secret._encrypted_dek, secret._secret_provider = envelope_encrypt(
                encryptor, create_request.value.get_secret_value()
            )
        except EncryptionProviderNotConfiguredError:
            logger.warning("Secrets encryption provider is not configured")
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={
                    "error": ENCRYPTION_PROVIDER_NOT_CONFIGURED,
                    "message": ENCRYPTION_PROVIDER_NOT_CONFIGURED_MESSAGE,
                },
            )
        except EncryptionError:
            logger.exception("Failed to encrypt secret value")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Unexpected error creating secret"
            )
        try:
            created_secret = await entity_store.create(secret)
            return schemas.HelixSecretResponse.from_entity(created_secret)
        except EntityConflictError:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Secret '{workspace}/{create_request.name}' already exists",
            )


@router.get(
    "/v2/workspaces/{workspace}/secrets",
    response_model=Page[schemas.HelixSecretResponse],
    response_model_exclude_none=True,
)
async def list_secrets(
    workspace: str,
    page_params: PageParams = Depends(make_page_dep(default_size=10)),
    entity_store: EntityClient = Depends(get_entity_client),
    platform_config: HelixConfig = Depends(get_platform_config),
) -> Page[schemas.HelixSecretResponse]:
    """List available secrets"""
    with scoped_app_ctx(SecretsContext(namespace=workspace)):
        result = await entity_store.list(
            entity_type=HelixSecret,
            workspace=workspace,
            page=page_params.page,
            page_size=page_params.page_size,
        )
        total_results = result.pagination.total_results
        total_pages = result.pagination.total_pages
        ngc_api_key_secret = platform_config.ngc_api_key_secret.split("/")
        include_default_ngc_api_key = is_default_ngc_api_key(
            platform_config, workspace, ngc_api_key_secret[1]
        ) and is_default_ngc_api_key_configured(platform_config)
        if include_default_ngc_api_key:
            total_results = result.pagination.total_results + 1
            total_pages = math.ceil(total_results / page_params.page_size) if page_params.page_size else 1
            if page_params.page == total_pages:
                result.data.append(get_default_ngc_api_key(platform_config))

        return Page(
            data=[schemas.HelixSecretResponse.from_entity(secret) for secret in result.data],
            pagination=PaginationData(
                page=result.pagination.page,
                page_size=result.pagination.page_size,
                current_page_size=len(result.data),
                total_pages=total_pages,
                total_results=total_results,
            ),
        )


@router.get(
    "/v2/workspaces/{workspace}/secrets/{name}",
    status_code=status.HTTP_200_OK,
    responses={404: {"model": ErrorResponse, "description": "Secret not found"}},
)
async def get_secret(
    name: str,
    workspace: str,
    entity_store: EntityClient = Depends(get_entity_client),
    platform_config: HelixConfig = Depends(get_platform_config),
) -> schemas.HelixSecretResponse:
    """Retrieve a secret by its name."""
    with scoped_app_ctx(SecretsContext(name=name, namespace=workspace)):
        # If the secret is the default NGC API key secret, return the default NGC API key secret metadata
        if is_default_ngc_api_key(platform_config, workspace, name):
            return schemas.HelixSecretResponse.from_entity(
                _require_default_ngc_api_key(platform_config, workspace, name)
            )

        try:
            secret = await entity_store.get(HelixSecret, workspace=workspace, name=name)
        except EntityNotFoundError:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Secret {workspace}/{name} not found")
        return schemas.HelixSecretResponse.from_entity(secret)


@router.patch(
    "/v2/workspaces/{workspace}/secrets/{name}",
    responses={404: {"model": ErrorResponse, "description": "Secret not found"}},
    status_code=status.HTTP_200_OK,
    response_model=schemas.HelixSecretResponse,
)
async def update_secret(
    name: str,
    workspace: str,
    patch_request: Annotated[
        schemas.HelixSecretUpdateRequest,
        Body(openapi_examples=_UPDATE_SECRET_OPENAPI_EXAMPLES),
    ],
    entity_store: EntityClient = Depends(get_entity_client),
    platform_config: HelixConfig = Depends(get_platform_config),
) -> schemas.HelixSecretResponse | JSONResponse:
    """Update a secret's metadata."""
    with scoped_app_ctx(SecretsContext(name=name, namespace=workspace)):
        # Disallow updating the default NGC API key secret
        if is_default_ngc_api_key(platform_config, workspace, name):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot update the default NGC API key secret",
            )

        try:
            secret = await entity_store.get(HelixSecret, workspace=workspace, name=name)
        except EntityNotFoundError:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Secret {workspace}/{name} not found")

        if patch_request.description is not None:
            secret.description = patch_request.description
        if patch_request.value is not None:
            try:
                encryptor = get_encryptor_by_name(secret._secret_provider)
                secret._data, secret._encrypted_dek, secret._secret_provider = envelope_encrypt(
                    encryptor, patch_request.value.get_secret_value()
                )
            except EncryptionProviderNotConfiguredError:
                logger.warning("Secrets encryption provider is not configured")
                return JSONResponse(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    content={
                        "error": ENCRYPTION_PROVIDER_NOT_CONFIGURED,
                        "message": ENCRYPTION_PROVIDER_NOT_CONFIGURED_MESSAGE,
                    },
                )

        updated_secret = await entity_store.update(secret)
        return schemas.HelixSecretResponse.from_entity(updated_secret)


@router.delete(
    "/v2/workspaces/{workspace}/secrets/{name}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"model": ErrorResponse, "description": "Secret not found"}},
)
async def delete_secret(
    name: str,
    workspace: str,
    entity_store: EntityClient = Depends(get_entity_client),
    platform_config: HelixConfig = Depends(get_platform_config),
) -> None:
    """Delete a secret."""
    with scoped_app_ctx(SecretsContext(name=name, namespace=workspace)):
        # Disallow deletion of the default NGC API key secret
        if is_default_ngc_api_key(platform_config, workspace, name):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot delete the default NGC API key secret",
            )
        try:
            _delete_target = await entity_store.get(HelixSecret, workspace=workspace, name=name)
            await entity_store.delete_by_id(
                HelixSecret, _delete_target.id, expected_db_version=_delete_target.db_version
            )
        except EntityNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Secret {workspace}/{name} not found"
            ) from exc
        except EntityConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="Secret changed during deletion; refresh and retry."
            ) from exc


@router.get(
    "/v2/workspaces/{workspace}/secrets/{name}/access",
    status_code=status.HTTP_200_OK,
    response_model=schemas.HelixSecretAccessResponse,
)
async def access_secret(
    name: str,
    workspace: str,
    entity_store: EntityClient = Depends(get_entity_client),
    auth_client: AuthClient = Depends(get_auth_client),
    platform_config: HelixConfig = Depends(get_platform_config),
) -> schemas.HelixSecretAccessResponse | JSONResponse:
    """Access the value of a secret."""
    with scoped_app_ctx(SecretsContext(name=name, namespace=workspace)):
        # Additional authorization check. The OPA policy only establishes that the caller is a service, with no
        # per-workspace scoping, so the workspace-scoped `secrets.read` check must run against the principal the
        # service acts for. When that principal is absent, fail closed unless the caller is configured in
        # `services_reading_secrets_without_delegation`: otherwise a bare service principal could read every
        # workspace's secret values. A service acting for another service passes `secrets.read` everywhere, so it
        # is not a valid principal to delegate to.
        if auth_client.auth_enabled:
            caller = auth_client.principal.id
            on_behalf_of = auth_client.principal.on_behalf_of
            if on_behalf_of is None:
                exempt = get_service_config(SecretsServiceConfig).services_reading_secrets_without_delegation
                if caller not in exempt:
                    logger.warning(
                        "Denied secret value access: caller %r sent no on-behalf-of principal and is not in "
                        "services_reading_secrets_without_delegation",
                        caller,
                    )
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
            else:
                if is_service_principal(on_behalf_of):
                    logger.warning("Denied secret value access: caller %r acts for service %r", caller, on_behalf_of)
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
                if not await auth_client.on_behalf_of_has_permissions(workspace, ["secrets.read"]):
                    logger.warning(
                        "Denied secret value access: caller %r acts for %r, which lacks secrets.read on workspace %r",
                        caller,
                        on_behalf_of,
                        workspace,
                    )
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")

        # If the secret is the default NGC API key secret, return its value directly
        if is_default_ngc_api_key(platform_config, workspace, name):
            return schemas.HelixSecretAccessResponse(
                name=name,
                workspace=workspace,
                value=_require_default_ngc_api_key(platform_config, workspace, name)._data,
            )

        try:
            secret = await entity_store.get(HelixSecret, workspace=workspace, name=name)
        except EntityNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Secret {workspace}/{name} not found",
            )

        try:
            encryptor = get_encryptor_by_name(secret._secret_provider)
            secret_data = envelope_decrypt(encryptor, secret._data, secret._encrypted_dek, secret._secret_provider)
        except EncryptionProviderNotConfiguredError:
            logger.warning("Secrets encryption provider is not configured")
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={
                    "error": ENCRYPTION_PROVIDER_NOT_CONFIGURED,
                    "message": ENCRYPTION_PROVIDER_NOT_CONFIGURED_MESSAGE,
                },
            )
        except EncryptionError:
            logger.exception("Failed to decrypt secret value")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Unexpected error retrieving secret"
            )
        return schemas.HelixSecretAccessResponse(
            name=secret.name,
            workspace=secret.workspace,
            value=secret_data,
        )
