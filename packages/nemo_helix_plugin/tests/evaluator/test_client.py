# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json

import httpx
import pytest
from nemo_helix_plugin.evals.client import AsyncEvaluatorClient, EvaluatorClient
from nemo_helix_plugin.evals.types import (
    BundledMetricOutputSpec,
    CreateMetricRequest,
    InlineMetricPayload,
    RetrieveEvalInputSpec,
    SubmitEvaluateJobRequest,
    SubmitRetrieveEvalJobRequest,
)
from pydantic import JsonValue

BASE = "http://test:8000"


def _metric_create_request() -> CreateMetricRequest:
    value_json_schema: dict[str, JsonValue] = {"type": "number"}
    metric: dict[str, JsonValue] = {
        "type": "exact-match",
        "reference": "{{item.expected}}",
        "candidate": "{{item.output}}",
    }
    return CreateMetricRequest(
        metric_type="exact-match",
        outputs=[BundledMetricOutputSpec(name="score", value_json_schema=value_json_schema)],
        payload=InlineMetricPayload(kind="inline", metric=metric),
    )


async def test_agent_results_and_logs_iterate_records_across_pages() -> None:
    """Results use numbered pages and logs use cursors. Both yield typed records."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/agent-eval-results"):
            page = int(request.url.params.get("page", "1"))
            return httpx.Response(
                200,
                json={
                    "data": [{"name": f"result-{page}"}],
                    "pagination": {
                        "page": page,
                        "page_size": 1,
                        "current_page_size": 1,
                        "total_pages": 2,
                        "total_results": 2,
                    },
                },
            )
        assert request.url.path.endswith("/agent-evaluate/jobs/job-1/logs")
        cursor = request.url.params.get("page_cursor")
        assert cursor in (None, "next")
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "timestamp": "2026-01-01T00:00:00Z",
                        "job": "job-1",
                        "job_step": "s",
                        "job_task": "t",
                        "message": "finished" if cursor else "started",
                    }
                ],
                "total": 2,
                "prev_page": None,
                "next_page": None if cursor else "next",
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as http_client:
        client = EvaluatorClient(base_url=BASE, workspace="default", http_client=http_client)
        assert [r.name for r in client.list_agent_eval_results()] == ["result-1", "result-2"]
        assert [log.message for log in client.list_agent_eval_job_logs(name="job-1")] == ["started", "finished"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as async_http_client:
        async_client = AsyncEvaluatorClient(base_url=BASE, workspace="default", http_client=async_http_client)
        results = await async_client.list_agent_eval_results()
        logs = await async_client.list_agent_eval_job_logs(name="job-1")
        assert [r.name async for r in results] == ["result-1", "result-2"]
        assert [log.message async for log in logs] == ["started", "finished"]


def test_sync_submit_evaluate_job_uses_typed_transport() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/apis/evals/v2/workspaces/default/evaluate/jobs"
        assert request.read() == b'{"spec":{"metrics":[],"dataset":[]}}'
        return httpx.Response(201, request=request, json={"name": "job-1", "status": "created"})

    client = EvaluatorClient(
        base_url=BASE,
        workspace="default",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    response = client.submit_evaluate_job(body=SubmitEvaluateJobRequest(spec={"metrics": [], "dataset": []}))

    assert response.data().name == "job-1"


def test_retrieve_eval_submit_and_get_parse_resolved_server_fields() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.startswith("/apis/evals/v2/workspaces/default/retrieve-eval/jobs")
        if request.method == "POST":
            assert json.loads(request.read())["spec"]["target"] == "default/embedder"
        return httpx.Response(
            201 if request.method == "POST" else 200,
            request=request,
            json={
                "name": "retrieval",
                "spec": {
                    "dataset": "default/beir",
                    "target": {
                        "embeddings": {
                            "url": "http://gateway/v1",
                            "name": "embedder",
                            "served_model_name": "default/embedder",
                            "inference": None,
                        },
                        "embedding_in_flight": 2,
                        "query_prefix": "query: ",
                        "passage_prefix": "passage: ",
                    },
                },
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = EvaluatorClient(base_url=BASE, workspace="default", http_client=http_client)
        submitted = client.submit_retrieve_eval_job(
            body=SubmitRetrieveEvalJobRequest(
                spec=RetrieveEvalInputSpec.model_validate({"dataset": "default/beir", "target": "default/embedder"})
            )
        ).data()
        fetched = client.get_retrieve_eval_job(name=submitted.name).data()

    for job in (submitted, fetched):
        assert job.spec.target.embeddings.served_model_name == "default/embedder"
        assert job.spec.target.embeddings.inference is None
        assert job.spec.target.embedding_in_flight == 2
        assert job.spec.target.query_prefix == "query: "
        assert job.spec.target.passage_prefix == "passage: "


@pytest.mark.asyncio
async def test_async_health_uses_typed_transport() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/apis/evals/v1/healthz"
        return httpx.Response(200, request=request, json={"plugin": "evals", "status": "ok"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = AsyncEvaluatorClient(base_url=BASE, http_client=http_client)

        response = await client.get_health()

    assert response.data().status == "ok"


def test_binary_download_returns_content() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/apis/evals/v2/workspaces/default/evaluate/jobs/job-1/results/artifacts/download"
        return httpx.Response(200, request=request, content=b"tar-bytes")

    client = EvaluatorClient(
        base_url=BASE,
        workspace="default",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    assert client.download_evaluate_job_artifacts(name="job-1").read() == b"tar-bytes"


def test_create_metric_sends_name_path_body_and_project_query() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/apis/evals/v2/workspaces/default/metrics/accuracy"
        assert request.url.params["project"] == "proj-a"
        assert json.loads(request.read()) == {
            "metric_type": "exact-match",
            "outputs": [{"name": "score", "value_json_schema": {"type": "number"}}],
            "payload": {
                "kind": "inline",
                "metric": {
                    "type": "exact-match",
                    "reference": "{{item.expected}}",
                    "candidate": "{{item.output}}",
                },
            },
        }
        return httpx.Response(201, request=request, json={"name": "accuracy", "workspace": "default"})

    client = EvaluatorClient(
        base_url=BASE,
        workspace="default",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    response = client.create_metric(
        name="accuracy",
        body=_metric_create_request(),
        query_params={"project": "proj-a"},
    )

    assert response.data().name == "accuracy"


def test_create_metric_exist_ok_returns_existing_on_conflict() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "POST":
            assert request.url.path == "/apis/evals/v2/workspaces/default/metrics/accuracy"
            return httpx.Response(409, request=request, json={"detail": "Metric already exists"})
        assert request.method == "GET"
        assert request.url.path == "/apis/evals/v2/workspaces/default/metrics/accuracy"
        return httpx.Response(200, request=request, json={"name": "accuracy", "workspace": "default"})

    client = EvaluatorClient(
        base_url=BASE,
        workspace="default",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    response = client.create_metric(
        name="accuracy",
        body=_metric_create_request(),
        exist_ok=True,
    )

    assert response.data().name == "accuracy"
    assert [request.method for request in calls] == ["POST", "GET"]


@pytest.mark.asyncio
async def test_async_create_metric_exist_ok_returns_existing_on_conflict() -> None:
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "POST":
            assert request.url.path == "/apis/evals/v2/workspaces/default/metrics/accuracy"
            return httpx.Response(409, request=request, json={"detail": "Metric already exists"})
        assert request.method == "GET"
        assert request.url.path == "/apis/evals/v2/workspaces/default/metrics/accuracy"
        return httpx.Response(200, request=request, json={"name": "accuracy", "workspace": "default"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = AsyncEvaluatorClient(base_url=BASE, workspace="default", http_client=http_client)

        response = await client.create_metric(
            name="accuracy",
            body=_metric_create_request(),
            exist_ok=True,
        )

    assert response.data().name == "accuracy"
    assert [request.method for request in calls] == ["POST", "GET"]


def test_list_metrics_returns_paginated_items() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/apis/evals/v2/workspaces/default/metrics"
        assert request.url.params["include_derived"] == "true"
        return httpx.Response(
            200,
            request=request,
            json={
                "data": [{"name": "accuracy", "workspace": "default"}],
                "pagination": {
                    "page": 1,
                    "page_size": 100,
                    "current_page_size": 1,
                    "total_pages": 1,
                    "total_results": 1,
                },
            },
        )

    client = EvaluatorClient(
        base_url=BASE,
        workspace="default",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    metrics = list(client.list_metrics(query_params={"include_derived": True}).items())

    assert len(metrics) == 1
    assert metrics[0].name == "accuracy"
