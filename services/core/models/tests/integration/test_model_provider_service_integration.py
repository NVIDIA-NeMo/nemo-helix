# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for ModelProvider service with in-memory EntityClient."""

import pytest
from nhx.common.api.common import Page
from nhx.common.api.filter import parse_json_filter
from nhx.common.entities.client import EntityConflictError, EntityNotFoundError
from nhx.core.models.api.service.model_provider_service import ModelProviderService
from nhx.core.models.entities import Model
from nhx.core.models.entities import ModelProvider as ModelProviderEntity
from nhx.core.models.schemas import (
    CreateModelProviderRequest,
    DeleteModelProviderRequest,
    GetModelProviderRequest,
    ModelProviderFilter,
    ModelProviderStatus,
    ServedModelMapping,
    UpdateModelProviderStatusRequest,
    UpsertModelProviderRequest,
)
from nhx.core.secrets.service import SecretsService
from nhx.testing import ClientContext, create_test_client

pytestmark = pytest.mark.time_machine("2026-01-01T00:00:00Z", tick=False)


@pytest.fixture
def client_context(secrets_service_config) -> ClientContext:
    """Create a ClientContext backed by in-memory storage for integration testing."""
    workspaces = ["default", "workspace1", "workspace2"]
    with create_test_client(
        SecretsService,
        client_type=ClientContext,
        workspaces=workspaces,
        service_configs={SecretsService: secrets_service_config},
    ) as ctx:
        yield ctx


@pytest.fixture
def model_provider_service(client_context):
    """Create a ModelProviderService with test EntityClient."""
    return ModelProviderService(client_context.entity_client)


@pytest.fixture
def sample_create_request():
    """Create a sample CreateModelProviderRequest for testing."""
    return CreateModelProviderRequest(
        name="test-provider",
        project="test-project",
        description="A test model provider",
        host_url="https://api.example.com/v1",
        api_key_secret_name="test-api-key-secret",
        enabled_models=["model1", "model2"],
    )


@pytest.mark.asyncio
async def test_nested_provider_persists_and_round_trips(model_provider_service):
    config = {"host_url": "https://nested.example/v1", "auth_header_format": "X-Key: <auth_secret>"}
    await model_provider_service.create_model_provider(
        CreateModelProviderRequest.model_validate({"name": "nested-provider", "backend_config": config}), "default"
    )
    retrieved = await model_provider_service.get_model_provider(
        GetModelProviderRequest(workspace="default", name="nested-provider")
    )
    assert retrieved is not None
    assert retrieved.host_url == config["host_url"]
    assert retrieved.auth_header_format == config["auth_header_format"]
    assert retrieved.backend_config is not None
    assert retrieved.backend_config.host_url == config["host_url"]
    assert retrieved.backend_config.auth_header_format == config["auth_header_format"]
    listed = await model_provider_service.list_model_providers("default")
    assert listed.data[0].backend_config == retrieved.backend_config

    await model_provider_service.upsert_model_provider(
        "default", "nested-provider", UpsertModelProviderRequest(host_url="https://legacy.example/v1")
    )
    migrated = await model_provider_service.get_model_provider(
        GetModelProviderRequest(workspace="default", name="nested-provider")
    )
    assert migrated is not None
    assert migrated.backend_config is not None
    assert migrated.backend_config.host_url == "https://legacy.example/v1"
    assert migrated.host_url == "https://legacy.example/v1"


@pytest.mark.asyncio
@pytest.mark.parametrize("operator", ["$eq", "$like"])
async def test_host_filter_matches_both_representations_before_pagination(
    model_provider_service, client_context, operator
):
    for name, nested in [("flat-provider", False), ("nested-provider", True), ("other-provider", True)]:
        connection = {"host_url": "https://other.example" if name == "other-provider" else "https://same.example/v1"}
        await client_context.entity_client.create(
            ModelProviderEntity(
                name=name, workspace="default", **({"backend_config": connection} if nested else connection)
            )
        )
        stored = await client_context.entity_client.get(ModelProviderEntity, name=name, workspace="default")
        assert (stored.backend_config is not None) is nested
        assert (stored.host_url is None) is nested
    value = "https://same.example/v1" if operator == "$eq" else "%same.example%"
    operation = ModelProviderFilter.translate_operation(
        parse_json_filter('{"host_url": {"' + operator + '": "' + value + '"}}')
    )
    first = await model_provider_service.list_model_providers("default", page_size=1, filter_operation=operation)
    second = await model_provider_service.list_model_providers(
        "default", page=2, page_size=1, filter_operation=operation
    )
    assert first.pagination.total_results == 2
    assert {first.data[0].name, second.data[0].name} == {"flat-provider", "nested-provider"}


@pytest.mark.asyncio
async def test_host_filter_ignores_stale_flat_host_when_nested_config_exists(model_provider_service, client_context):
    await client_context.entity_client.create(
        ModelProviderEntity(
            name="mirrored-provider",
            workspace="default",
            host_url="https://stale.example",
            backend_config={"host_url": "https://current.example"},
        )
    )
    for host, expected_count in [("stale", 0), ("current", 1)]:
        # Exercise recursion as well as both representation branches.
        operation = ModelProviderFilter.translate_operation(
            parse_json_filter('{"$and": [{"host_url": "https://' + host + '.example"}]}')
        )
        result = await model_provider_service.list_model_providers("default", filter_operation=operation)
        assert result.pagination.total_results == expected_count


@pytest.mark.asyncio
async def test_create_model_provider_integration(
    model_provider_service, sample_create_request, client_context, create_secret
):
    """Test end-to-end model provider creation."""
    # Arrange
    create_secret(client_context, "test-api-key-secret")

    # Act
    created_provider = await model_provider_service.create_model_provider(sample_create_request, "default")

    # Assert
    assert created_provider is not None
    assert created_provider.name == sample_create_request.name
    assert created_provider.workspace == "default"
    assert created_provider.project == sample_create_request.project
    assert created_provider.description == sample_create_request.description
    assert created_provider.host_url == sample_create_request.host_url
    assert created_provider.api_key_secret_name == "test-api-key-secret"
    assert created_provider.enabled_models == sample_create_request.enabled_models
    assert created_provider.status == ModelProviderStatus.CREATED
    assert created_provider.status_message == "Model provider created"
    assert created_provider.created_at is not None
    assert created_provider.updated_at is not None
    stored = await client_context.entity_client.get(
        ModelProviderEntity, name=sample_create_request.name, workspace="default"
    )
    assert stored.host_url is None
    assert stored.api_key_secret_name is None
    assert stored.backend_config.host_url == sample_create_request.host_url
    assert created_provider.backend_config.host_url == created_provider.host_url


@pytest.mark.asyncio
async def test_create_model_provider_duplicate_integration(
    model_provider_service, sample_create_request, client_context, create_secret
):
    """Test that creating duplicate model providers raises ValueError."""
    # Arrange
    create_secret(client_context, "test-api-key-secret")
    await model_provider_service.create_model_provider(sample_create_request, "default")

    # Act & Assert - try to create another with same workspace/name
    with pytest.raises(ValueError, match="already exists"):
        await model_provider_service.create_model_provider(sample_create_request, "default")


@pytest.mark.asyncio
async def test_get_model_provider_integration(
    model_provider_service, sample_create_request, client_context, create_secret
):
    """Test end-to-end model provider retrieval."""
    # Arrange
    create_secret(client_context, "test-api-key-secret")
    created_provider = await model_provider_service.create_model_provider(sample_create_request, "default")

    # Act
    get_request = GetModelProviderRequest(workspace="default", name=sample_create_request.name)
    retrieved_provider = await model_provider_service.get_model_provider(get_request)

    # Assert
    assert retrieved_provider is not None
    assert retrieved_provider.name == created_provider.name
    assert retrieved_provider.workspace == created_provider.workspace
    assert retrieved_provider.project == created_provider.project
    assert retrieved_provider.description == created_provider.description
    assert retrieved_provider.host_url == created_provider.host_url
    assert retrieved_provider.api_key_secret_name == created_provider.api_key_secret_name
    assert retrieved_provider.enabled_models == created_provider.enabled_models
    assert retrieved_provider.status == created_provider.status


@pytest.mark.asyncio
async def test_get_model_provider_not_found_integration(model_provider_service):
    """Test retrieving a non-existent model provider returns None."""
    # Act
    get_request = GetModelProviderRequest(workspace="nonexistent", name="provider")
    retrieved_provider = await model_provider_service.get_model_provider(get_request)

    # Assert
    assert retrieved_provider is None


@pytest.mark.asyncio
async def test_list_model_providers_empty_integration(model_provider_service):
    """Test listing model providers when none exist."""
    # Act
    result = await model_provider_service.list_model_providers(workspace="default")

    # Assert
    assert isinstance(result, Page)
    assert result.data == []
    assert result.pagination.total_results == 0


@pytest.mark.asyncio
async def test_list_model_providers_with_data_integration(
    model_provider_service, sample_create_request, client_context, create_secret
):
    """Test listing model providers with data."""
    # Arrange
    create_secret(client_context, "test-api-key-secret")
    created_provider = await model_provider_service.create_model_provider(sample_create_request, "default")

    # Act
    result = await model_provider_service.list_model_providers(workspace="default")

    # Assert
    assert isinstance(result, Page)
    assert len(result.data) == 1
    assert result.data[0].name == created_provider.name
    assert result.data[0].workspace == created_provider.workspace
    assert result.pagination.total_results == 1


@pytest.mark.asyncio
async def test_list_model_providers_filter_by_workspace_integration(model_provider_service):
    """Test listing model providers filtered by workspace."""
    # Arrange
    request1 = CreateModelProviderRequest(
        name="provider1",
        host_url="https://api1.example.com",
    )
    request2 = CreateModelProviderRequest(
        name="provider2",
        host_url="https://api2.example.com",
    )

    await model_provider_service.create_model_provider(request1, "workspace1")
    await model_provider_service.create_model_provider(request2, "workspace2")

    # Act
    result = await model_provider_service.list_model_providers(workspace="workspace1")

    # Assert
    assert isinstance(result, Page)
    assert len(result.data) == 1
    assert result.data[0].workspace == "workspace1"
    assert result.data[0].name == "provider1"
    assert result.pagination.total_results == 1


@pytest.mark.asyncio
async def test_upsert_model_provider_create_new_integration(model_provider_service, client_context, create_secret):
    """Test upserting a model provider when it doesn't exist (create)."""
    # Arrange
    create_secret(client_context, "upsert-api-key-secret")
    upsert_request = UpsertModelProviderRequest(
        description="A new provider",
        host_url="https://api.example.com/v1",
        api_key_secret_name="upsert-api-key-secret",
        enabled_models=["model1"],
    )

    # Act
    upserted_provider = await model_provider_service.upsert_model_provider(
        workspace="default", name="new-provider", request=upsert_request
    )

    # Assert
    assert upserted_provider is not None
    assert upserted_provider.name == "new-provider"
    assert upserted_provider.workspace == "default"
    assert upserted_provider.description == upsert_request.description
    assert upserted_provider.host_url == upsert_request.host_url
    assert upserted_provider.api_key_secret_name == "upsert-api-key-secret"
    assert upserted_provider.enabled_models == upsert_request.enabled_models


@pytest.mark.asyncio
async def test_upsert_model_provider_update_existing_integration(
    model_provider_service, sample_create_request, client_context, create_secret
):
    """Test upserting a model provider when it exists (update)."""
    # Arrange
    create_secret(client_context, "test-api-key-secret")
    create_secret(client_context, "updated-api-key-secret")
    created_provider = await model_provider_service.create_model_provider(sample_create_request, "default")

    upsert_request = UpsertModelProviderRequest(
        description="Updated description",
        host_url="https://api.updated.com/v1",
        api_key_secret_name="updated-api-key-secret",
        enabled_models=["updated-model"],
    )

    # Act
    upserted_provider = await model_provider_service.upsert_model_provider(
        "default", sample_create_request.name, upsert_request
    )

    # Assert
    assert upserted_provider is not None
    assert upserted_provider.name == created_provider.name
    assert upserted_provider.workspace == created_provider.workspace
    assert upserted_provider.description == upsert_request.description
    assert upserted_provider.host_url == upsert_request.host_url
    assert upserted_provider.api_key_secret_name == "updated-api-key-secret"
    assert upserted_provider.enabled_models == upsert_request.enabled_models


@pytest.mark.asyncio
async def test_delete_model_provider_integration(
    model_provider_service, sample_create_request, client_context, create_secret
):
    """Test end-to-end model provider deletion."""
    # Arrange
    create_secret(client_context, "test-api-key-secret")
    await model_provider_service.create_model_provider(sample_create_request, "default")

    # Act
    delete_request = DeleteModelProviderRequest(workspace="default", name=sample_create_request.name)
    deleted = await model_provider_service.delete_model_provider(delete_request)

    # Assert
    assert deleted is True

    # Verify it's actually deleted
    get_request = GetModelProviderRequest(workspace="default", name=sample_create_request.name)
    retrieved_provider = await model_provider_service.get_model_provider(get_request)
    assert retrieved_provider is None


@pytest.mark.asyncio
async def test_delete_model_provider_deletes_exclusively_served_model_integration(
    model_provider_service, sample_create_request, client_context, create_secret
):
    """Deleting a provider also deletes model entities that only it serves."""
    create_secret(client_context, "test-api-key-secret")
    provider = await model_provider_service.create_model_provider(sample_create_request, "default")
    model = await client_context.entity_client.create(
        Model(
            name="provider-model",
            workspace="default",
            model_providers=[f"default/{provider.name}"],
        )
    )
    await model_provider_service.update_model_provider_status(
        "default",
        provider.name,
        UpdateModelProviderStatusRequest(
            served_models=[
                ServedModelMapping(
                    model_entity_id=f"default/{model.name}",
                    served_model_name=model.name,
                )
            ]
        ),
    )

    deleted = await model_provider_service.delete_model_provider(
        DeleteModelProviderRequest(workspace="default", name=provider.name)
    )

    assert deleted is True
    with pytest.raises(EntityNotFoundError):
        await client_context.entity_client.get(Model, workspace="default", name=model.name)


@pytest.mark.asyncio
async def test_delete_model_provider_not_found_integration(model_provider_service):
    """Test deleting a non-existent model provider returns False."""
    # Act
    delete_request = DeleteModelProviderRequest(workspace="nonexistent", name="provider")
    deleted = await model_provider_service.delete_model_provider(delete_request)

    # Assert
    assert deleted is False


@pytest.mark.asyncio
async def test_update_model_provider_status_integration(
    model_provider_service, sample_create_request, client_context, create_secret
):
    """Test end-to-end model provider status update."""
    # Arrange
    create_secret(client_context, "test-api-key-secret")
    await model_provider_service.create_model_provider(sample_create_request, "default")

    request = UpdateModelProviderStatusRequest(
        status=ModelProviderStatus.READY,
        status_message="Provider is ready",
    )

    # Act
    updated_provider = await model_provider_service.update_model_provider_status(
        workspace="default",
        name=sample_create_request.name,
        request=request,
    )

    # Assert
    assert updated_provider is not None
    assert updated_provider.status == ModelProviderStatus.READY
    assert updated_provider.status_message == "Provider is ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("change_after_read", [False, True], ids=["stale-snapshot", "read-write-race"])
async def test_status_update_checks_discovery_revision_atomically(
    model_provider_service, monkeypatch, change_after_read
):
    service = model_provider_service
    snapshot = await service.create_model_provider(
        CreateModelProviderRequest(
            name="racing-provider", host_url="https://old.example", status=ModelProviderStatus.READY
        ),
        "default",
    )
    assert snapshot.db_version is not None
    original_update = service.entity_client.update

    async def change_endpoint():
        current = await service.entity_client.get(ModelProviderEntity, name=snapshot.name, workspace="default")
        current.host_url = "https://fixed.example"
        current.backend_config = None
        current.status = ModelProviderStatus.CREATED
        current.status_message = "Connection changed"
        return await original_update(current)

    if change_after_read:

        async def racing_update(entity):
            await change_endpoint()
            return await original_update(entity)

        monkeypatch.setattr(service.entity_client, "update", racing_update)
    else:
        await change_endpoint()

    with pytest.raises(EntityConflictError):
        await service.update_model_provider_status(
            "default",
            snapshot.name,
            UpdateModelProviderStatusRequest(
                status=ModelProviderStatus.ERROR,
                status_message="Stale failure",
                expected_db_version=snapshot.db_version,
            ),
        )
    monkeypatch.setattr(service.entity_client, "update", original_update)
    current = await service.get_model_provider(GetModelProviderRequest(workspace="default", name=snapshot.name))
    assert current is not None
    assert current.host_url == "https://fixed.example"
    assert current.status == ModelProviderStatus.CREATED
    assert current.status_message == "Connection changed"
    assert current.updated_at == snapshot.updated_at  # equal timestamps do not defeat revision protection
    assert current.db_version == snapshot.db_version + 1

    updated = await service.update_model_provider_status(
        "default",
        snapshot.name,
        UpdateModelProviderStatusRequest(status=ModelProviderStatus.READY, expected_db_version=current.db_version),
    )
    assert updated is not None and updated.status == ModelProviderStatus.READY
    assert updated.db_version == current.db_version + 1


@pytest.mark.asyncio
async def test_update_model_provider_status_not_found_integration(model_provider_service):
    """Test updating status of a non-existent model provider returns None."""
    # Arrange
    request = UpdateModelProviderStatusRequest(status=ModelProviderStatus.READY)

    # Act
    updated_provider = await model_provider_service.update_model_provider_status(
        workspace="nonexistent", name="provider", request=request
    )

    # Assert
    assert updated_provider is None


# Provider Name Tests


@pytest.mark.asyncio
async def test_create_provider_with_long_name(model_provider_service, client_context, create_secret):
    """Test that provider names work correctly with long names."""
    # Arrange
    create_secret(client_context, "long-name-api-key-secret")
    long_name = "p" * 32  # Max valid name length
    create_request = CreateModelProviderRequest(
        name=long_name,
        project="test-project",
        description="Test provider with long name",
        host_url="https://api.example.com/v1",
        api_key_secret_name="long-name-api-key-secret",
        enabled_models=["model1"],
    )

    # Act
    created_provider = await model_provider_service.create_model_provider(create_request, "default")

    # Assert - provider should be created successfully
    assert created_provider is not None
    assert created_provider.name == long_name
    assert created_provider.api_key_secret_name == "long-name-api-key-secret"


@pytest.mark.asyncio
async def test_bedrock_canonical_storage_list_and_replacement(model_provider_service, client_context):
    from nemo_helix_plugin.models.backends import BedrockRuntimeBackendConfig

    await model_provider_service.create_model_provider(
        CreateModelProviderRequest.model_validate(
            {
                "name": "bedrock",
                "backend_type": "aws_bedrock_runtime",
                "backend_config": {"region": "us-east-1", "model_discovery": {"global_profiles": True}},
            }
        ),
        "default",
    )
    stored = await client_context.entity_client.get(ModelProviderEntity, name="bedrock", workspace="default")
    assert isinstance(stored.backend_config, BedrockRuntimeBackendConfig)
    assert stored.host_url is stored.api_key_secret_name is stored.auth_header_format is None
    assert stored.backend_config.model_discovery.global_profiles is True
    read = (await model_provider_service.list_model_providers("default")).data[0]
    assert read.backend_config == stored.backend_config
    assert read.host_url is None
    await model_provider_service.upsert_model_provider(
        "default", "bedrock", UpsertModelProviderRequest.model_validate({"backend_type": "aws_bedrock_runtime"})
    )
    replaced = await client_context.entity_client.get(ModelProviderEntity, name="bedrock", workspace="default")
    assert isinstance(replaced.backend_config, BedrockRuntimeBackendConfig)
    assert replaced.backend_config.region is None
    assert replaced.backend_config.model_discovery.global_profiles is False


@pytest.mark.asyncio
async def test_mantle_storage_replacement_and_backend_transitions(model_provider_service, client_context):
    from nemo_helix_plugin.models.backends import BedrockMantleBackendConfig, BedrockRuntimeBackendConfig

    await model_provider_service.create_model_provider(
        CreateModelProviderRequest.model_validate(
            {
                "name": "mantle",
                "backend_type": "aws_bedrock_mantle",
                "backend_config": {"region": "us-east-1", "endpoint_url": "https://private.example/openai/v1"},
            }
        ),
        "default",
    )
    stored = await client_context.entity_client.get(ModelProviderEntity, name="mantle", workspace="default")
    assert isinstance(stored.backend_config, BedrockMantleBackendConfig)
    assert stored.host_url is stored.api_key_secret_name is stored.auth_header_format is None
    assert (await model_provider_service.list_model_providers("default")).data[
        0
    ].backend_config == stored.backend_config
    replaced = await model_provider_service.upsert_model_provider(
        "default", "mantle", UpsertModelProviderRequest(backend_type="aws_bedrock_mantle")
    )
    assert replaced.backend_config == BedrockMantleBackendConfig()
    runtime = await model_provider_service.upsert_model_provider(
        "default", "mantle", UpsertModelProviderRequest(backend_type="aws_bedrock_runtime")
    )
    assert isinstance(runtime.backend_config, BedrockRuntimeBackendConfig)
    http = await model_provider_service.upsert_model_provider(
        "default", "mantle", UpsertModelProviderRequest(host_url="https://http.example/v1")
    )
    assert http.host_url == http.backend_config.host_url == "https://http.example/v1"
    stored = await client_context.entity_client.get(ModelProviderEntity, name="mantle", workspace="default")
    assert stored.host_url is None  # HTTP storage stays canonical, reads mirror it.


@pytest.mark.parametrize("backend_type", ["generic_http", "aws_bedrock_runtime", "aws_bedrock_mantle"])
async def test_request_path_rules_storage_get_list_update_delete(model_provider_service, client_context, backend_type):
    connection = {"host_url": "https://example.com"} if backend_type == "generic_http" else {"region": "us-west-2"}
    rules = {"default_prefix": "/v1", "model_prefix_overrides": [{"model_pattern": "family-*", "prefix": "/custom/v1"}]}
    base = {"backend_type": backend_type, "backend_config": connection}
    created = await model_provider_service.create_model_provider(
        CreateModelProviderRequest.model_validate(
            {"name": "rewrite-provider", **base, "request_path_rewrite_rules": rules}
        ),
        "default",
    )
    stored = await client_context.entity_client.get(ModelProviderEntity, name="rewrite-provider", workspace="default")
    assert stored.model_dump()["request_path_rewrite_rules"] == rules
    retrieved = await model_provider_service.get_model_provider(
        GetModelProviderRequest(workspace="default", name="rewrite-provider")
    )
    listed = await model_provider_service.list_model_providers("default")
    assert (
        retrieved.request_path_rewrite_rules
        == created.request_path_rewrite_rules
        == listed.data[0].request_path_rewrite_rules
    )
    for replacement in ({"default_prefix": "/repaired"}, {}, None):
        await model_provider_service.upsert_model_provider(
            "default",
            "rewrite-provider",
            UpsertModelProviderRequest.model_validate({**base, "request_path_rewrite_rules": replacement}),
        )
        stored = await client_context.entity_client.get(
            ModelProviderEntity, name="rewrite-provider", workspace="default"
        )
        if replacement is None:
            assert stored.request_path_rewrite_rules is None
        else:
            assert stored.request_path_rewrite_rules is not None
            assert stored.request_path_rewrite_rules.default_prefix == replacement.get("default_prefix", "")
            assert stored.request_path_rewrite_rules.model_prefix_overrides == []
    assert await model_provider_service.delete_model_provider(
        DeleteModelProviderRequest(workspace="default", name="rewrite-provider")
    )
    assert (
        await model_provider_service.get_model_provider(
            GetModelProviderRequest(workspace="default", name="rewrite-provider")
        )
        is None
    )
