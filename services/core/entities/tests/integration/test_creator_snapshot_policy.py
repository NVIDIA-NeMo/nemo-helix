# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Creator snapshot policy through Entity Store's request dependencies."""

import asyncio
import json
from contextlib import AsyncExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import AsyncIterator

import pytest
import pytest_asyncio
import time_machine
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient, MockTransport
from httpx import Request as HttpRequest
from httpx import Response as HttpResponse
from nemo_helix_plugin.auth import ServiceAttributes
from nemo_helix_plugin.client.auth import StaticToken
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entities.types import EntityUpdate
from nhx.common.auth.client import AuthClient
from nhx.common.auth.dependencies import auth_client_context
from nhx.common.auth.middleware import AuthorizationMiddleware
from nhx.common.auth.models import AuthContext, Principal
from nhx.common.auth.workload_tokens import resolve_workload_access_token
from nhx.common.config import AuthConfig
from nhx.common.config.base import OIDCConfig, OIDCWorkloadConfig, TokenSigningConfig
from nhx.core.entities.api.server import app
from nhx.core.entities.app.repository import (
    SQLAlchemyEntityRepository,
    SQLAlchemyWorkspaceRepository,
    get_async_session_maker,
)
from nhx.core.entities.service import EntitiesService
from nhx.core.jobs.controllers.backends import subprocess_runtime
from nhx.platform_runner import server
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

pytestmark = pytest.mark.asyncio


def _client(principal: Principal, *, auth_enabled: bool) -> AsyncClient:
    auth_client = AuthClient(principal=principal, config=AuthConfig(enabled=auth_enabled))
    wrapper = FastAPI()

    @wrapper.middleware("http")
    async def bind_auth(request: Request, call_next: RequestResponseEndpoint) -> Response:
        token = auth_client_context.set(auth_client)
        try:
            return await call_next(request)
        finally:
            auth_client_context.reset(token)

    wrapper.mount("/apis/entities", app)
    return AsyncClient(transport=ASGITransport(app=wrapper), base_url="http://test")


@pytest_asyncio.fixture
async def policy_store(
    session_maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[SQLAlchemyEntityRepository]:
    async def allow_entity_reads(self: AuthClient, workspace_id: str, *, actor: list[str]) -> bool:
        assert workspace_id == "policy-one"
        assert actor == ["entities.read"]
        return True

    monkeypatch.setattr(AuthClient, "check_permissions", allow_entity_reads)
    old_overrides = app.dependency_overrides.copy()
    app.dependency_overrides[get_async_session_maker] = lambda: session_maker
    workspace_repo = SQLAlchemyWorkspaceRepository(session_maker)
    entity_repo = SQLAlchemyEntityRepository(session_maker)
    await workspace_repo.create_workspace(name="policy-one")
    await workspace_repo.create_workspace(name="policy-two")
    await entity_repo.create_entity(
        workspace="policy-one",
        entity_type="role_binding",
        name="policy-user-admin",
        data={
            "principal": "user@example.com",
            "workspace": "policy-one",
            "role": "Admin",
            "granted_by": "service:entities",
            "granted_at": datetime.now(timezone.utc).isoformat(),
            "revoked_at": None,
        },
    )
    try:
        yield entity_repo
    finally:
        app.dependency_overrides = old_overrides


async def test_snapshot_visibility_and_preservation(policy_store: SQLAlchemyEntityRepository) -> None:
    path = "/apis/entities/v2/workspaces/policy-one/entities/model"
    service_principal = Principal(id="service:evals")
    user_principal = Principal(id="user@example.com", email="user@example.com")
    delegated_principal = Principal(id="service:evals", on_behalf_of="user@example.com")
    original = {"id": "user@example.com", "groups": ["team-a"]}
    replacement = {"id": "other@example.com", "groups": ["team-b"]}

    async with AsyncExitStack() as stack:
        service = await stack.enter_async_context(_client(service_principal, auth_enabled=True))
        user = await stack.enter_async_context(_client(user_principal, auth_enabled=True))
        delegated = await stack.enter_async_context(_client(delegated_principal, auth_enabled=True))

        created = await service.post(path, json={"name": "protected", "data": {"value": 1, "_auth_context": original}})
        assert created.status_code == 201, created.text
        assert created.json()["data"]["_auth_context"] == original
        entity_id = created.json()["id"]

        for reader in (user, delegated):
            by_name = await reader.get(f"{path}/protected")
            by_id = await reader.get(f"/apis/entities/v2/entities/{entity_id}")
            listed = await reader.get(path)
            cross_workspace = await reader.get("/apis/entities/v2/workspaces/-/entities/model")
            for response in (by_name, by_id, listed, cross_workspace):
                assert response.status_code == 200, response.text
                row = response.json()["data"][0] if isinstance(response.json()["data"], list) else response.json()
                assert "_auth_context" not in row["data"]

        ignored = await user.put(path + "/protected", json={"data": {"value": 2, "_auth_context": replacement}})
        assert ignored.status_code == 200, ignored.text
        assert ignored.json()["data"] == {"value": 2}
        stored = await policy_store.get_entity_by_id(entity_id=entity_id)
        assert stored is not None and stored.data["_auth_context"] == original

        for new_data in ({"value": 3}, {"value": 4, "_auth_context": None}):
            preserved = await service.put(path + "/protected", json={"data": new_data})
            assert preserved.status_code == 200, preserved.text
            assert preserved.json()["data"]["_auth_context"] == original

        delegated_write = await delegated.put(
            path + "/protected", json={"data": {"value": 5, "_auth_context": replacement}}
        )
        assert delegated_write.status_code == 200, delegated_write.text
        assert "_auth_context" not in delegated_write.json()["data"]
        direct_read = await service.get(path + "/protected")
        assert direct_read.json()["data"]["_auth_context"] == replacement

        submitted = await delegated.post(
            path, json={"name": "delegated-submit", "data": {"_auth_context": original, "value": 6}}
        )
        assert submitted.status_code == 201, submitted.text
        assert "_auth_context" not in submitted.json()["data"]
        controller_read = await service.get(path + "/delegated-submit")
        assert controller_read.json()["data"]["_auth_context"]["groups"] == ["team-a"]

        forged = await user.post(path, json={"name": "forged", "data": {"_auth_context": replacement, "value": 1}})
        assert forged.status_code == 201, forged.text
        assert forged.json()["data"] == {"value": 1}
        forged_stored = await policy_store.get_entity_by_id(entity_id=forged.json()["id"])
        assert forged_stored is not None and forged_stored.data == {"value": 1}


async def test_snapshot_query_paths_are_rejected(policy_store: SQLAlchemyEntityRepository) -> None:
    path = "/apis/entities/v2/workspaces/policy-one/entities/model"
    user_principal = Principal(id="user@example.com", email="user@example.com")
    service_principal = Principal(id="service:evals")
    forbidden_queries = [
        {"filter": json.dumps({"$or": [{"name": "x"}, {"data._auth_context.groups": "team-a"}]})},
        {"filter": 'data._auth_context.id:"user@example.com"'},
        {"filter[data._auth_context.id][$eq]": "user@example.com"},
        {"filter": json.dumps({"adapters": {"_auth_context.id": "user@example.com"}})},
        {"sort": "-data._auth_context.id"},
        {"count_by": "data._auth_context"},
        {"filter": json.dumps({"data": {"$eq": {"_auth_context": {"id": "user@example.com"}}}})},
    ]
    async with AsyncExitStack() as stack:
        user = await stack.enter_async_context(_client(user_principal, auth_enabled=True))
        service = await stack.enter_async_context(_client(service_principal, auth_enabled=True))
        for query in forbidden_queries:
            response = await user.get(path, params=query)
            assert response.status_code == 400, (query, response.text)
            assert "not queryable" in response.text, (query, response.text)
        cross_workspace = await user.get(
            "/apis/entities/v2/workspaces/-/entities/model", params={"sort": "data._auth_context"}
        )
        assert cross_workspace.status_code == 400, cross_workspace.text
        assert "not queryable" in cross_workspace.text
        allowed = await service.get(path, params={"sort": "data._auth_context.id"})
        assert allowed.status_code == 200, allowed.text


async def test_auth_off_keeps_existing_behavior(policy_store: SQLAlchemyEntityRepository) -> None:
    path = "/apis/entities/v2/workspaces/policy-one/entities/model"
    async with _client(Principal(), auth_enabled=False) as client:
        created = await client.post(path, json={"name": "auth-off", "data": {"_auth_context": {"id": "untrusted"}}})
        assert created.status_code == 201, created.text
        assert created.json()["data"]["_auth_context"] == {"id": "untrusted"}
        updated = await client.put(path + "/auth-off", json={"data": {"_auth_context": None}})
        assert updated.status_code == 200, updated.text
        assert updated.json()["data"]["_auth_context"] is None


async def test_platform_auth_middleware_applies_entity_field_policy(
    policy_store: SQLAlchemyEntityRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth_config = AuthConfig(enabled=True)
    platform_config = SimpleNamespace(seed_on_startup=False, redirect_root_to_studio=False, services="")
    monkeypatch.setattr(server, "get_platform_config", lambda: platform_config)
    monkeypatch.setattr(server, "get_auth_config", lambda: auth_config)
    monkeypatch.setattr("nhx.common.auth.middleware.get_auth_config", lambda: auth_config)

    async def allow_request(self, auth_client, request, scopes, *, anonymous_denial_is_401):
        return None

    monkeypatch.setattr(AuthorizationMiddleware, "_call_pdp", allow_request)
    platform_app = server.create_app(services=[EntitiesService()])
    platform_app.dependency_overrides[get_async_session_maker] = lambda: policy_store.session_maker
    path = "/apis/entities/v2/workspaces/policy-one/entities/model"
    service_headers = {"X-NHX-Principal-Id": "service:evals"}
    user_headers = {"X-NHX-Principal-Id": "user@example.com"}

    async with AsyncClient(transport=ASGITransport(app=platform_app), base_url="http://test") as client:
        created = await client.post(
            path,
            headers=service_headers,
            json={"name": "platform-policy", "data": {"_auth_context": {"groups": ["team-a"]}}},
        )
        assert created.status_code == 201, created.text
        user_read = await client.get(path + "/platform-policy", headers=user_headers)
        direct_read = await client.get(path + "/platform-policy", headers=service_headers)

    assert user_read.status_code == direct_read.status_code == 200
    assert "_auth_context" not in user_read.json()["data"]
    assert direct_read.json()["data"]["_auth_context"] == {"groups": ["team-a"]}


async def test_rotated_subprocess_token_preserves_stored_auth_context(
    policy_store: SQLAlchemyEntityRepository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    key_path = tmp_path / "workload-signing.pem"
    key = await asyncio.to_thread(rsa.generate_private_key, public_exponent=65537, key_size=2048)
    await asyncio.to_thread(
        key_path.write_bytes,
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
    )
    auth_config = AuthConfig(
        enabled=True,
        policy_decision_point_base_url="http://127.0.0.1",
        oidc=OIDCConfig(enabled=True, audience="nemo-helix", workload=OIDCWorkloadConfig(client_id="tasks")),
        token_signing=TokenSigningConfig(issuer="https://auth.example.test", private_key_file=str(key_path)),
    )
    monkeypatch.setattr(subprocess_runtime, "get_auth_config", lambda: auth_config)
    monkeypatch.setattr("nhx.common.auth.middleware.get_auth_config", lambda: auth_config)

    submitter = Principal(id="user@example.com")
    grant: ServiceAttributes = {"evals": {"task_image_build": {"task": "quick", "attempt": 1, "record_id": "build-1"}}}
    context = AuthContext.from_principal(Principal(id="service:evals", on_behalf_of=submitter.id))
    context.service_attributes = grant
    stored_context = context.model_dump(mode="json")
    entity = await policy_store.create_entity(
        workspace="policy-one",
        entity_type="model",
        name="protected",
        data={"value": 1, "_auth_context": stored_context},
    )

    env = submitter.get_env_var()
    token_path = tmp_path / "task-token"
    with time_machine.travel(datetime.now(timezone.utc), tick=False) as clock:
        assert clock is not None
        await asyncio.to_thread(
            subprocess_runtime.inject_subprocess_task_auth,
            env,
            token_path,
            grant,
            task_id="task-1",
            job_id=None,
            attempt_id=None,
        )
        initial_token = await asyncio.to_thread(token_path.read_text, encoding="utf-8")
        clock.shift(timedelta(seconds=1))
        assert await asyncio.to_thread(
            subprocess_runtime.refresh_subprocess_task_auth,
            env,
            token_path,
            grant,
            task_id="task-1",
            job_id=None,
            attempt_id=None,
        )
        rotated_token = await asyncio.to_thread(token_path.read_text, encoding="utf-8")
        assert rotated_token != initial_token
        for token in (initial_token, rotated_token):
            resolved = await resolve_workload_access_token(auth_config, token)
            assert resolved is not None
            assert resolved.principal.id == "nhx:jobs:runtime"
            assert resolved.principal.on_behalf_of == submitter.id
            assert resolved.claims.raw_claims["nhx_service_attributes"] == stored_context["service_attributes"]

    def authorize_update(request: HttpRequest) -> HttpResponse:
        request_input = json.loads(request.content)["input"]
        assert request_input["principal_id"] == "nhx:jobs:runtime"
        assert request_input["verified_workload_delegation"] is True
        return HttpResponse(200, json={"result": {"allowed": True}})

    async with AsyncClient(transport=MockTransport(authorize_update)) as pdp:
        wrapper = FastAPI()
        wrapper.add_middleware(AuthorizationMiddleware, service_name="entities", http_client=pdp)
        wrapper.mount("/apis/entities", app)
        base_url = "https://entities.example.test"
        async with AsyncClient(transport=ASGITransport(app=wrapper), base_url=base_url) as http_client:
            client = AsyncNemoClient(base_url=base_url, http_client=http_client, auth=StaticToken(rotated_token))
            updated = await AsyncEntitiesClient.from_client(client).update_entity_by_name(
                workspace=entity.workspace,
                entity_type=entity.entity_type,
                name=entity.name,
                body=EntityUpdate(data={"value": 2, "_auth_context": {**stored_context, "service_attributes": {}}}),
            )
            assert updated.data().data == {"value": 2}

    stored = await policy_store.get_entity_by_id(entity_id=entity.id)
    assert stored is not None
    assert stored.data == {"value": 2, "_auth_context": stored_context}
