# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the evals plugin service surface."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_evals.job_sources import AGENT_EVAL_JOB_SOURCE, EVALUATE_JOB_SOURCE
from nemo_evals.sdk.resources import AsyncEvaluator
from nemo_evals.service import EvaluatorPluginService
from nemo_evals.shared.metric_bundles.bundles import bundle_metric
from nemo_evals.shared.metric_bundles.inline import InlineMetricBundlePackager
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.dependencies import get_nemo_client
from nemo_helix_plugin.evals.client import AsyncEvaluatorClient
from nhx_evals_sdk.metrics.exact_match import ExactMatchMetric


def _route_paths(app: FastAPI) -> set[str]:
    """Collect all route paths, compatible with FastAPI 0.138+ _IncludedRouter."""
    paths: set[str] = set()
    queue = list(app.routes)
    while queue:
        route = queue.pop()
        if hasattr(route, "path"):
            path = route.path
            if isinstance(path, str):
                paths.add(path)
        fn = getattr(route, "effective_candidates", None)
        if callable(fn):
            queue.extend(fn())  # type: ignore[arg-type]
    return paths


def test_service_health_route_mounts_with_valid_prefix() -> None:
    app = FastAPI()
    service = EvaluatorPluginService()
    for spec in service.get_routers():
        app.include_router(spec.router, prefix=spec.prefix)

    response = TestClient(app).get("/v1/healthz")

    assert response.status_code == 200
    assert response.json() == {
        "plugin": "evals",
        "status": "ok",
        "mode": "sdk-backed-job-scaffold",
        "jobs": ["evals.evaluate", "evals.agent-evaluate", "evals.retrieve-eval"],
    }


def test_service_mounts_evaluator_job_collection_at_sdk_route() -> None:
    app = FastAPI()
    service = EvaluatorPluginService()
    for spec in service.get_routers():
        app.include_router(spec.router, prefix=spec.prefix)

    route_paths = _route_paths(app)

    assert "/v2/workspaces/{workspace}/evaluate/jobs" in route_paths


def test_service_mounts_retrieve_eval_job_collection_at_sdk_route() -> None:
    app = FastAPI()
    service = EvaluatorPluginService()
    for spec in service.get_routers():
        app.include_router(spec.router, prefix=spec.prefix)

    assert "/v2/workspaces/{workspace}/retrieve-eval/jobs" in _route_paths(app)


@pytest.mark.parametrize(
    ("row_source", "agent_source"),
    [(EVALUATE_JOB_SOURCE, AGENT_EVAL_JOB_SOURCE), ("nemo-evaluator", "nemo-evaluator.agent-evaluate")],
)
async def test_reconnect_rejects_the_other_collection_before_rendering_its_spec(
    row_source: str, agent_source: str
) -> None:
    """Exercise the SDK and Evals handlers, stubbing only the underlying Jobs service."""
    metric = bundle_metric(
        ExactMatchMetric(reference="{{item.expected}}", candidate="{{item.output}}"), InlineMetricBundlePackager()
    )
    row_spec = {"metrics": [metric.model_dump(mode="json")], "dataset": [{"expected": "a", "output": "a"}]}
    jobs = {
        "rows": (row_source, row_spec),
        "agent": (agent_source, {"task_count": 2}),
        # Before the collections had distinct sources, both used the plugin's name.
        "early-agent": ("nemo-evaluator", {"tasks": [{"id": "task", "intent": "Reply DONE"}]}),
    }

    def read_job(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        source, job_spec = jobs[name]
        return httpx.Response(
            200,
            json={
                "id": f"id-{name}",
                "name": name,
                "workspace": "team",
                "source": source,
                "spec": job_spec,
                "platform_spec": {
                    "steps": [{"name": "step", "executor": {"provider": "cpu", "container": {"image": "x"}}}]
                },
                "fileset": "outputs",
                "status": "active",
            },
        )

    app = FastAPI()
    for spec in EvaluatorPluginService().get_routers():
        app.include_router(spec.router, prefix=f"/apis/evals{spec.prefix}")
    async with httpx.AsyncClient(transport=httpx.MockTransport(read_job)) as http_client:
        app.dependency_overrides[get_nemo_client] = lambda: AsyncNemoClient(
            base_url="http://jobs", http_client=http_client
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as async_transport:
            client = AsyncEvaluatorClient(base_url="http://testserver", workspace="team", http_client=async_transport)
            async_evaluator = AsyncEvaluator(client)
            with pytest.raises(NotFoundError, match="agent.*Evaluate job collection"):
                await async_evaluator.get_job_resource("agent")
            with pytest.raises(NotFoundError, match="early-agent.*Evaluate job collection"):
                await async_evaluator.get_job_resource("early-agent")
            with pytest.raises(NotFoundError, match="rows.*AgentEvaluate job collection"):
                await async_evaluator.get_agent_eval_job_resource("rows")
            with pytest.raises(NotFoundError, match="agent.*RetrieveEval job collection"):
                (await client.get_retrieve_eval_job(name="agent")).data()
            assert (await async_evaluator.get_agent_eval_job_resource("agent")).job.spec.task_count == 2
            assert (await async_evaluator.get_job_resource("rows")).name == "rows"
