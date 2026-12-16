# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stored run/status/task HTTP contracts, query validation and real authorization."""

import asyncio
import json
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from nemo_evals.api.dependencies import get_service_run_store, get_taskset_run_service
from nemo_evals.api.taskset_run_schemas import to_controller_status
from nemo_evals.api.v2.taskset_runs import router
from nemo_evals.entities import AgentEvalResultEntity
from nemo_evals.service import EvaluatorPluginService
from nemo_evals.taskset_runs.entities import (
    MemberPhase,
    ResultState,
    TasksetRunControllerEntity,
    TasksetRunEntity,
    TasksetRunMemberEntity,
    TasksetRunPhase,
    TasksetRunProgress,
)
from nemo_evals.taskset_runs.progress import build_progress, progress_snapshot
from nemo_evals.taskset_runs.store import TasksetRunStore
from nemo_evals.taskset_runs.trials import TrialCounts, TrialPhase
from nemo_helix_plugin.client.errors import (
    AuthenticationError,
    InternalServerError,
    PermissionDeniedError,
)
from nemo_helix_plugin.dependencies import get_effective_principal_id
from nemo_helix_plugin.entities import ListResponse, PaginationInfo
from nemo_helix_plugin.entity_client import NemoEntityConflictError
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.files.types import CreateFilesetRequest
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from nhx.core.entities.service import EntitiesService
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import ClientContext, create_test_client
from nhx.testing.files import InMemoryFilesService

PATH = "/apis/evals/v2/workspaces/default/agent-evaluate/runs"


@pytest.fixture
def read_app(service, run_store):
    """Mount the shared router over the real service/store and a controlled caller."""
    app = FastAPI()
    app.include_router(router, prefix="/apis/evals/v2/workspaces/{workspace}")
    app.dependency_overrides[get_taskset_run_service] = lambda: service
    app.dependency_overrides[get_service_run_store] = lambda: run_store
    app.dependency_overrides[get_effective_principal_id] = lambda: "user:alice"
    return app


@pytest.fixture
async def read_client(read_app):
    """Yield a network-free HTTP client for the mounted run routes."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=read_app), base_url="http://test") as client:
        yield client


async def add_members(entity_store, run: TasksetRunEntity, members: list[TasksetRunMemberEntity]) -> None:
    for member in members:
        member._parent = run.id
        await entity_store.create(member)


SNAPSHOT_AT = datetime(2026, 10, 14, 12, 5, tzinfo=timezone.utc)


async def store_snapshot(run_store, run: TasksetRunEntity) -> TasksetRunEntity:
    """Store the run's progress snapshot, counted and stamped as the run controller does at the end of a cycle."""
    snapshot = progress_snapshot(await run_store.list_all_members(run), stored=run.progress, now=SNAPSHOT_AT)
    return await run_store.write_progress(run, snapshot)


async def test_get_run_returns_all_stored_status_fields(read_client, seed_run, files_service, authorizer):
    """A populated record returns every public field without exposing its plan or persistence metadata."""
    from datetime import datetime, timezone

    await seed_run(
        phase=TasksetRunPhase.EXPIRED,
        result_state=ResultState.READY,
        cancel_requested_at=datetime(2026, 10, 14, 12, tzinfo=timezone.utc),
        error="execution expired",
        idempotency_key="original-key",
    )
    response = await read_client.get(f"{PATH}/run-selected")
    assert response.status_code == 200
    assert response.json() == {
        "run_id": "run-selected",
        "workspace": "default",
        "taskset_ref": "default/suite#" + "a" * 64,
        "phase": "expired",
        "result_state": "ready",
        "accepted_at": "2026-10-14T12:00:00Z",
        "timeout_seconds": 3600,
        "execution_deadline_at": "2026-10-14T13:00:00Z",
        "finalization_deadline_at": "2026-10-14T14:00:00Z",
        "cancel_requested_at": "2026-10-14T12:00:00Z",
        "error": "execution expired",
        "created_by": "user:alice",
        "idempotency_key": "original-key",
    }
    assert not files_service.calls
    authorizer.assert_not_awaited()


@pytest.mark.parametrize("suffix", ["unknown", "unknown/tasks", "run-selected", "run-selected/tasks"])
async def test_get_unknown_or_cross_workspace_run_returns_404(read_client, seed_run, suffix):
    """Neither single-run nor task reads disclose a record from another workspace."""
    await seed_run(workspace="other")
    response = await read_client.get(f"{PATH}/{suffix}")
    assert response.status_code == 404


@pytest.mark.parametrize(
    "active,mine,expected",
    [
        (False, False, ["bob-active", "alice-done", "alice-active"]),
        (True, False, ["bob-active", "alice-active"]),
        (False, True, ["alice-done", "alice-active"]),
        (True, True, ["alice-active"]),
    ],
)
async def test_run_lists_filter_before_paging_and_omit_nulls(
    read_client, seed_run, files_service, active, mine, expected
):
    """Every public filter combination produces newest-first pages and totals from the full filtered set."""
    await seed_run("alice-active")
    await seed_run("alice-done", phase=TasksetRunPhase.COMPLETED)
    await seed_run("bob-active", caller="user:bob", phase=TasksetRunPhase.RUNNING)
    await seed_run("outside", workspace="other")
    for page in range(1, len(expected) + 2):
        response = await read_client.get(PATH, params={"active": active, "mine": mine, "page": page, "page_size": 1})
        assert response.status_code == 200
        body = response.json()
        assert [run["run_id"] for run in body["data"]] == expected[page - 1 : page]
        assert body["pagination"] == {
            "page": page,
            "page_size": 1,
            "current_page_size": int(page <= len(expected)),
            "total_pages": len(expected),
            "total_results": len(expected),
        }
        assert body["sort"] == "-created_at"
        for run in body["data"]:
            assert (
                not {"warnings", "cancel_requested_at", "error", "idempotency_key", "plan_ref", "db_version"}
                & run.keys()
            )
    assert not files_service.calls


async def test_run_list_defaults_are_workspace_wide_and_trailing_slash_works(read_client, seed_run):
    """Omitting mine/active includes all workspace creators and the redirected slash URL behaves identically."""
    await seed_run("alice")
    await seed_run("bob", caller="user:bob", phase=TasksetRunPhase.FAILED)
    response = await read_client.get(PATH)
    assert response.status_code == 200
    assert [run["run_id"] for run in response.json()["data"]] == ["bob", "alice"]
    assert response.json()["pagination"] == {
        "page": 1,
        "page_size": 100,
        "current_page_size": 2,
        "total_pages": 1,
        "total_results": 2,
    }
    redirected = await read_client.get(PATH + "/", follow_redirects=True)
    assert redirected.status_code == 200 and redirected.json() == response.json()


async def test_m1_submission_has_empty_task_page(read_client, published, request_body):
    """The real submit path creates an accepted run whose task collection is empty until M4."""
    submitted = await read_client.post(PATH, json=request_body)
    assert submitted.status_code == 201
    assert submitted.json()["progress"] is None  # only GET /runs/{id} counts members
    response = await read_client.get(f"{PATH}/{submitted.json()['run_id']}/tasks")
    assert response.status_code == 200
    assert response.json() == {
        "data": [],
        "pagination": {
            "page": 1,
            "page_size": 100,
            "current_page_size": 0,
            "total_pages": 0,
            "total_results": 0,
        },
        "sort": "task_index",
    }


async def test_task_pages_are_numeric_parent_scoped_and_preserve_details(
    read_client, seed_run, entity_store, files_service
):
    """Stored members with identical names across runs stay isolated and order by their numeric index."""
    selected = await seed_run()
    other = await seed_run("run-other")
    for run in [selected, other]:
        for index, phase in [(100, MemberPhase.FAILED), (2, MemberPhase.FAILED), (10, MemberPhase.REGISTERED)]:
            member = TasksetRunMemberEntity(
                name=f"task-{index}",
                workspace="default",
                task_index=index,
                phase=phase,
                task_job=f"{run.name}-task-{index}" if index != 10 else None,
                error="verifier exited 1" if phase == MemberPhase.FAILED else None,
            )
            member._parent = run.id
            await entity_store.create(member)
    response = await read_client.get(f"{PATH}/run-selected/tasks", params={"page": 2, "page_size": 1})
    assert response.status_code == 200
    assert response.json() == {
        "data": [{"task": "task-10", "task_index": 10, "phase": "registered"}],
        "pagination": {"page": 2, "page_size": 1, "current_page_size": 1, "total_pages": 3, "total_results": 3},
        "sort": "task_index",
    }
    failed = await read_client.get(f"{PATH}/run-selected/tasks", params={"phase": "failed"})
    assert failed.status_code == 200
    assert failed.json()["data"] == [
        {
            "task": "task-2",
            "task_index": 2,
            "phase": "failed",
            "job": "run-selected-task-2",
            "error": "verifier exited 1",
        },
        {
            "task": "task-100",
            "task_index": 100,
            "phase": "failed",
            "job": "run-selected-task-100",
            "error": "verifier exited 1",
        },
    ]
    assert failed.json()["pagination"]["total_results"] == 2
    assert not files_service.calls


@pytest.mark.parametrize("phase", list(MemberPhase))
async def test_every_member_phase_is_a_valid_query(read_client, seed_run, entity_store, phase):
    """Every persisted phase can be selected through the public query enum."""
    run = await seed_run()
    member = TasksetRunMemberEntity(name="task-0", workspace="default", task_index=0, phase=phase)
    member._parent = run.id
    await entity_store.create(member)
    response = await read_client.get(f"{PATH}/run-selected/tasks", params={"phase": phase.value})
    assert response.status_code == 200
    assert response.json()["data"] == [{"task": "task-0", "task_index": 0, "phase": phase.value}]


@pytest.mark.parametrize("suffix", ["", "/run-selected/tasks"])
@pytest.mark.parametrize("params", [{"page": 0}, {"page_size": 0}, {"page_size": 1001}])
async def test_both_list_routes_validate_pagination(read_client, seed_run, suffix, params):
    """Invalid pagination bounds fail with 422 before querying the store."""
    await seed_run()
    response = await read_client.get(PATH + suffix, params=params)
    assert response.status_code == 422


@pytest.mark.parametrize("params", [{"active": "bogus"}, {"mine": "bogus"}])
async def test_run_lists_reject_malformed_booleans(read_client, params):
    """Invalid filters are rejected rather than silently changing the selected runs."""
    assert (await read_client.get(PATH, params=params)).status_code == 422


async def test_task_lists_reject_unknown_phase(read_client, seed_run):
    """Unknown phases cannot turn a filtered list into an unfiltered response."""
    await seed_run()
    assert (await read_client.get(f"{PATH}/run-selected/tasks", params={"phase": "bogus"})).status_code == 422


@pytest.mark.parametrize("suffix", ["", "/run-selected/tasks"])
@pytest.mark.parametrize("page_size", [1, 1000])
async def test_both_list_routes_accept_pagination_boundaries(read_client, seed_run, suffix, page_size):
    """The documented minimum and maximum page sizes remain valid."""
    await seed_run()
    response = await read_client.get(PATH + suffix, params={"page": 1, "page_size": page_size})
    assert response.status_code == 200 and response.json()["pagination"]["page_size"] == page_size


@pytest.mark.parametrize("suffix,operation", [("", "list"), ("/run-selected", "get"), ("/run-selected/tasks", "list")])
async def test_read_routes_sanitize_unexpected_storage_errors(
    read_client, seed_run, entity_store, monkeypatch, suffix, operation
):
    """Storage outages produce a generic 500 instead of leaking exception details or returning an empty collection."""
    await seed_run()
    monkeypatch.setattr(entity_store, operation, AsyncMock(side_effect=RuntimeError("private database failure")))
    response = await read_client.get(PATH + suffix)
    assert response.status_code == 500 and response.json() == {"detail": "Internal server error"}


async def test_a_populated_get_is_one_run_read_and_no_member_or_jobs_read(
    read_client, seed_run, entity_store, run_store, files_service, fake_task_jobs, monkeypatch
):
    """Single-run GET costs one record read however many members the run has: its progress is the stored snapshot."""
    run = await seed_run()
    await add_members(
        entity_store,
        run,
        [
            TasksetRunMemberEntity(name=f"task-{i}", workspace="default", task_index=i, phase=MemberPhase.REGISTERED)
            for i in range(1000)
        ],
    )
    await store_snapshot(run_store, run)
    files_service.calls.clear()
    get = AsyncMock(wraps=entity_store.get)
    list_ = AsyncMock(wraps=entity_store.list)
    monkeypatch.setattr(entity_store, "get", get)
    monkeypatch.setattr(entity_store, "list", list_)
    monkeypatch.setattr(entity_store, "update", AsyncMock(side_effect=AssertionError("a read wrote the run")))
    monkeypatch.setattr(run_store, "load_plan", AsyncMock(side_effect=AssertionError("status loaded plan")))
    monkeypatch.setattr(fake_task_jobs, "is_subprocess_profile", AsyncMock(side_effect=AssertionError("Jobs call")))
    response = await read_client.get(f"{PATH}/run-selected")
    assert response.status_code == 200 and response.json()["run_id"] == "run-selected"
    assert response.json()["progress"] == {
        "tasks": 1000,
        "members": {"registered": 1000},
        "queued": 0,
        "task_jobs": {},
        "changed_at": "2026-10-14T12:05:00Z",
    }
    assert get.await_count == 1 and not files_service.calls
    list_.assert_not_awaited()


async def test_a_run_without_a_snapshot_reports_no_progress_instead_of_counting_its_members(
    read_client, seed_run, entity_store, monkeypatch
):
    """A run that ended before snapshots were stored, or one the controller hasn't picked up: ``progress`` is
    left out (None), never zero counts, and its members are not read to fill it in."""
    ended = await seed_run("ended-before", phase=TasksetRunPhase.COMPLETED, result_state=ResultState.READY)
    await add_members(
        entity_store,
        ended,
        [TasksetRunMemberEntity(name="task-0", workspace="default", task_index=0, phase=MemberPhase.SUCCEEDED)],
    )
    await seed_run("just-accepted")
    list_ = AsyncMock(wraps=entity_store.list)
    monkeypatch.setattr(entity_store, "list", list_)

    for run_id in ["ended-before", "just-accepted"]:
        response = await read_client.get(f"{PATH}/{run_id}")
        assert response.status_code == 200 and "progress" not in response.json()
    list_.assert_not_awaited()
    listed = await read_client.get(PATH, params={"progress": "true"})
    assert [("progress" in run) for run in listed.json()["data"]] == [False, False]
    assert list_.await_count == 1  # the run page; no member page


async def test_run_state_comes_from_stored_records_without_jobs(
    read_client, seed_run, entity_store, run_store, fake_task_jobs, monkeypatch
):
    """GET /runs/{id} returns the stored progress and /tasks adds job_status, from Evals records only; GET /runs
    leaves progress out."""
    run = await seed_run(phase=TasksetRunPhase.RUNNING)
    for index, phase, job_status in [
        (0, MemberPhase.REGISTERED, HelixJobStatus.ACTIVE),
        (1, MemberPhase.REGISTERED, HelixJobStatus.PENDING),
        (2, MemberPhase.IMAGE_READY, None),  # a create intent
        (3, MemberPhase.IMAGE_READY, None),  # queued
        (4, MemberPhase.FAILED, HelixJobStatus.ERROR),
    ]:
        member = TasksetRunMemberEntity(
            name=f"task-{index}",
            workspace="default",
            task_index=index,
            phase=phase,
            task_job=f"run-selected-task-{index}" if index != 3 else None,
            job_status=job_status,
            error="job_failed: exit 1" if phase is MemberPhase.FAILED else None,
        )
        member._parent = run.id
        await entity_store.create(member)
    await store_snapshot(run_store, run)
    monkeypatch.setattr(fake_task_jobs, "is_subprocess_profile", AsyncMock(side_effect=AssertionError("Jobs call")))
    response = await read_client.get(f"{PATH}/run-selected")
    assert response.status_code == 200
    assert response.json()["progress"] == {
        "tasks": 5,
        "members": {"registered": 2, "image_ready": 2, "failed": 1},
        "queued": 1,
        "task_jobs": {"active": 1, "pending": 1},
        "changed_at": "2026-10-14T12:05:00Z",
    }
    listed = await read_client.get(PATH)
    assert listed.status_code == 200 and "progress" not in listed.json()["data"][0]
    tasks = await read_client.get(f"{PATH}/run-selected/tasks")
    assert tasks.status_code == 200
    assert tasks.json()["data"] == [
        {
            "task": "task-0",
            "task_index": 0,
            "phase": "registered",
            "job": "run-selected-task-0",
            "job_status": "active",
        },
        {
            "task": "task-1",
            "task_index": 1,
            "phase": "registered",
            "job": "run-selected-task-1",
            "job_status": "pending",
        },
        {"task": "task-2", "task_index": 2, "phase": "image_ready", "job": "run-selected-task-2"},
        {"task": "task-3", "task_index": 3, "phase": "image_ready"},
        {
            "task": "task-4",
            "task_index": 4,
            "phase": "failed",
            "job": "run-selected-task-4",
            "job_status": "error",
            "error": "job_failed: exit 1",
        },
    ]


class RunReadTestService(NemoServiceAdapter):
    """Mount the evaluator plugin unchanged in the real platform authorization harness."""

    __test__ = False

    def __init__(self) -> None:
        """Create the adapter for evaluator routes; takes no input and returns None."""
        super().__init__(EvaluatorPluginService())


def test_real_authorization_denies_missing_read_list_and_direct_service(tmp_path, service, entity_store, monkeypatch):
    """Real middleware rejects each denied caller before any Entity Store operation."""
    get = AsyncMock(side_effect=AssertionError("unauthorized get"))
    listing = AsyncMock(side_effect=AssertionError("unauthorized list"))
    monkeypatch.setattr(entity_store, "get", get)
    monkeypatch.setattr(entity_store, "list", listing)
    with create_test_client(
        RunReadTestService,
        EntitiesService,
        client_type=ClientContext,
        auth_enabled=True,
        tmp_dir=tmp_path,
        workspaces=["private"],
        projects=[],
        dependency_overrides={get_taskset_run_service: lambda: service},
    ) as ctx:
        for principal in ["no-run-permissions@example.com", "service:integration-test"]:
            runs = PATH.replace("/default/", "/private/")
            for path in [
                runs + suffix for suffix in ["", "/run-selected", "/run-selected/tasks", "/run-selected/tasks/0"]
            ]:
                response = ctx.test_client.get(path, headers={"X-NHX-Principal-Id": principal})
                assert response.status_code == 403, response.text
            controller = runs.removesuffix("/runs") + "/run-controller"
            response = ctx.test_client.get(controller, headers={"X-NHX-Principal-Id": principal})
            assert response.status_code == 403, response.text
    get.assert_not_awaited()
    listing.assert_not_awaited()


async def test_get_task_returns_its_trials_and_omits_nulls(read_client, seed_run, entity_store, fake_task_jobs):
    run = await seed_run()
    member = TasksetRunMemberEntity(
        name="task-2",
        workspace="default",
        task_index=2,
        task_name="hello",
        phase=MemberPhase.REGISTERED,
        task_job="run-selected-task-2",
        job_id="job-2",
        job_status=HelixJobStatus.ACTIVE,
    )
    member._parent = run.id
    await entity_store.create(member)

    fake_task_jobs.details["run-selected-task-2"] = {
        "trials": [{"trial": "hello__a", "phase": "verifying", "attempts": 1}]
    }
    fake_task_jobs.job_ids["run-selected-task-2"] = "job-2"

    response = await read_client.get(f"{PATH}/run-selected/tasks/2")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "task": "task-2",
        "task_index": 2,
        "task_name": "hello",
        "phase": "registered",
        "job": "run-selected-task-2",
        "job_status": "active",
        "trial_counts": {
            "total": 1,
            "completed": 0,
            "phases": {"verifying": 1},
            "rewarded": 0,
            "errors": {},
        },
        "trials": [{"trial": "hello__a", "phase": "verifying", "attempts": 1}],
    }


@pytest.mark.parametrize("suffix", ["/unknown/tasks/0", "/run-selected/tasks/9"])
async def test_get_task_of_an_unknown_run_or_task_returns_404(read_client, seed_run, suffix):
    await seed_run()
    assert (await read_client.get(PATH + suffix)).status_code == 404


async def test_run_lists_include_progress_only_when_asked(read_client, seed_run, entity_store, run_store):
    run = await seed_run()
    member = TasksetRunMemberEntity(
        name="task-0",
        workspace="default",
        task_index=0,
        phase=MemberPhase.SUCCEEDED,
        trial_counts=TrialCounts(total=1, phases={TrialPhase.SUCCEEDED: 1}, rewarded=1, reward=1.0),
    )
    member._parent = run.id
    await entity_store.create(member)
    await store_snapshot(run_store, run)

    plain = (await read_client.get(PATH)).json()["data"]
    counted = (await read_client.get(PATH, params={"progress": "true"})).json()["data"]

    assert "progress" not in plain[0]
    assert counted[0]["progress"] == {
        "tasks": 1,
        "members": {"succeeded": 1},
        "queued": 0,
        "task_jobs": {},
        "trial_counts": {
            "total": 1,
            "completed": 1,
            "phases": {"succeeded": 1},
            "rewarded": 1,
            "reward": 1.0,
            "errors": {},
        },
        "changed_at": "2026-10-14T12:05:00Z",
    }


async def test_auth_disabled_mine_uses_effective_development_creator(read_client, read_app, seed_run):
    """An empty effective principal selects the same development creator that submit stamps."""
    read_app.dependency_overrides[get_effective_principal_id] = lambda: ""
    await seed_run("dev-run", caller="user:development")
    await seed_run("alice-run")
    response = await read_client.get(PATH, params={"mine": True})
    assert response.status_code == 200
    assert [run["run_id"] for run in response.json()["data"]] == ["dev-run"]


# ---- cancel ----------------------------------------------------------------------------------------------

CANCEL_AT = datetime(2026, 10, 14, 12, 30, tzinfo=timezone.utc)


@pytest.fixture
def cancel_clock(monkeypatch):
    """Pin the cancel route's clock; returns a setter for a later request's time."""

    def at(when: datetime) -> None:
        monkeypatch.setattr("nemo_evals.api.v2.taskset_runs.utc_now", lambda: when)

    at(CANCEL_AT)
    return at


async def test_cancel_records_the_intent_and_the_run_stays_active(read_client, seed_run, cancel_clock):
    """Only ``cancel_requested_at`` changes; the run stays accepted, and listed as active, until the controller acts."""
    await seed_run()
    response = await read_client.post(f"{PATH}/run-selected/cancel")
    assert response.status_code == 200
    assert response.json()["cancel_requested_at"] == "2026-10-14T12:30:00Z"
    assert response.json()["phase"] == "accepted"
    assert (await read_client.get(f"{PATH}/run-selected")).json()["cancel_requested_at"] == "2026-10-14T12:30:00Z"
    active = await read_client.get(PATH, params={"active": True})
    assert [run["run_id"] for run in active.json()["data"]] == ["run-selected"]


async def test_a_submit_replay_leaves_the_stored_progress_out(read_client, run_store, published, request_body):
    """A replayed submit returns the run as it is now, which may have a snapshot; the response still has none."""
    submitted = await read_client.post(PATH, json=request_body)
    assert submitted.status_code == 201
    run_id = submitted.json()["run_id"]
    run = await run_store.find("default", run_id)
    snapshot = TasksetRunProgress(tasks=1, members={MemberPhase.REGISTERED: 1}, queued=0, task_jobs={})
    await run_store.write_progress(run, snapshot)

    replayed = await read_client.post(PATH, json=request_body)

    assert replayed.status_code == 200 and replayed.json()["run_id"] == run_id
    assert replayed.json()["progress"] is None  # submit responses keep their null fields
    assert (await read_client.get(f"{PATH}/{run_id}")).json()["progress"]["tasks"] == 1


async def test_a_cancel_response_leaves_the_stored_progress_out(
    read_client, seed_run, entity_store, run_store, cancel_clock
):
    """Only a GET of the run and a run list that asks for it return the snapshot."""
    run = await seed_run()
    await add_members(
        entity_store,
        run,
        [TasksetRunMemberEntity(name="task-0", workspace="default", task_index=0, phase=MemberPhase.REGISTERED)],
    )
    await store_snapshot(run_store, run)
    cancelled = await read_client.post(f"{PATH}/run-selected/cancel")
    assert cancelled.status_code == 200 and "progress" not in cancelled.json()
    assert (await read_client.get(f"{PATH}/run-selected")).json()["progress"]["tasks"] == 1


async def test_cancel_again_returns_the_first_request_time(read_client, seed_run, cancel_clock):
    await seed_run()
    first = await read_client.post(f"{PATH}/run-selected/cancel")
    cancel_clock(CANCEL_AT + timedelta(minutes=1))
    again = await read_client.post(f"{PATH}/run-selected/cancel")
    assert again.status_code == 200 and again.json() == first.json()


@pytest.mark.parametrize("phase", [TasksetRunPhase.COMPLETED, TasksetRunPhase.FAILED, TasksetRunPhase.EXPIRED])
async def test_cancel_of_a_finished_run_is_a_409_not_to_retry(read_client, seed_run, cancel_clock, phase):
    await seed_run(phase=phase)
    response = await read_client.post(f"{PATH}/run-selected/cancel")
    assert response.status_code == 409
    assert response.json()["detail"] == f"run run-selected already finished: {phase.value}"
    assert response.headers["x-should-retry"] == "false"
    assert "cancel_requested_at" not in (await read_client.get(f"{PATH}/run-selected")).json()


async def test_cancel_of_an_unknown_or_cross_workspace_run_is_a_404(read_client, seed_run, cancel_clock):
    await seed_run(workspace="other")
    for run_id in ["unknown", "run-selected"]:
        assert (await read_client.post(f"{PATH}/{run_id}/cancel")).status_code == 404


async def test_cancel_that_keeps_losing_to_the_controller_is_a_503_to_retry(
    read_client, seed_run, entity_store, cancel_clock, monkeypatch
):
    await seed_run()
    monkeypatch.setattr(entity_store, "update", AsyncMock(side_effect=NemoEntityConflictError("stale")))
    response = await read_client.post(f"{PATH}/run-selected/cancel")
    assert response.status_code == 503 and response.headers["x-should-retry"] == "true"


def test_real_authorization_denies_cancel_without_the_permission(
    tmp_path, service, run_store, entity_store, monkeypatch
):
    """A caller without ``evaluator.taskset-runs.cancel``, or a service caller, is refused before any read or write."""
    get = AsyncMock(side_effect=AssertionError("unauthorized get"))
    update = AsyncMock(side_effect=AssertionError("unauthorized update"))
    monkeypatch.setattr(entity_store, "get", get)
    monkeypatch.setattr(entity_store, "update", update)
    with create_test_client(
        RunReadTestService,
        EntitiesService,
        client_type=ClientContext,
        auth_enabled=True,
        tmp_dir=tmp_path,
        workspaces=["private"],
        projects=[],
        dependency_overrides={get_taskset_run_service: lambda: service, get_service_run_store: lambda: run_store},
    ) as ctx:
        for principal in ["no-run-permissions@example.com", "service:integration-test"]:
            response = ctx.test_client.post(
                PATH.replace("/default/", "/private/") + "/run-selected/cancel",
                headers={"X-NHX-Principal-Id": principal},
            )
            assert response.status_code == 403, response.text
    get.assert_not_awaited()
    update.assert_not_awaited()


@pytest.mark.parametrize("suffix", ["", "/run-selected", "/run-selected/tasks"])
async def test_read_routes_preserve_storage_permission_denials(read_client, service, monkeypatch, suffix):
    denied = PermissionDeniedError(
        httpx.Response(
            403,
            json={"detail": "private storage denial"},
            request=httpx.Request("GET", "http://entities.test/entities"),
        )
    )
    monkeypatch.setattr(service, "list_runs", AsyncMock(side_effect=denied))
    monkeypatch.setattr(service, "get", AsyncMock(side_effect=denied))
    monkeypatch.setattr(service, "list_tasks", AsyncMock(side_effect=denied))
    response = await read_client.get(PATH + suffix)
    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden"}


@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        (AuthenticationError(httpx.Response(401)), 401),
        (PermissionDeniedError(httpx.Response(403)), 403),
        (InternalServerError(httpx.Response(503)), 500),
        (httpx.ConnectError("Files service unavailable"), 500),
    ],
)
async def test_cancel_lookup_failure_preserves_run_for_retry(
    read_client: httpx.AsyncClient,
    seed_run,
    cancel_clock,
    run_store: TasksetRunStore,
    files_client: AsyncFilesClient,
    files_service: InMemoryFilesService,
    failure: Exception,
    expected_status: int,
) -> None:
    """Failed migration preserves the run; a successful retry records cancellation and the fileset ID."""
    allocation = (
        await files_client.create_fileset(workspace="default", body=CreateFilesetRequest(name="legacy-plan"))
    ).data()
    original = await seed_run(plan_ref="default/legacy-plan#plan.json")
    files_service.calls.clear()
    files_service.failures["get"] = failure

    response = await read_client.post(f"{PATH}/run-selected/cancel")

    assert response.status_code == expected_status
    current = await run_store.find("default", "run-selected")
    assert current is not None
    assert current.model_dump() == original.model_dump()
    assert current.db_version == original.db_version
    assert current.cancel_requested_at is None and current.plan_fileset_id is None
    assert files_service.calls == [("get", "default", "legacy-plan")]
    assert files_service.allocations[("default", "legacy-plan")] == allocation.id

    files_service.failures.clear()
    response = await read_client.post(f"{PATH}/run-selected/cancel")

    assert response.status_code == 200
    current = await run_store.find("default", "run-selected")
    assert current is not None
    assert current.cancel_requested_at == CANCEL_AT
    assert current.plan_fileset_id == allocation.id
    assert current.plan_digest == original.plan_digest
    assert current.db_version == original.db_version + 1
    assert not any(operation == "delete" for operation, _, _ in files_service.calls)


async def test_cancel_with_recorded_plan_id_does_not_require_files_lookup(
    read_client: httpx.AsyncClient,
    seed_run,
    cancel_clock,
    run_store: TasksetRunStore,
    files_service: InMemoryFilesService,
) -> None:
    """A captured plan ID lets cancellation proceed while Files is unavailable."""
    await seed_run(plan_fileset_id="recorded-plan-id")
    files_service.failures["get"] = 503

    response = await read_client.post(f"{PATH}/run-selected/cancel")

    assert response.status_code == 200
    current = await run_store.find("default", "run-selected")
    assert current is not None and current.plan_fileset_id == "recorded-plan-id"
    assert current.cancel_requested_at == CANCEL_AT
    assert files_service.calls == []


# ---- what a dashboard poll costs the Entity Store ---------------------------------------------------------


@dataclass
class StoreCost:
    """What a batch of polls asked of the Entity Store."""

    run_lists: int = 0
    member_lists: int = 0
    member_records: int = 0
    member_bytes: int = 0
    run_bytes: int = 0
    writes: int = 0
    gets: int = 0
    seconds: float = 0.0

    @property
    def requests(self) -> int:
        return self.run_lists + self.member_lists


@pytest.fixture
def metered_store(entity_store, monkeypatch):
    """Count the Entity Store requests, records and JSON bytes behind the run API.

    Members are served from a per-run index and counted, not scanned: the fake store filters every stored
    record on each list, which at 100,000 members would time the fake instead of the read path.
    """
    members_by_run: dict[str, list[TasksetRunMemberEntity]] = {}
    cost = StoreCost()
    real_list, real_get = entity_store.list, entity_store.get

    async def list_(entity_type, **kwargs):
        if entity_type is not TasksetRunMemberEntity:
            result = await real_list(entity_type, **kwargs)
            cost.run_lists += 1
            cost.run_bytes += sum(len(run.model_dump_json()) for run in result.data)
            return result
        parent = next(op.value for op in kwargs["filter_operation"].operations if op.field == "parent")
        page, page_size = kwargs["page"], kwargs["page_size"]
        every = members_by_run.get(parent, [])
        data = every[(page - 1) * page_size : page * page_size]
        cost.member_lists += 1
        cost.member_records += len(data)
        cost.member_bytes += sum(len(member.model_dump_json()) for member in data)
        return ListResponse(
            data=data,
            pagination=PaginationInfo(
                page=page,
                page_size=page_size,
                current_page_size=len(data),
                total_pages=-(-len(every) // page_size),
                total_results=len(every),
            ),
        )

    async def write(*args, **kwargs):
        cost.writes += 1
        raise AssertionError("a poll wrote to the Entity Store")

    async def get(*args, **kwargs):
        cost.gets += 1  # a poll that fetched each run on its own after listing them would show here
        return await real_get(*args, **kwargs)

    def measure() -> StoreCost:
        """Start counting: seeding is over."""
        monkeypatch.setattr(entity_store, "update", write)
        monkeypatch.setattr(entity_store, "create", write)
        monkeypatch.setattr(entity_store, "get", get)
        cost.__dict__.update(StoreCost().__dict__)
        return cost

    monkeypatch.setattr(entity_store, "list", list_)
    return members_by_run, measure


async def read_progress_page_as_before(run_store) -> list[dict]:
    """The run list's progress read before snapshots were stored: every member page of every listed run.

    Kept as the baseline for the comparison below; it is what ``list_runs(progress=True)`` did on every request.
    """
    page = await run_store.list_runs("default", page=1, page_size=100)
    return [
        build_progress(await run_store.list_all_members(run)).model_dump(mode="json", exclude_none=True)
        for run in page.data
    ]


@pytest.mark.parametrize("viewers", [1, 5])
@pytest.mark.parametrize("runs", [20, 100])
async def test_polling_a_run_page_reads_one_run_list_however_many_members_or_viewers(
    read_client, seed_run, run_store, metered_store, runs, viewers
):
    """A dashboard page of ``runs`` runs with 1,000 members each, polled by ``viewers`` viewers.

    Before: each poll listed the runs, then every run's members (1 + ``runs`` requests, ``runs`` x 1,000 member
    records). After: one run-list request, no member read and no write, for any number of members or viewers.
    Run with ``-s`` to print the measured counts. The seconds are in-process time over an in-memory store with no
    network or database, so they are not a latency measurement of a deployment.
    """
    members_per_run, polls = 1000, 2
    members_by_run, measure = metered_store
    phases = [MemberPhase.SUCCEEDED] * 400 + [MemberPhase.REGISTERED] * 350 + [MemberPhase.IMAGE_READY] * 250
    for index in range(runs):
        run = await seed_run(f"run-{index}", phase=TasksetRunPhase.RUNNING)
        members = [
            TasksetRunMemberEntity(
                name=f"task-{i}",
                workspace="default",
                task_index=i,
                phase=phase,
                task_job=f"{run.name}-task-{i}" if phase is not MemberPhase.IMAGE_READY else None,
                job_status=HelixJobStatus.ACTIVE if phase is MemberPhase.REGISTERED else None,
                trial_counts=TrialCounts(total=1, phases={TrialPhase.PENDING: 1}),
            )
            for i, phase in enumerate(phases)
        ]
        members_by_run[run.id] = members
        await run_store.write_progress(run, build_progress(members))  # what the controller stores each cycle

    async def polled(read):
        """``viewers`` clients polling at once, ``polls`` times each; every answer, viewer by viewer."""

        async def viewer():
            return [await read() for _ in range(polls)]

        return [answer for answers in await asyncio.gather(*(viewer() for _ in range(viewers))) for answer in answers]

    before = measure()
    started = time.perf_counter()
    counted = await polled(lambda: read_progress_page_as_before(run_store))
    before = replace(before, seconds=time.perf_counter() - started)  # a copy: the meter is reset below

    after = measure()
    started = time.perf_counter()
    responses = await polled(lambda: read_client.get(PATH, params={"progress": "true", "page_size": 100}))
    after.seconds = time.perf_counter() - started

    requests = viewers * polls
    assert (before.run_lists, before.member_lists) == (requests, requests * runs)
    assert before.member_records == requests * runs * members_per_run
    assert (after.run_lists, after.member_lists, after.member_records, after.writes) == (requests, 0, 0, 0)
    assert after.gets == 0  # one list a poll, and no run fetched on its own
    # The stored snapshots say what counting the members said.
    assert all(response.status_code == 200 for response in responses)
    assert [[run["progress"] for run in response.json()["data"]] for response in responses] == counted
    print(
        f"\nPOLLING COST runs={runs} members/run={members_per_run} viewers={viewers} polls/viewer={polls}: "
        f"before requests={before.requests} member_records={before.member_records} "
        f"member_bytes={before.member_bytes} run_bytes={before.run_bytes} seconds={before.seconds:.2f}; "
        f"after requests={after.requests} member_records={after.member_records} "
        f"member_bytes={after.member_bytes} run_bytes={after.run_bytes} writes={after.writes} "
        f"seconds={after.seconds:.3f}"
    )


# ---- the run controller's status ---------------------------------------------------------------------------

CONTROLLER_PATH = "/apis/evals/v2/workspaces/default/agent-evaluate/run-controller"
FINISHED_AT = datetime(2026, 10, 14, 12, 30, tzinfo=timezone.utc)


@pytest.fixture
def controller_clock(monkeypatch):
    """Pin the route's clock; returns a setter."""

    def at(when: datetime) -> None:
        monkeypatch.setattr("nemo_evals.api.v2.taskset_runs.utc_now", lambda: when)

    at(FINISHED_AT)
    return at


async def test_the_controller_status_is_stale_when_no_cycle_was_ever_recorded(read_client, controller_clock):
    """A platform the controller never ran on: there is nothing to say progress is current."""
    response = await read_client.get(CONTROLLER_PATH)
    assert response.status_code == 200
    assert response.json() == {"as_of": "2026-10-14T12:30:00Z", "stale": True, "stale_runs": []}


@pytest.mark.parametrize(
    "seconds_since,stale",
    [(0, False), (20, False), (60, False), (60.001, True), (3600, True)],
)
async def test_the_controller_status_turns_stale_three_intervals_after_its_last_cycle(
    read_client, run_store, controller_clock, seconds_since, stale
):
    started = FINISHED_AT - timedelta(seconds=30)
    await run_store.record_cycle(None, started_at=started, finished_at=FINISHED_AT, interval_seconds=20.0)
    controller_clock(FINISHED_AT + timedelta(seconds=seconds_since))

    response = await read_client.get(CONTROLLER_PATH)

    assert response.status_code == 200
    body = response.json()
    assert body.pop("as_of").startswith("2026-10-14T1")
    assert body == {
        "cycle_started_at": "2026-10-14T12:29:30Z",
        "cycle_finished_at": "2026-10-14T12:30:00Z",
        "interval_seconds": 20.0,
        "stale_after_seconds": 60.0,
        "stale": stale,
        "stale_runs": [],
    }


async def test_the_controller_status_names_this_workspaces_stale_runs_and_no_other(
    read_client, run_store, controller_clock
):
    """The record names runs of every workspace. The route returns those of the workspace in its path that have
    been behind for longer than three intervals, and says nothing of anyone else's."""
    long_ago, just_now = FINISHED_AT - timedelta(seconds=61), FINISHED_AT - timedelta(seconds=20)
    behind = {
        ("default", "run-old"): long_ago,
        ("default", "run-new"): just_now,
        ("other", "run-theirs"): long_ago,
    }
    await run_store.record_cycle(
        None, started_at=just_now, finished_at=FINISHED_AT, interval_seconds=20.0, behind=behind
    )

    response = await read_client.get(CONTROLLER_PATH)

    body = response.json()
    assert (body["stale"], body["stale_runs"]) == (False, ["run-old"])  # run-new has been behind for 20 s
    assert "run-theirs" not in response.text and "other" not in response.text
    theirs_view = (await read_client.get(CONTROLLER_PATH.replace("/default/", "/other/"))).json()
    assert theirs_view["stale_runs"] == ["run-theirs"]
    assert (await read_client.get(CONTROLLER_PATH.replace("/default/", "/empty/"))).json()["stale_runs"] == []


def test_a_run_left_behind_by_one_long_cycle_alone_is_not_named_stale():
    """Cycles that create many task Jobs outlast the interval. A run behind since the start of such a cycle has
    missed one write, however long ago that cycle began: the next cycle retries it. It is named once a cycle
    before the recorded one had left it behind too."""
    began = FINISHED_AT - timedelta(seconds=70)
    record = TasksetRunControllerEntity(
        name="evals-taskset-runs",
        workspace="system",
        cycle_started_at=began,
        cycle_finished_at=FINISHED_AT - timedelta(seconds=35),
        interval_seconds=20.0,
        behind={"default": {"run-once": began, "run-twice": began - timedelta(seconds=35)}},
    )

    current = to_controller_status(record, workspace="default", now=FINISHED_AT)

    assert (current.stale, current.stale_runs) == (False, ["run-twice"])
    assert to_controller_status(record, workspace="other", now=FINISHED_AT).stale_runs == []


async def test_the_controller_status_is_stale_when_more_runs_are_behind_than_the_record_names(
    read_client, run_store, controller_clock, monkeypatch
):
    """Past its bound the record can't say which runs: then any open run's progress may be behind."""
    monkeypatch.setattr("nemo_evals.taskset_runs.store.MAX_BEHIND_LISTED", 1)
    long_ago = FINISHED_AT - timedelta(seconds=61)
    await run_store.record_cycle(
        None,
        started_at=FINISHED_AT,
        finished_at=FINISHED_AT,
        interval_seconds=20.0,
        behind={("default", "run-a"): long_ago, ("default", "run-b"): long_ago},
    )

    for workspace in ("default", "other"):
        body = (await read_client.get(CONTROLLER_PATH.replace("/default/", f"/{workspace}/"))).json()
        assert body["stale"] is True, workspace
    assert (await read_client.get(CONTROLLER_PATH)).json()["stale_runs"] == ["run-a"]


async def test_the_controller_status_uses_the_controllers_own_interval(read_client, run_store, controller_clock):
    """The controller's configuration is read when it starts and may differ from the API's: its own is stored."""
    await run_store.record_cycle(None, started_at=FINISHED_AT, finished_at=FINISHED_AT, interval_seconds=5.0)
    controller_clock(FINISHED_AT + timedelta(seconds=16))
    body = (await read_client.get(CONTROLLER_PATH)).json()
    assert (body["stale_after_seconds"], body["stale"]) == (15.0, True)


async def test_the_controller_status_is_one_record_read(
    read_client, run_store, seed_run, entity_store, controller_clock, monkeypatch
):
    """It costs one get and lists nothing, so polling it beside the run list adds no run or member read."""
    await seed_run()
    await run_store.record_cycle(None, started_at=FINISHED_AT, finished_at=FINISHED_AT, interval_seconds=20.0)
    get = AsyncMock(wraps=entity_store.get)
    list_ = AsyncMock(wraps=entity_store.list)
    monkeypatch.setattr(entity_store, "get", get)
    monkeypatch.setattr(entity_store, "list", list_)
    monkeypatch.setattr(entity_store, "update", AsyncMock(side_effect=AssertionError("a read wrote")))

    assert (await read_client.get(CONTROLLER_PATH)).json()["stale"] is False

    assert get.await_count == 1
    list_.assert_not_awaited()


async def test_the_controller_status_hides_a_storage_failure(read_client, entity_store, controller_clock, monkeypatch):
    monkeypatch.setattr(entity_store, "get", AsyncMock(side_effect=RuntimeError("private database failure")))
    response = await read_client.get(CONTROLLER_PATH)
    assert response.status_code == 500 and response.json() == {"detail": "Internal server error"}


def test_a_cycle_record_read_back_without_a_timezone_is_judged_as_utc():
    """The Entity Store may return its timestamps naive; the record's are UTC."""
    record = TasksetRunControllerEntity(
        name="evals-taskset-runs",
        workspace="system",
        cycle_started_at=FINISHED_AT.replace(tzinfo=None),
        cycle_finished_at=FINISHED_AT.replace(tzinfo=None),
        interval_seconds=20.0,
        behind={"default": {"run-a": (FINISHED_AT - timedelta(seconds=20)).replace(tzinfo=None)}},
        more_behind_since=(FINISHED_AT - timedelta(seconds=20)).replace(tzinfo=None),
    )
    current = to_controller_status(record, workspace="default", now=FINISHED_AT + timedelta(seconds=30))
    assert current.stale is False
    # Returned beside an aware as_of that clients compare them with, so they carry the offset too.
    assert current.cycle_finished_at == FINISHED_AT and current.cycle_started_at == FINISHED_AT
    assert to_controller_status(record, workspace="default", now=FINISHED_AT + timedelta(seconds=90)).stale is True
    assert current.stale_runs == []  # behind for 50 s then
    later = to_controller_status(record, workspace="default", now=FINISHED_AT + timedelta(seconds=41))
    assert (later.stale, later.stale_runs) == (True, ["run-a"])  # 61 s: the named run, and the unnamed ones


async def test_the_handler_refuses_the_wildcard_workspace_before_reading_the_record(
    read_client, run_store, entity_store, controller_clock, monkeypatch
):
    """No authorization middleware here, so this 403 can only be the handler's, and it comes before the record
    is read. It holds for a caller who may list runs too: "-" names no workspace whose permission was checked."""
    await run_store.record_cycle(None, started_at=FINISHED_AT, finished_at=FINISHED_AT, interval_seconds=20.0)
    get = AsyncMock(wraps=entity_store.get)
    monkeypatch.setattr(entity_store, "get", get)

    response = await read_client.get(CONTROLLER_PATH.replace("/default/", "/-/"))

    assert response.status_code == 403 and response.json() == {"detail": "Forbidden"}
    get.assert_not_awaited()


def test_the_wildcard_workspace_gives_nobody_the_controller_status(tmp_path, service, run_store):
    """The platform admits any authenticated GET on workspace "-" and leaves the filtering to the handler. This
    handler reads one record as the evals service and returns the path workspace's runs from it; "-" names no
    workspace whose runs could be returned, so it must refuse instead, or a caller who may list runs in no
    workspace would read the status through "-".

    The user is the case the handler has to refuse: the policy lets them through. The service principal is
    refused by the policy itself, as on every principal-only route; it is here so the pair stays refused if
    either rule changes."""
    with create_test_client(
        RunReadTestService,
        EntitiesService,
        client_type=ClientContext,
        auth_enabled=True,
        tmp_dir=tmp_path,
        workspaces=["private"],
        projects=[],
        dependency_overrides={get_taskset_run_service: lambda: service, get_service_run_store: lambda: run_store},
    ) as ctx:
        wildcard = CONTROLLER_PATH.replace("/default/", "/-/")
        for principal in ["no-run-permissions@example.com", "service:integration-test"]:
            response = ctx.test_client.get(wildcard, headers={"X-NHX-Principal-Id": principal})
            assert response.status_code == 403, response.text
            assert "cycle_finished_at" not in response.text and "stale" not in response.text


@pytest.fixture
async def usage_run(seed_run, entity_store, files_service, files_client, monkeypatch):
    run = await seed_run(result_state=ResultState.READY)
    await add_members(
        entity_store,
        run,
        [
            TasksetRunMemberEntity(
                name=f"task-{index}",
                workspace="default",
                task_index=index,
                phase=MemberPhase.SUCCEEDED,
                task_job=f"run-selected-task-{index}",
                bundle_ref=f"default/task-files-{index}#results/task-att/agent-eval-results",
            )
            for index in range(25)
        ],
    )
    await add_members(
        entity_store,
        run,
        [
            TasksetRunMemberEntity(name="task-25", workspace="default", task_index=25, phase=MemberPhase.REGISTERED),
        ],
    )
    await entity_store.create(
        AgentEvalResultEntity(
            name=run.name,
            workspace=run.workspace,
            job_id=f"{run.name}-bundle-1",
            target_kind=None,
            target_name=None,
            target_url=None,
            scores={"scores": []},
            bundle_ref="default/merged-files#results/bundle-att/agent-eval-results",
        )
    )
    files_service.filesets[("default", "merged-files")] = {
        "results/bundle-att/agent-eval-results/model_usage.json": json.dumps(
            {str(index): {"status": "observed", "models": {"served": {"calls": index + 1}}} for index in range(25)}
        ).encode()
    }
    monkeypatch.setattr(AsyncFilesClient, "from_client", lambda client: files_client)
    # The bounded reader consumes a raw HTTP stream; make the in-memory fixture behave like a server.
    original = files_service._file

    async def streamed_file(*args):
        response = await original(*args)
        if response.status_code == 200:
            return httpx.Response(200, stream=httpx.ByteStream(response.content))
        return response

    monkeypatch.setattr(files_service, "_file", streamed_file)
    return run


async def test_usage_is_opt_in_and_reads_one_saved_snapshot_per_page(
    read_client,
    usage_run,
    files_service,
):
    tasks = f"{PATH}/run-selected/tasks"
    assert "model_usage" not in (await read_client.get(tasks)).json()["data"][0]
    assert "model_usage" not in (await read_client.get(f"{tasks}/0")).json()
    assert (await read_client.get(f"{tasks}/99?include_model_usage=true")).status_code == 404
    assert (await read_client.get(f"{tasks}/25?include_model_usage=true")).status_code == 200
    assert not files_service.calls
    page = await read_client.get(tasks, params={"include_model_usage": True})
    assert page.status_code == 200
    data = page.json()["data"]
    assert len(data) == 26
    assert data[0]["model_usage"]["models"]["served"]["calls"] == 1
    assert data[24]["model_usage"]["models"]["served"]["calls"] == 25
    assert "model_usage" not in data[25]
    assert files_service.calls == [("download", "default", "merged-files")]
    detail = await read_client.get(f"{tasks}/0", params={"include_model_usage": True})
    assert detail.json()["model_usage"] == data[0]["model_usage"]
    assert files_service.calls == [("download", "default", "merged-files")] * 2


async def test_usage_is_absent_until_the_merged_result_is_ready(
    read_client,
    usage_run,
    entity_store,
    files_service,
):
    usage_run.result_state = ResultState.PENDING
    await entity_store.update(usage_run)
    response = await read_client.get(f"{PATH}/run-selected/tasks?include_model_usage=true")
    assert response.status_code == 200
    assert all("model_usage" not in row for row in response.json()["data"])
    assert not files_service.calls


@pytest.mark.parametrize("failure", [403, 404, 500])
async def test_unreadable_snapshot_does_not_break_task_reads(
    read_client,
    usage_run,
    files_service,
    failure,
):
    files_service.failures["download"] = failure
    response = await read_client.get(f"{PATH}/run-selected/tasks?include_model_usage=true")
    assert response.status_code == 200
    usage = response.json()["data"][0]["model_usage"]
    assert usage["status"] == "unavailable" and usage["collection_error"] == "snapshot_unavailable"


async def test_snapshot_timeout_is_distinct_from_missing_telemetry(read_client, usage_run, monkeypatch):
    lookup = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr("nemo_evals.api.service.taskset_run_service.load_model_usage", lookup)
    response = await read_client.get(f"{PATH}/run-selected/tasks?include_model_usage=true")
    assert response.json()["data"][0]["model_usage"]["collection_error"] == "timeout"
