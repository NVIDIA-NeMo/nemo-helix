# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for Model (ModelEntity) API endpoints."""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from nemo_helix_plugin.client.errors import NemoTransportError
from nemo_helix_plugin.client.types import RESPONSE_VALIDATION_CONTEXT
from nemo_helix_plugin.entities.types import WORKSPACE_NOT_FOUND_CODE
from nemo_helix_plugin.models.types import ModelMetadata
from nhx.common.api.common import Page, PaginationData
from nhx.common.auth import AuthClient, AuthContext, Principal, get_auth_client
from nhx.common.auth.target import match_workspace_scoped_route
from nhx.common.entities.client import EntityConflictError, EntityNotFoundError, EntityValidationError
from nhx.common.errors.sdk_exception_handlers import register_sdk_exception_handlers
from nhx.core.models.api.service.adapter_entity_service import AdapterEntityService
from nhx.core.models.api.service.model_entity_service import ModelEntityService
from nhx.core.models.api.v2.models import router, start_update_model_spec_job
from nhx.core.models.entities import Model
from nhx.core.models.metadata.controller import LookupResult
from nhx.core.models.schemas import ModelEntity


@pytest.fixture
def mock_model_entity_service():
    """Create a mock ModelEntityService."""
    service = Mock(spec=ModelEntityService)
    service.list_model_entities = AsyncMock()
    service.get_model_entity = AsyncMock()
    service.create_model_entity = AsyncMock()
    service.update_model_entity = AsyncMock()
    service.delete_model_entity = AsyncMock()
    service.entity_client = Mock()
    service.entity_client.get = AsyncMock()
    return service


@pytest.fixture
def mock_adapter_entity_service():
    service = Mock(spec=AdapterEntityService)
    service.create_adapter = AsyncMock()
    service.delete_adapter = AsyncMock()
    service.update_adapter = AsyncMock()
    return service


@pytest.fixture
def mock_auth_client():
    """Create a mock AuthClient with auth disabled."""
    client = MagicMock(spec=AuthClient)
    client.auth_enabled = False
    client.scoped_workspace_id.return_value = None
    client.is_service_principal = False
    client.principal = Principal(id="test-principal", email="test@example.com", groups=[])
    return client


@pytest.fixture
def mock_files_client():
    """Create a mock Files client for create/update endpoints that depend on get_files_client."""
    files = AsyncMock()
    files.get_fileset.return_value = MagicMock()
    return files


@pytest.fixture
def test_app(mock_model_entity_service, mock_adapter_entity_service, mock_auth_client, mock_files_client):
    """Create a FastAPI test app with mocked dependencies."""
    from nhx.core.models.api.dependencies import (
        get_adapter_entity_service,
        get_files_client,
        get_model_entity_service,
    )

    app = FastAPI()
    # The deployed service registers these through the service base; entity
    # store validation errors rely on them to become 422 responses.
    register_sdk_exception_handlers(app)

    def override_model_entity_service():
        return mock_model_entity_service

    def override_adapter_entity_service():
        return mock_adapter_entity_service

    app.dependency_overrides[get_model_entity_service] = override_model_entity_service
    app.dependency_overrides[get_adapter_entity_service] = override_adapter_entity_service
    app.dependency_overrides[get_auth_client] = lambda: mock_auth_client
    app.dependency_overrides[get_files_client] = lambda: mock_files_client
    app.include_router(router, prefix="/apis/models")

    return app


@pytest.fixture
def client(test_app):
    """Create a test client."""
    return TestClient(test_app)


@pytest.fixture
def sample_model_entity():
    """Create a sample model entity for testing."""
    return ModelEntity(
        id="model-1",
        name="llama-3-8b-instruct",
        workspace="nvidia",
        description="Llama 3 8B Instruct model",
        schema_version="1.0",
        model_providers=[],
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )


@pytest.fixture
def sample_page(sample_model_entity):
    """Create a sample Page response."""
    return Page(
        data=[sample_model_entity],
        pagination=PaginationData(
            page=1,
            page_size=100,
            current_page_size=1,
            total_results=1,
            total_pages=1,
        ),
        sort="created_at",
        filter=None,
    )


def test_list_models_default_parameters(client, mock_model_entity_service, sample_page):
    """Test listing models with default parameters."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    assert call_args.kwargs["page"] == 1
    assert call_args.kwargs["page_size"] == 100
    assert call_args.kwargs["sort"] == "created_at"
    assert call_args.kwargs["workspace"] == "nvidia"
    assert call_args.kwargs["parsed_filter"] is not None
    assert call_args.kwargs["verbose"] is False


def test_list_models_with_verbose_true(client, mock_model_entity_service, sample_page):
    """Test listing models with verbose=true query parameter."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?verbose=true")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    assert call_args.kwargs["verbose"] is True


def test_list_models_with_pagination(client, mock_model_entity_service, sample_page):
    """Test listing models with custom pagination parameters."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?page=2&page_size=50")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    assert call_args.kwargs["page"] == 2
    assert call_args.kwargs["page_size"] == 50
    assert call_args.kwargs["sort"] == "created_at"
    assert call_args.kwargs["workspace"] == "nvidia"
    assert call_args.kwargs["parsed_filter"] is not None


def test_list_models_with_workspace_filter(client, mock_model_entity_service, sample_page):
    """Test listing models filtered by workspace."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?filter[workspace]=nvidia")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    assert call_args.kwargs["workspace"] == "nvidia"


@pytest.mark.parametrize(
    "query",
    ["filter[workspace]=other", 'filter={"workspace":"other"}', "filter[adapters]=true", 'filter={"adapters":false}'],
)
def test_scoped_model_list_rejects_cross_workspace_filters(client, mock_auth_client, mock_model_entity_service, query):
    mock_auth_client.scoped_workspace_id.return_value = "workspace-123"

    response = client.get(f"/apis/models/v2/workspaces/nvidia/models?{query}")

    assert response.status_code == 403
    mock_model_entity_service.list_model_entities.assert_not_awaited()


def test_scoped_model_list_uses_route_workspace(client, mock_auth_client, mock_model_entity_service, sample_page):
    mock_auth_client.scoped_workspace_id.return_value = "workspace-123"
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?filter[workspace]=nvidia")

    assert response.status_code == 200
    assert mock_model_entity_service.list_model_entities.await_args.kwargs["workspace"] == "nvidia"
    assert mock_model_entity_service.list_model_entities.await_args.kwargs["workspace_only"] is True


def test_model_delete_route_does_not_allow_workspace_scoped_keys(test_app: FastAPI) -> None:
    scope = {"type": "http", "path": "/apis/models/v2/workspaces/nvidia/models/example", "app": test_app}
    assert match_workspace_scoped_route(Request({**scope, "method": "GET"})) == "nvidia"
    assert match_workspace_scoped_route(Request({**scope, "method": "DELETE"})) is None


def test_list_models_cross_workspace(client, mock_model_entity_service, sample_page):
    """Test listing models across workspaces."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/-/models")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    assert call_args.kwargs["workspace"] == "-"


def test_list_models_with_project_filter(client, mock_model_entity_service, sample_page):
    """Test listing models filtered by project."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?filter[project]=my-project")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.extract("project") == "my-project"


def test_list_models_with_base_model_filter(client, mock_model_entity_service, sample_page):
    """Test listing models filtered by base_model."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?filter[base_model]=llama-3")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.extract("data.base_model") == "llama-3"


def test_list_models_with_base_model_filter_true(client, mock_model_entity_service, sample_page):
    """Test listing models filtered by base_model=true → $not { data.base_model $eq null }."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?filter[base_model]=true")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.operation is not None
    # Bool "true" is coerced to a not-null check
    assert parsed_filter.operation.to_dict() == {"$not": {"data.base_model": {"$eq": None}}}


def test_list_models_with_base_model_filter_false(client, mock_model_entity_service, sample_page):
    """Test listing models filtered by base_model=false → data.base_model $eq null."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?filter[base_model]=false")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.operation is not None
    # Bool "false" is coerced to a null check
    assert parsed_filter.operation.to_dict() == {"data.base_model": {"$eq": None}}


def test_list_models_with_base_model_filter_name(client, mock_model_entity_service, sample_page):
    """Test listing models filtered by base_model name using $eq."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?filter[base_model]=llama-3")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.extract("data.base_model") == "llama-3"


def test_list_models_with_fileset_filter_ref(client, mock_model_entity_service, sample_page):
    """Test listing models filtered by fileset reference using $eq."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?filter[fileset]=nvidia/my-fileset")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.extract("data.fileset") == "nvidia/my-fileset"


def test_list_models_with_fileset_filter_true(client, mock_model_entity_service, sample_page):
    """Test listing models filtered by fileset=true → $not { data.fileset $eq null }."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?filter[fileset]=true")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.operation is not None
    # Bool "true" is coerced to a not-null check
    assert parsed_filter.operation.to_dict() == {"$not": {"data.fileset": {"$eq": None}}}


def test_list_models_with_fileset_filter_false(client, mock_model_entity_service, sample_page):
    """Test listing models filtered by fileset=false → data.fileset $eq null."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?filter[fileset]=false")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.operation is not None
    # Bool "false" is coerced to a null check
    assert parsed_filter.operation.to_dict() == {"data.fileset": {"$eq": None}}


def test_list_models_with_name_filter(client, mock_model_entity_service, sample_page):
    """Test listing models with name filter using $like operator."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?filter[name][$like]=llama")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.operation is not None


def test_list_models_filter_json_format(client, mock_model_entity_service, sample_page):
    """Test listing models with JSON filter parameter."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get('/apis/models/v2/workspaces/nvidia/models?filter={"name":{"$like":"llama"}}')

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.operation is not None


def test_list_models_adapters_exists_preserves_relationship_field(client, mock_model_entity_service, sample_page):
    """`adapters` is a relationship, not a data column — the entity-store path must stay `adapters`.

    Regression: translating `adapters` to `data.adapters` breaks relationship detection
    in the entities service.
    """
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get('/apis/models/v2/workspaces/nvidia/models?filter={"adapters":{"$exists":true}}')

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.operation is not None
    assert parsed_filter.operation.to_dict() == {"adapters": {"$exists": True}}


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("filter[adapters]=true", {"adapters": {"$exists": True}}),
        ("filter[adapters]=false", {"adapters": {"$exists": False}}),
        ('filter={"adapters":false}', {"adapters": {"$exists": False}}),
    ],
)
def test_list_models_adapters_boolean_becomes_relationship_exists(
    client, mock_model_entity_service, sample_page, query, expected
):
    """Regression: the generic null check on the ``adapters`` relationship inverted true and false."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get(f"/apis/models/v2/workspaces/nvidia/models?{query}")

    assert response.status_code == 200, response.text
    parsed_filter = mock_model_entity_service.list_model_entities.call_args.kwargs["parsed_filter"]
    assert parsed_filter.operation.to_dict() == expected


@pytest.mark.parametrize(
    "query",
    ["filter[adapters]=lora", "filter[adapters][finetuning_type]=lora", "filter[base_model][name]=llama-3"],
)
def test_list_models_rejects_unsupported_adapter_and_base_model_filters(client, mock_model_entity_service, query):
    response = client.get(f"/apis/models/v2/workspaces/nvidia/models?{query}")

    assert response.status_code == 400, response.text
    mock_model_entity_service.list_model_entities.assert_not_called()


def test_list_models_studio_custom_models_default_filter(client, mock_model_entity_service, sample_page):
    """Studio's default Custom Models filter: $or of has-base-model and has-adapters.

    The forwarded filter tree must preserve `adapters` as a relationship key while
    still qualifying `data.base_model` with its data-column prefix.
    """
    mock_model_entity_service.list_model_entities.return_value = sample_page

    studio_filter = '{"$or":[{"data.base_model":{"$not":{"$eq":null}}},{"adapters":{"$exists":true}}]}'
    response = client.get(f"/apis/models/v2/workspaces/nvidia/models?filter={studio_filter}")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.operation is not None
    assert parsed_filter.operation.to_dict() == {
        "$or": [
            {"$not": {"data.base_model": {"$eq": None}}},
            {"adapters": {"$exists": True}},
        ],
    }


def test_list_models_with_description_filter(client, mock_model_entity_service, sample_page):
    """Test listing models with bracket description filter."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?filter[description][$like]=instruct")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.operation is not None


def test_list_models_with_sort(client, mock_model_entity_service, sample_page):
    """Test listing models with custom sort."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models?sort=-name")

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    assert call_args.kwargs["sort"] == "-name"


def test_list_models_response_structure(client, mock_model_entity_service, sample_page):
    """Test that the response has the correct structure."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get("/apis/models/v2/workspaces/nvidia/models")

    assert response.status_code == 200
    data = response.json()

    # Check Page structure
    assert "data" in data
    assert "pagination" in data
    assert "sort" in data

    # Check pagination structure
    assert "page" in data["pagination"]
    assert "page_size" in data["pagination"]
    assert "current_page_size" in data["pagination"]
    assert "total_results" in data["pagination"]
    assert "total_pages" in data["pagination"]

    # Check data
    assert isinstance(data["data"], list)
    assert len(data["data"]) == 1


def test_list_models_with_multiple_filters(client, mock_model_entity_service, sample_page):
    """Test listing models with multiple filters."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    response = client.get(
        "/apis/models/v2/workspaces/nvidia/models?filter[workspace]=nvidia&filter[base_model]=llama-3"
    )

    assert response.status_code == 200
    call_args = mock_model_entity_service.list_model_entities.call_args
    assert call_args.kwargs["workspace"] == "nvidia"
    parsed_filter = call_args.kwargs["parsed_filter"]
    assert parsed_filter.extract("data.base_model") == "llama-3"


def test_page_parameter_validation(client, mock_model_entity_service, sample_page):
    """Test page parameter validation."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    # Valid page number
    response = client.get("/apis/models/v2/workspaces/nvidia/models?page=5")
    assert response.status_code == 200


def test_page_size_parameter_validation(client, mock_model_entity_service, sample_page):
    """Test page_size parameter validation."""
    mock_model_entity_service.list_model_entities.return_value = sample_page

    # Valid page size
    response = client.get("/apis/models/v2/workspaces/nvidia/models?page_size=10")
    assert response.status_code == 200


def test_create_model_entity_validation_error_returns_422(client, mock_model_entity_service):
    """Test that entity store validation errors during model creation return 422."""
    mock_model_entity_service.create_model_entity.side_effect = EntityValidationError("name must match pattern")

    response = client.post(
        "/apis/models/v2/workspaces/nvidia/models",
        json={"name": "my-model"},
    )

    assert response.status_code == 422
    assert "name must match pattern" in response.json()["detail"]


def test_create_model_relays_entity_store_error_code(client, mock_model_entity_service):
    """The entity store's code survives the Models API so callers can act on it."""
    mock_model_entity_service.create_model_entity.side_effect = EntityValidationError(
        "Workspace 'nvidia' does not exist. Please create the workspace first.", code=WORKSPACE_NOT_FOUND_CODE
    )

    response = client.post("/apis/models/v2/workspaces/nvidia/models", json={"name": "my-model"})

    assert response.status_code == 422
    assert response.json()["code"] == WORKSPACE_NOT_FOUND_CODE


@pytest.mark.asyncio
async def test_model_spec_job_transport_failure_does_not_fail_persisted_model(sample_model_entity):
    request = httpx.Request("POST", "http://test/apis/jobs/v2/workspaces/nvidia/jobs")
    jobs = MagicMock()
    jobs.create_job = AsyncMock(
        side_effect=NemoTransportError(httpx.ConnectError("Connection refused", request=request))
    )

    with (
        patch("nhx.core.models.api.v2.models.get_async_nemo_client", return_value=AsyncMock()),
        patch("nhx.core.models.api.v2.models.AsyncJobsClient.from_client", return_value=jobs),
    ):
        await start_update_model_spec_job(sample_model_entity)

    jobs.create_job.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("context", "expected_id", "expected_groups"),
    [
        # A direct user call: the Job acts for that user, carrying their groups.
        (
            AuthContext(
                principal_id="user@example.com",
                principal_groups=["team-a", "team-b"],
                principal_email="user@example.com",
            ),
            "user@example.com",
            ["team-a", "team-b"],
        ),
        # A service acting for a user: the Job acts for the user, with the user's groups,
        # not the service's identity.
        (
            AuthContext(
                principal_id="service:evals",
                principal_groups=["svc-group"],
                principal_on_behalf_of="user@example.com",
                principal_on_behalf_of_groups=["team-a", "team-b"],
                principal_on_behalf_of_email="user@example.com",
            ),
            "user@example.com",
            ["team-a", "team-b"],
        ),
    ],
)
async def test_model_spec_job_runs_on_behalf_of_caller(sample_model_entity, context, expected_id, expected_groups):
    """The model-spec Job must carry the caller's full identity, never the bare models service.

    Under workload token exchange this scopes the Job's exchanged token to the requester's
    permissions rather than the service's own. The delegated principal must keep the
    requester's groups, or a group-gated fileset read could fail where the requester's own
    read succeeds.
    """
    jobs = MagicMock()
    jobs.create_job = AsyncMock(return_value=MagicMock(data=MagicMock(return_value=MagicMock(name="job"))))
    factory = MagicMock(return_value=AsyncMock())

    with (
        patch("nhx.core.models.api.v2.models.platform_auth_enabled", return_value=True),
        patch("nhx.core.models.api.v2.models.current_auth_context", return_value=context),
        patch("nhx.core.models.api.v2.models.get_async_nemo_client", factory),
        patch("nhx.core.models.api.v2.models.AsyncJobsClient.from_client", return_value=jobs),
    ):
        await start_update_model_spec_job(sample_model_entity)

    on_behalf_of = factory.call_args.kwargs["on_behalf_of"]
    assert isinstance(on_behalf_of, Principal)
    assert on_behalf_of.effective_principal.id == expected_id
    assert on_behalf_of.effective_principal.groups == expected_groups
    jobs.create_job.assert_awaited_once()


@pytest.mark.asyncio
async def test_model_spec_job_no_on_behalf_of_when_auth_disabled(sample_model_entity):
    """With platform auth off there is no exchange and no principal to carry."""
    jobs = MagicMock()
    jobs.create_job = AsyncMock(return_value=MagicMock(data=MagicMock(return_value=MagicMock(name="job"))))
    factory = MagicMock(return_value=AsyncMock())

    with (
        patch("nhx.core.models.api.v2.models.platform_auth_enabled", return_value=False),
        patch("nhx.core.models.api.v2.models.get_async_nemo_client", factory),
        patch("nhx.core.models.api.v2.models.AsyncJobsClient.from_client", return_value=jobs),
    ):
        await start_update_model_spec_job(sample_model_entity)

    assert factory.call_args.kwargs["on_behalf_of"] is None


@pytest.mark.asyncio
async def test_models_app_owns_one_metadata_resolver_and_closes_its_clients():
    from nemo_helix_plugin.client.client import AsyncNemoClient
    from nhx.core.models.api.dependencies import get_metadata_resolver
    from nhx.core.models.service import ModelsService

    internal_http = httpx.AsyncClient()
    upstream_http = httpx.AsyncClient()
    sdk_client = AsyncNemoClient(base_url="http://models.test", http_client=internal_http, owns_http_client=True)
    service = ModelsService()
    app = FastAPI()
    app.dependency_overrides.update(service.app.dependency_overrides)
    app.include_router(service.app.router)
    with (
        patch.object(service, "startup", new_callable=AsyncMock),
        patch("nhx.core.models.service.get_async_nemo_client", return_value=sdk_client) as client_factory,
        patch("nhx.core.models.service.build_http_client", return_value=upstream_http),
        patch("nhx.core.models.service.load_plugin_sources", return_value=[]),
    ):
        async with app.router.lifespan_context(app):
            resolve = app.dependency_overrides[get_metadata_resolver]
            assert await resolve() is await resolve()
            client_factory.assert_called_once_with(as_service="models", internal=True)

    assert internal_http.is_closed
    assert upstream_http.is_closed


def test_metadata_lookup_returns_metadata_for_stored_model(
    test_app, client, mock_model_entity_service, sample_model_entity
):
    from nhx.core.models.api.dependencies import get_metadata_resolver

    stored_model = Mock(spec=Model, workspace="nvidia")
    mock_model_entity_service.get_model_by_id = AsyncMock(
        side_effect=[EntityNotFoundError("Model not found", code="model_metadata_target_not_found"), stored_model]
    )
    resolver = Mock()
    resolver.lookup_registered_model = AsyncMock(return_value=LookupResult(ModelMetadata()))
    test_app.dependency_overrides[get_metadata_resolver] = lambda: resolver
    with patch("nhx.core.models.api.v2.models._model_to_model_entity", return_value=sample_model_entity):
        bad_workspace = client.post("/apis/models/v2/workspaces/other/models/model-1/metadata/lookup")
        response = client.post("/apis/models/v2/workspaces/nvidia/models/model-1/metadata/lookup")

    assert bad_workspace.status_code == 404
    assert bad_workspace.json()["code"] == "model_metadata_target_not_found"
    assert response.status_code == 200
    assert set(response.json()) == {"metadata", "provider_failed"}
    assert response.json()["provider_failed"] is False
    mock_model_entity_service.get_model_by_id.assert_awaited_with("nvidia", "model-1")
    resolver.lookup_registered_model.assert_awaited_once_with(sample_model_entity)


def test_update_model_entity_validation_error_returns_422(client, mock_model_entity_service, sample_model_entity):
    """Test that entity store validation errors during model update return 422."""
    mock_model_entity_service.entity_client.get.return_value = Mock()
    mock_model_entity_service.get_model_entity.return_value = sample_model_entity
    mock_model_entity_service.update_model_entity.side_effect = EntityValidationError("name must match pattern")

    response = client.patch(
        "/apis/models/v2/workspaces/nvidia/models/my-model",
        json={"name": "updated-model"},
    )

    assert response.status_code == 422
    assert "name must match pattern" in response.json()["detail"]


def test_update_model_relays_entity_store_error_code(client, mock_model_entity_service, sample_model_entity):
    """The entity store's code survives a Models API update, as it does a create."""
    mock_model_entity_service.entity_client.get.return_value = Mock()
    mock_model_entity_service.get_model_entity.return_value = sample_model_entity
    mock_model_entity_service.update_model_entity.side_effect = EntityValidationError(
        "Workspace 'nvidia' does not exist. Please create the workspace first.", code=WORKSPACE_NOT_FOUND_CODE
    )

    response = client.patch("/apis/models/v2/workspaces/nvidia/models/my-model", json={"description": "updated"})

    assert response.status_code == 422
    assert response.json()["code"] == WORKSPACE_NOT_FOUND_CODE


def test_update_model_default_verbose_false(client, mock_model_entity_service, sample_model_entity):
    """Test update model uses verbose=false by default."""
    mock_model_entity_service.entity_client.get.return_value = Mock()
    mock_model_entity_service.get_model_entity.return_value = sample_model_entity
    mock_model_entity_service.update_model_entity.return_value = sample_model_entity

    response = client.patch(
        "/apis/models/v2/workspaces/nvidia/models/my-model",
        json={"description": "updated"},
    )

    assert response.status_code == 200
    call_args = mock_model_entity_service.update_model_entity.call_args
    assert call_args.kwargs["verbose"] is False


def test_update_model_with_verbose_true(client, mock_model_entity_service, sample_model_entity):
    """Test update model forwards verbose=true query parameter."""
    mock_model_entity_service.entity_client.get.return_value = Mock()
    mock_model_entity_service.get_model_entity.return_value = sample_model_entity
    mock_model_entity_service.update_model_entity.return_value = sample_model_entity

    response = client.patch(
        "/apis/models/v2/workspaces/nvidia/models/my-model?verbose=true",
        json={"description": "updated"},
    )

    assert response.status_code == 200
    call_args = mock_model_entity_service.update_model_entity.call_args
    assert call_args.kwargs["verbose"] is True


def test_model_metadata_snapshot_returns_the_existing_entity_version(client, mock_model_entity_service):
    from nhx.core.models.entities import Model

    stored = Model.model_validate(
        {
            "workspace": "nvidia",
            "name": "example",
            "id": "model-1",
            "db_version": 17,
            "api_endpoint": {"model_id": "upstream", "api_key": "test-credential"},
        },
        context=RESPONSE_VALIDATION_CONTEXT,
    )
    mock_model_entity_service.get_model_by_id = AsyncMock(return_value=stored)

    response = client.get("/apis/models/v2/workspaces/nvidia/models/model-1/metadata")

    assert response.status_code == 200
    assert response.json()["api_endpoint"] == {"model_id": "upstream"}
    snapshot = Model.model_validate(response.json(), context=RESPONSE_VALIDATION_CONTEXT)
    assert (snapshot.id, snapshot.db_version) == ("model-1", 17)
    assert "db_version" not in ModelEntity.model_fields
    mock_model_entity_service.get_model_by_id.assert_awaited_once_with("nvidia", "model-1")


def test_metadata_refresh_can_update_a_model_created_before_the_snapshot_api(
    test_app, client, mock_model_entity_service, mock_files_client, sample_page
):
    from nhx.core.models.api.dependencies import get_model_entity_service
    from nhx.core.models.entities import Model

    listed = sample_page.data[0]
    listed.model_providers = ["nvidia/example-provider"]
    stored = Model.model_validate({**listed.model_dump(), "db_version": 17}, context=RESPONSE_VALIDATION_CONTEXT)
    entity_client = mock_model_entity_service.entity_client
    entity_client.get_by_id = AsyncMock(return_value=stored)
    entity_client.update = AsyncMock(return_value=stored)
    service = ModelEntityService(entity_client, mock_files_client)
    service.list_model_entities = AsyncMock(return_value=sample_page)
    test_app.dependency_overrides[get_model_entity_service] = lambda: service
    path = f"/apis/models/v2/workspaces/{stored.workspace}/models"

    listed_models = client.get(path).json()["data"]
    assert "db_version" not in listed_models[0]
    assert listed_models[0].get("metadata") is None

    snapshot = client.get(f"{path}/{listed_models[0]['id']}/metadata")
    assert snapshot.status_code == 200
    response = client.patch(
        f"{path}/{snapshot.json()['id']}/metadata",
        json={"expected_db_version": snapshot.json()["db_version"], "metadata": {"display_name": "Refreshed"}},
    )

    assert response.status_code == 204, response.text
    assert stored.metadata is not None
    assert stored.metadata.display_name == "Refreshed"
    entity_client.update.assert_awaited_once_with(stored)


@pytest.mark.parametrize(
    "error,status",
    [(None, 204), (EntityNotFoundError("Model not found"), 404), (EntityConflictError("Version conflict"), 409)],
)
def test_update_model_metadata_by_id(client, mock_model_entity_service, error, status):
    mock_model_entity_service.update_model_metadata = AsyncMock(side_effect=error)
    response = client.patch(
        "/apis/models/v2/workspaces/nvidia/models/model-1/metadata",
        json={"expected_db_version": 7, "metadata": {"display_name": "Refreshed"}},
    )

    assert response.status_code == status, response.text
    workspace, model_id, request = mock_model_entity_service.update_model_metadata.await_args.args
    assert (workspace, model_id, request.expected_db_version) == ("nvidia", "model-1", 7)


@pytest.mark.parametrize("extra", [{}, {"expected_db_version": 7, "description": "Unrelated update"}])
def test_update_model_metadata_requires_version_and_rejects_other_fields(client, mock_model_entity_service, extra):
    mock_model_entity_service.update_model_metadata = AsyncMock()
    response = client.patch(
        "/apis/models/v2/workspaces/nvidia/models/model-1/metadata",
        json={"metadata": {}, **extra},
    )

    assert response.status_code == 422
    mock_model_entity_service.update_model_metadata.assert_not_awaited()


def test_delete_model_conflict_returns_409(client, mock_model_entity_service):
    """Test stale model deletes return 409."""
    mock_model_entity_service.delete_model_entity.side_effect = EntityConflictError("stale version")

    response = client.delete("/apis/models/v2/workspaces/default/models/my-model")

    assert response.status_code == 409


def test_delete_model_adapter_conflict_returns_409(client, mock_adapter_entity_service):
    """Test stale model adapter deletes return 409."""
    mock_adapter_entity_service.delete_adapter.side_effect = EntityConflictError("stale version")

    response = client.delete("/apis/models/v2/workspaces/default/models/my-model/adapters/lora")

    assert response.status_code == 409


def test_create_model_adapter_entity_validation_error_returns_422(client, mock_adapter_entity_service):
    """Test that entity store validation errors during adapter creation return 422."""
    mock_adapter_entity_service.create_adapter.side_effect = EntityValidationError("adapter name invalid")

    response = client.post(
        "/apis/models/v2/workspaces/nvidia/models/my-model/adapters",
        json={
            "name": "my-adapter",
            "fileset": "nvidia/my-fileset",
            "finetuning_type": "lora",
        },
    )

    assert response.status_code == 422
    assert "adapter name invalid" in response.json()["detail"]


def test_update_model_adapter_entity_validation_error_returns_422(client, mock_adapter_entity_service):
    """Test that entity store validation errors during adapter update return 422."""
    mock_adapter_entity_service.update_adapter.side_effect = EntityValidationError("adapter name invalid")

    response = client.patch(
        "/apis/models/v2/workspaces/nvidia/models/my-model/adapters/my-adapter",
        json={"name": "updated-adapter"},
    )

    assert response.status_code == 422
    assert "adapter name invalid" in response.json()["detail"]


def test_get_model_default_verbose_false(client, mock_model_entity_service, sample_model_entity):
    """Test get model uses verbose=false by default."""
    mock_model_entity_service.get_model_entity.return_value = sample_model_entity

    response = client.get("/apis/models/v2/workspaces/nvidia/models/my-model")

    assert response.status_code == 200
    mock_model_entity_service.get_model_entity.assert_called_once_with(
        "nvidia", "my-model", verbose=False, workspace_only=False
    )


def test_get_model_with_verbose_true(client, mock_model_entity_service, sample_model_entity):
    """Test get model forwards verbose=true query parameter."""
    mock_model_entity_service.get_model_entity.return_value = sample_model_entity

    response = client.get("/apis/models/v2/workspaces/nvidia/models/my-model?verbose=true")

    assert response.status_code == 200
    mock_model_entity_service.get_model_entity.assert_called_once_with(
        "nvidia", "my-model", verbose=True, workspace_only=False
    )
