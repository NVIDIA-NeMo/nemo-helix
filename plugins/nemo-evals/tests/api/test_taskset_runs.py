# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""HTTP outcomes, concurrent acceptance and route registration for taskset runs."""

import asyncio
import json
from dataclasses import replace
from hashlib import sha256
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute
from nemo_evals.api.dependencies import get_taskset_run_service
from nemo_evals.api.fields import TaskRef
from nemo_evals.api.taskset_run_schemas import TasksetRunInput, request_digest
from nemo_evals.api.v2.taskset_runs import router
from nemo_evals.entities import TaskEntity, TaskRevisionEntity, TasksetRevisionEntity
from nemo_evals.harbor.remote.preparation import ImageBuildPreparer, ImagePreparationUnavailableError
from nemo_evals.jobs.agent_spec import registered_agent_source
from nemo_evals.jobs.attempt_tasks import frozen_tasks_bytes
from nemo_evals.revisions import publish_revision
from nemo_evals.service import EvaluatorPluginService
from nemo_evals.taskset_runs import store as store_module
from nemo_evals.taskset_runs.entities import TasksetRunEntity
from nemo_evals.taskset_runs.identifiers import derive_run_id
from nemo_evals.taskset_runs.store import PlanStorageError, TasksetRunStore
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.dependencies import get_effective_principal_id
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entities.types import Entity
from nemo_helix_plugin.entity_client import NemoEntityConflictError, NemoEntityNotFoundError

PATH = "/apis/evals/v2/workspaces/default/agent-evaluate/runs"
DRY_RUN = {"dry_run": "true"}


@pytest.fixture
def run_app(service):
    app = FastAPI()
    app.include_router(router, prefix="/apis/evals/v2/workspaces/{workspace}")
    app.dependency_overrides[get_taskset_run_service] = lambda: service
    app.dependency_overrides[get_effective_principal_id] = lambda: "user:alice"
    return app


@pytest.fixture
async def run_client(run_app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=run_app), base_url="http://test") as client:
        yield client


async def test_taskset_run_create_replay_and_conflict(run_client, published, request_body, files_client, files_service):
    first = await run_client.post(PATH, json=request_body)
    assert first.status_code == 201, first.text
    assert first.json()["phase"] == "accepted" and first.json()["result_state"] == "pending"
    assert first.json()["created_by"] == "user:alice"
    assert first.json()["warnings"] == []
    (plan,) = [json.loads(files["plan.json"]) for files in files_service.filesets.values() if "plan.json" in files]
    assert first.json()["frozen_tasks_digest"] == sha256(frozen_tasks_bytes(plan["spec"])).hexdigest()
    assert not {"plan_ref", "plan_digest", "request_digest", "db_version"} & first.json().keys()
    before = list(files_service.calls)
    replay = await run_client.post(PATH, json=request_body)
    assert replay.status_code == 200 and replay.json() == first.json()
    assert not [call for call in files_service.calls[len(before) :] if call[0] != "download"]
    request_body["timeout_seconds"] = 1
    conflict = await run_client.post(PATH, json=request_body)
    assert conflict.status_code == 409
    assert conflict.headers["x-should-retry"] == "false"
    assert (
        conflict.json()["detail"]
        == f"run {first.json()['run_id']} exists for this idempotency_key with a different request"
    )


async def test_legacy_submit_replay_omits_frozen_tasks_digest(run_client, request_body, seed_run):
    key = request_body["idempotency_key"]
    legacy = await seed_run(
        name=derive_run_id("default", "user:alice", key),
        idempotency_key=key,
        request_digest=request_digest(TasksetRunInput.model_validate(request_body)),
    )

    replay = await run_client.post(PATH, json=request_body)

    assert replay.status_code == 200, replay.text
    assert replay.json()["run_id"] == legacy.name
    assert "frozen_tasks_digest" not in replay.json()


@pytest.mark.parametrize("pattern", ["frozen_tasks.json", "frozen*.json", "*.tmp", "*.json"])
async def test_snapshot_exclusions_keep_the_digest_and_required_file_validation(
    run_client, published, request_body, pattern
):
    request_body["spec"]["result_ignore_patterns"] = [pattern]
    response = await run_client.post(PATH, json=request_body)
    if pattern == "*.json":
        assert response.status_code == 422
        assert "metadata.json" in response.text
    else:
        assert response.status_code == 201, response.text
        assert len(response.json()["frozen_tasks_digest"]) == 64


async def test_taskset_run_resent_with_other_sandbox_overrides_conflicts(run_client, published, request_body):
    request_body["execution"]["sandbox"] = {"cpus": 2}
    first = await run_client.post(PATH, json=request_body)
    assert first.status_code == 201, first.text
    request_body["execution"]["sandbox"] = {"cpus": 4}
    conflict = await run_client.post(PATH, json=request_body)
    assert conflict.status_code == 409, conflict.text


async def test_taskset_run_sandbox_override_over_the_disk_limit_is_422(run_client, published, request_body):
    request_body["execution"]["sandbox"] = {"storage_mb": 262_144}
    response = await run_client.post(PATH, json=request_body)
    assert response.status_code == 422, response.text
    assert "execution.sandbox.storage_mb=262144 exceeds" in response.json()["detail"]


async def test_taskset_run_timeout_validation_shape_matches_invalid_body(
    run_client, request_body, files_client, files_service, authorizer
):
    invalid = await run_client.post(PATH, json={**request_body, "timeout_seconds": 0})
    over_max = await run_client.post(PATH, json={**request_body, "timeout_seconds": 259_201})
    assert invalid.status_code == over_max.status_code == 422
    for response in (invalid, over_max):
        error = response.json()["detail"][0]
        assert error["loc"] == ["body", "timeout_seconds"]
        assert {"type", "loc", "msg", "input"} <= error.keys()
    assert not files_service.calls
    authorizer.assert_not_awaited()


@pytest.mark.parametrize("params", [None, DRY_RUN], ids=["submit", "dry run"])
async def test_taskset_run_source_denied(run_client, request_body, authorizer, files_client, files_service, params):
    authorizer.side_effect = HTTPException(status_code=403, detail="source denied")
    response = await run_client.post(PATH, params=params, json=request_body)
    assert response.status_code == 403 and response.json()["detail"] == "source denied"
    assert not files_service.calls


@pytest.mark.parametrize("change", ["missing", "empty", "non-harbor"])
async def test_taskset_run_invalid_source_returns_422(run_client, request_body, published, entity_store, change):
    from nemo_evals.api.fields import TaskRef
    from nemo_evals.api.task_definitions.evaluator import EvaluatorTaskDefinition
    from nemo_evals.entities import TaskEntity, TaskRevisionEntity, TasksetRevisionEntity
    from nemo_evals.revisions import publish_revision

    head, _ = published
    if change == "missing":
        request_body["spec"]["tasks"] = "missing"
    else:
        head.tasks = []
        if change == "non-harbor":
            definition = EvaluatorTaskDefinition(kind="evaluator", intent="hello")
            task = await entity_store.create(TaskEntity(name="row", workspace="default", spec=definition))
            revision, _, _ = await publish_revision(entity_store, entity_store, task, TaskRevisionEntity)
            head.tasks = [TaskRef(f"default/row#{revision.content_hash}")]
        await entity_store.update(head)
        await publish_revision(entity_store, entity_store, head, TasksetRevisionEntity)
    response = await run_client.post(PATH, json=request_body)
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("error", [RuntimeError("sensitive outage"), PlanStorageError("secret upload")])
async def test_taskset_run_unexpected_failure_is_sanitized(run_client, service, monkeypatch, request_body, error):
    monkeypatch.setattr(service, "submit", AsyncMock(side_effect=error))
    response = await run_client.post(PATH, json=request_body)
    assert response.status_code == 500 and response.json() == {"detail": "Internal server error"}
    assert "x-idempotency-key" not in response.headers


@pytest.mark.parametrize("different_body", [False, True])
async def test_taskset_run_concurrent_http_acceptance(
    run_client, published, registered_agent, request_body, files_client, files_service, entity_store, different_body
):
    from nemo_evals.taskset_runs.entities import TasksetRunEntity, TasksetRunMemberEntity

    barrier = asyncio.Event()
    uploads = 0

    async def after_upload():
        nonlocal uploads
        # Only plan uploads gate entity creation; agent snapshots precede them.
        _, workspace, name = files_service.calls[-1]
        if "plan.json" not in files_service.filesets[(workspace, name)]:
            return
        uploads += 1
        if uploads == 2:
            barrier.set()
        await barrier.wait()

    files_service.after_upload = after_upload
    second = {**request_body, "timeout_seconds": 1} if different_body else request_body
    async with asyncio.timeout(10):
        responses = await asyncio.gather(run_client.post(PATH, json=request_body), run_client.post(PATH, json=second))
    assert sorted(response.status_code for response in responses) == ([201, 409] if different_body else [200, 201])
    runs = (await entity_store.list(TasksetRunEntity, workspace="default")).data
    assert len(runs) == 1 and len(files_service.filesets) == 2
    plans = [files for (_, name), files in files_service.filesets.items() if "plan.json" in files]
    snapshots = [files for (ws, name), files in files_service.filesets.items() if name.startswith("agent-files-")]
    assert len(plans) == len(snapshots) == 1
    assert uploads == 2
    assert snapshots[0] == {"skills/coding/SKILL.md": b"# Coding instructions\n"}
    assert not (await entity_store.list(TasksetRunMemberEntity, workspace="default")).data


def test_taskset_run_router_is_registered_once():
    routes = [
        route
        for spec in EvaluatorPluginService().get_routers()
        for route in spec.router.routes
        if isinstance(route, APIRoute) and route.path == "/agent-evaluate/runs"
    ]
    assert len(routes) == 2
    assert any(route.methods == {"POST"} for route in routes)
    assert any(route.methods == {"GET"} for route in routes)


@pytest.mark.parametrize("mode", ["recover", "committed-exhausted", "uncommitted-exhausted"])
async def test_taskset_run_lost_create_reply_through_production_store(
    run_client,
    service,
    published,
    registered_agent,
    request_body,
    files_client,
    files_service,
    entity_store,
    monkeypatch,
    mode,
):
    """Exercise retries on the real raw client and retain uncertain resources after exhaustion."""
    posts = []
    healthy = False
    monkeypatch.setattr(
        store_module, "_ACCEPT_RETRY_POLICY", replace(store_module._ACCEPT_RETRY_POLICY, backoff_base=0)
    )

    def response_entity(run):
        return Entity(
            entity_type=run.__entity_type__,
            name=run.name,
            workspace=run.workspace,
            id=run.entity_id,
            created_by=run.created_by,
            created_at=run.created_at,
            updated_at=run.updated_at,
            db_version=run.db_version,
            data=run.model_dump(exclude=run.__base_fields__, exclude_computed_fields=True),
        ).model_dump(mode="json")

    async def request_handler(request):
        if request.method == "POST":
            posts.append(request)
            body = json.loads(request.content)
            if not healthy and mode.endswith("exhausted"):
                if mode == "committed-exhausted" and len(posts) == 1:
                    await entity_store.create(TasksetRunEntity(name=body["name"], workspace="default", **body["data"]))
                return httpx.Response(503, json={"detail": "reply unavailable"})
            try:
                run = await entity_store.create(
                    TasksetRunEntity(name=body["name"], workspace="default", **body["data"])
                )
            except NemoEntityConflictError:
                return httpx.Response(409, json={"detail": "exists"})
            if not healthy and mode == "recover":
                return httpx.Response(503, json={"detail": "lost committed reply"})
            return httpx.Response(201, json=response_entity(run))
        if request.url.path.endswith("/taskset_run"):
            return httpx.Response(
                200,
                json={
                    "data": [],
                    "pagination": {
                        "page": 1,
                        "page_size": 100,
                        "current_page_size": 0,
                        "total_pages": 1,
                        "total_results": 0,
                    },
                },
            )
        try:
            run = await entity_store.get(TasksetRunEntity, request.url.path.rsplit("/", 1)[1], workspace="default")
        except NemoEntityNotFoundError:
            return httpx.Response(404, json={"detail": "missing"})
        return httpx.Response(200, json=response_entity(run))

    async with httpx.AsyncClient(transport=httpx.MockTransport(request_handler)) as http_client:
        async with AsyncNemoClient(base_url="http://entities.test", http_client=http_client) as client:
            service._store = TasksetRunStore(AsyncEntitiesClient.from_client(client), files_client)
            first = await run_client.post(PATH, json=request_body)
            assert first.status_code == (201 if mode == "recover" else 500), first.text
            assert len(files_service.filesets) == 2
            assert len(posts) == (2 if mode == "recover" else 3)
            healthy = True
            second = await run_client.post(PATH, json=request_body)
            assert second.status_code == (201 if mode == "uncommitted-exhausted" else 200), second.text
            runs = (await entity_store.list(TasksetRunEntity, workspace="default")).data
            assert len(runs) == 1
            plan = await service._store.load_plan(runs[0])
            assert plan.taskset_ref == f"default/suite#{published[1].content_hash}"
            source = registered_agent_source(plan.spec.target)
            assert source is not None and source.files is not None
            snapshot_ref = source.files.root
            assert tuple(snapshot_ref.split("/")) in files_service.filesets
            if mode != "uncommitted-exhausted":
                assert len(files_service.filesets) == 2


@pytest.mark.parametrize("params", [None, DRY_RUN], ids=["submit", "dry run"])
async def test_a_task_without_images_is_422_and_stores_no_run(
    run_client, published, request_body, run_preparer, entity_store, fake_task_jobs, params
):
    run_preparer.fail = {"task-1": "image_unavailable"}
    response = await run_client.post(PATH, params=params, json=request_body)
    assert response.status_code == 422, response.text
    assert response.json()["detail"].startswith("tasks without images: task-1: image_unavailable")
    assert not (await entity_store.list(TasksetRunEntity, workspace="default")).data


@pytest.mark.parametrize("key", ["ci-run", None], ids=["keyed", "keyless"])
async def test_intake_failing_before_acceptance_is_a_retryable_503(
    run_client, published, request_body, fake_evaluations, entity_store, key
):
    body = request_body | {"idempotency_key": key, "publication": {"intake": {"experiment": "swe-agent-tuning"}}}
    fake_evaluations.fail = {"experiment"}
    response = await run_client.post(PATH, json=body)
    assert response.status_code == 503, response.text
    # Nothing was accepted yet, so even a keyless retry can't start a second run.
    assert response.headers["x-should-retry"] == "true"
    assert "nothing was accepted" in response.json()["detail"]
    assert not (await entity_store.list(TasksetRunEntity, workspace="default")).data
    fake_evaluations.fail = set()
    assert (await run_client.post(PATH, json=body)).status_code == 201


@pytest.mark.parametrize("key", ["ci-run", None], ids=["keyed", "keyless"])
async def test_an_evaluation_denied_before_acceptance_is_a_nonretryable_403_naming_the_run(
    run_client, published, request_body, fake_evaluations, entity_store, key
):
    body = request_body | {"idempotency_key": key, "publication": {"intake": {"experiment": "swe-agent-tuning"}}}
    fake_evaluations.fail = {"create-denied"}
    response = await run_client.post(PATH, json=body)
    assert response.status_code == 403, response.text
    assert response.headers["x-should-retry"] == "false"
    used = key or response.headers["x-idempotency-key"]
    detail = response.json()["detail"]
    assert detail.startswith("run run-") and detail.endswith(f"resubmit with idempotency_key={used}")
    assert not (await entity_store.list(TasksetRunEntity, workspace="default")).data
    fake_evaluations.fail = set()
    retry = await run_client.post(PATH, json=body | {"idempotency_key": used})
    assert retry.status_code == 201, retry.text
    assert detail.startswith(f"run {retry.json()['run_id']}:")


async def _leave_an_evaluation(run_client, service, body, monkeypatch) -> None:
    """Submit ``body`` once with an accept that fails, leaving the run's Intake Evaluation behind."""
    accept = service._store.accept

    async def failing_accept(acceptance):
        raise RuntimeError("entity store unavailable")

    monkeypatch.setattr(service._store, "accept", failing_accept)
    assert (await run_client.post(PATH, json=body)).status_code == 500
    monkeypatch.setattr(service._store, "accept", accept)


@pytest.mark.parametrize("params", [None, DRY_RUN], ids=["submit", "dry run"])
async def test_a_keyed_retry_against_a_republished_taskset_is_a_nonretryable_409(
    run_client, service, published, request_body, fake_evaluations, entity_store, monkeypatch, params
):
    """The failed attempt's Evaluation names the old revision; publishing into it would mislabel every trial."""
    body = request_body | {"publication": {"intake": {"experiment": "swe-agent-tuning"}}}
    await _leave_an_evaluation(run_client, service, body, monkeypatch)
    old_version = fake_evaluations.created[0].dataset_version
    task = await entity_store.get(TaskEntity, "task-1", workspace="default")
    task.spec.instruction = "Solve the task, revised."
    await entity_store.update(task)
    revision, _, _ = await publish_revision(entity_store, entity_store, task, TaskRevisionEntity)
    head, _ = published
    head.tasks = [TaskRef(f"default/task-1#{revision.content_hash}")]
    await entity_store.update(head)
    await publish_revision(entity_store, entity_store, head, TasksetRevisionEntity)

    response = await run_client.post(PATH, params=params, json=body)
    assert response.status_code == 409, response.text
    assert response.headers["x-should-retry"] == "false"
    assert "created with different dataset metadata" in response.json()["detail"]
    assert "resubmit with a new idempotency_key" in response.json()["detail"]
    assert not (await entity_store.list(TasksetRunEntity, workspace="default")).data
    (evaluation,) = fake_evaluations.evaluations.values()
    assert evaluation.dataset_version == old_version  # untouched


@pytest.mark.parametrize("params", [None, DRY_RUN], ids=["submit", "dry run"])
async def test_an_evaluation_under_the_runs_name_that_isnt_its_own_is_refused(
    run_client, service, published, request_body, fake_evaluations, entity_store, monkeypatch, params
):
    body = request_body | {"publication": {"intake": {"experiment": "swe-agent-tuning"}}}
    await _leave_an_evaluation(run_client, service, body, monkeypatch)
    [(name, evaluation)] = fake_evaluations.evaluations.items()
    fake_evaluations.evaluations[name] = evaluation.model_copy(update={"metadata": {}})

    response = await run_client.post(PATH, params=params, json=body)

    assert response.status_code == 503, response.text
    assert "belongs to something else" in response.json()["detail"]
    assert not (await entity_store.list(TasksetRunEntity, workspace="default")).data


async def test_a_dry_run_for_an_accepted_runs_key_returns_it_as_submit_does(
    run_client, published, request_body, fake_evaluations, entity_store
):
    """Submit returns an accepted run before touching its Evaluation, so a later republish refuses neither."""
    body = request_body | {"publication": {"intake": {"experiment": "swe-agent-tuning"}}}
    accepted = (await run_client.post(PATH, json=body)).json()
    [(name, evaluation)] = fake_evaluations.evaluations.items()
    fake_evaluations.evaluations[name] = evaluation.model_copy(update={"dataset_version": "another-revision"})

    response = await run_client.post(PATH, params=DRY_RUN, json=body)

    assert response.status_code == 200, response.text
    assert response.json()["warnings"] == [
        f"submitting returns run {accepted['run_id']}, which this idempotency_key already accepted"
    ]
    assert (await run_client.post(PATH, json=body)).status_code == 200


async def test_an_unreadable_experiment_is_403(run_client, published, request_body, fake_evaluations):
    fake_evaluations.deny_experiments = True
    body = request_body | {"publication": {"intake": {"experiment": "swe-agent-tuning"}}}
    response = await run_client.post(PATH, json=body)
    assert response.status_code == 403, response.text
    assert "swe-agent-tuning" in response.json()["detail"]


async def test_keyless_failure_after_acceptance_names_the_generated_key(
    run_client, service, published, request_body, entity_store, monkeypatch
):
    accept = service._store.accept

    async def accept_then_fail(acceptance):
        await accept(acceptance)
        raise RuntimeError("reply lost")

    monkeypatch.setattr(service._store, "accept", accept_then_fail)
    response = await run_client.post(PATH, json=request_body | {"idempotency_key": None})
    assert response.status_code == 500, response.text
    key = response.headers["x-idempotency-key"]
    assert response.json() == {"detail": f"Internal server error; retry with idempotency_key={key}"}
    assert response.headers["x-should-retry"] == "false"
    (run,) = (await entity_store.list(TasksetRunEntity, workspace="default")).data
    assert run.idempotency_key == key


@pytest.mark.parametrize("key", ["ci-run", None])
async def test_an_unavailable_build_service_is_a_retryable_503(run_client, service, monkeypatch, request_body, key):
    """Raised before acceptance, so resending the same request is safe even without a key."""
    error = ImagePreparationUnavailableError("could not read the image builds of task task-1: entities is down")
    monkeypatch.setattr(service, "submit", AsyncMock(side_effect=error))
    response = await run_client.post(PATH, json=request_body | {"idempotency_key": key})
    assert response.status_code == 503 and response.headers["x-should-retry"] == "true"
    assert response.json() == {"detail": str(error)} and "x-idempotency-key" not in response.headers


async def test_keyless_evaluation_failure_names_the_generated_key(
    run_client, published, request_body, fake_evaluations, entity_store
):
    """Intake may have saved the Evaluation, so the 503 names the key a retry needs to adopt it."""
    body = request_body | {"idempotency_key": None, "publication": {"intake": {"experiment": "swe-agent-tuning"}}}
    fake_evaluations.fail = {"create"}
    response = await run_client.post(PATH, json=body)
    assert response.status_code == 503 and response.headers["x-should-retry"] == "false"
    key = response.headers["x-idempotency-key"]
    assert response.json()["detail"].endswith(f"retry with idempotency_key={key}")
    assert "creating its Intake Evaluation failed" in response.json()["detail"]
    assert not (await entity_store.list(TasksetRunEntity, workspace="default")).data
    fake_evaluations.fail = set()
    retry = await run_client.post(PATH, json=body | {"idempotency_key": key})
    assert retry.status_code == 201 and len(fake_evaluations.created) == 1


async def test_keyless_submits_get_distinct_generated_keys(run_client, published, request_body):
    first, second = [await run_client.post(PATH, json=request_body | {"idempotency_key": None}) for _ in range(2)]
    assert first.status_code == second.status_code == 201
    assert first.json()["run_id"] != second.json()["run_id"]
    assert len({first.json()["idempotency_key"], second.json()["idempotency_key"]}) == 2


@pytest.fixture
def job_creation(monkeypatch):
    """Observe the real Jobs create boundary: submit must leave creation to the controller."""
    from nemo_helix_plugin.jobs.client import AsyncJobsClient

    create = AsyncMock(side_effect=AssertionError("submit must not create task Jobs"))
    monkeypatch.setattr(AsyncJobsClient, "create_job", create)
    return create


@pytest.mark.parametrize("key", ["ci-run", None], ids=["keyed", "keyless"])
async def test_submit_storage_permission_denial_preserves_key(run_client, service, monkeypatch, request_body, key):
    """Direct denials hide downstream details and expose generated replay keys in the response body."""
    denied = PermissionDeniedError(
        httpx.Response(
            403,
            json={"detail": "private storage denial"},
            request=httpx.Request("POST", "http://entities.test/entities"),
        )
    )
    monkeypatch.setattr(service, "submit", AsyncMock(side_effect=denied))
    response = await run_client.post(PATH, json=request_body | {"idempotency_key": key})
    assert response.status_code == 403
    assert response.headers["x-should-retry"] == "false"
    if key is None:
        generated_key = response.headers["x-idempotency-key"]
        assert response.json() == {
            "detail": f"Forbidden; once access is restored, resubmit the same request with idempotency_key={generated_key}"
        }
    else:
        assert response.json() == {"detail": "Forbidden"}
        assert "x-idempotency-key" not in response.headers


@pytest.mark.parametrize("key", ["ci-run", None], ids=["keyed", "keyless"])
@pytest.mark.parametrize("operation", ["create", "upload"])
@pytest.mark.parametrize("status_code", [403, 400], ids=["denied", "other-failure"])
async def test_plan_write_failures_preserve_http_status_and_cleanup(
    run_client, published, request_body, files_service, entity_store, job_creation, key, operation, status_code
):
    """Wrapped Files denials stay 403; other write failures stay 500 and accept no run."""
    files_service.failures[operation] = status_code
    response = await run_client.post(PATH, json=request_body | {"idempotency_key": key})
    assert response.status_code == (403 if status_code == 403 else 500), response.text
    detail = response.json()["detail"]
    assert detail.startswith("Forbidden" if status_code == 403 else "Internal server error")
    assert "failed" not in detail and "-plan-" not in detail
    if key is None:
        generated_key = response.headers["x-idempotency-key"]
        assert f"idempotency_key={generated_key}" in detail
        assert response.headers["x-should-retry"] == "false"
    else:
        assert "x-idempotency-key" not in response.headers
    if status_code == 403:
        assert response.headers["x-should-retry"] == "false"
    assert not (await entity_store.list(TasksetRunEntity, workspace="default")).data
    job_creation.assert_not_awaited()
    assert not files_service.filesets


@pytest.mark.parametrize("key", ["ci-run", None], ids=["keyed", "keyless"])
async def test_replay_needs_no_plan_read_and_creates_no_duplicate_run(
    run_client, published, request_body, files_service, entity_store, job_creation, key
):
    """Status-only replay does not read Files, even when plan downloads are denied."""
    body = request_body | {"idempotency_key": key}
    response = await run_client.post(PATH, json=body)
    assert response.status_code == 201, response.text
    replay_key = response.json()["idempotency_key"]
    (accepted,) = (await entity_store.list(TasksetRunEntity, workspace="default")).data
    assert accepted.idempotency_key == replay_key
    files_service.failures["download"] = 403
    before = list(files_service.calls)
    replay = await run_client.post(PATH, json=body | {"idempotency_key": replay_key})
    assert replay.status_code == 200, replay.text
    assert replay.json()["run_id"] == accepted.name
    assert len((await entity_store.list(TasksetRunEntity, workspace="default")).data) == 1
    assert files_service.calls == before
    job_creation.assert_not_awaited()


@pytest.mark.parametrize("key", ["ci-run", None], ids=["keyed", "keyless"])
async def test_submit_defers_job_creation_even_when_jobs_would_deny_it(
    run_client, published, request_body, job_creation, entity_store, monkeypatch, key
):
    """Submission and replay never create Jobs; the controller handles Jobs permission denials."""
    denied = PermissionDeniedError(
        httpx.Response(
            403,
            json={"detail": "private Jobs denial"},
            request=httpx.Request("POST", "http://jobs.test/jobs"),
        )
    )
    body = request_body | {"idempotency_key": key}
    job_creation.side_effect = denied
    response = await run_client.post(PATH, json=body)
    assert response.status_code == 201, response.text
    replay_key = response.json()["idempotency_key"]
    (accepted,) = (await entity_store.list(TasksetRunEntity, workspace="default")).data
    assert accepted.idempotency_key == replay_key
    job_creation.assert_not_awaited()
    replay = await run_client.post(PATH, json=body | {"idempotency_key": replay_key})
    assert replay.status_code == 200, replay.text
    assert replay.json()["run_id"] == accepted.name
    assert len((await entity_store.list(TasksetRunEntity, workspace="default")).data) == 1
    job_creation.assert_not_awaited()


@pytest.mark.parametrize("key", ["ci-run", None], ids=["keyed", "keyless"])
@pytest.mark.parametrize("status_code", [403, 404], ids=["denied", "unavailable"])
async def test_archive_read_failure_preserves_denial_or_retryable_unavailability(
    run_client,
    published,
    request_body,
    files_service,
    entity_store,
    job_creation,
    service,
    monkeypatch,
    key,
    status_code,
):
    """Real archive checks return 403 for Files denials and retryable 503 for other read failures."""
    monkeypatch.setattr(service, "_preparer", ImageBuildPreparer())
    files_service.failures["download"] = status_code
    response = await run_client.post(PATH, json=request_body | {"idempotency_key": key})
    assert response.status_code == (403 if status_code == 403 else 503), response.text
    assert response.headers["x-should-retry"] == ("false" if status_code == 403 else "true")
    if status_code == 403:
        detail = response.json()["detail"]
        assert detail.startswith("Forbidden")
        assert "harbor-tasks" not in detail and "failed" not in detail
    assert not (await entity_store.list(TasksetRunEntity, workspace="default")).data
    job_creation.assert_not_awaited()
    assert files_service.calls and all(operation == "download" for operation, _, _ in files_service.calls)


# --- Dry runs ----------------------------------------------------------------------------------------------


def _writes(files_service) -> list[tuple[str, str, str]]:
    return [call for call in files_service.calls if call[0] not in {"get", "download"}]


async def test_a_dry_run_checks_like_a_submission_and_accepts_nothing(
    run_client, published, request_body, entity_store, files_service, fake_evaluations, authorizer
):
    body = request_body | {"publication": {"intake": {"experiment": "swe-agent-tuning"}}}
    _, revision = published

    response = await run_client.post(PATH, params=DRY_RUN, json=body)

    assert response.status_code == 200, response.text
    assert response.json() == {"taskset": f"default/suite#{revision.content_hash}", "task_count": 1, "warnings": []}
    assert not (await entity_store.list(TasksetRunEntity, workspace="default")).data
    assert not _writes(files_service)  # no plan
    # A taskset run keeps its tasks in its plan. Only a standalone job uploads tasks.json.
    checked = [call.args for call in authorizer.await_args_list]
    [upload] = [path for method, path in checked if method == "PUT" and "/filesets/" in path]
    assert upload.endswith("/-/plan.json")
    assert not fake_evaluations.created
    assert (await run_client.post(PATH, json=body)).status_code == 201


async def test_a_dry_run_copies_no_agent_files(run_client, published, request_body, registered_agent, files_service):
    response = await run_client.post(PATH, params=DRY_RUN, json=request_body)

    assert response.status_code == 200, response.text
    assert not _writes(files_service)


async def test_a_dry_run_checks_the_caller_may_store_the_plan(run_client, published, request_body, authorizer):
    async def authorize(method: str, path: str) -> None:
        if (method, path) == ("POST", "/apis/files/v2/workspaces/default/filesets"):
            raise HTTPException(status_code=403, detail="may not create filesets")

    authorizer.side_effect = authorize

    response = await run_client.post(PATH, params=DRY_RUN, json=request_body)

    assert (response.status_code, response.json()["detail"]) == (403, "may not create filesets")


async def test_a_dry_run_answers_for_its_idempotency_key_as_a_submission_would(run_client, published, request_body):
    first = (await run_client.post(PATH, json=request_body)).json()

    again = await run_client.post(PATH, params=DRY_RUN, json=request_body)
    other_key = await run_client.post(PATH, params=DRY_RUN, json=request_body | {"idempotency_key": "ci-run-2"})
    conflict = await run_client.post(PATH, params=DRY_RUN, json=request_body | {"timeout_seconds": 1})

    assert again.status_code == 200, again.text
    assert again.json()["warnings"] == [
        f"submitting returns run {first['run_id']}, which this idempotency_key already accepted"
    ]
    assert other_key.json()["warnings"] == [f"{first['run_id']} is already running {first['taskset_ref']}"]
    assert conflict.status_code == 409, conflict.text
