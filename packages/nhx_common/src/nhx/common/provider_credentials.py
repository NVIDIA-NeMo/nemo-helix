# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve a registered model provider's key with its authorizer's current permissions."""

import hashlib
import json

from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.models.backends import GenericHTTPBackendConfig, ModelProviderConnection
from nemo_helix_plugin.models.types import ModelProvider
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nhx.common.auth import AuthContext, Principal
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.config import get_auth_config
from nhx.common.platform_provider import NVIDIA_BUILD, PLATFORM_SEED
from pydantic import BaseModel, ValidationError

_AUTHORIZATION_KEY = "models"
_INVALID_AUTHORIZATION = "The model provider has no valid authorization for its configured Secret."


class ProviderCredentialError(Exception):
    pass


class ProviderCredentialAuthorization(BaseModel):
    secret_name: str
    secret_id: str | None
    host_url: str
    auth_header_format: str | None = None
    authorizer: AuthContext


def record_provider_authorization(
    creator: AuthContext, authorization: ProviderCredentialAuthorization | None
) -> AuthContext:
    attributes = dict(creator.service_attributes)
    if authorization is None:
        attributes.pop(_AUTHORIZATION_KEY, None)
    else:
        attributes[_AUTHORIZATION_KEY] = authorization.model_dump(mode="json")
    return creator.model_copy(update={"service_attributes": attributes})


def provider_response_context(creator: AuthContext) -> AuthContext:
    """Let internal callers detect a new authorization without exposing the authorizer's claims."""
    stored = creator.service_attributes.get(_AUTHORIZATION_KEY)
    attributes = {}
    if stored is not None:
        encoded = json.dumps(stored, sort_keys=True, separators=(",", ":")).encode()
        attributes[_AUTHORIZATION_KEY] = {"revision": hashlib.sha256(encoded).hexdigest()}
    return creator.model_copy(update={"service_attributes": attributes})


def verified_provider_authorizer(principal: Principal) -> Principal:
    if principal.is_delegated or principal.verified_workload_delegation:
        if not principal.on_behalf_of:
            raise ProviderCredentialError(_INVALID_AUTHORIZATION)
        if principal.caller_kind != "service_principal" and not principal.verified_workload_delegation:
            raise ProviderCredentialError(_INVALID_AUTHORIZATION)
    subject = principal.effective_principal
    if not subject.id or subject.caller_kind == "service_principal":
        raise ProviderCredentialError(_INVALID_AUTHORIZATION)
    return subject


async def resolve_provider_api_key(provider: ModelProvider, client: AsyncNemoClient, *, service: str) -> str | None:
    connection = provider.connection_config
    if not isinstance(connection, GenericHTTPBackendConfig):
        return None
    name = connection.api_key_secret_name
    if not name:
        return None

    authorization: ProviderCredentialAuthorization | None = None
    platform_seeded = False
    if get_auth_config().enabled:
        entities_client = AsyncEntitiesClient.from_client(client)
        entity = (
            await entities_client.get_entity_by_name(
                workspace=provider.workspace, entity_type="model_provider", name=provider.name
            )
        ).data()
        try:
            stored_connection = ModelProviderConnection.model_validate(entity.data).connection_config
        except ValidationError:
            raise ProviderCredentialError(_INVALID_AUTHORIZATION) from None
        if entity.id != provider.id or stored_connection != connection:
            raise ProviderCredentialError("The model provider changed before its Secret could be read.")
        try:
            creator = AuthContext.model_validate(entity.data.get("_auth_context"))
            stored = creator.service_attributes.get(_AUTHORIZATION_KEY)
            if stored is not None:
                authorization = ProviderCredentialAuthorization.model_validate(stored)
        except ValidationError:
            raise ProviderCredentialError(_INVALID_AUTHORIZATION) from None

        if provider.auth_context is not None and (
            AuthContext.model_validate(provider.auth_context.model_dump()) != provider_response_context(creator)
        ):
            raise ProviderCredentialError("The model provider changed before its Secret could be read.")

        if authorization is not None:
            if (
                authorization.secret_name != name
                or authorization.host_url != connection.host_url
                or authorization.auth_header_format != connection.auth_header_format
            ):
                raise ProviderCredentialError(_INVALID_AUTHORIZATION)
            principal = verified_provider_authorizer(authorization.authorizer.to_principal())
        elif creator.principal_id == PLATFORM_SEED and creator.principal_on_behalf_of is None:
            # A keyed user edit always records its own authorization above.
            if (
                service not in {"models", "inference-gateway"}
                or entity.created_by != "service:models"
                or creator.service_attributes
                or not (entity.workspace == provider.workspace == NVIDIA_BUILD.workspace)
                or not (entity.name == provider.name == NVIDIA_BUILD.name)
                or connection != NVIDIA_BUILD.registration().connection_config
                or not NVIDIA_BUILD.uses_platform_secret()
            ):
                raise ProviderCredentialError(_INVALID_AUTHORIZATION)
            platform_seeded = True
            principal = None
        else:
            # Earlier Models versions stored the last editor here. Discovery updates also
            # increment db_version, so it cannot identify a change to the connection.
            principal = verified_provider_authorizer(creator.to_principal())

        client = get_async_nemo_client(
            as_service=service,
            on_behalf_of=principal,
            internal=True,
            http_client=client.http_client,
        )

    secrets_client = AsyncSecretsClient.from_client(client)
    secret = (await secrets_client.access_secret(workspace=provider.workspace, name=name)).data()
    if platform_seeded and secret.id is not None:
        raise ProviderCredentialError(_INVALID_AUTHORIZATION)
    if authorization is not None and secret.id != authorization.secret_id:
        raise ProviderCredentialError(_INVALID_AUTHORIZATION)
    if not secret.value:
        raise ProviderCredentialError("The model provider's Secret has an empty value.")
    return secret.value
