# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The job-runtime result routes an evals Job writes its own result record through.

Over the real routes, a fake Jobs service behind the real typed Jobs client, and an in-memory Entity Store: who is
admitted, which Job may write which record, and the create-once write rules.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from nemo_evals.api.v2 import job_runtime as job_runtime_routes
from nemo_evals.entities import AgentEvalResultEntity, EvaluateResultEntity
from nemo_evals.job_grants import ResultPublishGrant, ResultType, encode
from nemo_evals.job_sources import AGENT_EVAL_JOB_SOURCE, EVALUATE_JOB_SOURCE, TASK_JOB_SOURCE
from nemo_evals.jobs.agent_evaluate import AgentEvalJob
from nemo_evals.jobs.evaluate import EvaluateJob
from nemo_helix_plugin.auth import current_auth_client
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NemoHTTPError
from nemo_helix_plugin.client.types import PLATFORM_DEFAULT_RETRY_POLICY, RetryPolicy
from nemo_helix_plugin.dependencies import get_nemo_client
from nemo_helix_plugin.entities import EntityClient
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.jobs.providers import ContainerSpec, CPUExecutionProvider
from nemo_helix_plugin.jobs.routes import _derive_service_name
from nemo_helix_plugin.jobs.schemas import FileStorageType, HelixJobResultResponse, HelixJobStatus
from nemo_helix_plugin.jobs.spec import HelixJobSpec, HelixJobStepSpec
from nemo_helix_plugin.jobs.types import HelixJobResponse

_WS = "default"
_PREFIX = f"/apis/evals/v2/workspaces/{_WS}/job-runtime/jobs"
_JOBS = f"/apis/jobs/v2/workspaces/{_WS}/jobs"


@dataclass(frozen=True)
class _Kind:
    """One result route: the record it writes, the grant and Job sources it admits and the result name Jobs keeps."""

    name: str
    path: str
    result_type: ResultType
    source: str
    result_name: str
    entity: type[AgentEvalResultEntity | EvaluateResultEntity]
    extra: dict[str, Any] = field(default_factory=dict)


_AGENT = _Kind(
    name="agent-eval",
    path="agent-eval-result",
    result_type=ResultType.AGENT_EVAL,
    source=AGENT_EVAL_JOB_SOURCE,
    result_name="agent-eval-results",
    entity=AgentEvalResultEntity,
    extra={"summary": {"task_count": 1, "trial_count": 2, "score_count": 2, "error_count": 0}},
)
_TASK = _Kind(
    name="taskset-task",
    path="agent-eval-result",
    result_type=ResultType.AGENT_EVAL,
    source=TASK_JOB_SOURCE,
    result_name="agent-eval-results",
    entity=AgentEvalResultEntity,
    extra=_AGENT.extra,
)
_EVALUATE = _Kind(
    name="evaluate",
    path="evaluate-result",
    result_type=ResultType.EVALUATE,
    source=EVALUATE_JOB_SOURCE,
    result_name="evaluation-results",
    entity=EvaluateResultEntity,
    extra={"dataset_ref": "default/rows", "metric_types": ["exact_match"], "row_count": 3, "error_row_count": 0},
)
_KINDS = pytest.mark.parametrize("kind", [_AGENT, _TASK, _EVALUATE], ids=lambda kind: kind.name)


def _spec() -> HelixJobSpec:
    return HelixJobSpec(
        steps=[HelixJobStepSpec(name="run", executor=CPUExecutionProvider(container=ContainerSpec(image="img")))]
    )


class FakeJobs:
    """The Jobs service a route reads as the caller: Jobs by name or ID, and each Job's results by name."""

    def __init__(self) -> None:
        self.jobs: dict[str, HelixJobResponse] = {}
        self.results: dict[tuple[str, str], HelixJobResultResponse] = {}
        self.refused = False
        #: When set, every Jobs read fails: a response is returned, an exception raised.
        self.failure: httpx.Response | Exception | None = None
        self.reads: list[str] = []
        #: When set, a result read waits for it after recording its arrival in ``result_read_started``.
        self.result_gate: asyncio.Event | None = None
        self.result_read_started = asyncio.Event()

    def put(self, name: str, kind: _Kind, *, attempt: str = "att-1", **changes: Any) -> HelixJobResponse:
        job = HelixJobResponse(
            id=f"id-{name}",
            attempt_id=attempt,
            name=name,
            workspace=_WS,
            source=kind.source,
            platform_spec=_spec(),
            fileset=f"job-fileset-{name}",
            status=HelixJobStatus.ACTIVE,
        ).model_copy(update=changes)
        self.jobs[name] = job
        return job

    def register(self, job: HelixJobResponse, kind: _Kind, **changes: Any) -> HelixJobResultResponse:
        """Jobs registering ``job``'s result for its current attempt, at its own path."""
        result = HelixJobResultResponse(
            name=kind.result_name,
            job=job.id,
            workspace=_WS,
            attempt_id=job.attempt_id,
            artifact_url=own_ref(job, kind),
            artifact_storage_type=FileStorageType.FILESET,
        ).model_copy(update=changes)
        self.results[(job.name, kind.result_name)] = result
        return result

    def _job(self, key: str) -> HelixJobResponse | None:
        return self.jobs.get(key) or next((job for job in self.jobs.values() if job.id == key), None)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert path.startswith(_JOBS + "/"), path
        self.reads.append(path)
        if self.refused:
            return httpx.Response(403, json={"detail": "jobs.read refused"})
        if isinstance(self.failure, Exception):
            raise self.failure
        if self.failure is not None:
            return self.failure
        name, _, rest = path.removeprefix(_JOBS + "/").partition("/")
        if not rest:
            job = self._job(name)
            return httpx.Response(200, json=job.model_dump(mode="json")) if job else httpx.Response(404, json={})
        self.result_read_started.set()
        if self.result_gate is not None:
            await self.result_gate.wait()
        job = self._job(name)
        result = self.results.get((job.name, rest.removeprefix("results/"))) if job else None
        return httpx.Response(200, json=result.model_dump(mode="json")) if result else httpx.Response(404, json={})


def own_ref(job: HelixJobResponse, kind: _Kind, *, attempt: str | None = None) -> str:
    base = f"jobs/{job.name}/" if job.output_location else ""
    return f"{_WS}/{job.fileset}#{base}results/{attempt or job.attempt_id}/{kind.result_name}"


async def _keep_downstream_status(request: Request, exc: NemoHTTPError) -> JSONResponse:
    """What NemoService's SDK exception handlers do: a downstream HTTP error keeps its status."""
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


class ResultRoutes:
    """The result routes over ``FakeJobs`` and ``entity_store``, and the client a Job calls them with."""

    def __init__(self, entity_store, job_auth) -> None:
        self.jobs = FakeJobs()
        self.entities = entity_store
        self.auth = job_auth()
        self.writes = 0
        jobs_client = AsyncNemoClient(
            base_url="http://platform.test",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.jobs)),
            retry=RetryPolicy(max_retries=0),
        )

        original_create = entity_store.create

        async def counted_create(entity):
            self.writes += 1
            return await original_create(entity)

        entity_store.create = counted_create
        app = FastAPI()
        app.add_exception_handler(NemoHTTPError, _keep_downstream_status)  # ty: ignore[invalid-argument-type]
        app.include_router(job_runtime_routes.router, prefix="/apis/evals/v2/workspaces/{workspace}")
        app.dependency_overrides[current_auth_client] = lambda: self.auth
        app.dependency_overrides[get_nemo_client] = lambda: jobs_client
        app.dependency_overrides[job_runtime_routes.get_result_entities] = lambda: entity_store
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://evals.test")

    def as_job(self, job: HelixJobResponse, *, attempt: str | None = None, grant: _Kind | None = _AGENT) -> None:
        """The caller is ``job``'s pod: an exchanged token naming its ID and ``attempt`` (its current by default).

        The token carries the grant Evals sets on a Job of kind ``grant``; ``None`` is a Job Evals didn't create.
        """
        self.auth.as_workload(None if grant is None else _grant(grant))
        self.auth.workload_job_id = job.id
        self.auth.workload_attempt_id = attempt or job.attempt_id

    async def write(self, kind: _Kind, job: str, *, bundle_ref: str, **changes: Any) -> httpx.Response:
        body = {
            "target_kind": "model",
            "target_name": "m",
            "target_url": None,
            "scores": {"scores": [{"name": "reward", "count": 2, "nan_count": 0, "mean": 0.5}]},
            "bundle_ref": bundle_ref,
            **kind.extra,
            **changes,
        }
        return await self.http.put(f"{_PREFIX}/{job}/{kind.path}", json=body)

    async def stored(self, kind: _Kind, name: str) -> AgentEvalResultEntity | EvaluateResultEntity:
        return await self.entities.get(kind.entity, name=name, workspace=_WS)


def _grant(kind: _Kind) -> dict[str, Any]:
    """What Evals sets on a Job of ``kind``, as Auth signs it into the Job's tokens under ``evals``."""
    return encode(ResultPublishGrant(result_type=kind.result_type))


@pytest.fixture
def routes(entity_store, job_auth) -> ResultRoutes:
    return ResultRoutes(entity_store, job_auth)


async def _ready(routes: ResultRoutes, kind: _Kind, name: str = "eval-7", **changes: Any) -> HelixJobResponse:
    """A Job of ``kind`` that registered its result, called from its own pod."""
    job = routes.jobs.put(name, kind, **changes)
    routes.jobs.register(job, kind)
    routes.as_job(job, grant=kind)
    return job


# --- the Job's own write ---------------------------------------------------------------------------------------------


@_KINDS
async def test_a_job_writes_the_record_named_after_itself(routes, kind) -> None:
    job = await _ready(routes, kind)

    response = await routes.write(kind, job.name, bundle_ref=own_ref(job, kind))

    assert response.status_code == 200, response.text
    record = await routes.stored(kind, job.name)
    assert (record.name, record.workspace, record.job_id) == (job.name, _WS, job.name)
    assert record.bundle_ref == own_ref(job, kind) and record.target_name == "m"
    assert len(routes.jobs.reads) == 2  # the Job and its result, read once each


def test_the_evaluate_source_is_the_one_add_job_routes_stamps() -> None:
    assert _derive_service_name(EvaluateJob) == EVALUATE_JOB_SOURCE


async def test_the_body_cant_name_the_record(routes) -> None:
    job = await _ready(routes, _AGENT)
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT), name="another", job_id="x")
    assert response.status_code == 422 and routes.writes == 0


@pytest.mark.parametrize("name", ["eval@v1", "eval+v1"])
async def test_a_job_name_jobs_allows_is_admitted(routes, name) -> None:
    job = await _ready(routes, _AGENT, name)
    response = await routes.write(_AGENT, name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 200, response.text


async def test_a_job_with_an_output_location_writes_under_its_own_folder(routes) -> None:
    job = await _ready(routes, _AGENT, output_location="chosen", fileset="chosen")
    assert (
        await routes.write(_AGENT, job.name, bundle_ref=f"{_WS}/chosen#results/att-1/agent-eval-results")
    ).status_code == 422
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 200, response.text


# --- admission -------------------------------------------------------------------------------------------------------


async def test_a_token_for_another_job_is_refused(routes) -> None:
    job = await _ready(routes, _AGENT)
    other = routes.jobs.put("eval-9", _AGENT)
    routes.as_job(other)
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 403 and routes.writes == 0


async def test_an_earlier_attempts_token_is_refused(routes) -> None:
    job = await _ready(routes, _AGENT, attempt="att-2")
    routes.as_job(job, attempt="att-1")
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 403 and routes.writes == 0


@pytest.mark.parametrize("missing", ["workload_job_id", "workload_attempt_id"])
async def test_a_token_without_the_job_or_attempt_is_refused_before_any_read(routes, missing) -> None:
    """Docker and subprocess Job tokens, user tokens and access keys name no Job and attempt."""
    job = await _ready(routes, _AGENT)
    setattr(routes.auth, missing, None)
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 403
    assert routes.jobs.reads == [] and routes.writes == 0


async def test_an_undelegated_service_is_refused(routes, job_auth) -> None:
    job = await _ready(routes, _AGENT)
    routes.auth = job_auth("service:evals", enabled=True)
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 403 and routes.jobs.reads == []


@pytest.mark.parametrize(
    "auth",
    [
        {},  # auth off
        {"principal_id": "service:evals", "on_behalf_of": "user:alice", "enabled": True},  # exchange off
    ],
    ids=["auth off", "trusted headers"],
)
async def test_without_a_token_to_check_the_job_is_admitted(routes, job_auth, auth) -> None:
    job = await _ready(routes, _AGENT)
    routes.auth = job_auth(**auth)
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("job_kind", "route"),
    [(_EVALUATE, _AGENT), (_AGENT, _EVALUATE), (_TASK, _EVALUATE)],
    ids=["evaluate job, agent-eval route", "agent-eval job, evaluate route", "task job, evaluate route"],
)
async def test_a_job_writes_only_its_own_kind_of_record(routes, job_kind, route) -> None:
    job = routes.jobs.put("eval-7", job_kind)
    routes.jobs.register(job, route)
    routes.as_job(job, grant=route)  # the route's grant, so the source is what refuses the Job
    response = await routes.write(route, job.name, bundle_ref=own_ref(job, route))
    assert response.status_code == 403 and routes.writes == 0
    assert len(routes.jobs.reads) == 2  # admitted by its grant, refused once the Job was read


async def test_a_non_evals_job_is_refused(routes) -> None:
    job = await _ready(routes, _AGENT, source="nemo-customizer")
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 403 and routes.writes == 0


# --- the grant: only a Job Evals submitted publishes ------------------------------------------------------------------


@_KINDS
async def test_a_generic_job_without_a_grant_is_refused_before_any_read(routes, kind) -> None:
    """``source`` is a create field anyone with ``jobs.create`` sets. A Job created through the Jobs API with an evals
    source, holding a registered result and its own Job and attempt claims, still has no grant: Jobs lets only a
    platform service acting for a principal set one."""
    job = await _ready(routes, kind, ownership={"created_by": "user:mallory"})
    routes.as_job(job, grant=None)
    response = await routes.write(kind, job.name, bundle_ref=own_ref(job, kind))
    assert response.status_code == 403
    assert routes.jobs.reads == [] and routes.writes == 0


@pytest.mark.parametrize(
    ("kind", "granted"),
    [(_AGENT, _EVALUATE), (_TASK, _EVALUATE), (_EVALUATE, _AGENT)],
    ids=["agent-eval route, evaluate grant", "task job, evaluate grant", "evaluate route, agent-eval grant"],
)
async def test_a_grant_for_the_other_result_type_is_refused_before_any_read(routes, kind, granted) -> None:
    job = await _ready(routes, kind)
    routes.as_job(job, grant=granted)
    response = await routes.write(kind, job.name, bundle_ref=own_ref(job, kind))
    assert response.status_code == 403
    assert routes.jobs.reads == [] and routes.writes == 0


@pytest.mark.parametrize(
    "attributes",
    [
        {"evals": {}},
        {"evals": {"result_publish": None}},
        {"evals": {"result_publish": "agent_eval"}},
        {"evals": {"result_publish": {"result_type": "anything"}}},
        {"evals": {"task_image_build": {"result_type": "agent_eval"}}},
        {"customizer": {"result_publish": {"result_type": "agent_eval"}}},
    ],
    ids=["no grant", "null", "not an object", "unknown result type", "under a build grant's key", "another service's"],
)
async def test_a_malformed_or_foreign_grant_is_refused_not_an_error(routes, attributes) -> None:
    job = await _ready(routes, _AGENT)
    routes.auth.service_attributes = attributes
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 403
    assert routes.jobs.reads == [] and routes.writes == 0


@pytest.mark.parametrize(
    ("job_type", "kind"),
    [(AgentEvalJob, _AGENT), (EvaluateJob, _EVALUATE)],
    ids=["agent-evaluate", "evaluate"],
)
def test_each_job_type_sets_the_grant_its_route_admits(job_type, kind) -> None:
    assert job_type.service_attributes(None, workspace=_WS, job_name="eval-7") == _grant(kind)


# --- the Job, its status and its result --------------------------------------------------------------------------------


async def test_a_missing_job_is_404(routes) -> None:
    job = routes.jobs.put("eval-7", _AGENT)
    routes.as_job(job)
    response = await routes.write(_AGENT, "eval-8", bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 404


async def test_jobs_refusing_the_submitter_is_403(routes) -> None:
    job = await _ready(routes, _AGENT)
    routes.jobs.refused = True
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 403 and routes.writes == 0


@pytest.mark.parametrize(
    "status",
    [HelixJobStatus.COMPLETED, HelixJobStatus.ERROR, HelixJobStatus.CANCELLED, HelixJobStatus.DELETION_PENDING],
)
async def test_an_ended_job_is_refused(routes, status) -> None:
    job = await _ready(routes, _AGENT, status=status)
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 409 and response.headers["x-should-retry"] == "false"
    assert routes.writes == 0


@pytest.mark.parametrize(
    "status",
    [
        HelixJobStatus.CREATED,
        HelixJobStatus.QUEUED,
        HelixJobStatus.PENDING,
        HelixJobStatus.ACTIVE,
        HelixJobStatus.CANCELLING,
        HelixJobStatus.PAUSING,
        HelixJobStatus.PAUSED,
    ],
)
async def test_a_job_whose_status_lags_its_pod_is_admitted(routes, status) -> None:
    job = await _ready(routes, _AGENT, status=status)
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("ref", "refusal"),
    [
        (f"{_WS}/job-fileset-eval-7#results/att-0/agent-eval-results", "foreign_result"),
        (f"{_WS}/another#results/att-1/agent-eval-results", "foreign_result"),
        ("other/job-fileset-eval-7#results/att-1/agent-eval-results", "foreign_result"),
        ("job-fileset-eval-7#results/att-1/agent-eval-results", "invalid_result"),
    ],
    ids=["earlier attempt", "another fileset", "another workspace", "unparsable"],
)
async def test_a_ref_that_isnt_the_jobs_own_is_refused(routes, ref, refusal) -> None:
    job = await _ready(routes, _AGENT)
    routes.jobs.register(job, _AGENT, artifact_url=ref)
    response = await routes.write(_AGENT, job.name, bundle_ref=ref)
    assert response.status_code == 422 and refusal in response.text
    assert response.headers["x-should-retry"] == "false" and routes.writes == 0


@pytest.mark.parametrize(
    "registered",
    [None, {"attempt_id": "att-0"}, {"artifact_url": f"{_WS}/job-fileset-eval-7#results/att-1/agent-eval-results/x"}],
    ids=["not registered", "by another attempt", "at another URL"],
)
async def test_a_result_jobs_doesnt_hold_for_this_attempt_is_refused(routes, registered) -> None:
    job = routes.jobs.put("eval-7", _AGENT)
    if registered is not None:
        routes.jobs.register(job, _AGENT, **registered)
    routes.as_job(job)
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 422 and "unregistered_result" in response.text
    assert routes.writes == 0


async def test_a_stalled_write_from_an_attempt_that_never_registered_cant_take_the_reruns_name(routes) -> None:
    """Attempt 1 passes the Job and attempt checks, stalls, then fails; the rerun registers and writes.

    A fresh request from attempt 1 would fail the attempt check; this one was admitted, so the result read stops it.
    """
    job = routes.jobs.put("eval-7", _AGENT)  # attempt 1 registered nothing
    routes.as_job(job)
    routes.jobs.result_gate = asyncio.Event()
    stalled = asyncio.create_task(routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT)))
    await routes.jobs.result_read_started.wait()  # the Job read answered attempt 1 already
    rerun = routes.jobs.put("eval-7", _AGENT, attempt="att-2")
    routes.jobs.register(rerun, _AGENT)
    routes.jobs.result_gate.set()

    response = await stalled
    assert response.status_code == 422 and "unregistered_result" in response.text
    assert routes.writes == 0
    routes.jobs.result_gate = None
    routes.as_job(rerun)
    assert (await routes.write(_AGENT, rerun.name, bundle_ref=own_ref(rerun, _AGENT))).status_code == 200
    assert (await routes.stored(_AGENT, "eval-7")).bundle_ref == own_ref(rerun, _AGENT)


async def test_a_rerun_writes_its_record_and_the_earlier_attempts_token_cant(routes) -> None:
    """User B reruns after attempt 1 failed before registering: the rerun's scores publish, not attempt 1's.

    This checks the attempt rule alone, so the rerun's token is given a grant. A rerun through the Jobs API has
    none today: see ``test_a_rerun_or_an_edited_job_has_lost_its_grant_and_cant_publish``.
    """
    job = routes.jobs.put("eval-7", _AGENT, attempt="att-2")
    routes.jobs.register(job, _AGENT)
    routes.as_job(job, attempt="att-1")
    late = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT), target_name="attempt-1")
    assert late.status_code == 403
    routes.as_job(job)
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT), target_name="attempt-2")
    assert response.status_code == 200
    assert (await routes.stored(_AGENT, "eval-7")).target_name == "attempt-2"


@_KINDS
async def test_a_rerun_or_an_edited_job_has_lost_its_grant_and_cant_publish(routes, kind) -> None:
    """Known gap: the Jobs service drops a service's attributes on a rerun and on any ``PATCH``, so the token of a
    rerun, or of a Job whose description was edited before its step started, carries no grant.

    The Job is still the one Evals submitted, registered and on its current attempt; only the grant is gone. Until
    Evals has a trusted way to tell such a Job from one it never submitted, the write is refused.
    """
    job = routes.jobs.put("eval-7", kind, attempt="att-2")
    routes.jobs.register(job, kind)
    routes.as_job(job, grant=None)
    response = await routes.write(kind, job.name, bundle_ref=own_ref(job, kind))
    assert response.status_code == 403
    assert routes.writes == 0


# --- reserved run names ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("by", ["name", "id"])
async def test_an_agent_eval_job_named_like_a_taskset_run_is_refused(routes, by) -> None:
    name = "run-3fa9c1d2e4b5a6f7"
    job = await _ready(routes, _AGENT, name)
    response = await routes.write(_AGENT, job.name if by == "name" else job.id, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 422 and "reserved for a taskset run" in response.text
    assert routes.writes == 0
    # The run's merged record, saved by the controller, still gets the name.
    await routes.entities.create(
        AgentEvalResultEntity(
            name=name,
            workspace=_WS,
            job_id=f"{name}-bundle-1",
            target_kind=None,
            target_name=None,
            target_url=None,
            scores={"scores": []},
            bundle_ref="default/bundle#results/a/agent-eval-results",
        )
    )


async def test_an_evaluate_job_named_like_a_taskset_run_writes_its_record(routes) -> None:
    job = await _ready(routes, _EVALUATE, "run-3fa9c1d2e4b5a6f7")
    response = await routes.write(_EVALUATE, job.name, bundle_ref=own_ref(job, _EVALUATE))
    assert response.status_code == 200, response.text


async def test_a_job_given_by_id_writes_the_record_named_after_it(routes) -> None:
    job = await _ready(routes, _AGENT)
    response = await routes.write(_AGENT, job.id, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 200 and response.json()["name"] == job.name


# --- create once --------------------------------------------------------------------------------------------------------


@_KINDS
async def test_a_repeated_write_returns_the_record(routes, kind) -> None:
    job = await _ready(routes, kind)
    first = await routes.write(kind, job.name, bundle_ref=own_ref(job, kind))
    again = await routes.write(kind, job.name, bundle_ref=own_ref(job, kind), target_name="changed")
    assert (first.status_code, again.status_code) == (200, 200)
    assert again.json()["id"] == first.json()["id"] and again.json()["target_name"] == "m"


async def test_another_record_under_the_name_is_kept(routes) -> None:
    """A deleted Job's record under a reused name: same job_id, another bundle."""
    job = await _ready(routes, _AGENT, attempt="att-2")
    earlier = AgentEvalResultEntity(
        name=job.name,
        workspace=_WS,
        job_id=job.name,
        target_kind=None,
        target_name="deleted-job",
        target_url=None,
        scores={"scores": []},
        bundle_ref=f"{_WS}/job-fileset-eval-7#results/att-0/agent-eval-results",
    )
    await routes.entities.create(earlier)
    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))
    assert response.status_code == 409 and response.headers["x-should-retry"] == "false"
    assert (await routes.stored(_AGENT, job.name)).target_name == "deleted-job"


async def test_evals_entity_client_creates_once_on_a_conflict() -> None:
    """Through the client ``get_result_entities`` gives the route: a 409 reaches it after one create, not three."""
    data = {
        "job_id": "eval-7",
        "target_kind": None,
        "target_name": None,
        "target_url": None,
        "scores": {"scores": []},
        "bundle_ref": "b",
    }
    record = {
        "entity_type": "agent_eval_result",
        "id": "r-1",
        "name": "eval-7",
        "workspace": _WS,
        "data": data,
        "db_version": 1,
        "created_at": "2026-12-09T00:00:00Z",
        "updated_at": "2026-12-09T00:00:00Z",
    }
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(409, json={"detail": "exists"})
        return httpx.Response(200, json=record)

    service = AsyncNemoClient(
        base_url="http://platform.test",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        retry=PLATFORM_DEFAULT_RETRY_POLICY,
    )
    entities = job_runtime_routes.get_result_entities(EntityClient(AsyncEntitiesClient.from_client(service)))
    mine = AgentEvalResultEntity(
        name="eval-7",
        workspace=_WS,
        job_id="eval-7",
        target_kind=None,
        target_name=None,
        target_url=None,
        scores={"scores": []},
        bundle_ref="b",
    )
    saved = await job_runtime_routes._save_result(entities, mine)
    assert saved.id == "r-1"
    assert [r.method for r in requests] == ["POST", "GET"]
    assert json.loads(requests[0].content)["name"] == "eval-7"


@pytest.mark.parametrize("conflict", [False, True], ids=["create", "conflict-readback"])
async def test_an_unreachable_entity_store_answers_a_retryable_503(conflict) -> None:
    """Through the typed Entity Store client: a connection failure on the create or the readback is a 503."""

    def handler(request: httpx.Request) -> httpx.Response:
        if conflict and request.method == "POST":
            return httpx.Response(409, json={"detail": "exists"})
        raise httpx.ConnectError("refused", request=request)

    service = AsyncNemoClient(
        base_url="http://platform.test",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        retry=RetryPolicy(max_retries=0),
    )
    entities = EntityClient(AsyncEntitiesClient.from_client(service))
    mine = AgentEvalResultEntity(
        name="eval-7",
        workspace=_WS,
        job_id="eval-7",
        target_kind=None,
        target_name=None,
        target_url=None,
        scores={"scores": []},
        bundle_ref="b",
    )
    with pytest.raises(HTTPException) as refused:
        await job_runtime_routes._save_result(entities, mine)
    assert refused.value.status_code == 503  # the worker's record client retries 502/503/504


# --- Jobs outages ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(httpx.Response(503, json={"detail": "jobs down"}), id="jobs-503"),
        pytest.param(httpx.ConnectError("refused"), id="jobs-unreachable"),
    ],
)
async def test_a_jobs_outage_answers_a_retryable_503(routes, failure) -> None:
    job = await _ready(routes, _AGENT)
    routes.jobs.failure = failure

    response = await routes.write(_AGENT, job.name, bundle_ref=own_ref(job, _AGENT))

    assert response.status_code == 503, response.text  # the worker's record client retries 502/503/504
    assert routes.writes == 0
