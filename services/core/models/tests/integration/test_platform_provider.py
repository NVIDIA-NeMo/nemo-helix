# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verify the platform seed registration through the Models API."""

import pytest
from nemo_helix_plugin.client.errors import ConflictError
from nemo_helix_plugin.models.client import AsyncModelsClient
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest
from nhx.common.auth import Principal
from nhx.common.config import get_platform_config
from nhx.common.platform_provider import NVIDIA_BUILD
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
