# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_helix_plugin.inference_middleware_models import MiddlewareCall, VirtualModel
from nemo_helix_plugin.models.types import ModelProviderStatus
from nhx.common.entities import EntityNotFoundError
from nhx.common.service.dependencies import get_entity_client
from nhx.core.inference_gateway.api.model_cache import ModelCache
from nhx.core.inference_gateway.api.virtual_model_cache import VirtualModelCache

ENTITY = "e2e-test/meta_llama-3.2-1b-instruct"
URL = "/v2/workspaces/e2e-test/virtual-models/{name}/status"


def _status(client: TestClient, name: str = "meta_llama-3.2-1b-instruct") -> dict:
    response = client.get(URL.format(name=name))
    assert response.status_code == 200, response.text
    return response.json()


def _set_provider(model_cache: ModelCache, name: str, **fields) -> None:
    info = model_cache.get_from_provider("default", name)
    assert info is not None
    info.model_provider = info.model_provider.model_copy(update=fields)


def _add_vm(virtual_model_cache: VirtualModelCache, **fields) -> None:
    virtual_model_cache.virtual_model_map[("e2e-test", "custom")] = VirtualModel(
        workspace="e2e-test", name="custom", **fields
    )


def test_ready_reports_the_provider_requests_route_to(client: TestClient) -> None:
    assert _status(client) == {
        "virtual_model": ENTITY,
        "status": "ready",
        "model_entity": ENTITY,
        "model_provider": "default/ollama",
    }


def test_first_provider_failing_is_unavailable_even_if_a_later_one_is_ready(
    client: TestClient, model_cache: ModelCache
) -> None:
    _set_provider(model_cache, "ollama", status=ModelProviderStatus.ERROR, status_message="401 Unauthorized")

    assert _status(client) == {
        "virtual_model": ENTITY,
        "status": "unavailable",
        "model_entity": ENTITY,
        "model_provider": "default/ollama",
        "message": "Provider 'default/ollama' is ERROR: 401 Unauthorized",
    }


def test_pending_provider_is_unknown(client: TestClient, model_cache: ModelCache) -> None:
    _set_provider(model_cache, "ollama", status=ModelProviderStatus.PENDING, status_message="")

    body = _status(client)

    assert (body["status"], body["message"]) == ("unknown", "Provider 'default/ollama' is PENDING.")


def test_unreadable_api_key_is_unavailable(client: TestClient, model_cache: ModelCache) -> None:
    _set_provider(model_cache, "ollama", api_key_secret_name="missing")

    body = _status(client)

    assert (body["status"], body["message"]) == ("unavailable", "Provider 'default/ollama' has no readable API key.")


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (
            {"default_model_entity": "e2e-test/missing"},
            {
                "status": "unavailable",
                "model_entity": "e2e-test/missing",
                "message": "No provider serves 'e2e-test/missing'.",
            },
        ),
        (
            {
                "default_model_entity": ENTITY,
                "request_middleware": [MiddlewareCall(name="router", config_type="route", config={})],
            },
            {"status": "unknown", "message": "Its request middleware decides which model serves it."},
        ),
        (
            {},
            {"status": "unknown", "message": "Its request middleware decides which model serves it."},
        ),
    ],
)
def test_custom_virtual_model(
    client: TestClient, virtual_model_cache: VirtualModelCache, fields: dict, expected: dict
) -> None:
    _add_vm(virtual_model_cache, **fields)

    assert _status(client, "custom") == {"virtual_model": "e2e-test/custom", **expected}


def _entity_store_get(app: FastAPI, side_effect: object) -> None:
    entity_client = AsyncMock()
    entity_client.get.side_effect = side_effect
    app.dependency_overrides[get_entity_client] = lambda: entity_client


def test_missing_virtual_model_is_404(app: FastAPI, client: TestClient) -> None:
    _entity_store_get(app, EntityNotFoundError("nope"))

    assert client.get(URL.format(name="nope")).status_code == 404


def test_virtual_model_the_gateway_has_not_loaded_is_unknown(app: FastAPI, client: TestClient) -> None:
    _entity_store_get(app, [VirtualModel(workspace="e2e-test", name="new")])

    assert _status(client, "new") == {
        "virtual_model": "e2e-test/new",
        "status": "unknown",
        "message": "The gateway hasn't loaded it yet.",
    }
