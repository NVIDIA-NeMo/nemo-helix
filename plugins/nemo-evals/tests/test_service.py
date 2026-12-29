# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the evals plugin service surface."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from nemo_evals.job_sources import AGENT_EVAL_JOB_SOURCE, EVALUATE_JOB_SOURCE
from nemo_evals.jobs.retrieve_eval import RetrieveEvalJob
from nemo_evals.sdk.resources import AsyncEvaluator
from nemo_evals.service import RETRIEVE_EVAL_JOB_SOURCE, EvaluatorPluginService
from nemo_evals.shared.metric_bundles.bundles import bundle_metric
from nemo_evals.shared.metric_bundles.inline import InlineMetricBundlePackager
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.dependencies import get_entity_client, get_nemo_client, get_request_authorizer
from nemo_helix_plugin.evals.client import AsyncEvaluatorClient
from nemo_helix_plugin.jobs.types import HelixJobResponse
from nhx_evals_sdk.metrics.exact_match import ExactMatchMetric
from pytest_mock import MockerFixture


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


_EVALS = "/apis/evals/v2/workspaces/team"
_JOBS = "/apis/jobs/v2/workspaces/team/jobs"
_COLLECTIONS = ("evaluate", "agent-evaluate", "retrieve-eval")


@pytest.fixture(scope="module")
def evals_app() -> FastAPI:
    app = FastAPI()
    for spec in EvaluatorPluginService().get_routers():
        app.include_router(spec.router, prefix=f"/apis/evals{spec.prefix}")
    return app


@pytest.fixture(scope="module", params=["current", "legacy"])
def jobs(request: pytest.FixtureRequest) -> dict[str, HelixJobResponse]:
    """One workspace with all three kinds, before and after the service rename."""
    metric = bundle_metric(
        ExactMatchMetric(reference="{{item.expected}}", candidate="{{item.output}}"), InlineMetricBundlePackager()
    )
    row_spec = {"metrics": [metric.model_dump(mode="json")], "dataset": [{"expected": "a", "output": "a"}]}
    retrieval_spec = {
        "dataset": "team/beir",
        "target": {"embeddings": {"url": "https://example.test/v1", "name": "embed"}},
    }

    def job(name: str, source: str, spec: dict) -> HelixJobResponse:
        return HelixJobResponse.model_validate(
            {
                "id": str(uuid4()),
                "name": name,
                "workspace": "team",
                "source": source.replace("nemo-evals", "nemo-evaluator") if request.param == "legacy" else source,
                "spec": spec,
                "platform_spec": {
                    "steps": [{"name": "step", "executor": {"provider": "cpu", "container": {"image": "x"}}}]
                },
                "fileset": "outputs",
                "status": "active",
            }
        )

    return {
        "evaluate": job("rows", EVALUATE_JOB_SOURCE, row_spec),
        "agent-evaluate": job("agent", AGENT_EVAL_JOB_SOURCE, {"task_count": 2}),
        "retrieve-eval": job("retrieval", RETRIEVE_EVAL_JOB_SOURCE, retrieval_spec),
        "foreign": job("unrelated", "another-plugin", row_spec),
        # Before the collections had distinct sources, both used the plugin's name.
        "early-agent": job("early-agent", "nemo-evaluator", {"tasks": [{"id": "task", "intent": "Reply DONE"}]}),
    }


@pytest.fixture
def calls() -> list[tuple[str, str, str]]:
    return []


@pytest.fixture
async def job_api(evals_app: FastAPI, jobs, calls, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """Run the Evals routes and both typed Jobs clients against one in-memory Jobs endpoint."""
    by_key = {key: job for job in jobs.values() for key in (job.name, job.id)}

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append((request.url.host, request.method, path))
        key, _, action = path.removeprefix(f"{_JOBS}/").partition("/")
        job = by_key.get(key)
        if job is None:
            return httpx.Response(404, json={"detail": f"Job '{key}' not found in workspace 'team'."})
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "PATCH":
            return httpx.Response(200, json={**job.model_dump(mode="json"), **json.loads(request.content)})
        if action == "status":
            return httpx.Response(200, json={**job.model_dump(mode="json"), "steps": []})
        if action == "cancel":
            return httpx.Response(200, json={**job.model_dump(mode="json"), "status": "cancelling"})
        assert not action, f"Unexpected downstream request: {path}"
        return httpx.Response(200, json=job.model_dump(mode="json"))

    async def authorize(method: str, path: str) -> None:
        calls.append(("authorize", method, path))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as transport:

        def internal_client(*, as_service: str, internal: bool, workspace: str) -> AsyncNemoClient:
            assert (as_service, internal, workspace) == ("evals", True, "team")
            return AsyncNemoClient(base_url="http://internal", http_client=transport)

        caller = AsyncNemoClient(base_url="http://caller", http_client=transport)
        monkeypatch.setattr("nemo_helix_plugin.jobs.api_factory.get_async_nemo_client", internal_client)
        monkeypatch.setitem(evals_app.dependency_overrides, get_nemo_client, lambda: caller)
        monkeypatch.setitem(evals_app.dependency_overrides, get_request_authorizer, lambda: authorize)
        monkeypatch.setitem(evals_app.dependency_overrides, get_entity_client, lambda: object())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=evals_app), base_url="http://testserver") as api:
            yield api


async def test_flat_agent_target_is_readable_but_cannot_be_submitted(
    job_api: httpx.AsyncClient, jobs, calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = {"kind": "harbor", "agent_name": "codex"}
    monkeypatch.setitem(jobs["agent-evaluate"].spec, "target", target)
    route = f"{_EVALS}/agent-evaluate/jobs"

    response = await job_api.post(route, json={"spec": {"tasks": "team/suite", "target": target}})
    assert response.status_code == 422, response.text
    assert "target.source" in response.text
    # The CLI prints the 422 detail. Never echo the rejected target or its configuration.
    assert "codex" not in response.text
    assert calls == []

    reply = await job_api.get(f"{route}/agent")
    assert reply.status_code == 200, reply.text
    returned = reply.json()["spec"]["target"]
    assert returned["source"]["name"] == "codex"
    assert "agent_name" not in returned
    assert calls == [("caller", "GET", f"{_JOBS}/agent")]


@pytest.mark.parametrize("leftover", [{"model": None}, {"agent": None}, {"model": {"name": "SENTINEL"}}])
async def test_partly_migrated_target_without_a_kind_gets_one_error_without_its_config(
    job_api: httpx.AsyncClient, calls, leftover: dict
) -> None:
    target = {"source": {"config": {"harness": {"adapter_id": "SENTINEL"}}}, **leftover}

    response = await job_api.post(
        f"{_EVALS}/agent-evaluate/jobs", json={"spec": {"tasks": "team/suite", "target": target}}
    )

    assert response.status_code == 422, response.text
    assert [error["loc"][-2:] for error in response.json()["detail"]] == [["target", "source"]]
    assert "SENTINEL" not in response.text
    assert calls == []


async def test_reconnect_rejects_the_other_collection_before_rendering_its_spec(job_api: httpx.AsyncClient) -> None:
    client = AsyncEvaluatorClient(base_url="http://testserver", workspace="team", http_client=job_api)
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


_MUTATIONS = [("POST", "/cancel"), ("DELETE", ""), ("PATCH", "")]
_READS = ["", "/status", "/logs", "/attempts", "/attempts/1", "/results", "/results/report", "/results/report/download"]


@pytest.mark.parametrize(("method", "suffix"), [*_MUTATIONS, *(("GET", path) for path in _READS)])
@pytest.mark.parametrize("key", ["name", "id"])
@pytest.mark.parametrize("collection", _COLLECTIONS)
async def test_wrong_collection_is_indistinguishable_from_missing(
    job_api: httpx.AsyncClient, jobs, calls, collection: str, key: str, method: str, suffix: str
) -> None:
    body = {"description": "changed"} if method == "PATCH" else None
    base = f"{_EVALS}/{collection}/jobs"
    missing = await job_api.request(method, f"{base}/missing{suffix}", json=body)
    assert missing.status_code == 404, missing.text
    for kind, job in jobs.items():
        if kind == collection:
            continue
        identifier = getattr(job, key)
        calls.clear()
        response = await job_api.request(method, f"{base}/{identifier}{suffix}", json=body)
        assert response.status_code == 404, response.text
        assert response.text == missing.text.replace("missing", identifier)
        # No mutation, spec rendering, subresource read or artifact download may follow the lookup.
        if method == "GET":
            assert calls == [("caller", "GET", f"{_JOBS}/{identifier}")]
        else:
            assert calls == [
                ("authorize", method, f"{_JOBS}/{identifier}{suffix}"),
                ("internal", "GET", f"{_JOBS}/{identifier}"),
            ]


@pytest.mark.parametrize(("method", "suffix"), _MUTATIONS)
@pytest.mark.parametrize("key", ["name", "id"])
@pytest.mark.parametrize("collection", _COLLECTIONS)
async def test_write_only_caller_mutates_verified_job_by_id(
    job_api: httpx.AsyncClient, jobs, calls, collection: str, key: str, method: str, suffix: str
) -> None:
    job = jobs[collection]
    identifier = getattr(job, key)
    body = {"description": "changed"} if method == "PATCH" else None
    response = await job_api.request(method, f"{_EVALS}/{collection}/jobs/{identifier}{suffix}", json=body)
    assert response.status_code == (204 if method == "DELETE" else 200), response.text
    assert calls == [
        ("authorize", method, f"{_JOBS}/{identifier}{suffix}"),
        ("internal", "GET", f"{_JOBS}/{identifier}"),
        ("caller", method, f"{_JOBS}/{job.id}{suffix}"),
    ]
    if method == "PATCH":
        assert response.json()["description"] == "changed"
    if method == "POST":
        assert response.json()["status"] == "cancelling"


@pytest.mark.parametrize(("method", "suffix"), _MUTATIONS)
async def test_mutation_denial_precedes_privileged_lookup(
    job_api: httpx.AsyncClient, evals_app: FastAPI, calls, monkeypatch: pytest.MonkeyPatch, method: str, suffix: str
) -> None:
    async def deny(method: str, path: str) -> None:
        raise HTTPException(status_code=403, detail="mutation denied")

    monkeypatch.setitem(evals_app.dependency_overrides, get_request_authorizer, lambda: deny)
    body = {"description": "changed"} if method == "PATCH" else None
    response = await job_api.request(method, f"{_EVALS}/evaluate/jobs/agent{suffix}", json=body)
    assert response.status_code == 403, response.text
    assert calls == []


@pytest.mark.parametrize("collection", _COLLECTIONS)
async def test_status_read_uses_caller_and_verified_id(
    job_api: httpx.AsyncClient, jobs, calls, collection: str
) -> None:
    job = jobs[collection]
    response = await job_api.get(f"{_EVALS}/{collection}/jobs/{job.name}/status")
    assert response.status_code == 200, response.text
    assert response.json()["id"] == job.id
    assert calls == [("caller", "GET", f"{_JOBS}/{job.name}"), ("caller", "GET", f"{_JOBS}/{job.id}/status")]


@pytest.mark.parametrize(("name", "expected"), [("rows", 404), ("agent", 422)])
async def test_agent_spec_replacement_checks_kind_before_refusing_update(
    job_api: httpx.AsyncClient, calls, name: str, expected: int
) -> None:
    response = await job_api.patch(
        f"{_EVALS}/agent-evaluate/jobs/{name}", json={"spec": {"tasks": "team/suite", "target": {"kind": "harbor"}}}
    )
    assert response.status_code == expected, response.text
    assert calls == [("authorize", "PATCH", f"{_JOBS}/{name}"), ("internal", "GET", f"{_JOBS}/{name}")]


async def test_spec_update_checks_kind_before_transforming_or_compiling(
    job_api: httpx.AsyncClient, jobs, calls, mocker: MockerFixture
) -> None:
    transform = mocker.spy(RetrieveEvalJob, "to_spec")
    compile_job = mocker.spy(RetrieveEvalJob, "compile")
    job = jobs["retrieve-eval"]
    body = {"spec": {**job.spec, "k": [3]}}
    base = f"{_EVALS}/retrieve-eval/jobs"

    rejected = await job_api.patch(f"{base}/rows", json=body)
    assert rejected.status_code == 404, rejected.text
    transform.assert_not_called()
    compile_job.assert_not_called()
    assert calls == [("authorize", "PATCH", f"{_JOBS}/rows"), ("internal", "GET", f"{_JOBS}/rows")]

    updated = await job_api.patch(f"{base}/{job.name}", json=body)
    assert updated.status_code == 200, updated.text
    assert updated.json()["spec"]["k"] == [3]
    assert calls[-1] == ("caller", "PATCH", f"{_JOBS}/{job.id}")
    transform.assert_called_once()
    compile_job.assert_called_once()
