# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run the platform bootstrap with real authorization and the bundled Garak job."""

from unittest.mock import patch

import pytest
from nemo_garak.entities import AuditConfig
from nemo_garak.seed_job import GarakSeedJob
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nhx.common.auth import Principal
from nhx.common.entities import EntityClient
from nhx.core.auth.entities import RoleBindingEntity
from nhx.core.models.entities import ModelProvider
from nhx.core.models.service import ModelsService
from nhx.core.secrets.service import SecretsService
from nhx.guardrails.entities import GuardrailConfig
from nhx.platform_seed.config import HelixSeedConfig
from nhx.platform_seed.tasks.seed import run_platform_seed
from nhx.testing import ClientContext, create_test_client


@pytest.fixture
def platform(monkeypatch):
    monkeypatch.setenv("NGC_API_KEY", "synthetic-test-value")
    monkeypatch.setenv("NHX_AUTH_ADMIN_EMAIL", "bootstrap@example.test")
    with (
        patch("nhx.platform_seed.tasks.seed.run.discover_seed_jobs", return_value={"garak": GarakSeedJob}),
        create_test_client(
            ModelsService,
            SecretsService,
            auth_enabled=True,
            workspaces=["default", "system"],
            client_type=ClientContext,
        ) as context,
    ):
        yield context.async_client.with_headers(Principal(id="service:platform-seed").get_headers())


@pytest.mark.asyncio
async def test_authenticated_platform_seed(platform):
    entities = EntityClient(AsyncEntitiesClient.from_client(platform))
    models = EntityClient(
        AsyncEntitiesClient.from_client(platform.with_headers(Principal(id="service:models").get_headers()))
    )
    # The test harness preloads these grants. Exercise the Job's create path as well as repeat startup.
    setup = EntityClient(
        AsyncEntitiesClient.from_client(platform.with_headers(Principal(id="service:auth").get_headers()))
    )
    for workspace, name in (
        ("system", "bootstrap-example-test-system-helixadmin"),
        ("system", "wildcard-system-viewer"),
        ("system", "wildcard-system-workspacecreator"),
        ("default", "wildcard-default-editor"),
    ):
        await setup.delete(RoleBindingEntity, name, workspace=workspace)
    config = HelixSeedConfig(model_provider_enabled=True)
    versions = []
    for _ in range(2):
        result = await run_platform_seed(entities, platform, config)
        assert not result.errors, result.errors
        assert result.auth_ok and result.guardrails_ok and result.models_ok
        assert result.plugin_results == {"garak": True}
        provider = await models.get(ModelProvider, workspace="system", name="nvidia-build")
        assert provider.auth_context is not None
        assert provider.auth_context.principal_id == "service:platform-seed"
        assert provider.auth_context.principal_on_behalf_of is None
        versions.append((provider.id, provider.db_version))
    assert versions[0] == versions[1]
    audit = await entities.get(AuditConfig, workspace="system", name="default")
    with pytest.raises(PermissionDeniedError):
        await entities.update(audit)
    with pytest.raises(PermissionDeniedError):
        await entities.get(AuditConfig, workspace="default", name="default")
    with pytest.raises(PermissionDeniedError):
        await entities.list(AuditConfig, workspace="system")
    for name in ("default", "content-safety", "self-check"):
        assert (await entities.get(GuardrailConfig, workspace="system", name=name)).name == name
    admin = await entities.get(RoleBindingEntity, workspace="system", name="bootstrap-example-test-system-helixadmin")
    bindings = await entities.list(
        RoleBindingEntity, workspace="system", filter_obj={"principal": admin.principal, "role": admin.role}
    )
    assert [item.id for item in bindings.data] == [admin.id]
    assert admin.created_by == "service:platform-seed"
    assert (admin.principal, admin.role) == ("bootstrap@example.test", "HelixAdmin")
    with pytest.raises(PermissionDeniedError):
        await entities.update(admin)


@pytest.mark.asyncio
async def test_platform_seed_rejects_unrelated_operations(platform):
    with pytest.raises(PermissionDeniedError):
        await AsyncSecretsClient.from_client(platform).access_secret(workspace="system", name="ngc-api-key")
    entities = EntityClient(AsyncEntitiesClient.from_client(platform))
    with pytest.raises(PermissionDeniedError):
        await entities.get(ModelProvider, workspace="system", name="nvidia-build")
    with pytest.raises(PermissionDeniedError):
        await entities.create(ModelProvider(workspace="system", name="other", host_url="https://other.example"))
    with pytest.raises(PermissionDeniedError):
        await entities.list(RoleBindingEntity, workspace="default")
    with pytest.raises(PermissionDeniedError):
        await entities.list(GuardrailConfig, workspace="system")
