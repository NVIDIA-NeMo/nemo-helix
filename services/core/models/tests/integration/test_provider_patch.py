# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Partial provider updates through real routes/storage, with deterministic timestamps."""

from unittest.mock import AsyncMock

import pytest
from nemo_helix_plugin.client.errors import ConflictError, NotFoundError, PermissionDeniedError
from nemo_helix_plugin.models.client import AsyncModelsClient
from nemo_helix_plugin.models.types import (
    CreateModelProviderRequest,
    ModelProviderStatus,
    PatchModelProviderRequest,
    UpdateModelProviderStatusRequest,
)
from nemo_helix_plugin.projects.client import AsyncProjectsClient
from nemo_helix_plugin.projects.types import CreateProjectRequest
from nhx.common.auth import AuthContext
from nhx.core.models.api.service.model_provider_service import ModelProviderService
from nhx.core.models.entities import ModelProvider as ModelProviderEntity
from nhx.core.models.schemas import CreateModelProviderRequest as ServerCreateRequest
from nhx.core.models.service import ModelsService
from nhx.testing import ClientContext, create_test_client

pytestmark = pytest.mark.time_machine("2026-01-01T00:00:00Z", tick=False)


@pytest.fixture
def clients():
    with create_test_client(ModelsService, client_type=ClientContext) as context:
        yield context


@pytest.fixture
def client(clients):
    return AsyncModelsClient.from_client(clients.async_client)


@pytest.fixture
async def provider(client):
    return (
        await client.create_provider(
            workspace="default",
            body=CreateModelProviderRequest.model_validate(
                {
                    "name": "provider",
                    "host_url": "https://old.example/v1",
                    "description": "keep me",
                    "request_path_rewrite_rules": {"default_prefix": "/custom/v1"},
                    "enabled_models": ["model"],
                    "required_extra_headers": {"X-Required": "keep"},
                    "default_extra_body": {"temperature": 0.1},
                    "status": "READY",
                    "status_message": "healthy",
                }
            ),
        )
    ).data()


@pytest.mark.parametrize(
    "changes,expected_project",
    [
        ({"description": "changed"}, "first-project"),
        ({"project": "second-project"}, "second-project"),
        ({"project": None}, "first-project"),
    ],
)
async def test_patch_project_omission_replacement_and_null(clients, client, changes, expected_project):
    projects_client = AsyncProjectsClient.from_client(clients.async_client)
    for name in ("first-project", "second-project"):
        await projects_client.create_project(workspace="default", body=CreateProjectRequest(name=name))
    original = (
        await client.create_provider(
            workspace="default",
            body=CreateModelProviderRequest(
                name="project-provider", host_url="https://example.com", project="first-project"
            ),
        )
    ).data()
    assert original.project == "first-project"
    response = await clients.async_client.http_client.patch(
        "/apis/models/v2/workspaces/default/providers/project-provider", json=changes
    )
    stored = (await client.get_provider(workspace="default", name=original.name)).data()
    assert stored.project == expected_project
    if "project" in changes and changes["project"] is None:
        assert response.status_code == 422, response.text
        assert stored == original
    else:
        assert response.status_code == 200, response.text
        assert response.json()["project"] == expected_project
        assert stored.db_version == original.db_version + 1


async def test_patch_preserves_omitted_fields_and_resets_connection_status(client, provider):
    updated = (
        await client.patch_provider(
            workspace="default", name=provider.name, body=PatchModelProviderRequest(host_url="https://new.example")
        )
    ).data()
    assert updated.host_url == "https://new.example"
    assert updated.description == provider.description
    assert updated.request_path_rewrite_rules == provider.request_path_rewrite_rules
    assert updated.required_extra_headers == provider.required_extra_headers
    assert updated.default_extra_body == provider.default_extra_body
    assert updated.enabled_models == provider.enabled_models
    assert updated.status == "CREATED"
    assert updated.db_version == provider.db_version + 1


async def test_patch_null_clears_nullable_fields_and_maps_replace(client, provider):
    updated = (
        await client.patch_provider(
            workspace="default",
            name=provider.name,
            body=PatchModelProviderRequest.model_validate(
                {
                    "description": None,
                    "enabled_models": None,
                    "request_path_rewrite_rules": None,
                    "required_extra_headers": {},
                    "default_extra_body": {"seed": 4},
                }
            ),
        )
    ).data()
    assert updated.description is updated.enabled_models is updated.request_path_rewrite_rules is None
    assert updated.required_extra_headers == {}
    assert updated.default_extra_body == {"seed": 4}
    assert updated.status == "READY" and updated.status_message == "healthy"


async def test_patch_auth_header_format_restarts_discovery(client, provider):
    await client.update_provider_status(
        workspace="default", name=provider.name, body=UpdateModelProviderStatusRequest(status=ModelProviderStatus.LOST)
    )
    updated = (
        await client.patch_provider(
            workspace="default",
            name=provider.name,
            body=PatchModelProviderRequest(auth_header_format="X-Api-Key: <auth_secret>"),
        )
    ).data()
    assert updated.auth_header_format == "X-Api-Key: <auth_secret>"
    assert updated.status == "CREATED"


@pytest.mark.parametrize("legacy", [False, True])
async def test_patch_retained_secret_denied_before_mutation_and_auth_context_refresh(
    clients, client, monkeypatch, legacy
):
    # Seed credentials without a route access check; the PATCH must perform that check itself.
    service = ModelProviderService(clients.entity_client)
    created = await service.create_model_provider(
        ServerCreateRequest(
            name="protected",
            host_url="https://old.example",
            api_key_secret_name="retained-key",
            auth_header_format="X-Key: <auth_secret>",
            status="READY",
        ),
        "default",
        auth_context=AuthContext(principal_id="previous-owner"),
    )
    if legacy:
        entity = await clients.entity_client.get(ModelProviderEntity, workspace="default", name=created.name)
        entity.backend_config = None
        entity.host_url = "https://old.example"
        entity.api_key_secret_name = "retained-key"
        entity.auth_header_format = "X-Key: <auth_secret>"
        await clients.entity_client.update(entity)
    before = await clients.entity_client.get(ModelProviderEntity, workspace="default", name=created.name)
    denied = AsyncMock(side_effect=PermissionError("no access to retained key"))
    monkeypatch.setattr("nhx.core.models.api.v2.providers.check_secret_access", denied)
    with pytest.raises(PermissionDeniedError):
        await client.patch_provider(
            workspace="default", name=created.name, body=PatchModelProviderRequest(host_url="https://untrusted.example")
        )
    denied.assert_awaited_once()
    assert denied.call_args.args[1:] == ("retained-key", "default")
    after = await clients.entity_client.get(ModelProviderEntity, workspace="default", name=created.name)
    assert after.model_dump() == before.model_dump()
    assert after.db_version == before.db_version

    allowed = AsyncMock()
    monkeypatch.setattr("nhx.core.models.api.v2.providers.check_secret_access", allowed)
    await client.patch_provider(
        workspace="default",
        name=created.name,
        body=PatchModelProviderRequest.model_validate({"backend_config": {"host_url": "https://new.example"}}),
    )
    allowed.assert_awaited_once()
    stored = await clients.entity_client.get(ModelProviderEntity, workspace="default", name=created.name)
    assert stored.http_config.api_key_secret_name == "retained-key"
    assert stored.http_config.auth_header_format == "X-Key: <auth_secret>"
    assert stored.auth_context is not None and stored.auth_context.principal_id != "previous-owner"
    assert stored.host_url is None  # Legacy storage migrates only on the authorized write.


async def test_patch_explicit_secret_clear_does_not_access_old_secret(clients, client, monkeypatch):
    await ModelProviderService(clients.entity_client).create_model_provider(
        ServerCreateRequest(name="protected", host_url="https://old.example", api_key_secret_name="old-key"), "default"
    )
    check = AsyncMock(side_effect=AssertionError("cleared credential must not be accessed"))
    monkeypatch.setattr("nhx.core.models.api.v2.providers.check_secret_access", check)
    updated = (
        await client.patch_provider(
            workspace="default",
            name="protected",
            body=PatchModelProviderRequest(host_url="https://new.example", api_key_secret_name=None),
        )
    ).data()
    assert updated.http_config.api_key_secret_name is None
    check.assert_not_awaited()


async def test_patch_backend_switch_and_nested_merge(client, provider):
    switched = (
        await client.patch_provider(
            workspace="default",
            name=provider.name,
            body=PatchModelProviderRequest.model_validate(
                {
                    "backend_type": "aws_bedrock_runtime",
                    "backend_config": {
                        "region": "us-east-1",
                        "model_discovery": {"direct_models": False, "geographic_profiles": True},
                    },
                }
            ),
        )
    ).data()
    assert switched.host_url is switched.api_key_secret_name is None
    merged = (
        await client.patch_provider(
            workspace="default",
            name=provider.name,
            body=PatchModelProviderRequest.model_validate(
                {"backend_config": {"model_discovery": {"global_profiles": True}}}
            ),
        )
    ).data()
    assert merged.backend_config.region == "us-east-1"
    assert merged.backend_config.model_discovery.model_dump() == {
        "direct_models": False,
        "geographic_profiles": True,
        "global_profiles": True,
    }
    mantle = (
        await client.patch_provider(
            workspace="default",
            name=provider.name,
            body=PatchModelProviderRequest.model_validate({"backend_type": "aws_bedrock_mantle", "backend_config": {}}),
        )
    ).data()
    assert mantle.backend_config.model_dump() == {"region": None, "endpoint_url": None}
    http = (
        await client.patch_provider(
            workspace="default",
            name=provider.name,
            body=PatchModelProviderRequest.model_validate(
                {"backend_type": "generic_http", "backend_config": {"host_url": "https://http.example"}}
            ),
        )
    ).data()
    assert http.host_url == "https://http.example" and http.api_key_secret_name is None
    assert http.request_path_rewrite_rules == provider.request_path_rewrite_rules


@pytest.mark.parametrize(
    "payload",
    [
        {"backend_type": "aws_bedrock_runtime"},
        {"backend_config": {"region": None}},
        {"backend_config": {"host_url": "not-a-url"}},
        {"backend_config": {"auth_header_format": "invalid"}},
        {"backend_type": "aws_bedrock_runtime", "backend_config": {}, "calls_back_as_caller": True},
        {"backend_type": "aws_bedrock_runtime", "backend_config": {}, "api_key_secret_name": None},
        {"backend_type": "aws_bedrock_runtime", "backend_config": {"endpoint_url": "http://bad.example"}},
        {"backend_type": "aws_bedrock_mantle", "backend_config": {"model_discovery": {"direct_models": True}}},
        {"host_url": None},
        {"backend_config": None},
        {"status": "READY"},
        {"status_message": "message"},
        {"calls_back_as_caller": None},
        {"unknown": "value"},
        {"name": "renamed"},
    ],
)
async def test_invalid_patch_has_no_storage_effect(clients, client, provider, payload):
    response = await clients.async_client.http_client.patch(
        "/apis/models/v2/workspaces/default/providers/provider", json=payload
    )
    assert response.status_code == 422, response.text
    assert (await client.get_provider(workspace="default", name=provider.name)).data() == provider


async def test_patch_missing_is_404_not_upsert(client):
    with pytest.raises(NotFoundError):
        await client.patch_provider(
            workspace="default", name="missing", body=PatchModelProviderRequest(host_url="https://example.com")
        )
    with pytest.raises(NotFoundError):
        await client.get_provider(workspace="default", name="missing")


@pytest.mark.parametrize("change_secret", [False, True])
async def test_patch_conflicting_write_returns_409_without_overwriting(
    clients, client, provider, monkeypatch, change_secret
):
    # Force a storage write between snapshot/authorization and persistence, with identical timestamps.
    original_update = clients.entity_client.update
    original_patch = ModelProviderService.patch_model_provider

    async def patch_with_race(service, *args, **kwargs):
        original_service_update = service.entity_client.update

        async def racing_update(entity):
            current = await clients.entity_client.get(ModelProviderEntity, workspace="default", name=provider.name)
            current.description = "concurrent update"
            if change_secret:
                # Authorization checked the earlier connection, not this new credential.
                current.backend_config = current.http_config.model_copy(update={"api_key_secret_name": "new-key"})
            await original_update(current)
            return await original_service_update(entity)

        monkeypatch.setattr(service.entity_client, "update", racing_update)
        return await original_patch(service, *args, **kwargs)

    monkeypatch.setattr(ModelProviderService, "patch_model_provider", patch_with_race)
    with pytest.raises(ConflictError):
        await client.patch_provider(
            workspace="default", name=provider.name, body=PatchModelProviderRequest(host_url="https://new.example")
        )
    stored = (await client.get_provider(workspace="default", name=provider.name)).data()
    assert stored.host_url == provider.host_url
    assert stored.description == "concurrent update"
    assert stored.api_key_secret_name == ("new-key" if change_secret else None)
    assert stored.updated_at == provider.updated_at


@pytest.mark.parametrize("backend_type", ["aws_bedrock_runtime", "aws_bedrock_mantle"])
async def test_patch_aws_nullable_fields_and_switch_requires_full_http_config(clients, client, backend_type):
    await client.create_provider(
        workspace="default",
        body=CreateModelProviderRequest.model_validate(
            {
                "name": "aws-provider",
                "backend_type": backend_type,
                "backend_config": {"region": "us-east-1", "endpoint_url": "https://proxy.example"},
            }
        ),
    )
    updated = (
        await client.patch_provider(
            workspace="default",
            name="aws-provider",
            body=PatchModelProviderRequest.model_validate({"backend_config": {"region": None, "endpoint_url": None}}),
        )
    ).data()
    assert updated.backend_config.region is updated.backend_config.endpoint_url is None
    for payload in (
        {"backend_type": "generic_http", "backend_config": {}},
        {"backend_type": "generic_http", "backend_config": {}, "host_url": "https://flat.example"},
        {"host_url": "https://flat.example"},
    ):
        response = await clients.async_client.http_client.patch(
            "/apis/models/v2/workspaces/default/providers/aws-provider", json=payload
        )
        assert response.status_code == 422, response.text
    assert (await client.get_provider(workspace="default", name="aws-provider")).data() == updated


async def test_patch_rejects_reserved_headers_without_mutating(client, clients, provider):
    for name in ("required_extra_headers", "default_extra_headers"):
        response = await clients.async_client.http_client.patch(
            "/apis/models/v2/workspaces/default/providers/provider", json={name: {"Authorization": "value"}}
        )
        assert response.status_code == 400, response.text
    assert (await client.get_provider(workspace="default", name=provider.name)).data() == provider


async def test_backend_switch_does_not_inherit_http_credentials(clients, client, monkeypatch):
    await ModelProviderService(clients.entity_client).create_model_provider(
        ServerCreateRequest(name="protected", host_url="https://old.example", api_key_secret_name="old-key"), "default"
    )
    check = AsyncMock(side_effect=AssertionError("AWS must not inherit or read HTTP secrets"))
    monkeypatch.setattr("nhx.core.models.api.v2.providers.check_secret_access", check)
    switched = (
        await client.patch_provider(
            workspace="default",
            name="protected",
            body=PatchModelProviderRequest.model_validate({"backend_type": "aws_bedrock_mantle", "backend_config": {}}),
        )
    ).data()
    assert switched.api_key_secret_name is switched.host_url is None
    check.assert_not_awaited()


async def test_patch_empty_preserves_provider_configuration(client, provider):
    updated = (
        await client.patch_provider(workspace="default", name=provider.name, body=PatchModelProviderRequest())
    ).data()
    assert updated.model_dump(exclude={"db_version"}) == provider.model_dump(exclude={"db_version"})


async def test_deployment_repoint_preserves_rules_through_patch(clients, client, provider):
    from unittest.mock import Mock

    from nemo_helix_plugin.models.types import ModelDeployment
    from nhx.core.models.config import ControllerConfig
    from nhx.core.models.controllers.backends.registry import BackendRegistry
    from nhx.core.models.controllers.deployment_reconciler import ModelDeploymentReconciler
    from nhx.core.models.controllers.entity_cache import ModelEntityCache

    deployment = ModelDeployment.model_validate(
        {
            "name": "deployment",
            "workspace": "default",
            "config": "config",
            "config_version": 1,
            "entity_version": 1,
            "model_provider_id": "default/provider",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
    )
    reconciler = ModelDeploymentReconciler(
        clients.async_client,
        Mock(spec=BackendRegistry),
        ControllerConfig(),
        Mock(spec=ModelEntityCache),
        lambda: None,
    )
    assert (
        await reconciler._ensure_model_provider(deployment, "https://deployment.example", provider)
        == "default/provider"
    )
    updated = (await client.get_provider(workspace="default", name="provider")).data()
    assert updated.host_url == "https://deployment.example"
    assert updated.description == provider.description
    assert updated.required_extra_headers == provider.required_extra_headers
    assert updated.default_extra_body == provider.default_extra_body
    assert updated.request_path_rewrite_rules == provider.request_path_rewrite_rules
    assert updated.enabled_models == provider.enabled_models
