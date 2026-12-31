# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for ModelsClient / AsyncModelsClient via mocked httpx transport."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from nemo_helix_plugin.client.auth import StaticToken
from nemo_helix_plugin.client.errors import ConflictError, NemoHTTPError, NotFoundError
from nemo_helix_plugin.models import client as models_client_module
from nemo_helix_plugin.models.backends import BedrockRuntimeBackendConfig
from nemo_helix_plugin.models.client import AsyncModelsClient, ModelsClient, UnroutableModelError
from nemo_helix_plugin.models.refs import split_adapter_ref
from nemo_helix_plugin.models.types import (
    CreateModelDeploymentRequest,
    CreateModelEntityRequest,
    CreateModelProviderRequest,
    ModelDeployment,
    ModelEntity,
    ModelProvider,
    UpdateModelProviderStatusRequest,
)

BASE = "http://test:8000"


@pytest.fixture(autouse=True)
def polling_clock(monkeypatch, time_machine):
    """Advance only the client polling clock; never freeze the event loop's clock."""
    time_machine.move_to("2026-01-01T00:00:00Z", tick=False)
    elapsed = 0.0

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds
        time_machine.shift(seconds)

    async def async_sleep(seconds):
        sleep(seconds)

    monkeypatch.setattr(
        models_client_module,
        "time",
        SimpleNamespace(
            monotonic=lambda: elapsed,
            time=lambda: elapsed,
            sleep=sleep,
        ),
    )
    monkeypatch.setattr(models_client_module, "asyncio", SimpleNamespace(sleep=async_sleep))


def _model_json(name: str = "llama", workspace: str = "default", **extra: object) -> dict:
    base = {
        "id": f"model-{name}",
        "name": name,
        "workspace": workspace,
        "created_at": "2020-01-01T00:00:00Z",
        "updated_at": "2020-01-01T00:00:00Z",
    }
    base.update(extra)
    return base


def _provider_json(status: str = "PENDING", name: str = "my-provider", **extra: object) -> dict:
    base = {
        "id": f"provider-{name}",
        "name": name,
        "workspace": "default",
        "host_url": "https://api.example.com",
        "status": status,
        "status_message": "",
        "created_at": "2020-01-01T00:00:00Z",
        "updated_at": "2020-01-01T00:00:00Z",
    }
    base.update(extra)
    return base


def _deployment_json(status: str = "PENDING", history: list | None = None, **extra: object) -> dict:
    base = {
        "id": "dep-1",
        "name": "my-deploy",
        "workspace": "default",
        "entity_version": 1,
        "config": "cfg",
        "config_version": 1,
        "status": status,
        "status_message": "",
        "status_history": history if history is not None else [],
        "created_at": "2020-01-01T00:00:00Z",
        "updated_at": "2020-01-01T00:00:00Z",
    }
    base.update(extra)
    return base


# ---------------------------------------------------------------------------
# Round-trips
# ---------------------------------------------------------------------------


def test_create_model_round_trip() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(201, request=httpx.Request("POST", BASE), json=_model_json())
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    out = client.create_model(body=CreateModelEntityRequest(name="llama")).data()

    assert isinstance(out, ModelEntity)
    assert out.name == "llama"
    args, kwargs = http.request.call_args
    assert args == ("POST", f"{BASE}/apis/models/v2/workspaces/default/models")
    assert kwargs["content"] == b'{"name":"llama"}'


def test_list_models_paginates_across_pages() -> None:
    http = MagicMock(spec=httpx.Client)
    page1 = {
        "data": [_model_json("a"), _model_json("b")],
        "pagination": {
            "page": 1,
            "page_size": 2,
            "current_page_size": 2,
            "total_pages": 2,
            "total_results": 3,
        },
    }
    page2 = {
        "data": [_model_json("c")],
        "pagination": {
            "page": 2,
            "page_size": 2,
            "current_page_size": 1,
            "total_pages": 2,
            "total_results": 3,
        },
    }
    http.request.side_effect = [
        httpx.Response(200, request=httpx.Request("GET", BASE), json=page1),
        httpx.Response(200, request=httpx.Request("GET", BASE), json=page2),
    ]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    names = [m.name for m in client.list_models().items()]
    assert names == ["a", "b", "c"]


def test_get_model_not_found_raises() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(404, request=httpx.Request("GET", BASE), json={"detail": "not found"})
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    with pytest.raises(NotFoundError) as exc:
        client.get_model(name="missing")
    assert exc.value.status_code == 404


def test_delete_deployment_returns_none_on_202() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(202, request=httpx.Request("DELETE", BASE))
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    resp = client.delete_deployment(name="d")
    assert resp.data() is None
    assert resp.http_response.status_code == 202


def test_delete_deployment_returns_none_on_204() -> None:
    """Synchronous hard-delete: 204 No Content is success with a ``None`` body."""
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(204, request=httpx.Request("DELETE", BASE))
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    resp = client.delete_deployment(name="d")
    assert resp.data() is None
    # The 202/204 distinction is only observable via the raw status code.
    assert resp.http_response.status_code == 204


def test_delete_deployment_version_accepts_202_and_204() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = [
        httpx.Response(202, request=httpx.Request("DELETE", BASE)),
        httpx.Response(204, request=httpx.Request("DELETE", BASE)),
    ]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.delete_deployment_version(deployment="d", name="1").data() is None
    assert client.delete_deployment_version(deployment="d", name="2").data() is None


def test_create_deployment_conflict_without_exist_ok_raises() -> None:
    """Default exist_ok=False: a 409 surfaces as ConflictError (no GET replay)."""
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(409, request=httpx.Request("POST", BASE), json={"detail": "exists"})
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    with pytest.raises(ConflictError) as exc:
        client.create_deployment(body=CreateModelDeploymentRequest(name="d", config="cfg"))
    assert exc.value.status_code == 409
    # A single POST was made; no conflict-resolving GET replay happened.
    assert http.request.call_count == 1


def test_create_provider_exist_ok_resolves_conflict() -> None:
    """exist_ok=True: a 409 replays the linked GET and returns the existing entity."""
    http = MagicMock(spec=httpx.Client)
    conflict = httpx.Response(409, request=httpx.Request("POST", BASE), json={"detail": "exists"})
    existing = httpx.Response(
        200,
        request=httpx.Request("GET", BASE),
        json=_model_json("p", host_url="http://x") | {"host_url": "http://x"},
    )
    http.request.side_effect = [conflict, existing]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    out = client.create_provider(body=CreateModelProviderRequest(name="p", host_url="http://x"), exist_ok=True).data()

    assert isinstance(out, ModelProvider)
    assert out.name == "p"
    # Second call is the GET replay for the existing provider.
    assert http.request.call_args_list[1].args[0] == "GET"
    assert http.request.call_args_list[1].args[1].endswith("/providers/p")


# ---------------------------------------------------------------------------
# URL builders
# ---------------------------------------------------------------------------


def test_openai_route_base_url() -> None:
    client = ModelsClient(base_url=BASE + "/", workspace="default")
    assert client.get_openai_route_base_url() == f"{BASE}/apis/inference-gateway/v2/workspaces/default/openai/-/v1"
    assert (
        client.get_openai_route_base_url(workspace="other")
        == f"{BASE}/apis/inference-gateway/v2/workspaces/other/openai/-/v1"
    )


def test_openai_route_base_url_missing_workspace_raises() -> None:
    client = ModelsClient(base_url=BASE)
    with pytest.raises(ValueError, match="Missing workspace"):
        client.get_openai_route_base_url()


@pytest.mark.parametrize("nested", [False, True])
def test_provider_route_appends_v1_conditionally(nested: bool) -> None:
    client = ModelsClient(base_url=BASE, workspace="default")
    p_openai = ModelProvider.model_validate(_model_json("p", host_url="https://api.openai.com"))
    p_nim = ModelProvider.model_validate(_model_json("p", host_url="https://nim.example.com/v1"))
    if nested:
        for provider in (p_openai, p_nim):
            provider.backend_config = provider.http_config
            provider.host_url = None

    assert client.get_provider_route_openai_url(p_openai).endswith("/provider/p/-/v1")
    assert client.get_provider_route_openai_url(p_nim).endswith("/provider/p/-")


def test_model_entity_route_always_v1() -> None:
    client = ModelsClient(base_url=BASE, workspace="default")
    me = ModelEntity.model_validate(_model_json("m"))
    assert client.get_model_entity_route_openai_url(me).endswith("/model/m/-/v1")


def _response(status: int, body: object) -> httpx.Response:
    return httpx.Response(status, request=httpx.Request("GET", BASE), json=body)


def _passthrough_json(name: str) -> dict:
    return {"name": name, "workspace": "default", "autoprovisioned": True, "default_model_entity": f"default/{name}"}


def _user_virtual_model_json(name: str) -> dict:
    return {"name": name, "workspace": "default", "default_model_entity": "default/other-model"}


VM_PATH = f"{BASE}/apis/inference-gateway/v2/workspaces/default/virtual-models"


def test_resolve_model_reference_fetches_model_and_provider() -> None:
    """A model entity reached through its own passthrough VirtualModel resolves with its provider's details."""
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = [
        _response(200, _passthrough_json("judge")),
        _response(200, _model_json("judge", model_providers=["default/provider"])),
        _response(
            200,
            _provider_json(
                "READY",
                name="provider",
                host_url="http://nim.example.test:8000",
                served_models=[{"model_entity_id": "default/judge", "served_model_name": "publisher/upstream-judge"}],
            ),
        ),
    ]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    result = client.resolve_model_reference("default/judge")

    assert [call.args[1] for call in http.request.call_args_list] == [
        f"{VM_PATH}/judge",
        f"{BASE}/apis/models/v2/workspaces/default/models/judge",
        f"{BASE}/apis/models/v2/workspaces/default/providers/provider",
    ]
    assert result.name == "judge"
    assert result.url == f"{BASE}/apis/inference-gateway/v2/workspaces/default/model/judge/-/v1"
    assert result.host_url == "http://nim.example.test:8000"
    assert result.served_model_name == "publisher/upstream-judge"
    assert not result.virtual_model


def test_resolve_model_reference_ignores_missing_provider() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = [
        _response(200, _passthrough_json("judge")),
        _response(200, _model_json("judge", model_providers=["default/missing-provider"])),
        _response(404, {"detail": "missing"}),
    ]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    result = client.resolve_model_reference("default/judge")

    assert result.name == "judge"
    assert result.host_url is None


PROVIDER_ROUTE = f"{BASE}/apis/inference-gateway/v2/workspaces/default/provider/provider/-/v1"


@pytest.mark.parametrize(
    ("served_models", "name"),
    [
        (
            [{"model_entity_id": "default/judge", "served_model_name": "publisher/upstream-judge"}],
            "publisher/upstream-judge",
        ),
        ([], "judge"),
    ],
    ids=["provider-maps-the-entity", "provider-without-model-discovery"],
)
def test_resolve_model_reference_reaches_an_entity_without_a_virtual_model_through_its_provider(
    served_models: list[dict], name: str
) -> None:
    """The gateway's model route 404s without a VirtualModel; an entity created by hand gets none, but its
    provider's route serves it, under the provider's name for the model."""
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = [
        _response(404, {"detail": "no virtual model"}),
        _response(200, _model_json("judge", model_providers=["default/provider"])),
        _response(200, _provider_json("READY", name="provider", served_models=served_models)),
    ]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    result = client.resolve_model_reference("default/judge")

    assert result.url == PROVIDER_ROUTE
    assert result.name == name
    assert result.host_url == "https://api.example.com"
    assert not result.virtual_model


@pytest.mark.parametrize(
    "responses",
    [
        [_response(404, {"detail": "no virtual model"}), _response(200, _model_json("judge"))],
        [
            _response(404, {"detail": "no virtual model"}),
            _response(200, _model_json("judge", model_providers=["default/provider"])),
            _response(404, {"detail": "no provider"}),
        ],
    ],
    ids=["no-provider", "provider-missing"],
)
def test_resolve_model_reference_refuses_an_entity_nothing_routes(responses: list[httpx.Response]) -> None:
    """Returning the entity's route would 404 at call time, so it fails at resolution instead."""
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = responses
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    with pytest.raises(UnroutableModelError, match="has no VirtualModel and no provider") as raised:
        client.resolve_model_reference("default/judge")

    assert isinstance(raised.value, NotFoundError)


def test_resolve_model_reference_gives_only_the_route_for_an_unreadable_virtual_model() -> None:
    """It may be a user-managed VirtualModel the calls reach instead of the entity, so the entity's provider is
    never described as the model; the entity must still exist."""
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = [
        _response(403, {"detail": "Forbidden"}),
        _response(200, _model_json("judge", model_providers=["default/provider"])),
    ]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    result = client.resolve_model_reference("default/judge")

    assert [call.args[1] for call in http.request.call_args_list] == [
        f"{VM_PATH}/judge",
        f"{BASE}/apis/models/v2/workspaces/default/models/judge",
    ]
    assert result.url == f"{BASE}/apis/inference-gateway/v2/workspaces/default/model/judge/-/v1"
    assert result.virtual_model
    assert result.host_url is None
    assert result.served_model_name is None


def test_resolve_model_reference_fails_when_the_virtual_model_lookup_fails() -> None:
    """Falling back to the entity could name it while a VirtualModel owns the name."""
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = [_response(500, {"detail": "gateway down"})]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    with pytest.raises(NemoHTTPError, match="gateway down"):
        client.resolve_model_reference("default/judge")


def test_resolve_model_reference_names_a_user_managed_virtual_model() -> None:
    """The gateway routes by VirtualModel name, so a user's VirtualModel is what the reference reaches.

    That holds even when a model entity has the same name: its calls never reach the entity, so its provider's
    details would describe a model the reference doesn't use.
    """
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = [_response(200, _user_virtual_model_json("cb-judge"))]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    result = client.resolve_model_reference("default/cb-judge")

    assert [call.args[1] for call in http.request.call_args_list] == [f"{VM_PATH}/cb-judge"]
    assert result.url == f"{BASE}/apis/inference-gateway/v2/workspaces/default/model/cb-judge/-/v1"
    assert result.name == "cb-judge"
    assert result.virtual_model
    assert result.host_url is None
    assert result.served_model_name is None


def test_resolve_model_reference_raises_when_neither_a_virtual_model_nor_a_model_exists() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = [
        _response(404, {"detail": "no virtual model"}),
        _response(404, {"detail": "no model"}),
    ]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    with pytest.raises(NotFoundError, match="no model"):
        client.resolve_model_reference("default/missing")


def test_provider_route_for_deployment_fetches_provider() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(
        200,
        request=httpx.Request("GET", BASE),
        json=_model_json("my-provider", host_url="https://api.example.com"),
    )
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)
    deployment = ModelDeployment.model_validate(_deployment_json(model_provider_id="default/my-provider"))

    url = client.get_provider_route_openai_url_for_deployment(deployment)
    assert url.endswith("/workspaces/default/provider/my-provider/-/v1")
    assert http.request.call_args.args[1].endswith("/providers/my-provider")


def test_provider_route_for_deployment_uses_uid_without_name_fallback() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = _response(404, {"detail": "provider gone"})
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)
    deployment = ModelDeployment.model_validate(
        _deployment_json(model_provider_id="default/reused-name", model_provider_uid="provider-uid")
    )

    with pytest.raises(NotFoundError):
        client.get_provider_route_openai_url_for_deployment(deployment)

    http.request.assert_called_once()
    assert http.request.call_args.args[1].endswith("/providers/by-id/provider-uid")


def test_provider_route_for_deployment_without_provider_id_raises() -> None:
    client = ModelsClient(base_url=BASE, workspace="default")
    deployment = ModelDeployment.model_validate(_deployment_json(model_provider_id=None))
    with pytest.raises(ValueError, match="no associated model_provider_id"):
        client.get_provider_route_openai_url_for_deployment(deployment)


def test_provider_route_for_deployment_malformed_id_raises() -> None:
    """A provider id without a ``workspace/`` prefix raises a clear error, not an unpack crash."""
    client = ModelsClient(base_url=BASE, workspace="default")
    deployment = ModelDeployment.model_validate(_deployment_json(model_provider_id="no-slash-here"))
    with pytest.raises(ValueError, match="malformed model_provider_id"):
        client.get_provider_route_openai_url_for_deployment(deployment)


# ---------------------------------------------------------------------------
# Deployment polling
# ---------------------------------------------------------------------------


def test_wait_for_deployment_status_reaches_ready() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = [
        httpx.Response(200, request=httpx.Request("GET", BASE), json=_deployment_json("PENDING")),
        httpx.Response(200, request=httpx.Request("GET", BASE), json=_deployment_json("READY")),
    ]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.wait_for_deployment_status("my-deploy", "READY", poll_interval=0.0) is True


def _error_then_404() -> list[httpx.Response]:
    """A failed deployment being deleted: it reads ERROR until it is gone."""
    return [
        httpx.Response(200, request=httpx.Request("GET", BASE), json=_deployment_json("ERROR", status_message="boom")),
        httpx.Response(404, request=httpx.Request("GET", BASE), json={"detail": "x"}),
    ]


def test_wait_for_deployment_status_deleted_on_404_even_after_error() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = _error_then_404()
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.wait_for_deployment_status("my-deploy", "DELETED", poll_interval=0.0) is True


@pytest.mark.asyncio
async def test_async_wait_for_deployment_status_deleted_on_404_even_after_error() -> None:
    http = AsyncMock(spec=httpx.AsyncClient)
    http.request.side_effect = _error_then_404()
    client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert await client.wait_for_deployment_status("my-deploy", "DELETED", poll_interval=0.0) is True


@pytest.mark.parametrize("use_async", [False, True])
def test_wait_for_deployment_status_sleeps_no_longer_than_the_timeout(use_async: bool) -> None:
    error = httpx.Response(200, request=httpx.Request("GET", BASE), json=_deployment_json("ERROR"))
    # A clock that moves only when the poller sleeps, put in place of the client module's time and asyncio.
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    async def async_sleep(seconds: float) -> None:
        sleep(seconds)

    clock = SimpleNamespace(time=lambda: now[0], sleep=sleep)
    with (
        patch("nemo_helix_plugin.models.client.time", clock),
        patch("nemo_helix_plugin.models.client.asyncio", SimpleNamespace(sleep=async_sleep)),
    ):
        if use_async:
            http = AsyncMock(spec=httpx.AsyncClient)
            http.request.return_value = error
            async_client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)
            reached = asyncio.run(async_client.wait_for_deployment_status("d", "DELETED", timeout=1, poll_interval=300))
        else:
            http = MagicMock(spec=httpx.Client)
            http.request.return_value = error
            client = ModelsClient(base_url=BASE, workspace="default", http_client=http)
            reached = client.wait_for_deployment_status("d", "DELETED", timeout=1, poll_interval=300)

    assert reached is False
    assert sleeps == [1]


def test_wait_for_deployment_status_error_returns_false() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(
        200, request=httpx.Request("GET", BASE), json=_deployment_json("ERROR", status_message="boom")
    )
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.wait_for_deployment_status("my-deploy", "READY", poll_interval=0.0) is False


def test_wait_for_deployment_status_uses_history_tail() -> None:
    history = [
        {"timestamp": "2020-01-01T00:00:01Z", "status": "PENDING", "status_message": ""},
        {"timestamp": "2020-01-01T00:00:05Z", "status": "READY", "status_message": "up"},
    ]
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(
        200, request=httpx.Request("GET", BASE), json=_deployment_json("PENDING", history=history)
    )
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    # Top-level status is PENDING but history tail is READY -> reached.
    assert client.wait_for_deployment_status("my-deploy", "READY", poll_interval=0.0) is True


def test_wait_for_deployment_status_timeout() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(
        200, request=httpx.Request("GET", BASE), json=_deployment_json("PENDING")
    )
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.wait_for_deployment_status("my-deploy", "READY", timeout=0, poll_interval=0.0) is False


# ---------------------------------------------------------------------------
# Provider polling
# ---------------------------------------------------------------------------


def test_wait_for_provider_status_reaches_ready() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = [
        httpx.Response(200, request=httpx.Request("GET", BASE), json=_provider_json("PENDING")),
        httpx.Response(200, request=httpx.Request("GET", BASE), json=_provider_json("READY")),
    ]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.wait_for_provider_status("my-provider", "READY", poll_interval=0.0) is True


def test_wait_for_provider_status_error_returns_false() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(
        200, request=httpx.Request("GET", BASE), json=_provider_json("ERROR", status_message="boom")
    )
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.wait_for_provider_status("my-provider", "READY", poll_interval=0.0) is False


def test_wait_for_provider_status_not_found_returns_false() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(404, request=httpx.Request("GET", BASE), json={"detail": "x"})
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.wait_for_provider_status("my-provider", "READY", poll_interval=0.0) is False


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_provider_poll_timeout_uses_controlled_elapsed_time(asynchronous):
    response = httpx.Response(200, request=httpx.Request("GET", BASE), json=_provider_json("PENDING"))
    if asynchronous:
        http = AsyncMock(spec=httpx.AsyncClient)
        http.request.return_value = response
        client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)
        assert await client.wait_for_provider_status("my-provider", timeout=5, poll_interval=2) is False
    else:
        http = MagicMock(spec=httpx.Client)
        http.request.return_value = response
        client = ModelsClient(base_url=BASE, workspace="default", http_client=http)
        assert client.wait_for_provider_status("my-provider", timeout=5, poll_interval=2) is False
    assert http.request.call_count == 3
    assert models_client_module.time.time() == 6


def test_update_provider_status_sends_discovery_revision() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(
        200, request=httpx.Request("PATCH", BASE), json=_provider_json("ERROR", db_version=8)
    )
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)
    provider = client.update_provider_status(
        name="my-provider", body=UpdateModelProviderStatusRequest(status="ERROR", expected_db_version=7)
    ).data()
    assert provider.db_version == 8
    assert json.loads(http.request.call_args.kwargs["content"]) == {"status": "ERROR", "expected_db_version": 7}


def test_wait_for_provider_status_timeout() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(200, request=httpx.Request("GET", BASE), json=_provider_json("PENDING"))
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.wait_for_provider_status("my-provider", "READY", timeout=0, poll_interval=0.0) is False


# ---------------------------------------------------------------------------
# OpenAI clients and gateway readiness
# ---------------------------------------------------------------------------


def _capture_openai_request(seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"object": "list", "data": []})

    return httpx.MockTransport(handler)


def test_get_openai_client_targets_gateway_route_with_token_provider() -> None:
    client = ModelsClient(base_url=BASE, workspace="default", auth="tok-1", default_headers={"X-Team": "a"})
    seen: list[httpx.Request] = []

    oai = client.get_openai_client(workspace="team")
    oai.with_options(http_client=httpx.Client(transport=_capture_openai_request(seen))).models.list()

    assert str(seen[0].url) == f"{BASE}/apis/inference-gateway/v2/workspaces/team/openai/-/v1/models"
    assert seen[0].headers["Authorization"] == "Bearer tok-1"
    assert seen[0].headers["X-Team"] == "a"


def test_get_openai_client_without_auth_sends_placeholder_key() -> None:
    seen: list[httpx.Request] = []

    oai = ModelsClient(base_url=BASE, workspace="default").get_openai_client()
    oai.with_options(http_client=httpx.Client(transport=_capture_openai_request(seen))).models.list()

    assert str(seen[0].url) == f"{BASE}/apis/inference-gateway/v2/workspaces/default/openai/-/v1/models"
    assert seen[0].headers["Authorization"] == "Bearer not-used"


@pytest.mark.asyncio
async def test_get_async_openai_client_sends_token_provider_bearer() -> None:
    client = AsyncModelsClient(base_url=BASE, workspace="default", auth=StaticToken("tok-2"))
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"object": "list", "data": []})

    oai = client.get_async_openai_client()
    transport = httpx.MockTransport(handler)
    await oai.with_options(http_client=httpx.AsyncClient(transport=transport)).models.list()

    assert str(seen[0].url) == f"{BASE}/apis/inference-gateway/v2/workspaces/default/openai/-/v1/models"
    assert seen[0].headers["Authorization"] == "Bearer tok-2"


def test_wait_for_gateway_retries_until_provider_routes() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = [
        httpx.Response(404, request=httpx.Request("GET", BASE), json={"detail": "unknown provider"}),
        httpx.Response(503, request=httpx.Request("GET", BASE), json={"detail": "warming up"}),
        httpx.Response(200, request=httpx.Request("GET", BASE), json={"workspace": "default", "name": "p"}),
    ]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.wait_for_gateway("p", poll_interval=0.0) is True
    url = http.request.call_args.args[1]
    assert url == f"{BASE}/apis/inference-gateway/v2/workspaces/default/provider/p/ready"


def test_wait_for_gateway_stops_on_non_transient_error() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(403, request=httpx.Request("GET", BASE), json={"detail": "denied"})
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.wait_for_gateway("p", poll_interval=0.0) is False


def test_wait_for_gateway_timeout() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(404, request=httpx.Request("GET", BASE), json={"detail": "x"})
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.wait_for_gateway("p", timeout=0, poll_interval=0.0) is False


def test_wait_for_model_retries_until_the_route_is_routable() -> None:
    model = "default/base&adapters/default/adapter"
    http = MagicMock(spec=httpx.Client)
    http.request.side_effect = [
        httpx.Response(404, request=httpx.Request("GET", BASE), json={"detail": "Model entity not found"}),
        httpx.Response(200, request=httpx.Request("GET", BASE), json={"id": model, "object": "model"}),
    ]
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.wait_for_model(model, poll_interval=0.0) is True
    assert http.request.call_count == 2
    assert "/openai/-/v1/models/" in http.request.call_args.args[1]


def test_wait_for_model_stops_on_non_transient_error() -> None:
    http = MagicMock(spec=httpx.Client)
    http.request.return_value = httpx.Response(403, request=httpx.Request("GET", BASE), json={"detail": "denied"})
    client = ModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert client.wait_for_model("default/base&adapters/default/adapter", poll_interval=0.0) is False
    assert http.request.call_count == 1


@pytest.mark.asyncio
async def test_async_wait_for_model_retries_until_the_route_is_routable() -> None:
    http = AsyncMock(spec=httpx.AsyncClient)
    http.request.side_effect = [
        httpx.Response(404, request=httpx.Request("GET", BASE), json={"detail": "Model entity not found"}),
        httpx.Response(200, request=httpx.Request("GET", BASE), json={"id": "m", "object": "model"}),
    ]
    client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert await client.wait_for_model("default/base&adapters/default/adapter", poll_interval=0.0) is True


@pytest.mark.asyncio
async def test_async_wait_for_gateway_returns_true_when_ready() -> None:
    http = AsyncMock(spec=httpx.AsyncClient)
    http.request.side_effect = [
        httpx.Response(404, request=httpx.Request("GET", BASE), json={"detail": "x"}),
        httpx.Response(200, request=httpx.Request("GET", BASE), json={"workspace": "default", "name": "p"}),
    ]
    client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert await client.wait_for_gateway("p", poll_interval=0.0) is True


# ---------------------------------------------------------------------------
# Async
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_create_model() -> None:
    http = AsyncMock(spec=httpx.AsyncClient)
    http.request.return_value = httpx.Response(201, request=httpx.Request("POST", BASE), json=_model_json())
    client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)

    out = (await client.create_model(body=CreateModelEntityRequest(name="llama"))).data()
    assert out.name == "llama"


@pytest.mark.asyncio
async def test_async_resolve_model_reference_fetches_model_and_provider() -> None:
    http = AsyncMock(spec=httpx.AsyncClient)
    http.request.side_effect = [
        _response(200, _passthrough_json("judge")),
        _response(200, _model_json("judge", model_providers=["default/provider"])),
        _response(200, _provider_json("READY", name="provider", host_url="http://nim.example.test:8000")),
    ]
    client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)

    result = await client.resolve_model_reference("default/judge")

    assert [call.args[1] for call in http.request.call_args_list] == [
        f"{VM_PATH}/judge",
        f"{BASE}/apis/models/v2/workspaces/default/models/judge",
        f"{BASE}/apis/models/v2/workspaces/default/providers/provider",
    ]
    assert result.url == f"{BASE}/apis/inference-gateway/v2/workspaces/default/model/judge/-/v1"
    assert result.host_url == "http://nim.example.test:8000"


@pytest.mark.asyncio
async def test_async_resolve_model_reference_names_a_user_managed_virtual_model() -> None:
    http = AsyncMock(spec=httpx.AsyncClient)
    http.request.side_effect = [_response(200, _user_virtual_model_json("cb-judge"))]
    client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)

    result = await client.resolve_model_reference("default/cb-judge")

    assert [call.args[1] for call in http.request.call_args_list] == [f"{VM_PATH}/cb-judge"]
    assert result.virtual_model


@pytest.mark.asyncio
async def test_async_resolve_model_reference_gives_only_the_route_for_an_unreadable_virtual_model() -> None:
    http = AsyncMock(spec=httpx.AsyncClient)
    http.request.side_effect = [_response(403, {"detail": "Forbidden"}), _response(200, _model_json("judge"))]
    client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)

    result = await client.resolve_model_reference("default/judge")

    assert len(http.request.call_args_list) == 2
    assert result.virtual_model
    assert result.host_url is None


@pytest.mark.asyncio
async def test_async_resolve_model_reference_reaches_an_entity_without_a_virtual_model_through_its_provider() -> None:
    http = AsyncMock(spec=httpx.AsyncClient)
    http.request.side_effect = [
        _response(404, {"detail": "no virtual model"}),
        _response(200, _model_json("judge", model_providers=["default/provider"])),
        _response(200, _provider_json("READY", name="provider")),
    ]
    client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)

    result = await client.resolve_model_reference("default/judge")

    assert (result.url, result.name) == (PROVIDER_ROUTE, "judge")


@pytest.mark.asyncio
async def test_async_resolve_model_reference_refuses_an_entity_nothing_routes() -> None:
    http = AsyncMock(spec=httpx.AsyncClient)
    http.request.side_effect = [_response(404, {"detail": "no virtual model"}), _response(200, _model_json("judge"))]
    client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)

    with pytest.raises(UnroutableModelError):
        await client.resolve_model_reference("default/judge")


@pytest.mark.asyncio
async def test_async_resolve_model_reference_raises_when_neither_exists() -> None:
    http = AsyncMock(spec=httpx.AsyncClient)
    http.request.side_effect = [
        _response(404, {"detail": "no virtual model"}),
        _response(404, {"detail": "no model"}),
    ]
    client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)

    with pytest.raises(NotFoundError, match="no model"):
        await client.resolve_model_reference("default/missing")


@pytest.mark.asyncio
async def test_async_wait_for_deployment_status_ready() -> None:
    http = AsyncMock(spec=httpx.AsyncClient)
    http.request.side_effect = [
        httpx.Response(200, request=httpx.Request("GET", BASE), json=_deployment_json("PENDING")),
        httpx.Response(200, request=httpx.Request("GET", BASE), json=_deployment_json("READY")),
    ]
    client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert await client.wait_for_deployment_status("my-deploy", "READY", poll_interval=0.0) is True


@pytest.mark.asyncio
async def test_async_wait_for_provider_status_ready() -> None:
    http = AsyncMock(spec=httpx.AsyncClient)
    http.request.side_effect = [
        httpx.Response(200, request=httpx.Request("GET", BASE), json=_provider_json("PENDING")),
        httpx.Response(200, request=httpx.Request("GET", BASE), json=_provider_json("READY")),
    ]
    client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert await client.wait_for_provider_status("my-provider", "READY", poll_interval=0.0) is True


@pytest.mark.asyncio
async def test_async_wait_for_provider_status_error_returns_false() -> None:
    http = AsyncMock(spec=httpx.AsyncClient)
    http.request.return_value = httpx.Response(
        200, request=httpx.Request("GET", BASE), json=_provider_json("ERROR", status_message="boom")
    )
    client = AsyncModelsClient(base_url=BASE, workspace="default", http_client=http)

    assert await client.wait_for_provider_status("my-provider", "READY", poll_interval=0.0) is False


OPENAI_ROUTE = f"{BASE}/apis/inference-gateway/v2/workspaces/default/openai/-/v1"
ADAPTER_REF = "default/judge&adapters/default/judge-lora"


def _judge_gateway(paths: list[str]) -> httpx.MockTransport:
    """A gateway serving one model, ``judge``, through its own passthrough VirtualModel."""

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/virtual-models/judge"):
            return httpx.Response(200, json=_passthrough_json("judge"))
        if request.url.path.endswith("/models/judge"):
            return httpx.Response(200, json=_model_json("judge"))
        return httpx.Response(404, json={"detail": "missing"})

    return httpx.MockTransport(handler)


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("default/judge", ("default/judge", None)),
        (ADAPTER_REF, ("default/judge", ("default", "judge-lora"))),
        # Malformed composites stay whole so the strict parser rejects them.
        ("default/judge&adapters/judge-lora", ("default/judge&adapters/judge-lora", None)),
        ("default/judge&adapters/default/", ("default/judge&adapters/default/", None)),
        ("default/judge&adapters//judge-lora", ("default/judge&adapters//judge-lora", None)),
        ("default/judge&adapters/default/a/b", ("default/judge&adapters/default/a/b", None)),
        ("&adapters/default/judge-lora", ("&adapters/default/judge-lora", None)),
    ],
)
def test_split_adapter_ref(ref: str, expected: tuple[str, tuple[str, str] | None]) -> None:
    assert split_adapter_ref(ref) == expected


def test_resolve_model_reference_routes_an_adapter_through_the_gateway_openai_route() -> None:
    """The gateway sends the composite id through its base model, so the route is the shared OpenAI one."""
    paths: list[str] = []
    client = ModelsClient(base_url=BASE, workspace="default", http_client=httpx.Client(transport=_judge_gateway(paths)))

    result = client.resolve_model_reference(ADAPTER_REF)

    assert result.url == OPENAI_ROUTE
    assert result.name == ADAPTER_REF
    assert result.host_url is None
    assert result.served_model_name is None
    assert any(path.endswith("/virtual-models/judge") for path in paths)
    assert not any("judge-lora" in path for path in paths)


def test_resolve_model_reference_keeps_a_plain_ref_on_its_entity_route() -> None:
    client = ModelsClient(base_url=BASE, workspace="default", http_client=httpx.Client(transport=_judge_gateway([])))

    result = client.resolve_model_reference("default/judge")

    assert result.url == f"{BASE}/apis/inference-gateway/v2/workspaces/default/model/judge/-/v1"
    assert result.name == "judge"


def test_resolve_model_reference_for_an_adapter_of_a_missing_base_raises_not_found() -> None:
    client = ModelsClient(base_url=BASE, workspace="default", http_client=httpx.Client(transport=_judge_gateway([])))

    with pytest.raises(NotFoundError):
        client.resolve_model_reference("default/absent&adapters/default/judge-lora")


@pytest.mark.asyncio
async def test_async_resolve_model_reference_routes_an_adapter_through_the_gateway_openai_route() -> None:
    client = AsyncModelsClient(
        base_url=BASE, workspace="default", http_client=httpx.AsyncClient(transport=_judge_gateway([]))
    )

    result = await client.resolve_model_reference(ADAPTER_REF)

    assert result.url == OPENAI_ROUTE
    assert result.name == ADAPTER_REF


@pytest.mark.parametrize("client_type", [ModelsClient, AsyncModelsClient])
def test_bedrock_provider_url_uses_authenticated_gateway_without_region_resolution(client_type):
    client = client_type(base_url=BASE, workspace="client-workspace")
    provider = ModelProvider.model_validate(
        _provider_json(
            backend_type="aws_bedrock_runtime",
            backend_config={},
            host_url=None,
            workspace="provider-workspace",
        )
    )
    assert client.get_provider_route_openai_url(provider) == (
        f"{BASE}/apis/inference-gateway/v2/workspaces/provider-workspace/provider/my-provider/-/openai/v1"
    )
    assert client.workspace == "client-workspace"
    assert isinstance(provider.connection_config, BedrockRuntimeBackendConfig)
    assert provider.connection_config.region is None


@pytest.mark.parametrize("client_type", [ModelsClient, AsyncModelsClient])
def test_mantle_provider_url_uses_explicit_v1_gateway_path_without_aws_resolution(client_type):
    from nemo_helix_plugin.models.backends import BedrockMantleBackendConfig

    client = client_type(base_url=BASE, workspace="default")
    provider = ModelProvider.model_validate(
        _provider_json(
            backend_type="aws_bedrock_mantle",
            backend_config={},
            host_url=None,
        )
    )
    assert client.get_provider_route_openai_url(provider).endswith("/provider/my-provider/-/v1")
    assert provider.connection_config == BedrockMantleBackendConfig()
