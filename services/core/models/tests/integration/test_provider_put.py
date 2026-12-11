# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Provider PUT connection agreement through real API routes and entity storage."""

from unittest.mock import AsyncMock

import pytest
from nemo_helix_plugin.models.client import AsyncModelsClient
from nemo_helix_plugin.models.types import UpsertModelProviderRequest
from nhx.common.entities.client import EntityNotFoundError
from nhx.core.models.entities import ModelProvider as ModelProviderEntity
from nhx.core.models.service import ModelsService
from nhx.testing import ClientContext, create_test_client

pytestmark = pytest.mark.time_machine("2026-01-01T00:00:00Z", tick=False)


@pytest.fixture
def clients():
    with create_test_client(ModelsService, client_type=ClientContext) as context:
        yield context


@pytest.fixture
def secret_access(monkeypatch):
    check = AsyncMock()
    monkeypatch.setattr("nhx.core.models.api.v2.providers.check_secret_access", check)
    return check


@pytest.mark.parametrize("stored_shape", ["missing", "flat", "nested"])
@pytest.mark.parametrize("request_shape", ["flat", "nested", "both"])
@pytest.mark.parametrize("optional_fields", ["set", "null", "omitted"])
async def test_put_connection_is_repeatable_and_stores_only_nested(
    clients, secret_access, stored_shape, request_shape, optional_fields
):
    old = {
        "host_url": "https://old.example",
        "api_key_secret_name": "old-key",
        "auth_header_format": "X-Old: <auth_secret>",
    }
    if stored_shape != "missing":
        await clients.entity_client.create(
            ModelProviderEntity.model_validate(
                {
                    "name": "provider",
                    "workspace": "default",
                    **({"backend_config": old} if stored_shape == "nested" else old),
                }
            )
        )
    connection: dict[str, str | None] = {
        "host_url": "https://new.example",
        "api_key_secret_name": "new-key",
        "auth_header_format": "X-New: <auth_secret>",
    }
    if optional_fields != "set":
        connection = {"host_url": connection["host_url"]}
        if optional_fields == "null":
            connection.update(api_key_secret_name=None, auth_header_format=None)
    expected_connection = {"api_key_secret_name": None, "auth_header_format": None, **connection}
    payload = {}
    if request_shape in ("flat", "both"):
        payload.update(connection)
    if request_shape in ("nested", "both"):
        payload["backend_config"] = connection
    client = AsyncModelsClient.from_client(clients.async_client)
    body = UpsertModelProviderRequest.model_validate(payload)
    for _ in range(2):
        response = (await client.upsert_provider(workspace="default", name="provider", body=body)).data()
        assert response.backend_config is not None
        assert response.backend_config.model_dump() == expected_connection
        assert {name: getattr(response, name) for name in expected_connection} == expected_connection
        stored = await clients.entity_client.get(ModelProviderEntity, workspace="default", name="provider")
        assert stored.backend_config.model_dump() == expected_connection
        assert all(getattr(stored, name) is None for name in expected_connection)
    if optional_fields == "set":
        assert secret_access.await_count == 2
        assert secret_access.await_args.args[1:] == ("new-key", "default")
    else:
        secret_access.assert_not_awaited()


@pytest.mark.parametrize("stored_copy", ["missing", "flat", "nested"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("host_url", "https://new.example"),
        ("api_key_secret_name", "new-key"),
        ("auth_header_format", "X-New: <auth_secret>"),
        ("api_key_secret_name", None),
        ("auth_header_format", None),
    ],
)
async def test_put_conflicting_copies_never_choose_based_on_storage(clients, secret_access, stored_copy, field, value):
    flat = {
        "host_url": "https://old.example",
        "api_key_secret_name": "old-key",
        "auth_header_format": "X-Old: <auth_secret>",
    }
    nested = {**flat, field: value}
    before = None
    if stored_copy != "missing":
        before = await clients.entity_client.create(
            ModelProviderEntity.model_validate(
                {
                    "name": "provider",
                    "workspace": "default",
                    **(flat if stored_copy == "flat" else {"backend_config": nested}),
                }
            )
        )
    for _ in range(2):
        response = clients.test_client.put(
            "/apis/models/v2/workspaces/default/providers/provider", json={**flat, "backend_config": nested}
        )
        assert response.status_code == 422
        assert "Conflicting connection configurations" in response.json()["detail"]
        if before is None:
            with pytest.raises(EntityNotFoundError):
                await clients.entity_client.get(ModelProviderEntity, workspace="default", name="provider")
        else:
            after = await clients.entity_client.get(ModelProviderEntity, workspace="default", name="provider")
            assert after.model_dump() == before.model_dump()
            assert after.db_version == before.db_version
    secret_access.assert_not_awaited()


@pytest.mark.parametrize("stored_shape", ["missing", "flat", "nested"])
async def test_put_equal_copies_authorizes_before_create_or_update(clients, secret_access, stored_shape):
    before = None
    if stored_shape != "missing":
        old = {"host_url": "https://old.example", "api_key_secret_name": "old-key"}
        before = await clients.entity_client.create(
            ModelProviderEntity.model_validate(
                {
                    "name": "provider",
                    "workspace": "default",
                    **({"backend_config": old} if stored_shape == "nested" else old),
                }
            )
        )
    connection = {"host_url": "https://new.example", "api_key_secret_name": "denied-key"}
    secret_access.side_effect = PermissionError("denied")
    response = clients.test_client.put(
        "/apis/models/v2/workspaces/default/providers/provider", json={**connection, "backend_config": connection}
    )
    assert response.status_code == 403
    secret_access.assert_awaited_once()
    assert secret_access.await_args.args[1:] == ("denied-key", "default")
    if before is None:
        with pytest.raises(EntityNotFoundError):
            await clients.entity_client.get(ModelProviderEntity, workspace="default", name="provider")
    else:
        after = await clients.entity_client.get(ModelProviderEntity, workspace="default", name="provider")
        assert after.model_dump() == before.model_dump()
        assert after.db_version == before.db_version


async def test_post_still_rejects_equal_copies_without_creating_provider(clients, secret_access):
    connection = {"host_url": "https://example.com", "api_key_secret_name": "key"}
    response = clients.test_client.post(
        "/apis/models/v2/workspaces/default/providers",
        json={"name": "provider", **connection, "backend_config": connection},
    )
    assert response.status_code == 422
    secret_access.assert_not_awaited()
    with pytest.raises(EntityNotFoundError):
        await clients.entity_client.get(ModelProviderEntity, workspace="default", name="provider")
