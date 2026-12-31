# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Workspace error handling across entity-backed service routes."""

from collections.abc import AsyncIterator
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from nemo_agent_hardener_plugin.api.v2 import manifests, runs
from nemo_compass_plugin.service import CompassService
from nemo_customizer.api.v2 import templates
from nemo_evals.api import dependencies as evals_dependencies
from nemo_evals.api.service.taskset_run_service import TasksetRunService
from nemo_evals.api.v2 import metrics, results, tasks, taskset_runs, tasksets
from nemo_evals.config import EvaluatorConfig
from nemo_evals.taskset_runs.store import TasksetRunStore
from nemo_garak.api.v2 import configs, targets
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.dependencies import (
    get_effective_principal_id,
    get_entity_client,
    get_nemo_client,
    get_request_authorizer,
)
from nemo_helix_plugin.entities import EntityClient
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.files.client import AsyncFilesClient
from nhx.common.auth.client import AuthClient
from nhx.common.auth.dependencies import get_auth_client
from nhx.common.auth.models import Principal
from nhx.common.config import AuthConfig
from nhx.common.errors.sdk_exception_handlers import register_sdk_exception_handlers
from nhx.core.entities import entities
from nhx.core.entities.api.dependencies import dep_entity_repository_with_session, dep_workspace_repository_with_session
from nhx.core.entities.api.v2.entities import endpoints as entity_endpoints
from nhx.core.inference_gateway.api.v2 import virtual_models
from nhx.hello_world.api.v1.messages import endpoints as messages
from nhx.intake.spans.api.dependencies import get_spans_service

OPERATIONS = [
    ("GET", "hello-world", "messages"),
    ("POST", "hello-world", "messages"),
    ("GET", "evals", "eval-results"),
    ("GET", "evals", "metrics"),
    ("GET", "evals", "agent-eval-results"),
    ("GET", "evals", "tasks"),
    ("GET", "evals", "tasksets"),
    ("GET", "evals", "agent-evaluate/runs"),
    ("GET", "inference-gateway", "virtual-models"),
    ("GET", "agent-hardener", "runs"),
    ("GET", "agent-hardener", "manifests"),
    ("GET", "compass", "analysis-configs"),
    ("GET", "compass", "insights"),
    ("GET", "compass", "analysis-run-statuses"),
    ("GET", "garak", "targets"),
    ("GET", "garak", "configs"),
    ("GET", "customization", "job-templates"),
]
MESSAGE = {"name": "hello", "message": "Hello, world!"}


@pytest.fixture
def entity_repository() -> AsyncMock:
    now = datetime.now(timezone.utc)
    repository = AsyncMock()
    repository.list_entities.return_value = ([], 0)
    repository.create_entity.side_effect = lambda **fields: entities.Entity(
        id="message-id", created_at=now, updated_at=now, db_version=1, **fields
    )
    return repository


@pytest.fixture
async def route_client(entity_repository: AsyncMock) -> AsyncIterator[httpx.AsyncClient]:
    now = datetime.now(timezone.utc)
    auth = AuthClient(principal=Principal(id="tester"), config=AuthConfig(enabled=False))
    entity_store = FastAPI()
    register_sdk_exception_handlers(entity_store)
    entity_store.include_router(entity_endpoints.router, prefix="/apis/entities")
    workspace = entities.Workspace(id="default-id", name="default", created_at=now, updated_at=now)
    workspace_repository = AsyncMock()
    workspace_repository.get_workspace_by_name.side_effect = lambda *, name: workspace if name == "default" else None
    entity_store.dependency_overrides.update(
        {
            get_auth_client: lambda: auth,
            dep_entity_repository_with_session: lambda: entity_repository,
            dep_workspace_repository_with_session: lambda: workspace_repository,
        }
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=entity_store)) as transport_client:
        client = AsyncNemoClient(base_url="http://entity-store", http_client=transport_client)
        entities_client = AsyncEntitiesClient.from_client(client)
        entity_client = EntityClient(entities_client)
        authorize = AsyncMock()
        app = FastAPI()
        register_sdk_exception_handlers(app)
        routers = {
            "hello-world": [messages.router],
            "evals": [
                results.evaluate_results_router,
                results.agent_eval_results_router,
                metrics.router,
                tasks.router,
                tasksets.router,
                taskset_runs.router,
            ],
            "agent-hardener": [runs.router, manifests.router],
            "compass": [spec.router for spec in CompassService().get_routers()],
            "garak": [targets.router, configs.router],
            "customization": [templates.router],
        }
        app.include_router(virtual_models.router, prefix="/apis/inference-gateway")
        for name, service_routers in routers.items():
            for router in service_routers:
                app.include_router(router, prefix=f"/apis/{name}/v2/workspaces/{{workspace}}")
        app.dependency_overrides.update(
            {
                get_nemo_client: lambda: client,
                get_entity_client: lambda: entity_client,
                get_effective_principal_id: lambda: "tester",
                get_request_authorizer: lambda: authorize,
                get_spans_service: lambda: None,
                evals_dependencies.get_taskset_run_service: lambda: TasksetRunService(
                    TasksetRunStore(
                        entities_client, AsyncFilesClient.from_client(client), retry=RetryPolicy(max_retries=0)
                    ),
                    entity_client,
                    client,
                    authorize,
                    EvaluatorConfig(),
                ),
            }
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://services"
        ) as route_client:
            yield route_client


@pytest.mark.asyncio
@pytest.mark.parametrize("method,service,resource", OPERATIONS)
async def test_missing_workspace_returns_404(route_client: httpx.AsyncClient, method: str, service: str, resource: str):
    response = await route_client.request(
        method,
        f"/apis/{service}/v2/workspaces/missing-workspace/{resource}",
        json=MESSAGE if method == "POST" else None,
    )
    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Workspace 'missing-workspace' not found"


@pytest.mark.asyncio
@pytest.mark.parametrize("method,service,resource", OPERATIONS)
async def test_existing_workspace_succeeds(route_client: httpx.AsyncClient, method: str, service: str, resource: str):
    response = await route_client.request(
        method, f"/apis/{service}/v2/workspaces/default/{resource}", json=MESSAGE if method == "POST" else None
    )
    assert response.status_code == (201 if method == "POST" else 200), response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,service,resource,repository_method,upstream_status,expected_status",
    [
        ("GET", "evals", "eval-results", "list_entities", 404, 500),
        ("GET", "evals", "agent-evaluate/runs", "list_entities", 403, 403),
        ("POST", "hello-world", "messages", "create_entity", 422, 500),
        ("POST", "hello-world", "messages", "create_entity", 409, 409),
    ],
)
async def test_unrelated_entity_errors_keep_their_status(
    route_client: httpx.AsyncClient,
    entity_repository: AsyncMock,
    method: str,
    service: str,
    resource: str,
    repository_method: str,
    upstream_status: int,
    expected_status: int,
):
    getattr(entity_repository, repository_method).side_effect = HTTPException(
        status_code=upstream_status, detail="Unrelated Entity Store error"
    )
    response = await route_client.request(
        method, f"/apis/{service}/v2/workspaces/default/{resource}", json=MESSAGE if method == "POST" else None
    )
    assert response.status_code == expected_status, response.text
