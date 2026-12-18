# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve a registered model provider's key with its authorizer's current permissions."""

from datetime import datetime

from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.models.types import ModelProvider
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nhx.common.auth import AuthContext, Principal
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.config import get_auth_config
from pydantic import BaseModel, ValidationError

_AUTHORIZATION_KEY = "models"
_REAUTHORIZE = "Replace the model provider with PUT using an account that can read its configured Secret."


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


def verified_provider_authorizer(context: AuthContext) -> Principal:
    principal = context.to_principal()
    subject = principal.effective_principal
    if (
        not subject.id
        or subject.caller_kind == "service_principal"
        or principal.is_delegated
        and principal.caller_kind != "service_principal"
    ):
        raise ProviderCredentialError(_REAUTHORIZE)
    return subject


async def resolve_provider_api_key(provider: ModelProvider, client: AsyncNemoClient, *, service: str) -> str | None:
    name = provider.api_key_secret_name
    if not name:
        return None

    authorization: ProviderCredentialAuthorization | None = None
    legacy_created_at: datetime | None = None
    if get_auth_config().enabled:
        entities_client = AsyncEntitiesClient.from_client(client)
        entity = (
            await entities_client.get_entity_by_name(
                workspace=provider.workspace, entity_type="model_provider", name=provider.name
            )
        ).data()
        if (
            entity.id != provider.id
            or entity.data.get("host_url") != provider.host_url
            or entity.data.get("api_key_secret_name") != name
            or entity.data.get("auth_header_format") != provider.auth_header_format
        ):
            raise ProviderCredentialError("The model provider changed before its Secret could be read.")
        try:
            creator = AuthContext.model_validate(entity.data.get("_auth_context"))
            stored = creator.service_attributes.get(_AUTHORIZATION_KEY)
            if stored is not None:
                authorization = ProviderCredentialAuthorization.model_validate(stored)
        except ValidationError:
            raise ProviderCredentialError(_REAUTHORIZE) from None

        if authorization is not None:
            if (
                authorization.secret_name != name
                or authorization.host_url != provider.host_url
                or authorization.auth_header_format != provider.auth_header_format
            ):
                raise ProviderCredentialError(_REAUTHORIZE)
            principal = verified_provider_authorizer(authorization.authorizer)
        else:
            principal = verified_provider_authorizer(creator)
            if principal.id != entity.created_by or entity.db_version != 1:
                raise ProviderCredentialError(_REAUTHORIZE)
            legacy_created_at = entity.created_at

        client = get_async_nemo_client(
            as_service=service,
            on_behalf_of=principal,
            internal=True,
            http_client=client.http_client,
        )

    secrets_client = AsyncSecretsClient.from_client(client)
    legacy_secret_id: str | None = None
    if legacy_created_at is not None:
        metadata = (await secrets_client.get_secret(workspace=provider.workspace, name=name)).data()
        legacy_secret_id = metadata.id
        if metadata.id is not None and (metadata.created_at is None or metadata.created_at > legacy_created_at):
            raise ProviderCredentialError(_REAUTHORIZE)

    secret = (await secrets_client.access_secret(workspace=provider.workspace, name=name)).data()
    if authorization is not None and secret.id != authorization.secret_id:
        raise ProviderCredentialError(_REAUTHORIZE)
    if legacy_created_at is not None and secret.id != legacy_secret_id:
        raise ProviderCredentialError(_REAUTHORIZE)
    if not secret.value:
        raise ProviderCredentialError("The model provider's Secret has an empty value.")
    return secret.value
