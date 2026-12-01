# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``CompassClient.analyze`` and ``client.compass.analyze``: the SDK form of ``nemo compass analyze``."""

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from nemo_compass_plugin.analyst import CompassAgentNotFoundError
from nemo_compass_plugin.client import AsyncCompassClient, CompassClient
from nemo_compass_plugin.sdk import AsyncCompassPluginResource, CompassPluginResource
from nemo_compass_plugin.testing.cli import BASE_URL, FakeCompassAPI, page_json
from nemo_helix_plugin.agents import context_defaults
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient

JOB = {"name": "job-1", "status": "created"}
MODELS = {"default_model": "default/big", "fast_model": "default/small"}
EXPECTED_SPEC = {
    "agent": "compass-analyst",
    "context": {"agent": "my-agent", **MODELS, "evaluation_id": "eval-7"},
}


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """A CLI config whose models the SDK must never pick up: it may name another platform's models."""
    configured = SimpleNamespace(default_model="default/configured", fast_model="default/configured-fast")
    monkeypatch.setattr(context_defaults, "get_context", lambda: configured)


@pytest.fixture
def api() -> FakeCompassAPI:
    api = FakeCompassAPI()
    api.on(
        "GET", "/agents", page_json([{"name": "compass-analyst", "plugin_managed_agent": {"type": "compass.analyst"}}])
    )
    api.on("POST", "/jobs/execute", JOB)
    return api


def _sync(api: FakeCompassAPI) -> NemoClient:
    return NemoClient(
        base_url=BASE_URL, workspace="research", http_client=httpx.Client(transport=httpx.MockTransport(api))
    )


def _async(api: FakeCompassAPI) -> AsyncNemoClient:
    return AsyncNemoClient(
        base_url=BASE_URL, workspace="research", http_client=httpx.AsyncClient(transport=httpx.MockTransport(api))
    )


def _submitted(api: FakeCompassAPI) -> Any:
    [submit] = [request for request in api.requests if request.method == "POST"]
    assert submit.workspace == "research"
    return submit.body


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_typed_clients_submit_the_compass_job(api: FakeCompassAPI, asynchronous: bool) -> None:
    if asynchronous:
        response = await AsyncCompassClient.from_client(_async(api)).analyze(
            target_agent="my-agent", evaluation_id="eval-7", **MODELS
        )
    else:
        response = CompassClient.from_client(_sync(api)).analyze(
            target_agent="my-agent", evaluation_id="eval-7", **MODELS
        )

    assert response.data() == JOB
    assert _submitted(api) == {"spec": EXPECTED_SPEC}


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_the_sdk_namespace_returns_the_created_job(api: FakeCompassAPI, asynchronous: bool) -> None:
    if asynchronous:
        job = await AsyncCompassPluginResource(_async(api)).analyze(
            target_agent="my-agent", evaluation_id="eval-7", **MODELS
        )
    else:
        job = CompassPluginResource(_sync(api)).analyze(target_agent="my-agent", evaluation_id="eval-7", **MODELS)

    assert job == JOB
    assert _submitted(api) == {"spec": EXPECTED_SPEC}


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_no_compass_agent_raises_before_submitting(asynchronous: bool) -> None:
    api = FakeCompassAPI()
    api.on("GET", "/agents", page_json([]))

    with pytest.raises(CompassAgentNotFoundError, match="nemo agents create compass.analyst --workspace research"):
        if asynchronous:
            await AsyncCompassClient.from_client(_async(api)).analyze(
                target_agent="my-agent", default_model="default/big"
            )
        else:
            CompassClient.from_client(_sync(api)).analyze(target_agent="my-agent", default_model="default/big")

    assert [request.method for request in api.requests] == ["GET"]


def test_a_left_out_fast_model_is_not_filled_from_the_cli_config(api: FakeCompassAPI) -> None:
    CompassClient.from_client(_sync(api)).analyze(target_agent="my-agent", default_model="default/big")

    assert _submitted(api) == {
        "spec": {"agent": "compass-analyst", "context": {"agent": "my-agent", "default_model": "default/big"}}
    }


@pytest.mark.parametrize(
    ("target_agent", "default_model", "field"),
    [("  ", "default/big", "agent"), ("my-agent", "  ", "default_model")],
    ids=["blank-agent", "blank-model"],
)
def test_a_blank_field_fails_before_any_request(
    api: FakeCompassAPI, target_agent: str, default_model: str, field: str
) -> None:
    with pytest.raises(ValueError, match=field):
        CompassClient.from_client(_sync(api)).analyze(target_agent=target_agent, default_model=default_model)

    assert api.requests == []
