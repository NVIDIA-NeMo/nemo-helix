# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ModelProvider service with mocked EntityClient."""

from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from nhx.common.auth import AuthContext
from nhx.common.entities.client import EntityClient, EntityConflictError, EntityNotFoundError
from nhx.common.provider_credentials import ProviderCredentialAuthorization
from nhx.core.models.api.service.model_provider_service import (
    ModelProviderService,
    ModelProviderValidationError,
)
from nhx.core.models.entities import Model
from nhx.core.models.entities import ModelProvider as ModelProviderEntity
from nhx.core.models.schemas import (
    CreateModelProviderRequest,
    DeleteModelProviderRequest,
    GetModelProviderRequest,
    ModelProvider,
    ModelProviderStatus,
    PatchModelProviderRequest,
    ServedModelMapping,
    UpdateModelProviderStatusRequest,
    UpsertModelProviderRequest,
)


def create_provider_entity(
    entity_id: str = "provider-id-123",
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
    **kwargs: Any,
) -> ModelProviderEntity:
    """Helper to create ModelProviderEntity with proper private attributes."""
    entity = ModelProviderEntity(**kwargs)
    entity._id = entity_id
    entity._created_at = created_at or datetime(2026, 1, 1, tzinfo=timezone.utc)
    entity._updated_at = updated_at or datetime(2026, 1, 1, tzinfo=timezone.utc)
    return entity


@pytest.fixture
def mock_entity_client() -> AsyncMock:
    """Create a mock EntityClient for testing."""
    mock = AsyncMock(spec=EntityClient)
    return mock


@pytest.fixture
def model_provider_service(mock_entity_client):
    """Create a ModelProviderService with mocked EntityClient."""
    return ModelProviderService(mock_entity_client)


@pytest.fixture
def sample_create_request():
    """Create a sample CreateModelProviderRequest for testing."""
    return CreateModelProviderRequest(
        name="test-provider",
        project="test-project",
        description="A test model provider",
        host_url="https://api.example.com/v1",
        api_key="sk-test123456789",
        enabled_models=["model1", "model2"],
    )


@pytest.fixture
def sample_provider_entity():
    """Create a sample ModelProvider entity for testing."""
    return create_provider_entity(
        name="test-provider",
        workspace="default",
        project="test-project",
        description="A test model provider",
        host_url="https://api.example.com/v1",
        api_key_secret_name="test-api-key-id",
        served_models=[],
        enabled_models=["model1", "model2"],
        status=ModelProviderStatus.CREATED,
        status_message="Model provider created",
    )


@pytest.mark.asyncio
async def test_migrate_provider_connection_preserves_representation_and_status(mock_entity_client):
    entity = create_provider_entity(
        name="provider",
        workspace="default",
        host_url="https://example.com/v1",
        api_key_secret_name="key",
        status=ModelProviderStatus.READY,
    )
    mock_entity_client.get.return_value = entity
    mock_entity_client.update.side_effect = lambda value: value
    service = ModelProviderService(mock_entity_client)
    request = UpsertModelProviderRequest.model_validate(
        {"backend_config": {"host_url": "https://example.com/v1", "api_key_secret_name": "key"}}
    )

    nested = await service.upsert_model_provider("default", "provider", request)

    assert nested.host_url == "https://example.com/v1"
    assert nested.api_key_secret_name == "key"
    assert entity.host_url is None
    assert entity.api_key_secret_name is None
    assert nested.backend_config == request.backend_config
    assert nested.status == ModelProviderStatus.READY
    assert entity.model_dump()["backend_config"]["api_key_secret_name"] == "key"

    legacy = await service.upsert_model_provider(
        "default", "provider", UpsertModelProviderRequest(host_url="https://example.com/v1", api_key_secret_name="key")
    )
    assert legacy.backend_config == request.backend_config
    assert legacy.host_url == "https://example.com/v1"
    assert legacy.status == ModelProviderStatus.READY


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_nested", [False, True])
@pytest.mark.parametrize("legacy,nested", [("B", None), (None, "B"), ("B", "B")])
async def test_update_authorizes_resolved_configuration_and_persists_only_nested(
    mock_entity_client, stored_nested, legacy, nested
):
    old = {"host_url": "https://A.example", "api_key_secret_name": "A-key"}
    fields: dict[str, Any] = {"backend_config": old} if stored_nested else old
    entity = create_provider_entity(name="provider", workspace="default", **fields)
    mock_entity_client.get.return_value = entity
    mock_entity_client.update.side_effect = lambda value: value
    authorize = AsyncMock(
        return_value=ProviderCredentialAuthorization(
            host_url="https://B.example",
            secret_name="B-key",
            secret_id="secret-b",
            authorizer=AuthContext(principal_id="alice@example.test"),
        )
    )
    result = await ModelProviderService(mock_entity_client).upsert_model_provider(
        "default",
        "provider",
        UpsertModelProviderRequest.model_validate(
            {
                **({"host_url": f"https://{legacy}.example", "api_key_secret_name": f"{legacy}-key"} if legacy else {}),
                **(
                    {
                        "backend_config": {
                            "host_url": f"https://{nested}.example",
                            "api_key_secret_name": f"{nested}-key",
                        }
                    }
                    if nested
                    else {}
                ),
            }
        ),
        authorize_connection=authorize,
    )
    assert authorize.await_args is not None
    connection = authorize.await_args.args[0]
    assert connection.host_url == "https://B.example"
    assert connection.api_key_secret_name == "B-key"
    assert entity.host_url is None and entity.api_key_secret_name is None
    assert result.host_url == result.backend_config.host_url == "https://B.example"


@pytest.mark.asyncio
@pytest.mark.parametrize("repair_nested", [False, True])
@pytest.mark.parametrize(
    "invalid_field,invalid_value",
    [("host_url", "historical-host"), ("auth_header_format", "X-Key: {{ auth_secret | upper }}")],
)
async def test_update_repairs_historical_connection_using_one_representation(
    mock_entity_client, repair_nested, invalid_field, invalid_value
):
    old: dict[str, Any] = {"host_url": "https://example.com", "auth_header_format": "X-Key: <auth_secret>"}
    old[invalid_field] = invalid_value
    repaired = {"host_url": "https://example.com", "auth_header_format": "X-Key: <auth_secret>"}
    entity = create_provider_entity(name="provider", workspace="default", **old)
    mock_entity_client.get.return_value = entity
    mock_entity_client.update.side_effect = lambda value: value
    request = UpsertModelProviderRequest.model_validate({"backend_config": repaired} if repair_nested else repaired)
    result = await ModelProviderService(mock_entity_client).upsert_model_provider("default", "provider", request)
    assert result.http_config.model_dump()[invalid_field] == repaired[invalid_field]


@pytest.mark.asyncio
async def test_denied_resolved_connection_does_not_mutate_storage(mock_entity_client):
    entity = create_provider_entity(name="provider", workspace="default", host_url="https://old.example")
    before = entity.model_dump()
    mock_entity_client.get.return_value = entity
    with pytest.raises(PermissionError):
        await ModelProviderService(mock_entity_client).upsert_model_provider(
            "default",
            "provider",
            UpsertModelProviderRequest(host_url="https://new.example", api_key_secret_name="key"),
            authorize_connection=AsyncMock(side_effect=PermissionError("denied")),
        )
    assert entity.model_dump() == before
    mock_entity_client.update.assert_not_awaited()


@pytest.mark.asyncio
async def test_nested_connection_change_resets_status(mock_entity_client):
    entity = create_provider_entity(
        name="provider", workspace="default", host_url="https://old.example", status=ModelProviderStatus.READY
    )
    mock_entity_client.get.return_value = entity
    mock_entity_client.update.side_effect = lambda value: value
    service = ModelProviderService(mock_entity_client)
    result = await service.upsert_model_provider(
        "default",
        "provider",
        UpsertModelProviderRequest.model_validate({"backend_config": {"host_url": "https://new.example"}}),
    )
    assert result.status == ModelProviderStatus.CREATED
    assert result.http_config.host_url == "https://new.example"


@pytest.mark.asyncio
async def test_create_model_provider_success(
    model_provider_service, mock_entity_client, sample_create_request, sample_provider_entity
):
    """Test successful model provider creation."""
    # Arrange
    mock_entity_client.get.side_effect = EntityNotFoundError("Entity not found")
    mock_entity_client.create.return_value = sample_provider_entity

    # Act
    result = await model_provider_service.create_model_provider(sample_create_request, "default")

    # Assert
    assert result is not None
    assert isinstance(result, ModelProvider)
    assert result.name == sample_create_request.name
    assert result.workspace == sample_provider_entity.workspace
    mock_entity_client.create.assert_called_once()
    call_args = mock_entity_client.create.call_args[0][0]
    assert isinstance(call_args, ModelProviderEntity)
    assert call_args.name == sample_create_request.name


@pytest.mark.asyncio
async def test_create_model_provider_conflict_error(
    model_provider_service, mock_entity_client, sample_create_request, sample_provider_entity
):
    """Test that EntityConflictError is converted to ValueError."""
    # Arrange
    mock_entity_client.get.return_value = sample_provider_entity  # Provider already exists

    # Act & Assert
    with pytest.raises(ValueError, match="already exists"):
        await model_provider_service.create_model_provider(sample_create_request, "default")

    mock_entity_client.create.assert_not_called()


@pytest.mark.asyncio
async def test_get_model_provider_found(model_provider_service, mock_entity_client, sample_provider_entity):
    """Test retrieving an existing model provider."""
    # Arrange
    mock_entity_client.get.return_value = sample_provider_entity
    get_request = GetModelProviderRequest(workspace="default", name="test-provider")

    # Act
    result = await model_provider_service.get_model_provider(get_request)

    # Assert
    assert result is not None
    assert isinstance(result, ModelProvider)
    assert result.name == sample_provider_entity.name
    mock_entity_client.get.assert_called_once_with(ModelProviderEntity, workspace="default", name="test-provider")


@pytest.mark.asyncio
async def test_get_model_provider_not_found(model_provider_service, mock_entity_client):
    """Test retrieving a non-existent model provider."""
    # Arrange
    mock_entity_client.get.side_effect = EntityNotFoundError("Entity not found")
    get_request = GetModelProviderRequest(workspace="default", name="nonexistent")

    # Act
    result = await model_provider_service.get_model_provider(get_request)

    # Assert
    assert result is None


@pytest.mark.asyncio
async def test_list_model_providers_empty(model_provider_service, mock_entity_client):
    """Test listing model providers when none exist."""
    # Arrange
    mock_result = MagicMock()
    mock_result.data = []
    mock_result.pagination = MagicMock()
    mock_result.pagination.page = 1
    mock_result.pagination.page_size = 100
    mock_result.pagination.total_pages = 0
    mock_result.pagination.total_results = 0
    mock_entity_client.list.return_value = mock_result

    # Act
    result = await model_provider_service.list_model_providers(workspace="default")

    # Assert
    assert result.data == []
    assert result.pagination.total_results == 0
    mock_entity_client.list.assert_called_once()


@pytest.mark.asyncio
async def test_list_model_providers_with_data(model_provider_service, mock_entity_client, sample_provider_entity):
    """Test listing model providers with data."""
    # Arrange
    mock_result = MagicMock()
    mock_result.data = [sample_provider_entity]
    mock_result.pagination = MagicMock()
    mock_result.pagination.page = 1
    mock_result.pagination.page_size = 100
    mock_result.pagination.total_pages = 1
    mock_result.pagination.total_results = 1
    mock_entity_client.list.return_value = mock_result

    # Act
    result = await model_provider_service.list_model_providers(workspace="default")

    # Assert
    assert len(result.data) == 1
    assert result.data[0].name == sample_provider_entity.name
    assert result.pagination.total_results == 1


@pytest.mark.asyncio
async def test_upsert_model_provider_create_new(model_provider_service, mock_entity_client, sample_provider_entity):
    """Test upserting a new model provider (creates it)."""
    # Arrange
    mock_entity_client.get.side_effect = EntityNotFoundError("Entity not found")
    mock_entity_client.create.return_value = sample_provider_entity

    upsert_request = UpsertModelProviderRequest(
        description="New description",
        host_url="https://api.new.com/v1",
        api_key="sk-new123456789",
        enabled_models=["new-model"],
    )

    # Act
    result = await model_provider_service.upsert_model_provider("default", "test-provider", upsert_request)

    # Assert
    assert result is not None
    mock_entity_client.create.assert_called_once()
    call_args = mock_entity_client.create.call_args[0][0]
    assert call_args.name == "test-provider"
    assert call_args.workspace == "default"


@pytest.mark.asyncio
async def test_upsert_model_provider_update_existing(
    model_provider_service, mock_entity_client, sample_provider_entity
):
    """Test upserting an existing model provider (updates it)."""
    # Arrange
    mock_entity_client.get.return_value = sample_provider_entity
    updated_entity = create_provider_entity(
        entity_id=sample_provider_entity.id,
        name=sample_provider_entity.name,
        workspace=sample_provider_entity.workspace,
        project="updated-project",
        description="Updated description",
        host_url="https://api.updated.com/v1",
        api_key_secret_name="new-secret-name",
        served_models=[],
        enabled_models=["updated-model"],
        status=ModelProviderStatus.CREATED,
        status_message="Model provider created",
        created_at=sample_provider_entity.created_at,
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    mock_entity_client.update.return_value = updated_entity

    upsert_request = UpsertModelProviderRequest(
        project="updated-project",
        description="Updated description",
        host_url="https://api.updated.com/v1",
        api_key_secret_name="new-secret-name",
        enabled_models=["updated-model"],
    )

    # Act
    result = await model_provider_service.upsert_model_provider("default", "test-provider", upsert_request)

    # Assert
    assert result is not None
    assert result.description == "Updated description"
    mock_entity_client.update.assert_called_once()


@pytest.mark.asyncio
async def test_upsert_resets_status_to_created_on_host_url_change(
    model_provider_service, mock_entity_client, sample_provider_entity
):
    """Editing a READY provider's host_url must reset status to CREATED, ignoring any incoming
    status (Studio's edit modal re-sends the old status), so the reconciler re-evaluates."""
    # Existing provider is READY.
    sample_provider_entity.host_url = "https://api.old.com/v1"
    sample_provider_entity.api_key_secret_name = "secret-a"
    sample_provider_entity.status = ModelProviderStatus.READY
    sample_provider_entity.status_message = "ready"
    mock_entity_client.get.return_value = sample_provider_entity
    mock_entity_client.update.side_effect = lambda entity: entity

    upsert_request = UpsertModelProviderRequest(
        host_url="https://api.new.com/v1",  # changed
        api_key_secret_name="secret-a",  # unchanged
        status=ModelProviderStatus.READY,  # stale status re-sent by the edit modal
        status_message="ready",
    )

    await model_provider_service.upsert_model_provider("default", "test-provider", upsert_request)

    updated = mock_entity_client.update.call_args[0][0]
    assert updated.status == ModelProviderStatus.CREATED
    assert updated.http_config.host_url == "https://api.new.com/v1"
    assert updated.host_url is None


@pytest.mark.asyncio
async def test_upsert_resets_status_to_created_on_api_key_change(
    model_provider_service, mock_entity_client, sample_provider_entity
):
    """Rotating a READY provider's api_key_secret_name must reset status to CREATED."""
    sample_provider_entity.host_url = "https://api.example.com/v1"
    sample_provider_entity.api_key_secret_name = "secret-old"
    sample_provider_entity.status = ModelProviderStatus.READY
    sample_provider_entity.status_message = "ready"
    mock_entity_client.get.return_value = sample_provider_entity
    mock_entity_client.update.side_effect = lambda entity: entity

    upsert_request = UpsertModelProviderRequest(
        host_url="https://api.example.com/v1",  # unchanged
        api_key_secret_name="secret-new",  # rotated
        status=ModelProviderStatus.READY,  # stale status re-sent
        status_message="ready",
    )

    await model_provider_service.upsert_model_provider("default", "test-provider", upsert_request)

    updated = mock_entity_client.update.call_args[0][0]
    assert updated.status == ModelProviderStatus.CREATED
    assert updated.http_config.api_key_secret_name == "secret-new"
    assert updated.api_key_secret_name is None


@pytest.mark.asyncio
async def test_upsert_preserves_status_when_connection_unchanged(
    model_provider_service, mock_entity_client, sample_provider_entity
):
    """When neither host_url nor api_key_secret_name changes, an incoming status is honored
    verbatim (no spurious reset) — e.g. a metadata-only edit of a READY provider stays READY."""
    sample_provider_entity.host_url = "https://api.example.com/v1"
    sample_provider_entity.api_key_secret_name = "secret-a"
    sample_provider_entity.status = ModelProviderStatus.READY
    sample_provider_entity.status_message = "ready"
    mock_entity_client.get.return_value = sample_provider_entity
    mock_entity_client.update.side_effect = lambda entity: entity

    upsert_request = UpsertModelProviderRequest(
        host_url="https://api.example.com/v1",  # unchanged
        api_key_secret_name="secret-a",  # unchanged
        description="just a description tweak",
        status=ModelProviderStatus.READY,
        status_message="ready",
    )

    await model_provider_service.upsert_model_provider("default", "test-provider", upsert_request)

    updated = mock_entity_client.update.call_args[0][0]
    assert updated.status == ModelProviderStatus.READY


@pytest.mark.asyncio
async def test_upsert_status_omitted_metadata_edit_preserves_existing_status(
    model_provider_service, mock_entity_client, sample_provider_entity
):
    """Mirror the real post-fix Studio edit payload: the edit modal now OMITS status entirely
    (status=None). On a metadata-only edit (connection unchanged), the existing status must be
    preserved — a READY provider stays READY, not reset to CREATED."""
    sample_provider_entity.host_url = "https://api.example.com/v1"
    sample_provider_entity.api_key_secret_name = "secret-a"
    sample_provider_entity.status = ModelProviderStatus.READY
    sample_provider_entity.status_message = "ready"
    mock_entity_client.get.return_value = sample_provider_entity
    mock_entity_client.update.side_effect = lambda entity: entity

    upsert_request = UpsertModelProviderRequest(
        host_url="https://api.example.com/v1",  # unchanged
        api_key_secret_name="secret-a",  # unchanged
        description="just a description tweak",
        # status/status_message deliberately omitted — exactly what the edit modal now sends.
    )

    await model_provider_service.upsert_model_provider("default", "test-provider", upsert_request)

    updated = mock_entity_client.update.call_args[0][0]
    assert updated.status == ModelProviderStatus.READY


@pytest.mark.asyncio
async def test_upsert_status_omitted_still_resets_on_key_change(
    model_provider_service, mock_entity_client, sample_provider_entity
):
    """Even with status omitted (the new modal payload), a key/host change still resets to
    CREATED so the reconciler re-evaluates the rotated credential."""
    sample_provider_entity.host_url = "https://api.example.com/v1"
    sample_provider_entity.api_key_secret_name = "secret-old"
    sample_provider_entity.status = ModelProviderStatus.READY
    sample_provider_entity.status_message = "ready"
    mock_entity_client.get.return_value = sample_provider_entity
    mock_entity_client.update.side_effect = lambda entity: entity

    upsert_request = UpsertModelProviderRequest(
        host_url="https://api.example.com/v1",  # unchanged
        api_key_secret_name="secret-new",  # rotated
        # status omitted — the reset must come from the connection-change detection, not a caller.
    )

    await model_provider_service.upsert_model_provider("default", "test-provider", upsert_request)

    updated = mock_entity_client.update.call_args[0][0]
    assert updated.status == ModelProviderStatus.CREATED


@pytest.mark.asyncio
async def test_delete_model_provider_success(model_provider_service, mock_entity_client, sample_provider_entity):
    """Test successful model provider deletion."""
    # Arrange
    mock_entity_client.get.return_value = sample_provider_entity
    mock_entity_client.delete_by_id.return_value = None
    delete_request = DeleteModelProviderRequest(workspace="default", name="test-provider")

    # Act
    result = await model_provider_service.delete_model_provider(delete_request)

    # Assert
    assert result is True
    mock_entity_client.delete_by_id.assert_called_once_with(
        ModelProviderEntity, sample_provider_entity.id, expected_db_version=sample_provider_entity.db_version
    )


@pytest.mark.asyncio
async def test_delete_model_provider_retries_when_the_provider_changes_underneath(
    model_provider_service, mock_entity_client
):
    """A status write landing between the read and the delete is re-read, not surfaced as a conflict."""
    stale = create_provider_entity(name="test-provider", workspace="default", host_url="https://api.example.com/v1")
    stale._db_version = 1
    current = create_provider_entity(name="test-provider", workspace="default", host_url="https://api.example.com/v1")
    current._db_version = 2
    mock_entity_client.get.return_value = stale
    mock_entity_client.get_by_id.return_value = current
    mock_entity_client.delete_by_id.side_effect = [EntityConflictError("version changed"), None]

    result = await model_provider_service.delete_model_provider(
        DeleteModelProviderRequest(workspace="default", name="test-provider")
    )

    assert result is True
    assert mock_entity_client.delete_by_id.call_args_list == [
        call(ModelProviderEntity, mock_entity_client.get.return_value.id, expected_db_version=1),
        call(ModelProviderEntity, mock_entity_client.get.return_value.id, expected_db_version=2),
    ]


@pytest.mark.asyncio
async def test_delete_model_provider_gives_up_on_a_persistent_conflict(
    model_provider_service, mock_entity_client, sample_provider_entity
):
    """Conflicts on every attempt are a real concurrent edit, so the conflict reaches the caller."""
    mock_entity_client.get.return_value = sample_provider_entity
    mock_entity_client.get_by_id.return_value = sample_provider_entity
    mock_entity_client.delete_by_id.side_effect = EntityConflictError("version changed")

    with pytest.raises(EntityConflictError):
        await model_provider_service.delete_model_provider(
            DeleteModelProviderRequest(workspace="default", name="test-provider")
        )

    assert mock_entity_client.delete_by_id.call_count == 3


@pytest.mark.asyncio
async def test_delete_model_provider_not_found(model_provider_service, mock_entity_client):
    """Test deleting a non-existent model provider."""
    # Arrange
    mock_entity_client.get.side_effect = EntityNotFoundError("Entity not found")
    delete_request = DeleteModelProviderRequest(workspace="default", name="nonexistent")

    # Act
    result = await model_provider_service.delete_model_provider(delete_request)

    # Assert
    assert result is False
    mock_entity_client.delete_by_id.assert_not_called()


@pytest.mark.asyncio
async def test_update_model_provider_status_success(model_provider_service, mock_entity_client, sample_provider_entity):
    """Test successful model provider status fields update."""
    # Arrange
    mock_entity_client.get.return_value = sample_provider_entity

    served_models = [
        ServedModelMapping(model_entity_id="default/model-1", served_model_name="nvidia/model-1"),
        ServedModelMapping(model_entity_id="default/model-2", served_model_name="meta/model-2"),
    ]

    updated_entity = create_provider_entity(
        entity_id=sample_provider_entity.id,
        name=sample_provider_entity.name,
        workspace=sample_provider_entity.workspace,
        project=sample_provider_entity.project,
        description=sample_provider_entity.description,
        host_url=sample_provider_entity.host_url,
        api_key_secret_name=sample_provider_entity.api_key_secret_name,
        served_models=served_models,
        enabled_models=sample_provider_entity.enabled_models,
        model_deployment_id="deployment-123",
        status=ModelProviderStatus.READY,
        status_message="All models discovered",
        created_at=sample_provider_entity.created_at,
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    mock_entity_client.update.return_value = updated_entity

    request = UpdateModelProviderStatusRequest(
        model_deployment_id="deployment-123",
        served_models=served_models,
        status=ModelProviderStatus.READY,
        status_message="All models discovered",
    )

    # Act
    result = await model_provider_service.update_model_provider_status("default", "test-provider", request)

    # Assert
    assert result is not None
    assert result.status == ModelProviderStatus.READY
    assert result.status_message == "All models discovered"
    assert result.model_deployment_id == "deployment-123"
    mock_entity_client.update.assert_called_once()


@pytest.mark.asyncio
async def test_update_model_provider_status_partial(model_provider_service, mock_entity_client, sample_provider_entity):
    """Test partial update of status fields (only served_models)."""
    # Arrange
    mock_entity_client.get.return_value = sample_provider_entity
    served_models = [ServedModelMapping(model_entity_id="default/model-1", served_model_name="nvidia/model-1")]

    updated_entity = create_provider_entity(
        entity_id=sample_provider_entity.id,
        name=sample_provider_entity.name,
        workspace=sample_provider_entity.workspace,
        project=sample_provider_entity.project,
        description=sample_provider_entity.description,
        host_url=sample_provider_entity.host_url,
        api_key_secret_name=sample_provider_entity.api_key_secret_name,
        served_models=served_models,
        enabled_models=sample_provider_entity.enabled_models,
        status=sample_provider_entity.status,
        status_message=sample_provider_entity.status_message,
        created_at=sample_provider_entity.created_at,
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    mock_entity_client.update.return_value = updated_entity

    request = UpdateModelProviderStatusRequest(served_models=served_models)

    # Act
    result = await model_provider_service.update_model_provider_status("default", "test-provider", request)

    # Assert
    assert result is not None
    assert len(result.served_models) == 1
    mock_entity_client.update.assert_called_once()


@pytest.mark.asyncio
async def test_update_model_provider_status_not_found(model_provider_service, mock_entity_client):
    """Test updating status fields of a non-existent model provider."""
    # Arrange
    mock_entity_client.get.side_effect = EntityNotFoundError("Entity not found")
    request = UpdateModelProviderStatusRequest(status=ModelProviderStatus.READY, status_message="Ready")

    # Act
    result = await model_provider_service.update_model_provider_status("default", "nonexistent", request)

    # Assert
    assert result is None
    mock_entity_client.update.assert_not_called()


@pytest.mark.asyncio
async def test_create_model_provider_without_api_key(model_provider_service, mock_entity_client):
    """Test creating a model provider without an API key secret name."""
    # Arrange
    request = CreateModelProviderRequest(
        name="test-provider",
        host_url="https://api.example.com/v1",
        # No api_key_secret_name provided
    )

    created_entity = create_provider_entity(
        name="test-provider",
        workspace="default",
        host_url="https://api.example.com/v1",
        api_key_secret_name=None,  # No API key secret name
        served_models=[],
        status=ModelProviderStatus.CREATED,
        status_message="Model provider created",
    )
    mock_entity_client.get.side_effect = EntityNotFoundError("Entity not found")
    mock_entity_client.create.return_value = created_entity

    # Act
    result = await model_provider_service.create_model_provider(request, "default")

    # Assert
    assert result is not None
    assert result.api_key_secret_name is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header_key,field_name,expected_error",
    [
        ("Authorization", "default_extra_headers", "Authorization header is not allowed"),
        ("authorization", "default_extra_headers", "Authorization header is not allowed"),
        ("AUTHORIZATION", "default_extra_headers", "Authorization header is not allowed"),
        ("Authorization", "required_extra_headers", "Authorization header is not allowed"),
        ("Cookie", "default_extra_headers", "Cookie header is not allowed"),
        ("cookie", "default_extra_headers", "Cookie header is not allowed"),
        ("COOKIE", "required_extra_headers", "Cookie header is not allowed"),
    ],
)
async def test_create_model_provider_rejects_reserved_headers(
    model_provider_service, header_key, field_name, expected_error
):
    """Test that create_model_provider rejects reserved headers (case-insensitive)."""
    kwargs = {field_name: {header_key: "some-value"}}
    request = CreateModelProviderRequest(
        name="test-provider",
        host_url="https://api.example.com/v1",
        **kwargs,
    )

    with pytest.raises(ModelProviderValidationError) as exc_info:
        await model_provider_service.create_model_provider(request, "default")

    assert expected_error in str(exc_info.value)
    assert field_name in str(exc_info.value)


@pytest.mark.asyncio
async def test_create_model_provider_accepts_valid_extra_headers(
    model_provider_service, mock_entity_client, sample_provider_entity
):
    """Test that create_model_provider accepts valid headers (non-Authorization, None, empty)."""
    mock_entity_client.get.side_effect = EntityNotFoundError("Entity not found")
    mock_entity_client.create.return_value = sample_provider_entity

    request = CreateModelProviderRequest(
        name="test-provider",
        host_url="https://api.example.com/v1",
        default_extra_headers={"X-Custom-Header": "value"},
        required_extra_headers={},
    )

    result = await model_provider_service.create_model_provider(request, "default")
    assert result is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header_key,field_name,expected_error",
    [
        ("Authorization", "default_extra_headers", "Authorization header is not allowed"),
        ("Authorization", "required_extra_headers", "Authorization header is not allowed"),
        ("Cookie", "default_extra_headers", "Cookie header is not allowed"),
        ("Cookie", "required_extra_headers", "Cookie header is not allowed"),
    ],
)
async def test_upsert_model_provider_rejects_reserved_headers(
    model_provider_service, header_key, field_name, expected_error
):
    """Test that upsert_model_provider rejects reserved headers."""
    kwargs = {field_name: {header_key: "some-value"}}
    request = UpsertModelProviderRequest(host_url="https://api.example.com/v1", **kwargs)

    with pytest.raises(ModelProviderValidationError) as exc_info:
        await model_provider_service.upsert_model_provider("default", "test-provider", request)

    assert expected_error in str(exc_info.value)
    assert field_name in str(exc_info.value)


# --- Model entity cleanup on provider deletion ---


def _create_model_entity(
    name: str = "test-model",
    workspace: str = "default",
    model_providers: list[str] | None = None,
    **kwargs: Any,
) -> Model:
    """Helper to create a Model entity for testing."""
    model = Model(
        name=name,
        workspace=workspace,
        model_providers=model_providers or [],
        **kwargs,
    )
    model._id = f"model-{name}"
    model._created_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    model._updated_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return model


def _make_entity_get_dispatcher(
    provider: ModelProviderEntity,
    models: dict[str, Model] | None = None,
):
    """Build a mock side_effect for entity_client.get that dispatches by entity type.

    Returns the given provider for ModelProviderEntity lookups.
    For Model lookups, returns matching entries from *models* (keyed by name),
    raising EntityNotFoundError when no match exists.
    """

    async def _dispatch(entity_type, **kwargs):
        if entity_type is ModelProviderEntity:
            return provider
        if entity_type is Model and models:
            name = kwargs.get("name")
            if name in models:
                return models[name]
        raise EntityNotFoundError("not found")

    return _dispatch


@pytest.mark.asyncio
async def test_delete_provider_unlinks_shared_model_entity(model_provider_service, mock_entity_client):
    """Deleting a provider preserves models that are served by another provider."""
    model_entity = _create_model_entity(
        name="my-model",
        workspace="ws",
        model_providers=["ws/provider-to-delete", "ws/other-provider"],
    )
    provider_entity = create_provider_entity(
        name="provider-to-delete",
        workspace="ws",
        host_url="https://api.example.com/v1",
        served_models=[
            ServedModelMapping(model_entity_id="ws/my-model", served_model_name="my-model"),
        ],
        status=ModelProviderStatus.READY,
    )

    mock_entity_client.get.side_effect = _make_entity_get_dispatcher(provider_entity, {"my-model": model_entity})
    mock_entity_client.update.return_value = model_entity
    mock_entity_client.delete_by_id.return_value = None

    request = DeleteModelProviderRequest(workspace="ws", name="provider-to-delete")
    result = await model_provider_service.delete_model_provider(request)

    assert result is True
    mock_entity_client.update.assert_called_once()
    updated_model = mock_entity_client.update.call_args[0][0]
    assert updated_model.model_providers == ["ws/other-provider"]
    mock_entity_client.delete_by_id.assert_called_once_with(
        ModelProviderEntity, provider_entity.id, expected_db_version=provider_entity.db_version
    )


@pytest.mark.asyncio
async def test_delete_provider_deletes_exclusively_served_model_entity(model_provider_service, mock_entity_client):
    """Deleting a provider deletes a model entity when no other provider serves it."""
    model_entity = _create_model_entity(
        name="my-model",
        workspace="ws",
        model_providers=["ws/provider-to-delete"],
    )
    provider_entity = create_provider_entity(
        name="provider-to-delete",
        workspace="ws",
        host_url="https://api.example.com/v1",
        served_models=[
            ServedModelMapping(model_entity_id="ws/my-model", served_model_name="my-model"),
        ],
        status=ModelProviderStatus.READY,
    )

    mock_entity_client.get.side_effect = _make_entity_get_dispatcher(provider_entity, {"my-model": model_entity})
    mock_entity_client.delete_by_id.return_value = None

    request = DeleteModelProviderRequest(workspace="ws", name="provider-to-delete")
    result = await model_provider_service.delete_model_provider(request)

    assert result is True
    mock_entity_client.update.assert_not_called()
    assert mock_entity_client.delete_by_id.call_args_list == [
        call(ModelProviderEntity, provider_entity.id, expected_db_version=provider_entity.db_version),
        call(Model, model_entity.id, expected_db_version=model_entity.db_version),
    ]


@pytest.mark.asyncio
async def test_delete_provider_deletes_associated_model_that_is_already_orphaned(
    model_provider_service, mock_entity_client
):
    """Deleting a provider deletes its associated models when they already have no providers."""
    model_entity = _create_model_entity(
        name="orphaned-model",
        workspace="ws",
        model_providers=[],
    )
    provider_entity = create_provider_entity(
        name="provider-to-delete",
        workspace="ws",
        host_url="https://api.example.com/v1",
        served_models=[
            ServedModelMapping(model_entity_id="ws/orphaned-model", served_model_name="orphaned-model"),
        ],
        status=ModelProviderStatus.READY,
    )

    mock_entity_client.get.side_effect = _make_entity_get_dispatcher(provider_entity, {"orphaned-model": model_entity})
    mock_entity_client.delete_by_id.return_value = None

    result = await model_provider_service.delete_model_provider(
        DeleteModelProviderRequest(workspace="ws", name="provider-to-delete")
    )

    assert result is True
    mock_entity_client.update.assert_not_called()
    assert mock_entity_client.delete_by_id.call_args_list == [
        call(ModelProviderEntity, provider_entity.id, expected_db_version=provider_entity.db_version),
        call(Model, model_entity.id, expected_db_version=model_entity.db_version),
    ]


@pytest.mark.asyncio
async def test_delete_provider_deletes_exclusively_served_user_model_entity(model_provider_service, mock_entity_client):
    """Deleting a provider deletes a user-created model when no other provider serves it."""
    model_entity = _create_model_entity(
        name="user-model",
        workspace="ws",
        description="User-managed model metadata",
        model_providers=["ws/provider-to-delete"],
    )
    provider_entity = create_provider_entity(
        name="provider-to-delete",
        workspace="ws",
        host_url="https://api.example.com/v1",
        served_models=[
            ServedModelMapping(model_entity_id="ws/user-model", served_model_name="user-model"),
        ],
        status=ModelProviderStatus.READY,
    )

    mock_entity_client.get.side_effect = _make_entity_get_dispatcher(provider_entity, {"user-model": model_entity})
    mock_entity_client.delete_by_id.return_value = None

    result = await model_provider_service.delete_model_provider(
        DeleteModelProviderRequest(workspace="ws", name="provider-to-delete")
    )

    assert result is True
    mock_entity_client.update.assert_not_called()
    assert mock_entity_client.delete_by_id.call_args_list == [
        call(ModelProviderEntity, provider_entity.id, expected_db_version=provider_entity.db_version),
        call(Model, model_entity.id, expected_db_version=model_entity.db_version),
    ]


@pytest.mark.asyncio
async def test_delete_deployment_provider_unlinks_exclusively_served_model_entity(
    model_provider_service, mock_entity_client
):
    """Deleting a deployment provider keeps its model even when no other provider serves it."""
    model_entity = _create_model_entity(
        name="deployed-model",
        workspace="ws",
        model_providers=["ws/deployment-provider"],
    )
    provider_entity = create_provider_entity(
        name="deployment-provider",
        workspace="ws",
        host_url="https://api.example.com/v1",
        model_deployment_id="ws/deployment",
        served_models=[
            ServedModelMapping(model_entity_id="ws/deployed-model", served_model_name="deployed-model"),
        ],
        status=ModelProviderStatus.READY,
    )

    mock_entity_client.get.side_effect = _make_entity_get_dispatcher(provider_entity, {"deployed-model": model_entity})
    mock_entity_client.update.return_value = model_entity
    mock_entity_client.delete_by_id.return_value = None

    result = await model_provider_service.delete_model_provider(
        DeleteModelProviderRequest(workspace="ws", name="deployment-provider")
    )

    assert result is True
    mock_entity_client.update.assert_called_once()
    updated_model = mock_entity_client.update.call_args[0][0]
    assert updated_model.model_providers == []
    mock_entity_client.delete_by_id.assert_called_once_with(
        ModelProviderEntity, provider_entity.id, expected_db_version=provider_entity.db_version
    )


@pytest.mark.asyncio
async def test_delete_deployment_provider_keeps_already_unlinked_model_entity(
    model_provider_service, mock_entity_client
):
    """Deleting a deployment provider keeps a model the deployment teardown already unlinked."""
    model_entity = _create_model_entity(
        name="deployed-model",
        workspace="ws",
        fileset="ws/deployed-model-weights",
        model_providers=[],
    )
    provider_entity = create_provider_entity(
        name="deployment-provider",
        workspace="ws",
        host_url="https://api.example.com/v1",
        model_deployment_id="ws/deployment",
        served_models=[
            ServedModelMapping(model_entity_id="ws/deployed-model", served_model_name="deployed-model"),
        ],
        status=ModelProviderStatus.READY,
    )

    mock_entity_client.get.side_effect = _make_entity_get_dispatcher(provider_entity, {"deployed-model": model_entity})
    mock_entity_client.delete_by_id.return_value = None

    result = await model_provider_service.delete_model_provider(
        DeleteModelProviderRequest(workspace="ws", name="deployment-provider")
    )

    assert result is True
    mock_entity_client.update.assert_not_called()
    mock_entity_client.delete_by_id.assert_called_once_with(
        ModelProviderEntity, provider_entity.id, expected_db_version=provider_entity.db_version
    )


@pytest.mark.asyncio
async def test_delete_provider_conflict_leaves_model_entity_references(model_provider_service, mock_entity_client):
    """A stale provider version must not clean up linked model references."""
    model_entity = _create_model_entity(
        name="my-model",
        workspace="ws",
        model_providers=["ws/provider-to-delete", "ws/other-provider"],
    )
    provider_entity = create_provider_entity(
        name="provider-to-delete",
        workspace="ws",
        host_url="https://api.example.com/v1",
        served_models=[
            ServedModelMapping(model_entity_id="ws/my-model", served_model_name="my-model"),
        ],
        status=ModelProviderStatus.READY,
    )

    mock_entity_client.get.side_effect = _make_entity_get_dispatcher(provider_entity, {"my-model": model_entity})
    mock_entity_client.delete_by_id.side_effect = EntityConflictError("stale version")

    request = DeleteModelProviderRequest(workspace="ws", name="provider-to-delete")
    with pytest.raises(EntityConflictError):
        await model_provider_service.delete_model_provider(request)

    mock_entity_client.update.assert_not_called()
    assert model_entity.model_providers == ["ws/provider-to-delete", "ws/other-provider"]


@pytest.mark.asyncio
async def test_delete_provider_no_served_models_skips_cleanup(
    model_provider_service, mock_entity_client, sample_provider_entity
):
    """When the provider has no served_models the delete proceeds without cleanup queries."""
    mock_entity_client.get.return_value = sample_provider_entity  # served_models=[]
    mock_entity_client.delete_by_id.return_value = None

    request = DeleteModelProviderRequest(workspace="default", name="test-provider")
    result = await model_provider_service.delete_model_provider(request)

    assert result is True
    mock_entity_client.update.assert_not_called()
    mock_entity_client.delete_by_id.assert_called_once()


@pytest.mark.asyncio
async def test_delete_provider_cleanup_missing_model_entity(model_provider_service, mock_entity_client):
    """Cleanup gracefully skips model entities that no longer exist."""
    provider_entity = create_provider_entity(
        name="my-provider",
        workspace="ws",
        host_url="https://api.example.com/v1",
        served_models=[
            ServedModelMapping(model_entity_id="ws/gone-model", served_model_name="gone-model"),
        ],
        status=ModelProviderStatus.READY,
    )

    mock_entity_client.get.side_effect = _make_entity_get_dispatcher(provider_entity)
    mock_entity_client.delete_by_id.return_value = None

    request = DeleteModelProviderRequest(workspace="ws", name="my-provider")
    result = await model_provider_service.delete_model_provider(request)

    assert result is True
    mock_entity_client.update.assert_not_called()
    mock_entity_client.delete_by_id.assert_called_once()


@pytest.mark.asyncio
async def test_delete_provider_cleanup_provider_not_in_model_providers(model_provider_service, mock_entity_client):
    """Cleanup skips update when the model entity doesn't reference the provider."""
    model_entity = _create_model_entity(
        name="my-model",
        workspace="ws",
        model_providers=["ws/some-other-provider"],
    )
    provider_entity = create_provider_entity(
        name="my-provider",
        workspace="ws",
        host_url="https://api.example.com/v1",
        served_models=[
            ServedModelMapping(model_entity_id="ws/my-model", served_model_name="my-model"),
        ],
        status=ModelProviderStatus.READY,
    )

    mock_entity_client.get.side_effect = _make_entity_get_dispatcher(provider_entity, {"my-model": model_entity})
    mock_entity_client.delete_by_id.return_value = None

    request = DeleteModelProviderRequest(workspace="ws", name="my-provider")
    result = await model_provider_service.delete_model_provider(request)

    assert result is True
    mock_entity_client.update.assert_not_called()
    mock_entity_client.delete_by_id.assert_called_once_with(
        ModelProviderEntity, provider_entity.id, expected_db_version=provider_entity.db_version
    )


@pytest.mark.asyncio
async def test_delete_provider_cleanup_malformed_model_entity_id(model_provider_service, mock_entity_client):
    """Cleanup skips model entities with malformed model_entity_id (no slash separator)."""
    provider_entity = create_provider_entity(
        name="my-provider",
        workspace="ws",
        host_url="https://api.example.com/v1",
        served_models=[
            ServedModelMapping(model_entity_id="no-slash-here", served_model_name="bad-model"),
        ],
        status=ModelProviderStatus.READY,
    )

    mock_entity_client.get.return_value = provider_entity
    mock_entity_client.delete_by_id.return_value = None

    request = DeleteModelProviderRequest(workspace="ws", name="my-provider")
    result = await model_provider_service.delete_model_provider(request)

    assert result is True
    mock_entity_client.update.assert_not_called()
    mock_entity_client.delete_by_id.assert_called_once_with(
        ModelProviderEntity, provider_entity.id, expected_db_version=provider_entity.db_version
    )


@pytest.mark.asyncio
async def test_delete_provider_cleanup_error_does_not_block_deletion(model_provider_service, mock_entity_client):
    """A failure during model entity cleanup must not prevent the provider from being deleted."""
    provider_entity = create_provider_entity(
        name="my-provider",
        workspace="ws",
        host_url="https://api.example.com/v1",
        served_models=[
            ServedModelMapping(model_entity_id="ws/model-a", served_model_name="model-a"),
        ],
        status=ModelProviderStatus.READY,
    )

    call_count = 0

    async def _failing_model_get(entity_type, **kwargs):
        nonlocal call_count
        if entity_type is ModelProviderEntity:
            return provider_entity
        call_count += 1
        raise RuntimeError("transient entity-store error")

    mock_entity_client.get.side_effect = _failing_model_get
    mock_entity_client.delete_by_id.return_value = None

    request = DeleteModelProviderRequest(workspace="ws", name="my-provider")
    result = await model_provider_service.delete_model_provider(request)

    assert result is True
    assert call_count == 1
    mock_entity_client.delete_by_id.assert_called_once_with(
        ModelProviderEntity, provider_entity.id, expected_db_version=provider_entity.db_version
    )


@pytest.mark.asyncio
async def test_delete_provider_cleans_up_multiple_model_entities(model_provider_service, mock_entity_client):
    """Deletion removes exclusive models and unlinks shared models."""
    model_a = _create_model_entity(
        name="model-a",
        workspace="ws",
        model_providers=["ws/prov"],
    )
    model_b = _create_model_entity(name="model-b", workspace="ws", model_providers=["ws/prov", "ws/other"])
    provider_entity = create_provider_entity(
        name="prov",
        workspace="ws",
        host_url="https://api.example.com/v1",
        served_models=[
            ServedModelMapping(model_entity_id="ws/model-a", served_model_name="model-a"),
            ServedModelMapping(model_entity_id="ws/model-b", served_model_name="model-b"),
        ],
        status=ModelProviderStatus.READY,
    )

    mock_entity_client.get.side_effect = _make_entity_get_dispatcher(
        provider_entity, {"model-a": model_a, "model-b": model_b}
    )
    mock_entity_client.update.return_value = model_a
    mock_entity_client.delete_by_id.return_value = None

    request = DeleteModelProviderRequest(workspace="ws", name="prov")
    result = await model_provider_service.delete_model_provider(request)

    assert result is True
    mock_entity_client.update.assert_called_once_with(model_b)
    assert model_b.model_providers == ["ws/other"]
    assert mock_entity_client.delete_by_id.call_args_list == [
        call(ModelProviderEntity, provider_entity.id, expected_db_version=provider_entity.db_version),
        call(Model, model_a.id, expected_db_version=model_a.db_version),
    ]


@pytest.mark.asyncio
async def test_delete_provider_retry_cannot_select_a_replacement(model_provider_service, mock_entity_client):
    """After a conflict, the retry follows the original ID even if its name has been reused."""
    original = create_provider_entity(
        entity_id="original-id", name="provider", workspace="default", host_url="https://api.example.com/v1"
    )
    mock_entity_client.get.return_value = original
    mock_entity_client.delete_by_id.side_effect = EntityConflictError("changed")
    mock_entity_client.get_by_id.side_effect = EntityNotFoundError("original deleted")

    result = await model_provider_service.delete_model_provider(
        DeleteModelProviderRequest(workspace="default", name="provider")
    )

    assert result is False
    mock_entity_client.get.assert_awaited_once()
    mock_entity_client.get_by_id.assert_awaited_once_with(ModelProviderEntity, "original-id")
    mock_entity_client.delete_by_id.assert_awaited_once_with(
        ModelProviderEntity, "original-id", expected_db_version=original.db_version
    )


@pytest.mark.asyncio
async def test_bedrock_create_and_update_are_canonical_schema_only(mock_entity_client):
    from nemo_helix_plugin.models.backends import BedrockRuntimeBackendConfig

    mock_entity_client.get.side_effect = EntityNotFoundError("missing")
    mock_entity_client.create.side_effect = lambda value: create_provider_entity(**value.model_dump())
    service = ModelProviderService(mock_entity_client)
    created = await service.create_model_provider(
        CreateModelProviderRequest.model_validate({"name": "bedrock", "backend_type": "aws_bedrock_runtime"}), "default"
    )
    assert isinstance(created.backend_config, BedrockRuntimeBackendConfig)
    assert created.backend_config.region is None
    assert created.host_url is created.api_key_secret_name is created.auth_header_format is None
    entity = create_provider_entity(
        name="bedrock",
        workspace="default",
        backend_type=created.backend_type,
        backend_config=created.backend_config,
        status=ModelProviderStatus.READY,
    )
    mock_entity_client.get.side_effect = None
    mock_entity_client.get.return_value = entity
    mock_entity_client.update.side_effect = lambda value: value
    authorize = AsyncMock(return_value=None)
    updated = await service.upsert_model_provider(
        "default",
        "bedrock",
        UpsertModelProviderRequest.model_validate(
            {"backend_type": "aws_bedrock_runtime", "backend_config": {"region": "us-east-1"}}
        ),
        authorize_connection=authorize,
    )
    authorize.assert_awaited_once_with(updated.backend_config)
    assert updated.status == ModelProviderStatus.CREATED
    assert isinstance(entity.backend_config, BedrockRuntimeBackendConfig)
    assert entity.backend_config.region == "us-east-1"
    assert entity.host_url is entity.api_key_secret_name is None


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_type", ["aws_bedrock_runtime", "aws_bedrock_mantle"])
async def test_http_to_aws_does_not_inherit_router_flag_or_mutate_before_authorization(
    mock_entity_client, backend_type
):
    from nhx.core.models.api.service.model_provider_service import ModelProviderConnectionError

    entity = create_provider_entity(
        name="provider", workspace="default", host_url="https://example.com", calls_back_as_caller=True
    )
    mock_entity_client.get.return_value = entity
    service = ModelProviderService(mock_entity_client)
    with pytest.raises(ModelProviderConnectionError, match="calls_back_as_caller"):
        await service.upsert_model_provider(
            "default", "provider", UpsertModelProviderRequest(backend_type=backend_type)
        )
    mock_entity_client.update.assert_not_called()
    with pytest.raises(PermissionError):
        await service.upsert_model_provider(
            "default",
            "provider",
            UpsertModelProviderRequest(backend_type=backend_type, calls_back_as_caller=False),
            authorize_connection=AsyncMock(side_effect=PermissionError()),
        )
    assert entity.host_url == "https://example.com" and entity.calls_back_as_caller
    assert entity.backend_type == "generic_http"


@pytest.mark.parametrize("backend_type", ["generic_http", "aws_bedrock_runtime", "aws_bedrock_mantle"])
@pytest.mark.parametrize("put_create", [False, True])
async def test_request_path_rules_crud_replacement_roundtrip(mock_entity_client, backend_type, put_create):
    """Rules survive canonical storage and read projections; PUT omission resets, not merges."""
    connection = {"host_url": "https://example.com"} if backend_type == "generic_http" else {"region": "us-west-2"}
    rules = {"default_prefix": "/v1", "model_prefix_overrides": [{"model_pattern": "family-*", "prefix": "/custom/v1"}]}
    values = {"backend_type": backend_type, "backend_config": connection, "request_path_rewrite_rules": rules}
    mock_entity_client.get.side_effect = EntityNotFoundError("missing")
    mock_entity_client.create.side_effect = lambda value: create_provider_entity(**value.model_dump())
    mock_entity_client.update.side_effect = lambda value: value
    service = ModelProviderService(mock_entity_client)
    if put_create:
        created = await service.upsert_model_provider(
            "default", "provider", UpsertModelProviderRequest.model_validate(values)
        )
    else:
        created = await service.create_model_provider(
            CreateModelProviderRequest.model_validate({"name": "provider", **values}), "default"
        )
    assert created.request_path_rewrite_rules is not None
    assert created.request_path_rewrite_rules.model_dump() == rules
    saved = mock_entity_client.create.call_args.args[0]
    assert saved.model_dump()["request_path_rewrite_rules"] == rules
    entity = create_provider_entity(**saved.model_dump())
    mock_entity_client.get.side_effect = None
    mock_entity_client.get.return_value = entity
    read = await service.get_model_provider(GetModelProviderRequest(workspace="default", name="provider"))
    assert read is not None
    assert read.request_path_rewrite_rules == created.request_path_rewrite_rules
    for replacement in ({"default_prefix": "/repaired"}, {}, None):
        updated = await service.upsert_model_provider(
            "default",
            "provider",
            UpsertModelProviderRequest.model_validate({**values, "request_path_rewrite_rules": replacement}),
        )
        assert updated.request_path_rewrite_rules == entity.request_path_rewrite_rules
        if replacement is None:
            assert updated.request_path_rewrite_rules is None
        else:
            assert updated.request_path_rewrite_rules is not None
            assert updated.request_path_rewrite_rules.default_prefix == replacement.get("default_prefix", "")
            assert updated.request_path_rewrite_rules.model_prefix_overrides == []
    await service.upsert_model_provider("default", "provider", UpsertModelProviderRequest.model_validate(values))
    omitted = await service.upsert_model_provider(
        "default",
        "provider",
        UpsertModelProviderRequest.model_validate({"backend_type": backend_type, "backend_config": connection}),
    )
    assert omitted.request_path_rewrite_rules is None


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_replacement_preserves_creator_and_hides_credential_authorization(
    partial,
    mock_entity_client,
    sample_provider_entity,
):
    creator = AuthContext(principal_id="alice@example.test")
    authorizer = AuthContext(principal_id="bob@example.test")
    sample_provider_entity._created_by = creator.principal_id
    sample_provider_entity.with_auth_context(creator)
    auth_context_client = AsyncMock(spec=EntityClient)
    auth_context_client.get.return_value = sample_provider_entity
    mock_entity_client.update.return_value = sample_provider_entity
    service = ModelProviderService(mock_entity_client, auth_context_client=auth_context_client)
    request = UpsertModelProviderRequest(
        host_url="https://new.example.test",
        api_key_secret_name="new-key",
    )
    authorization = ProviderCredentialAuthorization(
        host_url=request.http_config.host_url,
        secret_name="new-key",
        secret_id="new-secret-id",
        authorizer=authorizer,
    )

    authorize = AsyncMock(return_value=authorization)
    if partial:
        sample_provider_entity.api_key_secret_name = "new-key"
        result = await service.patch_model_provider(
            "default",
            sample_provider_entity.name,
            PatchModelProviderRequest(host_url=request.http_config.host_url),
            auth_context=authorizer,
            authorize_connection=authorize,
        )
    else:
        result = await service.upsert_model_provider(
            "default",
            sample_provider_entity.name,
            request,
            auth_context=authorizer,
            authorize_connection=authorize,
        )
    authorize.assert_awaited_once_with(request.http_config)
    assert result.auth_context is not None
    assert result.auth_context.principal_id == creator.principal_id
    assert set(result.auth_context.service_attributes["models"]) == {"revision"}
    assert authorizer.principal_id not in result.auth_context.model_dump_json()
    assert sample_provider_entity.auth_context is not None
    assert sample_provider_entity.auth_context.principal_id == creator.principal_id
    assert sample_provider_entity.auth_context.service_attributes["models"] == authorization.model_dump(mode="json")
    mock_entity_client.update.assert_awaited_once_with(sample_provider_entity)
