# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from nemo_helix_plugin.secrets.grants import ReadableSecretsGrant
from nhx.common.config import HelixConfig
from nhx.common.entities import EntityConflictError, EntityNotFoundError
from nhx.core.secrets.api.v2.secrets import endpoints as secrets_endpoints
from nhx.core.secrets.app.encryptor import EncryptionProviderNotConfiguredError
from nhx.core.secrets.config import SecretsServiceConfig
from nhx.core.secrets.entities import HelixSecret
from nhx.core.secrets.service import SecretsService
from nhx.testing import create_test_client

_ENCRYPTION_PROVIDER_NOT_CONFIGURED = {
    "error": "ENCRYPTION_PROVIDER_NOT_CONFIGURED",
    "message": "Secret management requires a configured encryption provider.",
}


async def test_create_secret(test_client):
    secret_name = "test-secret"
    secret_value = "supersecret"

    response = test_client.post(
        "/apis/secrets/v2/workspaces/default/secrets",
        json={
            "name": secret_name,
            "value": secret_value,
        },
    )
    assert response.status_code == 201
    secret = response.json()
    assert secret["name"] == secret_name
    assert "data" not in secret  # Secret value should not be in the list response
    assert "value" not in secret  # Secret value should not be in the list response
    assert "_data" not in secret


async def test_a_recreated_secret_gets_a_new_id_and_rotation_keeps_it(test_client):
    """Jobs bind the Secrets they may read to these IDs, so a replacement under the same name is a different Secret."""
    base = "/apis/secrets/v2/workspaces/default/secrets"
    created = test_client.post(base, json={"name": "bound", "value": "v1"}).json()
    assert created["id"]
    assert test_client.get(f"{base}/bound").json()["id"] == created["id"]

    assert test_client.patch(f"{base}/bound", json={"value": "v2"}).json()["id"] == created["id"]

    assert test_client.delete(f"{base}/bound").status_code == 204
    recreated = test_client.post(base, json={"name": "bound", "value": "v3"}).json()
    assert recreated["id"] != created["id"]


async def test_access_returns_the_id_of_the_secret_it_read(test_client):
    """A job launcher checks this ID against the one its step was authorized with, in the same request as the value."""
    base = "/apis/secrets/v2/workspaces/default/secrets"
    created = test_client.post(base, json={"name": "read-with-id", "value": "v1"}).json()

    access = test_client.get(f"{base}/read-with-id/access").json()

    assert access["id"] == created["id"]
    assert access["value"] == "v1"


@pytest.mark.parametrize("workload", [True, False])
async def test_access_refuses_a_stored_secret_without_an_id(workload: bool) -> None:
    """Only the env-backed NGC key reads as a null ID; a stored row without one must not match a null binding."""
    stored = HelixSecret(name="no-id", workspace="default")
    stored._id = ""
    store = AsyncMock()
    store.get.return_value = stored
    auth_client = MagicMock()
    auth_client.principal.on_behalf_of = None
    auth_client.principal.verified_workload_delegation = workload
    auth_client.principal.caller_kind = "principal"
    auth_client.workload_service_attributes.return_value = ReadableSecretsGrant(
        readable={"default/no-id": None}
    ).service_attributes()

    with pytest.raises(HTTPException) as caught:
        await secrets_endpoints.access_secret(
            name="no-id",
            workspace="default",
            entity_store=store,
            auth_client=auth_client,
            platform_config=HelixConfig(),
        )

    assert caught.value.status_code == 500
    assert caught.value.detail == "Unexpected error retrieving secret"


async def test_create_and_list_secrets(test_client):
    secret_name_1 = "test-secret-1"
    secret_name_2 = "test-secret-2"
    test_client.post(
        "/apis/secrets/v2/workspaces/default/secrets",
        json={
            "name": secret_name_1,
            "value": "value1",
        },
    )
    test_client.post(
        "/apis/secrets/v2/workspaces/default/secrets",
        json={
            "name": secret_name_2,
            "value": "value2",
        },
    )

    response = test_client.get("/apis/secrets/v2/workspaces/default/secrets", params={"page": 1, "page_size": 10})
    assert response.status_code == 200
    secrets = response.json()
    secret_names = [secret["name"] for secret in secrets["data"]]
    assert secret_name_1 in secret_names
    assert secret_name_2 in secret_names
    for secret in secrets["data"]:
        assert "data" not in secret  # Secret value should not be in the list response
        assert "value" not in secret
        assert "_data" not in secret


async def test_create_secret_with_empty_value(test_client):
    secret_name = "test-secret-empty"
    response = test_client.post(
        "/apis/secrets/v2/workspaces/default/secrets",
        json={
            "name": secret_name,
            "value": "",
        },
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "invalid_name",
    ["bad name", "bad/name", "no!way", "MySecret", "1secret", "my--secret", "secret-", "a" * 64],
)
async def test_create_secret_with_invalid_name_is_rejected(test_client, invalid_name):
    """Names the entity store would reject must fail at the API boundary, not downstream."""
    response = test_client.post(
        "/apis/secrets/v2/workspaces/default/secrets",
        json={"name": invalid_name, "value": "x"},
    )
    assert response.status_code == 422


@pytest.mark.parametrize("valid_name", ["hf-token", "a@b", "model.v1", "svc_key", "ab"])
async def test_create_secret_accepts_entity_store_names(test_client, valid_name):
    response = test_client.post(
        "/apis/secrets/v2/workspaces/default/secrets",
        json={"name": valid_name, "value": "x"},
    )
    assert response.status_code == 201


async def test_create_and_delete_secret(test_client):
    secret_name = "test-secret-delete"
    secret_value = "deletesecret"
    create_response = test_client.post(
        "/apis/secrets/v2/workspaces/default/secrets",
        json={
            "name": secret_name,
            "value": secret_value,
        },
    )
    assert create_response.status_code == 201
    delete_response = test_client.delete(f"/apis/secrets/v2/workspaces/default/secrets/{secret_name}")
    assert delete_response.status_code == 204

    access_response = test_client.get(f"/apis/secrets/v2/workspaces/default/secrets/{secret_name}/access")
    assert access_response.status_code == 404


def test_create_secret_without_encryption_provider_returns_422():
    """A missing encryption provider is a configuration error, not an internal failure."""
    with create_test_client(
        SecretsService,
        client_type=TestClient,
        service_configs={SecretsService: SecretsServiceConfig()},
    ) as client:
        response = client.post(
            "/apis/secrets/v2/workspaces/default/secrets",
            json={"name": "hf-token", "value": "dummy-not-a-real-secret"},
        )
        assert response.status_code == 422
        assert response.json() == _ENCRYPTION_PROVIDER_NOT_CONFIGURED

        listed = client.get("/apis/secrets/v2/workspaces/default/secrets")
        assert listed.status_code == 200
        assert listed.json()["data"] == []


def test_secret_value_operations_without_encryption_provider_return_422(test_client, monkeypatch):
    """Reading or replacing a secret value reports the same configuration error."""
    created = test_client.post(
        "/apis/secrets/v2/workspaces/default/secrets",
        json={"name": "hf-token", "value": "dummy-not-a-real-secret"},
    )
    assert created.status_code == 201

    def _missing_provider(name: str):
        raise EncryptionProviderNotConfiguredError(f"No encryptor configuration found with name: {name}")

    monkeypatch.setattr(secrets_endpoints, "get_encryptor_by_name", _missing_provider)

    access = test_client.get("/apis/secrets/v2/workspaces/default/secrets/hf-token/access")
    assert access.status_code == 422
    assert access.json() == _ENCRYPTION_PROVIDER_NOT_CONFIGURED

    replaced = test_client.patch(
        "/apis/secrets/v2/workspaces/default/secrets/hf-token",
        json={"value": "replacement"},
    )
    assert replaced.status_code == 422
    assert replaced.json() == _ENCRYPTION_PROVIDER_NOT_CONFIGURED

    described = test_client.patch(
        "/apis/secrets/v2/workspaces/default/secrets/hf-token",
        json={"description": "metadata only"},
    )
    assert described.status_code == 200
    assert described.json()["description"] == "metadata only"


@pytest.mark.parametrize("phase", ["lookup", "delete"])
@pytest.mark.parametrize(
    ("error", "expected_status"),
    [(EntityNotFoundError("gone"), 404), (EntityConflictError("changed"), 409)],
)
async def test_delete_secret_maps_entity_races(phase: str, error: Exception, expected_status: int) -> None:
    selected = HelixSecret(name="test-secret", workspace="default")
    selected._id = "selected-secret-id"
    store = AsyncMock()
    store.get.return_value = selected
    if phase == "lookup":
        store.get.side_effect = error
    else:
        store.delete_by_id.side_effect = error

    with pytest.raises(HTTPException) as caught:
        await secrets_endpoints.delete_secret(
            name=selected.name, workspace=selected.workspace, entity_store=store, platform_config=HelixConfig()
        )

    assert caught.value.status_code == expected_status
    if phase == "lookup":
        store.delete_by_id.assert_not_awaited()
    else:
        store.delete_by_id.assert_awaited_once_with(HelixSecret, selected.id, expected_db_version=selected.db_version)
