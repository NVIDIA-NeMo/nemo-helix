# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verify the platform seed registration through the Models API."""

from unittest.mock import patch

import pytest
from nemo_helix_plugin.client.errors import ConflictError
from nemo_helix_plugin.models.client import AsyncModelsClient
from nemo_helix_plugin.models.types import PatchModelProviderRequest
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest
from nhx.common.auth import Principal
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.config import get_platform_config
from nhx.common.platform_provider import NVIDIA_BUILD
from nhx.common.provider_credentials import ProviderCredentialError, resolve_provider_api_key
from nhx.core.models.service import ModelsService
from nhx.core.secrets.service import SecretsService
from nhx.testing import ClientContext, create_test_client
from pydantic import SecretStr


@pytest.fixture
def platform(monkeypatch):
    monkeypatch.setenv("NGC_API_KEY", "synthetic-test-value")
    with create_test_client(
        ModelsService, SecretsService, auth_enabled=True, workspaces=["default", "system"], client_type=ClientContext
    ) as context:
        yield context.async_client


@pytest.mark.asyncio
async def test_existing_provider_still_returns_conflict_with_custom_ngc_secret(platform, monkeypatch):
    monkeypatch.setattr(get_platform_config(), "ngc_api_key_secret", "system/other-key")
    admin = platform.with_headers(Principal(id="admin@example.com").get_headers())
    await AsyncSecretsClient.from_client(admin).create_secret(
        workspace="system", body=HelixSecretCreateRequest(name="ngc-api-key", value=SecretStr("synthetic-stored-key"))
    )
    await AsyncModelsClient.from_client(admin).create_provider(workspace="system", body=NVIDIA_BUILD.registration())
    seed = AsyncModelsClient.from_client(platform.with_headers(Principal(id="service:platform-seed").get_headers()))
    with pytest.raises(ConflictError):
        await seed.create_provider(workspace="system", body=NVIDIA_BUILD.registration())


@pytest.mark.asyncio
async def test_seed_registration_does_not_grant_a_different_host_the_platform_key(platform):
    seed = AsyncModelsClient.from_client(platform.with_headers(Principal(id="service:platform-seed").get_headers()))
    request = NVIDIA_BUILD.registration().model_copy(update={"host_url": "https://other.example"})
    await seed.create_provider(workspace="system", body=request)
    client = platform.with_headers(Principal(id="service:models").get_headers())
    provider = (await AsyncModelsClient.from_client(client).get_provider(workspace="system", name=request.name)).data()
    with pytest.raises(ProviderCredentialError):
        await resolve_provider_api_key(provider, client, service="models")


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["models", "inference-gateway"])
async def test_edit_replaces_platform_credential_access_with_user_authorization(platform, service):
    seed = AsyncModelsClient.from_client(platform.with_headers(Principal(id="service:platform-seed").get_headers()))
    await seed.create_provider(workspace="system", body=NVIDIA_BUILD.registration())
    client = platform.with_headers(Principal(id=f"service:{service}").get_headers())
    models = AsyncModelsClient.from_client(client)
    provider = (await models.get_provider(workspace="system", name=NVIDIA_BUILD.name)).data()
    assert await resolve_provider_api_key(provider, client, service=service) == "synthetic-test-value"
    with patch("nhx.common.platform_provider.get_platform_config") as config:
        config.return_value.ngc_api_key_secret = "system/different"
        with pytest.raises(ProviderCredentialError):
            await resolve_provider_api_key(provider, client, service=service)

    editor = Principal(id="admin@example.com")
    await AsyncModelsClient.from_client(platform.with_headers(editor.get_headers())).patch_provider(
        workspace="system", name=NVIDIA_BUILD.name, body=PatchModelProviderRequest(description="Changed by an account")
    )
    with pytest.raises(ProviderCredentialError):
        await resolve_provider_api_key(provider, client, service=service)
    updated = (await models.get_provider(workspace="system", name=NVIDIA_BUILD.name)).data()
    with patch("nhx.common.provider_credentials.get_async_nemo_client", wraps=get_async_nemo_client) as factory:
        assert await resolve_provider_api_key(updated, client, service=service) == "synthetic-test-value"
        assert factory.call_args.kwargs["on_behalf_of"].id == editor.id
