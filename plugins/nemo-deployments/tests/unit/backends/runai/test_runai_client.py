# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import time

import httpx
import pytest
from backends.runai.runai_helpers import EXECUTOR, make_config
from nemo_deployments_plugin.backends.runai import models as m
from nemo_deployments_plugin.backends.runai.client import RunaiApiError, RunaiClient
from nemo_deployments_plugin.backends.runai.compiler import compile_inference_spec
from nemo_deployments_plugin.backends.runai.config import RunaiExecutorConfig


async def _credentials() -> tuple[str, str]:
    return "i", "s"


SPEC = compile_inference_spec(
    make_config(), "default", {}, None, RunaiExecutorConfig.model_validate(EXECUTOR), None, set()
)


@pytest.mark.asyncio
async def test_client() -> None:
    tokens, secrets, seen, sent = iter(["old", "new"]), iter(["s1", "s2"]), [], []

    async def credentials() -> tuple[str, str]:  # read on every token request, so a rotated Secret is picked up
        return "i", next(secrets)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/token":
            sent.append(json.loads(request.content)["clientSecret"])
            return httpx.Response(200, json={"accessToken": next(tokens), "expiresIn": 3600})
        seen.append(request.headers["Authorization"])
        if request.method != "GET":
            return httpx.Response(404 if request.method == "DELETE" else 403)
        if request.url.path.endswith("/inferences/wl"):
            return httpx.Response(200, json={"spec": {"labels": [{"name": "k", "value": "v"}]}})
        if len(seen) == 1:
            return httpx.Response(401)
        first = request.url.params["offset"] == "0"
        item = {"id": "7", "name": "a", "type": "Inference", "projectId": 1, "clusterId": "c"}
        items = [{**item, "name": "other"}] if first else [item]
        return httpx.Response(200, json={"projects": items, "workloads": items, "next": 1 if first else None})

    client = RunaiClient("https://x", credentials, transport=httpx.MockTransport(handler))
    found = await client.find_inference(name="a", project_id="1")
    assert found is not None and found.id == "7"  # on the second page
    assert seen[:3] == ["Bearer old", "Bearer new", "Bearer new"]  # a 401 refreshes the token once
    assert sent == ["s1", "s2"]
    assert (await client.get_project("a", "c")).id == "7"
    assert await client.get_inference_labels("wl") == {"k": "v"}
    await client.delete_inference("wl")  # already gone
    with pytest.raises(RunaiApiError, match="403"):
        await client.create_inference(m.CreateInference(name="a", project_id="1", cluster_id="c", spec=SPEC))


def test_responses_treat_null_as_absent() -> None:
    workload = m.Workload.model_validate(
        {"id": "1", "name": "n", "type": "Inference", "projectId": 1, "phase": None, "conditions": None}
    )
    assert (workload.phase, workload.conditions) == ("Unknown", [])


@pytest.mark.asyncio
async def test_token_is_reminted_when_less_than_min_ttl_is_left() -> None:
    tokens = iter(["a", "b"])
    body = lambda request: httpx.Response(200, json={"accessToken": next(tokens), "expiresIn": 1800})  # noqa: E731
    client = RunaiClient("https://x", _credentials, transport=httpx.MockTransport(body))
    tokens_seen = [(await client.token(60))[0], (await client.token(60))[0], (await client.token(3600))[0]]
    assert tokens_seen == ["a", "a", "b"]
    assert (await client.token(60))[1] > time.monotonic()
