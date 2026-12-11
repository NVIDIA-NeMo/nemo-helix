# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Controller cycles over in-memory records and Jobs: members, slots, registration, settling, stops, bundling."""

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import nemo_evals.taskset_runs.controller as controller_module
import nemo_evals.taskset_runs.store as store_module
import pytest
from nemo_evals.agent_layers.models import AgentLayerEntity, AgentLayerRequest, image_digest
from nemo_evals.api.task_definitions.harbor import ResolvedHarborTaskDefinition
from nemo_evals.api.taskset_run_schemas import to_controller_status
from nemo_evals.config import RunControllerConfig
from nemo_evals.entities import AgentEvalResultEntity
from nemo_evals.image_builds.models import BuildImage, BuildStatus
from nemo_evals.taskset_runs.controller import (
    LIST_CHUNK,
    TERMINAL_JOB_STATUSES,
    GuardedRunJobs,
    JobsBreaker,
    JobsServiceRunJobs,
    JobsUnavailableError,
    StuckJob,
    TasksetRunReconciler,
)
from nemo_evals.taskset_runs.entities import (
    MemberPhase,
    ResultState,
    TasksetRunControllerEntity,
    TasksetRunEntity,
    TasksetRunMemberEntity,
    TasksetRunPhase,
    TasksetRunProgress,
)
from nemo_evals.taskset_runs.progress import build_progress
from nemo_evals.taskset_runs.run_evaluation import QUEUE_DURATION_KEY, RESULT_STATE_KEY, ensure_run_evaluation
from nemo_evals.taskset_runs.specs import (
    PlannedAgentLayers,
    RunIntakePublication,
    TasksetBundleSpec,
    TasksetRunPlan,
)
from nemo_evals.taskset_runs.store import PlanDigestMismatchError, TasksetRunStore
from nemo_evals.taskset_runs.task_jobs import member_environment, task_job_request
from nemo_evals.taskset_runs.trials import TrialCounts, TrialPhase
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import (
    ConflictError,
    InternalServerError,
    NemoHTTPError,
    NemoTransportError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableEntityError,
)
from nemo_helix_plugin.entity_client import NemoEntityConflictError
from nemo_helix_plugin.jobs.providers import CPUExecutionProvider
from nemo_helix_plugin.jobs.schemas import FileStorageType, HelixJobResultResponse
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest, HelixJobResponse, HelixJobStatus
from nhx_evals_sdk.agent_eval.results import AgentEvalSummary

# harbor_run is accepted 2026-10-15 12:00, execution deadline 13:00, finalization deadline 14:00.
T0 = datetime(2026, 10, 15, 12, 0, 30, tzinfo=timezone.utc)
BEFORE_DEADLINE = datetime(2026, 10, 15, 12, 30, tzinfo=timezone.utc)
AFTER_EXECUTION = datetime(2026, 10, 15, 13, 0, tzinfo=timezone.utc)
AFTER_FINALIZATION = datetime(2026, 10, 15, 14, 0, tzinfo=timezone.utc)
CYCLE = timedelta(seconds=15)
GRACE = timedelta(seconds=600)
SUMMARY = AgentEvalSummary.model_validate(
    {
        "scores": {
            "scores": [{"name": "harbor_reward.reward", "score_type": "range", "count": 2, "nan_count": 0, "mean": 0.5}]
        },
        "task_count": 2,
        "trial_count": 2,
        "score_count": 2,
    }
)


def http_error[ErrorT: NemoHTTPError](cls: type[ErrorT], status: int, detail: str = "scripted") -> ErrorT:
    return cls(httpx.Response(status, json={"detail": detail}, request=httpx.Request("POST", "http://jobs.test")))


def timeout() -> NemoTransportError:
    return NemoTransportError(httpx.ReadTimeout("timed out", request=httpx.Request("POST", "http://jobs.test")))


class FakeRunJobs:
    """In-memory Jobs (and the run's records) with scripted failures.

    ``script(op, *outcomes)`` queues outcomes for the next calls of ``op`` ("create", "get", "cancel",
    "has_job_steps", "result"): an exception to raise, or a callable run before the call.
    Cancel moves a running Job to ``cancelling``; ``finish`` ends it, as Jobs does later. Every saved Job gets a
    new id, and a result names the id of the Job it was saved under.
    """

    def __init__(self) -> None:
        self.jobs: dict[str, HelixJobResponse] = {}
        self.results: dict[tuple[str, str], HelixJobResultResponse] = {}
        self.saved = 0
        self.created: list[CreateHelixJobRequest] = []
        self.creates: list[str] = []  # every create call's name, including refused ones
        self.records: list[AgentEvalResultEntity] = []
        self.workspaces: dict[str, str] = {}  # run name -> its workspace, set by ``Harness.submit``
        self.summaries: list[str] = []  # every bundle ref whose summary was read
        self.cancelled: list[str] = []
        self.stepless: set[str] = set()
        self.stepless_attempts: set[str] = set()
        self.calls: list[str] = []
        self.scripted: dict[str, list[Any]] = {}
        self.broken: dict[str, Exception] = {}  # Job name -> what every get of it raises
        self.evaluations: Any = None  # a FakeRunEvaluations, for runs that publish to Intake

    def workspace_of(self, name: str) -> str:
        """The workspace of Job ``name``: its run's (``<run>-task-<i>``, ``<run>-bundle-<n>``), else ``default``."""
        runs = [run for run in self.workspaces if name.startswith(f"{run}-")]
        return self.workspaces[max(runs, key=len)] if runs else "default"

    def script(self, op: str, *outcomes: Any) -> None:
        self.scripted.setdefault(op, []).extend(outcomes)

    async def _scripted(self, op: str) -> None:
        self.calls.append(op)
        queue = self.scripted.get(op)
        if queue:
            outcome = queue.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome is not None:
                result = outcome()
                if hasattr(result, "__await__"):
                    await result

    def put(self, request: CreateHelixJobRequest, status: str) -> HelixJobResponse:
        assert request.name is not None
        self.saved += 1
        self.jobs[request.name] = HelixJobResponse(
            id=f"id-{request.name}-{self.saved}",
            attempt_id="a",
            name=request.name,
            workspace=self.workspace_of(request.name),
            source=request.source,
            spec=request.spec,
            platform_spec=request.platform_spec,
            fileset=f"job-fileset-{request.name}",
            output_location=request.output_location,
            status=HelixJobStatus(status),
        )
        return self.jobs[request.name]

    def finish(self, name: str, status: str, *, result: bool = True) -> None:
        # The Jobs API returns naive timestamps, which once broke the bundle Job's duration.
        naive = datetime(2026, 10, 16, 17, 32, 49)
        self.jobs[name] = self.jobs[name].model_copy(update={"status": HelixJobStatus(status), "updated_at": naive})
        if result and status == "completed":
            self.results[(name, "agent-eval-results")] = HelixJobResultResponse(
                name="agent-eval-results",
                job=self.jobs[name].id,
                workspace=self.jobs[name].workspace,
                attempt_id="a",
                artifact_url=f"{self.jobs[name].workspace}/job-fileset-{name}#results/a/agent-eval-results",
                artifact_storage_type=FileStorageType.FILESET,
            )

    def replace(self, name: str, status: str = "active") -> HelixJobResponse:
        """Delete ended Job ``name`` and save another under its name, as a later create would: same work, new id."""
        job = self.jobs[name]
        assert job.status.value in TERMINAL_JOB_STATUSES, "Jobs deletes only ended Jobs"
        self.results.pop((name, "agent-eval-results"), None)
        request = CreateHelixJobRequest(name=name, source=job.source, spec=job.spec, platform_spec=job.platform_spec)
        return self.put(request, status)

    def finish_all(self, status: str = "completed", *, prefix: str = "") -> None:
        for name, job in list(self.jobs.items()):
            if name.startswith(prefix) and "-task-" in name and job.status.value not in TERMINAL_JOB_STATUSES:
                self.finish(name, status)

    def active(self, prefix: str = "") -> list[str]:
        return [n for n, j in self.jobs.items() if n.startswith(prefix) and j.status.value not in TERMINAL_JOB_STATUSES]

    def _name(self, reference: str) -> str:
        return next((job.name for job in self.jobs.values() if job.id == reference), reference)

    async def get(self, name):
        await self._scripted("get")
        if name in self.broken:
            raise self.broken[name]
        return self.jobs.get(self._name(name))

    async def list_named(self, names):
        assert len(names) <= LIST_CHUNK, "GuardedRunJobs chunks the names"
        await self._scripted("list")
        broken = next((self.broken[name] for name in names if name in self.broken), None)
        if broken is not None:
            raise broken  # one Job that can't be read fails the whole list, as its page would
        return {name: self.jobs[name] for name in names if name in self.jobs}

    async def result(self, job, name):
        await self._scripted("result")
        return self.results.get((self._name(job), name))

    async def create(self, request):
        self.creates.append(request.name)
        await self._scripted("create")
        if request.name in self.jobs:
            raise http_error(ConflictError, 409, f"Job {request.name} already exists")
        self.created.append(request)
        return self.put(request, "created")

    async def has_job_steps(self, job_id):
        await self._scripted("has_job_steps")
        return self._name(job_id) not in self.stepless

    async def has_attempt_steps(self, job_id, attempt_id):
        return attempt_id not in self.stepless_attempts and await self.has_job_steps(job_id)

    async def read_summary(self, bundle_ref):
        self.summaries.append(bundle_ref)
        return SUMMARY

    async def save_record(self, entity):
        # Like the entity store: a new record whose name exists is a conflict.
        if any(record.name == entity.name for record in self.records):
            raise NemoEntityConflictError(entity.name)
        self.records.append(entity)

    async def get_record(self, name):
        return next((record for record in self.records if record.name == name), None)

    async def cancel(self, name):
        await self._scripted("cancel")
        name = self._name(name)
        self.cancelled.append(name)
        if name in self.jobs and self.jobs[name].status.value not in TERMINAL_JOB_STATUSES:
            self.jobs[name] = self.jobs[name].model_copy(update={"status": HelixJobStatus.CANCELLING})


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Harness:
    """A reconciler over ``FakeEntityStore``, one ``FakeRunJobs`` for every workspace, and a fake clock."""

    def __init__(self, entity_store, store: TasksetRunStore, jobs: FakeRunJobs, config: RunControllerConfig) -> None:
        self.entity_store = entity_store
        self.store = store
        self.jobs = jobs
        self.clock = Clock(T0)
        self.plans: dict[str, TasksetRunPlan] = {}
        self.plan_errors: dict[str, Exception] = {}
        # Agent layers by (task entity name, revision digest); an Exception is raised by the read.
        self.layers: dict[tuple[str, str], AgentLayerEntity | Exception] = {}
        self.layer_reads: list[tuple[str, str, str]] = []
        self.layer_job_checks: list[bool] = []  # per read: whether its Job may be read
        self.layer_job_check_times_out = False  # a Job check trips the breaker it's given, as a timeout does
        self.reconciler = TasksetRunReconciler(
            store, self.jobs_for, config, clock=self.clock, agent_layers=self.agent_layer
        )

        async def load_plan(run: TasksetRunEntity) -> TasksetRunPlan:
            if run.name in self.plan_errors:
                raise self.plan_errors[run.name]
            return self.plans[run.name]

        store.load_plan = load_plan  # ty: ignore[invalid-assignment]

    @asynccontextmanager
    async def jobs_for(self, workspace: str, run: TasksetRunEntity | None) -> AsyncGenerator[FakeRunJobs]:
        yield self.jobs

    async def agent_layer(
        self, task: str, revision: str, key: str, breaker: JobsBreaker | None
    ) -> AgentLayerEntity | None:
        self.layer_reads.append((task, revision, key))
        self.layer_job_checks.append(breaker is not None)
        if breaker is not None and self.layer_job_check_times_out:
            breaker.trip()
        layer = self.layers.get((task, revision))
        if isinstance(layer, Exception):
            raise layer
        return layer

    async def submit(
        self, plan: TasksetRunPlan, *, name: str, creator: str = "user:alice", workspace: str = "default", **run: Any
    ) -> TasksetRunEntity:
        accepted = run.pop("accepted_at", datetime(2026, 10, 15, 12, tzinfo=timezone.utc))
        self.entity_store.caller = creator
        self.jobs.workspaces[name] = workspace
        record = TasksetRunEntity(
            name=name,
            workspace=workspace,
            plan_ref=f"{workspace}/{name}-plan#plan.json",
            plan_digest="f" * 64,
            request_digest="0" * 64,
            taskset_ref=plan.taskset_ref,
            accepted_at=accepted,
            # Started by the first cycle at T0, the run's deadlines are still AFTER_EXECUTION and AFTER_FINALIZATION.
            timeout_seconds=run.pop("timeout_seconds", int((AFTER_EXECUTION - T0).total_seconds())),
            execution_deadline_at=run.pop("execution_deadline_at", accepted + timedelta(hours=1)),
            finalization_deadline_at=run.pop("finalization_deadline_at", accepted + timedelta(hours=2)),
            **run,
        )
        self.plans[name] = plan.model_copy(update={"run_id": name, "workspace": workspace})
        return await self.entity_store.create(record)

    async def cycle(self, at: datetime | None = None):
        if at is not None:
            self.clock.now = at
        report = await self.reconciler.reconcile()
        self.clock.now += CYCLE
        return report

    async def run(self, run: TasksetRunEntity) -> TasksetRunEntity:
        return await self.entity_store.get(TasksetRunEntity, name=run.name, workspace=run.workspace)

    async def members(self, run: TasksetRunEntity) -> list[TasksetRunMemberEntity]:
        return await self.store.list_all_members(await self.run(run))

    async def phases(self, run: TasksetRunEntity) -> list[str]:
        return [m.phase.value for m in await self.members(run)]

    async def cancel(self, run: TasksetRunEntity, at: datetime) -> None:
        current = await self.run(run)
        await self.entity_store.update(current.model_copy(update={"cancel_requested_at": at}))

    def request(self, run: TasksetRunEntity, index: int):
        plan = self.plans[run.name]
        return task_job_request(plan, run, index, plan.task_environments[index])


def sized(plan: TasksetRunPlan, tasks: int, *, cap: int | None = None) -> TasksetRunPlan:
    """``plan`` with ``tasks`` tasks (copies of its first) and a request cap."""
    spec = plan.spec.model_copy(update={"tasks": [plan.spec.tasks[0]] * tasks})
    return plan.model_copy(
        update={
            "spec": spec,
            "task_environments": [plan.task_environments[0]] * tasks,
            "max_concurrent_task_jobs": cap,
        }
    )


def config(**caps: Any) -> RunControllerConfig:
    """Caps for a test; the create budget is unbounded unless a test sets ``max_creates_per_cycle``."""
    return RunControllerConfig.model_validate(
        {"default_max_concurrent_task_jobs": None, "max_creates_per_cycle": 10_000, **caps}
    )


@pytest.fixture
def store(entity_store, files_client) -> TasksetRunStore:
    store = TasksetRunStore._with_entity_adapter(entity_store, files_client)
    return store


@pytest.fixture
def jobs() -> FakeRunJobs:
    return FakeRunJobs()


@pytest.fixture
def make_harness(entity_store, store, jobs) -> Callable[..., Harness]:
    return lambda **caps: Harness(entity_store, store, jobs, config(**caps))


@pytest.fixture
def harness(make_harness) -> Harness:
    return make_harness()


def task(run: TasksetRunEntity, index: int) -> str:
    return f"{run.name}-task-{index}"


# ---- the happy path and the bundle ----------------------------------------------------------------------


async def test_first_cycle_creates_members_and_registers_the_run_running(harness, harbor_plan, jobs):
    run = await harness.submit(harbor_plan, name="run-a")
    report = await harness.cycle()
    assert report.created == 2 and [r.name for r in jobs.created] == [task(run, 0), task(run, 1)]
    members = await harness.members(run)
    assert [(m.phase, m.task_job, m.job_status) for m in members] == [
        (MemberPhase.REGISTERED, task(run, 0), HelixJobStatus.CREATED),
        (MemberPhase.REGISTERED, task(run, 1), HelixJobStatus.CREATED),
    ]
    assert all(m.create_sent_at == T0 for m in members)
    assert (await harness.run(run)).phase is TasksetRunPhase.RUNNING
    # Every Job runs the images frozen in the plan.
    assert jobs.created[0] == await harness.request(run, 0)


async def test_job_status_is_written_only_when_it_changes(harness, harbor_plan, jobs, entity_store):
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    versions = [m.db_version for m in await harness.members(run)]
    await harness.cycle()
    assert [m.db_version for m in await harness.members(run)] == versions  # unchanged status: no write
    jobs.finish(task(run, 0), "active")
    jobs.broken[task(run, 1)] = http_error(InternalServerError, 500)  # task 1's read fails
    await harness.cycle()
    m0, m1 = await harness.members(run)
    assert m0.job_status is HelixJobStatus.ACTIVE and m0.db_version == versions[0] + 1
    assert m1.job_status is HelixJobStatus.CREATED and m1.phase is MemberPhase.REGISTERED  # last read kept


async def test_members_carry_their_tasks_id_and_planned_trials_from_the_plan(harness, harbor_plan):
    attempts = harbor_plan.spec.target.model_copy(update={"n_attempts": 3})
    plan = harbor_plan.model_copy(update={"spec": harbor_plan.spec.model_copy(update={"target": attempts})})
    run = await harness.submit(plan, name="run-a")

    await harness.cycle()

    members = await harness.members(run)
    assert [m.task_name for m in members] == [t.id for t in harbor_plan.spec.tasks]
    # Before any task Job reports, each task counts its planned trials as pending.
    planned = TrialCounts(total=3, phases={TrialPhase.PENDING: 3})
    assert [m.trial_counts for m in members] == [planned] * len(members)


def reports_trials(jobs: FakeRunJobs, name: str, *phases: str, reward: float | None = None) -> None:
    """Job ``name`` reports one trial per phase in its status details, as the task Job does while Harbor runs."""
    trials = [{"trial": f"t{i}", "phase": phase, "reward": reward} for i, phase in enumerate(phases)]

    details = {**(jobs.jobs[name].status_details or {}), "trials": trials}
    jobs.jobs[name] = jobs.jobs[name].model_copy(update={"status_details": details})


async def test_a_running_tasks_trial_counts_are_written_only_when_they_change(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "active")

    reports_trials(jobs, task(run, 0), "agent_running", "pending")
    await harness.cycle()

    (member,) = await harness.members(run)
    assert member.trial_counts is not None
    assert member.trial_counts.phases == {TrialPhase.AGENT_RUNNING: 1, TrialPhase.PENDING: 1}
    version = member.db_version

    await harness.cycle()

    assert (await harness.members(run))[0].db_version == version  # same counts: no write

    reports_trials(jobs, task(run, 0), "succeeded", "verifying", reward=1.0)
    await harness.cycle()

    (member,) = await harness.members(run)
    assert member.trial_counts is not None
    assert member.trial_counts.phases == {TrialPhase.SUCCEEDED: 1, TrialPhase.VERIFYING: 1}
    assert member.trial_counts.reward == 1.0
    assert member.db_version == version + 1


async def test_a_settled_task_keeps_its_jobs_last_trial_counts(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()

    reports_trials(jobs, task(run, 0), "succeeded", "errored", reward=0.5)
    jobs.finish(task(run, 0), "completed")
    await harness.cycle()

    (member,) = await harness.members(run)
    assert member.phase is MemberPhase.SUCCEEDED
    assert member.trial_counts is not None
    assert member.trial_counts.phases == {TrialPhase.SUCCEEDED: 1, TrialPhase.ERRORED: 1}


async def test_a_job_that_stops_reporting_trials_keeps_the_last_counts(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "active")

    reports_trials(jobs, task(run, 0), "agent_running")
    await harness.cycle()

    jobs.jobs[task(run, 0)] = jobs.jobs[task(run, 0)].model_copy(update={"status_details": {"trials": "unreadable"}})
    jobs.finish(task(run, 0), "error")
    await harness.cycle()

    (member,) = await harness.members(run)
    assert member.phase is MemberPhase.FAILED
    assert member.trial_counts is not None and member.trial_counts.total == 1


async def test_finished_tasks_get_one_bundle_then_a_ready_result(harness, harbor_plan, jobs):
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all()
    await harness.cycle()
    assert await harness.phases(run) == ["succeeded", "succeeded"]
    await harness.cycle()
    bundle = jobs.created[-1]
    assert bundle.name == f"{run.name}-bundle-1" and bundle.source == "evals.taskset-bundle"
    assert len(jobs.created) == 3  # once, although two cycles saw it
    spec = TasksetBundleSpec.model_validate(bundle.spec)
    assert [(a.task_index, a.job) for a in spec.accepted] == [(0, task(run, 0)), (1, task(run, 1))]
    # The latest succeeded member's write: fixed once the members settle, so every pass sends the same request.
    assert spec.finished_at == max(m.updated_at for m in await harness.members(run) if m.updated_at)
    jobs.finish(bundle.name, "completed")
    await harness.cycle()
    (record,) = jobs.records
    assert record.name == run.name and record.job_id == bundle.name and record.target_kind == "harbor"
    run = await harness.run(run)
    assert run.phase is TasksetRunPhase.COMPLETED and run.result_state is ResultState.READY


async def test_errored_tasks_are_left_out_of_the_bundle_and_none_succeeded_fails(harness, harbor_plan, jobs):
    run = await harness.submit(harbor_plan, name="run-a")
    other = await harness.submit(harbor_plan, name="run-b")
    await harness.cycle()
    jobs.finish(task(run, 0), "completed")
    jobs.finish(task(run, 1), "error")
    jobs.finish(task(other, 0), "error")
    jobs.finish(task(other, 1), "completed", result=False)
    await harness.cycle()
    assert [m.error for m in await harness.members(run)] == [None, "job_failed"]
    assert [m.error for m in await harness.members(other)] == ["job_failed", "no_result"]
    await harness.cycle()
    bundle = next(r for r in jobs.created if r.name == f"{run.name}-bundle-1")
    assert [a.task_index for a in TasksetBundleSpec.model_validate(bundle.spec).accepted] == [0]
    other = await harness.run(other)
    assert other.phase is TasksetRunPhase.FAILED and other.result_state is ResultState.NONE


async def test_failed_bundle_is_retried_then_given_up(harness, harbor_plan, jobs):
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all()
    await harness.cycle()
    for attempt in (1, 2, 3):
        await harness.cycle()
        jobs.finish(f"{run.name}-bundle-{attempt}", "error")
    await harness.cycle()
    run = await harness.run(run)
    assert run.phase is TasksetRunPhase.COMPLETED and run.result_state is ResultState.FAILED
    assert "bundle-3" in (run.error or "")


async def test_a_bundle_result_from_another_job_under_the_name_is_not_saved(harness, harbor_plan, jobs):
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all()
    await harness.cycle()
    await harness.cycle()
    bundle = jobs.created[-1]
    jobs.finish(bundle.name, "completed")
    key = (bundle.name, "agent-eval-results")
    ours = jobs.results[key]
    jobs.results[key] = ours.model_copy(update={"job": "job-someone-else", "artifact_url": "default/elsewhere"})
    await harness.cycle()
    assert not jobs.records and (await harness.run(run)).result_state is ResultState.PENDING
    jobs.results[key] = ours
    await harness.cycle()
    (record,) = jobs.records
    assert record.job_id == bundle.name and (await harness.run(run)).result_state is ResultState.READY


def tampered(request: CreateHelixJobRequest) -> CreateHelixJobRequest:
    """``request`` under its own name, but running another image: someone else's Job squatting the name."""
    platform_spec = request.platform_spec.model_copy(deep=True)
    executor = platform_spec.steps[0].executor
    assert isinstance(executor, CPUExecutionProvider)
    executor.container.image = "registry.invalid/evil@sha256:" + "e" * 64
    return request.model_copy(update={"platform_spec": platform_spec})


def chosen_output(request: CreateHelixJobRequest) -> CreateHelixJobRequest:
    """``request`` with its results sent to a fileset its creator chose: the same work, but not ours."""
    return request.model_copy(update={"output_location": "chosen-fileset"})


@pytest.mark.parametrize("squat", [tampered, chosen_output])
async def test_a_foreign_job_under_the_bundle_name_is_never_adopted(harness, harbor_plan, jobs, squat):
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all()
    await harness.cycle()
    await harness.cycle()
    bundle = jobs.created[-1]
    jobs.put(squat(bundle), "completed")
    jobs.finish(bundle.name, "completed")
    await harness.cycle()
    assert not jobs.records and (await harness.run(run)).result_state is ResultState.PENDING
    await harness.cycle(at=AFTER_FINALIZATION)
    assert bundle.name not in jobs.cancelled  # never cancelled either
    run = await harness.run(run)
    assert run.phase is TasksetRunPhase.COMPLETED and run.result_state is ResultState.FAILED


async def test_bundle_job_saved_without_its_step_is_replaced(harness, harbor_plan, jobs):
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all()
    await harness.cycle()
    await harness.cycle()
    first = f"{run.name}-bundle-1"
    jobs.stepless.add(first)
    jobs.jobs[first] = jobs.jobs[first].model_copy(update={"created_at": harness.clock.now})
    await harness.cycle()
    assert [r.name for r in jobs.created if "bundle" in r.name] == [first]  # may still be saving
    await harness.cycle(at=harness.clock.now + timedelta(seconds=60))
    assert [r.name for r in jobs.created if "bundle" in r.name] == [first, f"{run.name}-bundle-2"]


@pytest.fixture
def publishing(harbor_plan) -> TasksetRunPlan:
    intake = RunIntakePublication(
        experiment="swe-agent-tuning",
        experiment_id="exp-1",
        agent_name="o",
        dataset_name="default/debug",
        dataset_version="e" * 64,
    )
    return harbor_plan.model_copy(update={"intake": intake})


async def test_a_publishing_run_stamps_its_evaluation_once_at_the_end(harness, publishing, jobs, fake_evaluations):
    jobs.evaluations = fake_evaluations
    run = await harness.submit(publishing, name="run-a")
    await ensure_run_evaluation(fake_evaluations, run.workspace, run.name, harness.plans[run.name])
    await harness.cycle()
    jobs.finish_all()
    await harness.cycle()
    await harness.cycle()
    assert not fake_evaluations.patches  # task Jobs publish trials; only the run's end touches the Evaluation
    jobs.finish(f"{run.name}-bundle-1", "completed")
    done = harness.clock.now
    await harness.cycle()
    ((name, patch),) = fake_evaluations.patches
    assert name == run.name and patch.status == "completed" and patch.metadata is not None
    assert patch.metadata[RESULT_STATE_KEY] == "ready"
    assert float(patch.metadata["eval_duration_sec"]) == (done - run.accepted_at).total_seconds()
    assert float(patch.metadata[QUEUE_DURATION_KEY]) == (T0 - run.accepted_at).total_seconds()  # its first slot


async def test_a_publishing_run_that_never_started_stamps_its_whole_life_as_queued(
    harness, publishing, jobs, fake_evaluations
):
    jobs.evaluations = fake_evaluations
    run = await harness.submit(publishing, name="run-a")
    await ensure_run_evaluation(fake_evaluations, run.workspace, run.name, harness.plans[run.name])
    await harness.cycle(at=AFTER_EXECUTION)  # its queue timeout passed before any slot
    ((_, patch),) = fake_evaluations.patches
    assert patch.status == "expired" and patch.metadata is not None
    waited = (AFTER_EXECUTION - run.accepted_at).total_seconds()
    assert float(patch.metadata[QUEUE_DURATION_KEY]) == float(patch.metadata["eval_duration_sec"]) == waited


async def test_an_expired_publishing_run_stamps_expired_and_a_failed_stamp_never_blocks(
    harness, publishing, jobs, fake_evaluations
):
    jobs.evaluations = fake_evaluations
    run = await harness.submit(publishing, name="run-a")
    await ensure_run_evaluation(fake_evaluations, run.workspace, run.name, harness.plans[run.name])
    fake_evaluations.fail = {"patch"}
    await harness.cycle(at=AFTER_EXECUTION)
    assert (await harness.run(run)).phase is TasksetRunPhase.EXPIRED
    fake_evaluations.fail = set()
    other = await harness.submit(publishing, name="run-b")
    await ensure_run_evaluation(fake_evaluations, other.workspace, other.name, harness.plans[other.name])
    await harness.cycle(at=AFTER_EXECUTION)
    ((_, patch),) = fake_evaluations.patches
    assert patch.status == "expired" and patch.metadata is not None and patch.metadata[RESULT_STATE_KEY] == "none"


async def test_an_expired_publishing_run_with_a_partial_result_stamps_expired_and_ready(
    harness, publishing, jobs, fake_evaluations
):
    jobs.evaluations = fake_evaluations
    run = await stopped_with_one_finished(harness, publishing, jobs, "expired")
    await ensure_run_evaluation(fake_evaluations, run.workspace, run.name, harness.plans[run.name])
    jobs.finish(f"{run.name}-bundle-1", "completed")
    await harness.cycle()
    ((_, patch),) = fake_evaluations.patches
    assert patch.status == "expired" and patch.metadata is not None and patch.metadata[RESULT_STATE_KEY] == "ready"


# ---- caps and slot order --------------------------------------------------------------------------------


async def test_a_cancel_between_the_stamp_and_the_state_write_leaves_the_evaluation_matching_the_run(
    harness, store, publishing, jobs, fake_evaluations, monkeypatch
):
    """The cancel route's write lands after the pass stamps ``expired``: its ``set_state`` loses, and the next pass
    stamps again before its own write, so the last stamp matches the run. The members were already written
    ``expired``, so the run ends ``expired``: the expiry came first."""
    jobs.evaluations = fake_evaluations
    run = await harness.submit(publishing, name="run-a")
    await ensure_run_evaluation(fake_evaluations, run.workspace, run.name, harness.plans[run.name])
    stamp = fake_evaluations.patch

    async def cancel_after_the_stamp(workspace, name, body):
        await stamp(workspace, name, body)
        if len(fake_evaluations.patches) == 1:
            await store.request_cancel(workspace, name, now=harness.clock.now)

    monkeypatch.setattr(fake_evaluations, "patch", cancel_after_the_stamp)
    await harness.cycle(at=AFTER_EXECUTION)
    assert (await harness.run(run)).phase is TasksetRunPhase.ACCEPTED  # set_state lost to the cancel's write
    await harness.cycle()
    run = await harness.run(run)
    assert run.phase is TasksetRunPhase.EXPIRED and run.cancel_requested_at is not None
    # The refused write carried the final snapshot too; the one that won carries it with the phase.
    assert run.progress is not None and set(run.progress.members) == {MemberPhase.EXPIRED}
    assert [patch.status for _, patch in fake_evaluations.patches] == ["expired", "expired"]
    evaluation = fake_evaluations.evaluations[run.name]
    assert evaluation.status == run.phase.value and evaluation.metadata[RESULT_STATE_KEY] == run.result_state.value


async def test_the_operator_cap_takes_precedence_over_the_request(make_harness, harbor_plan, jobs):
    harness = make_harness(default_max_concurrent_task_jobs=2)
    asks_more = await harness.submit(sized(harbor_plan, 5, cap=4), name="run-a")
    asks_less = await harness.submit(sized(harbor_plan, 5, cap=1), name="run-b")
    await harness.cycle()
    assert len(jobs.active(asks_more.name)) == 2 and len(jobs.active(asks_less.name)) == 1
    await harness.cycle()
    assert len(jobs.created) == 3  # nothing more until a slot frees
    jobs.finish(task(asks_more, 0), "completed")
    await harness.cycle()
    assert len(jobs.active(asks_more.name)) == 2 and len(jobs.created) == 4


async def test_the_two_run_example(make_harness, harbor_plan, jobs):
    harness = make_harness(max_cluster_concurrent_jobs=50)
    a = await harness.submit(sized(harbor_plan, 45), name="run-a", creator="user:a")
    await harness.cycle()
    b = await harness.submit(sized(harbor_plan, 50), name="run-b", creator="user:b")
    await harness.cycle()
    assert len(jobs.active(a.name)) == 45 and len(jobs.active(b.name)) == 5
    for i in range(10):
        jobs.finish(task(a, i), "completed")
    report = await harness.cycle()
    assert len(jobs.active(b.name)) == 15 and report.used == 50 and report.queued == 35


async def test_creators_share_the_cluster_least_loaded_first(make_harness, harbor_plan, jobs):
    harness = make_harness(
        max_cluster_concurrent_jobs=50, max_concurrent_task_jobs_per_creator=30, default_max_concurrent_task_jobs=20
    )
    a = [await harness.submit(sized(harbor_plan, 113), name=f"run-a{i}", creator="user:a") for i in range(3)]
    await harness.cycle()
    assert [len(jobs.active(r.name)) for r in a] == [20, 10, 0]  # A's creator cap; 20 slots stay free
    b = [await harness.submit(sized(harbor_plan, 113), name=f"run-b{i}", creator="user:b") for i in range(2)]
    report = await harness.cycle()
    assert [len(jobs.active(r.name)) for r in b] == [20, 0]  # B holds the fewest: all 20 at once
    assert report.held_by_creator == {"user:a": 30, "user:b": 20}
    for i in range(10):  # 10 of A's run 1 finish
        jobs.finish(task(a[0], i), "completed")
    report = await harness.cycle()
    assert report.held_by_creator == {"user:a": 25, "user:b": 25}
    assert [len(jobs.active(r.name)) for r in (*a, *b)] == [15, 10, 0, 20, 5]


async def test_a_run_whose_jobs_client_wont_open_for_its_creates_doesnt_stop_the_others(
    make_harness, harbor_plan, jobs
):
    harness = make_harness()
    a = await harness.submit(sized(harbor_plan, 2), name="run-a", creator="user:a")
    b = await harness.submit(sized(harbor_plan, 2), name="run-b", creator="user:b")
    opens: dict[str, int] = {}
    real = harness.reconciler._jobs_for

    @asynccontextmanager
    async def failing_for_a_creates(workspace, run):
        if run is not None:
            opens[run.name] = opens.get(run.name, 0) + 1
            if (
                run.name == a.name and opens[a.name] == 2
            ):  # the settle phase's open worked; the grant phase's fails (no token)
                raise RuntimeError("token unavailable")
        async with real(workspace, run) as inner:
            yield inner

    harness.reconciler._jobs_for = failing_for_a_creates
    report = await harness.cycle()
    assert jobs.active(a.name) == [] and len(jobs.active(b.name)) == 2
    assert report.created == 2  # the cycle finished and reported
    await harness.cycle()
    assert len(jobs.active(a.name)) == 2


# ---- registration ---------------------------------------------------------------------------------------


async def test_a_create_timeout_ends_the_grants_and_keeps_its_slot_then_the_job_is_adopted(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 3), name="run-a")
    request = await harness.request(run, 0)

    def saved_then_timed_out():
        jobs.put(request, "created")  # Jobs saved it; the reply was lost
        raise timeout()

    jobs.script("create", saved_then_timed_out)
    report = await harness.cycle()
    assert jobs.creates == [task(run, 0)] and report.jobs_timeouts == 1  # the other two grants wait
    m0, m1, m2 = await harness.members(run)
    assert m0.phase is MemberPhase.IMAGE_READY and m0.task_job == task(run, 0)  # the intent holds the slot
    assert m1.task_job is None and m2.task_job is None
    assert report.used == 1 and report.queued == 2
    await harness.cycle()
    assert (await harness.members(run))[0].phase is MemberPhase.REGISTERED  # adopted, not created twice
    assert jobs.creates.count(task(run, 0)) == 1 and len(jobs.active(run.name)) == 3


async def test_every_registration_records_the_id_of_the_job_it_registered(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 3), name="run-a")
    second, third = await harness.request(run, 1), await harness.request(run, 2)

    def saved_then_timed_out():
        jobs.put(third, "created")
        raise timeout()

    # Task 0 is created (201); task 1's POST meets the Job an earlier POST saved (409, adopted); task 2's POST
    # times out after Jobs saved it, and the next cycle's read adopts it.
    jobs.script("create", None, lambda: jobs.put(second, "created"), saved_then_timed_out)
    await harness.cycle()
    await harness.cycle()
    members = await harness.members(run)
    assert [m.phase for m in members] == [MemberPhase.REGISTERED] * 3
    assert [m.job_id for m in members] == [jobs.jobs[task(run, i)].id for i in range(3)]


async def test_a_create_whose_job_was_not_saved_is_retried_after_the_grants(make_harness, harbor_plan, jobs):
    harness = make_harness(default_max_concurrent_task_jobs=1)
    run = await harness.submit(sized(harbor_plan, 2), name="run-a")
    jobs.script("create", timeout())
    await harness.cycle()
    assert (await harness.members(run))[0].task_job == task(run, 0)
    report = await harness.cycle()  # 404 → retried with no new slot (the run cap is 1: no grant)
    assert jobs.creates == [task(run, 0), task(run, 0)] and report.grants == []
    assert (await harness.phases(run)) == ["registered", "image_ready"]


async def test_a_delayed_commit_holds_its_slot_through_a_cancel_until_it_is_adopted_and_cancelled(
    harness, harbor_plan, jobs
):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    request = await harness.request(run, 0)
    jobs.script("create", timeout())  # the create times out at T0 + 30 s; Jobs saves it at T0 + 50 s
    await harness.cycle(at=T0)
    jobs.script("create", http_error(ConflictError, 409, "taken"))  # the retry meets the half-saved name
    await harness.cycle(at=T0 + timedelta(seconds=15))
    await harness.cancel(run, T0 + timedelta(seconds=40))
    report = await harness.cycle(at=T0 + timedelta(seconds=45))  # GET 404, within grace: held, not settled
    assert report.used == 1 and await harness.phases(run) == ["image_ready"]
    jobs.put(request, "created")  # saved at T0 + 50 s
    await harness.cycle(at=T0 + timedelta(seconds=60))
    assert jobs.cancelled == [task(run, 0)] and await harness.phases(run) == ["registered"]
    assert (await harness.run(run)).phase is not TasksetRunPhase.CANCELLED  # waits for the Job to end
    jobs.finish(task(run, 0), "cancelled")
    await harness.cycle()
    assert await harness.phases(run) == ["cancelled"]
    assert (await harness.run(run)).phase is TasksetRunPhase.CANCELLED


async def test_a_delayed_commit_with_a_refused_retry_keeps_its_slot_and_is_adopted(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    request = await harness.request(run, 0)
    jobs.script("create", timeout())
    await harness.cycle(at=T0)
    jobs.script("create", http_error(UnprocessableEntityError, 422, "profile gone"))
    report = await harness.cycle(at=T0 + timedelta(seconds=15))
    (member,) = await harness.members(run)
    assert member.phase is MemberPhase.IMAGE_READY and member.create_sent_at == T0  # restored, still held
    assert report.used == 1
    jobs.put(request, "created")
    await harness.cycle(at=T0 + timedelta(seconds=60))
    assert await harness.phases(run) == ["registered"]


async def test_a_refused_retry_fails_with_its_own_reason_past_grace(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    jobs.script("create", timeout())
    await harness.cycle(at=T0)
    jobs.script("create", *[http_error(PermissionDeniedError, 403, "no access")] * 100)
    await harness.cycle(at=T0 + GRACE - CYCLE)
    assert await harness.phases(run) == ["image_ready"]
    await harness.cycle(at=T0 + GRACE)
    (member,) = await harness.members(run)
    assert member.phase is MemberPhase.FAILED and member.error == "job_forbidden: no access"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (http_error(UnprocessableEntityError, 422, "bad spec"), "job_spec_invalid: bad spec"),
        (http_error(NotFoundError, 404, "no profile"), "job_spec_invalid: no profile"),
        (http_error(PermissionDeniedError, 403, "forbidden"), "job_forbidden: forbidden"),
    ],
)
async def test_a_refused_first_post_fails_at_once_and_releases_its_slot(make_harness, harbor_plan, jobs, error, reason):
    harness = make_harness(max_cluster_concurrent_jobs=1)
    run = await harness.submit(sized(harbor_plan, 2), name="run-a")
    jobs.script("create", error)
    report = await harness.cycle()
    (m0, m1) = await harness.members(run)
    assert m0.phase is MemberPhase.FAILED and m0.error == reason and report.used == 0
    await harness.cycle()
    assert (await harness.members(run))[1].phase is MemberPhase.REGISTERED  # the slot went to the next task


async def test_a_delayed_first_step_stays_pending_then_registers_and_stepless_past_grace_fails(
    harness, harbor_plan, jobs
):
    run = await harness.submit(sized(harbor_plan, 2), name="run-a")
    for i in (0, 1):
        jobs.put(await harness.request(run, i), "created")  # e.g. a create that timed out mid-save
        jobs.stepless.add(task(run, i))
    jobs.script("create", http_error(ConflictError, 409, "taken"), http_error(ConflictError, 409, "taken"))
    await harness.cycle(at=T0)
    assert await harness.phases(run) == ["image_ready", "image_ready"]  # 409, ours but stepless: pending
    jobs.stepless.discard(task(run, 0))
    await harness.cycle(at=T0 + CYCLE)
    assert await harness.phases(run) == ["registered", "image_ready"]
    await harness.cycle(at=T0 + GRACE)
    m1 = (await harness.members(run))[1]
    assert m1.phase is MemberPhase.FAILED and m1.error is not None and m1.error.startswith("job_name_conflict")


async def test_a_lost_name_fails_one_cycle_after_grace_and_releases_its_slot(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    jobs.script("create", timeout())
    await harness.cycle(at=T0)
    jobs.script("create", *[http_error(ConflictError, 409, "name taken")] * 100)  # every retry 409, every GET 404
    at = T0 + CYCLE
    while at < T0 + GRACE:
        await harness.cycle(at=at)
        (member,) = await harness.members(run)
        assert member.phase is MemberPhase.IMAGE_READY and member.create_sent_at == T0  # restored after each 409
        at += CYCLE
    report = await harness.cycle(at=at)
    (member,) = await harness.members(run)
    assert member.phase is MemberPhase.FAILED and member.error == "job_name_conflict: name taken"
    assert report.used == 0


async def test_a_409_whose_lookup_fails_keeps_the_earlier_creates_window(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    jobs.script("create", timeout())
    await harness.cycle(at=T0)  # the first create's outcome is unknown: its window opens at T0
    for at in (T0 + CYCLE, T0 + 2 * CYCLE):
        jobs.script("create", http_error(ConflictError, 409, "taken"))
        jobs.script("get", None, timeout())  # P3 reads 404; the lookup after the retry's 409 times out
        await harness.cycle(at=at)
        (member,) = await harness.members(run)
        # The 409 saved nothing: the window stays T0's, so the slot can't outlive create_grace.
        assert member.phase is MemberPhase.IMAGE_READY and member.create_sent_at == T0


async def test_a_first_post_409_with_no_job_is_retried_until_grace_keeping_jobs_detail(harness, harbor_plan, jobs):
    transient = await harness.submit(sized(harbor_plan, 1), name="run-a")
    persistent = await harness.submit(sized(harbor_plan, 1), name="run-b")
    missing = http_error(ConflictError, 409, "secret 'hf-token' not found")
    jobs.script("create", missing, missing, None, missing)  # run-a: 409, then succeeds; run-b: 409 forever
    await harness.cycle(at=T0)
    await harness.cycle(at=T0 + CYCLE)
    assert await harness.phases(transient) == ["registered"]
    jobs.script("create", *[missing] * 100)
    await harness.cycle(at=T0 + GRACE)
    (member,) = await harness.members(persistent)
    assert member.phase is MemberPhase.FAILED and member.error == "job_name_conflict: secret 'hf-token' not found"


async def test_a_foreign_job_under_an_intent_name_fails_the_member_and_is_never_cancelled(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    jobs.put(tampered(await harness.request(run, 0)), "active")
    await harness.cycle()
    (member,) = await harness.members(run)
    assert member.phase is MemberPhase.FAILED and (member.error or "").startswith("job_name_conflict")
    await harness.cycle(at=AFTER_FINALIZATION)
    assert not jobs.cancelled


async def test_grant_order_follows_creators_and_ends_at_an_ambiguous_create(make_harness, harbor_plan, jobs):
    harness = make_harness(max_cluster_concurrent_jobs=10)
    a = await harness.submit(sized(harbor_plan, 5), name="run-a", creator="user:a")
    b = await harness.submit(sized(harbor_plan, 5), name="run-b", creator="user:b")
    jobs.script("create", None, None, timeout())  # A, B, then A's second times out
    report = await harness.cycle()
    assert report.grants[:4] == ["run-a", "run-b", "run-a", "run-b"]
    assert jobs.creates == [task(a, 0), task(b, 0), task(a, 1)]
    assert report.held_by_creator == {"user:a": 2, "user:b": 1}
    assert await harness.phases(a) == ["registered", "image_ready", *["image_ready"] * 3]
    assert (await harness.members(a))[2].task_job is None


async def test_an_ambiguous_retry_does_not_stop_the_grants(make_harness, harbor_plan, jobs):
    harness = make_harness()
    old = await harness.submit(sized(harbor_plan, 1), name="run-a")
    jobs.script("create", timeout())
    await harness.cycle()
    new = await harness.submit(sized(harbor_plan, 2), name="run-b")
    jobs.script("create", None, None, http_error(InternalServerError, 503, "busy"))  # grants ok, the retry 503s
    await harness.cycle()
    assert await harness.phases(new) == ["registered", "registered"]
    assert await harness.phases(old) == ["image_ready"]


# ---- settling ---------------------------------------------------------------------------------------------


async def test_job_outcomes_settle_members_and_release_slots(make_harness, harbor_plan, jobs):
    harness = make_harness(max_cluster_concurrent_jobs=4)
    run = await harness.submit(sized(harbor_plan, 6), name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "error")
    jobs.finish(task(run, 1), "cancelled")  # an operator cancelled it
    jobs.finish(task(run, 2), "completed", result=False)
    del jobs.jobs[task(run, 3)]  # deleted after it ended
    report = await harness.cycle()
    assert [m.error for m in (await harness.members(run))[:4]] == [
        "job_failed",
        "job_cancelled",
        "no_result",
        "job_missing",
    ]
    assert report.created == 2 and len(jobs.active(run.name)) == 2


PUBLISHED = {"status": "completed", "evaluation_id": "eval-1", "trial_count": 2}


def published(jobs: FakeRunJobs, name: str, publication: Any = PUBLISHED) -> None:
    """Job ``name`` reports ``publication`` in its status details, as the dispatcher does before it ends."""
    jobs.jobs[name] = jobs.jobs[name].model_copy(update={"status_details": {"publication": publication}})


@pytest.mark.parametrize(
    ("stop", "status", "phase"),
    [
        (None, "completed", "succeeded"),
        (None, "error", "failed"),
        ("cancelled", "cancelled", "cancelled"),  # cancelled tasks may already have published (AC 9 issue 19)
        ("expired", "cancelled", "expired"),
    ],
)
async def test_a_settled_task_records_what_its_job_published(harness, harbor_plan, jobs, stop, status, phase):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    at = None
    if stop == "cancelled":
        await harness.cancel(run, BEFORE_DEADLINE)
        at = BEFORE_DEADLINE
    elif stop == "expired":
        at = AFTER_EXECUTION
    await harness.cycle(at=at)  # a stop cancels the Job; without one, nothing changes yet
    published(jobs, task(run, 0))
    jobs.finish(task(run, 0), status)
    await harness.cycle()
    (member,) = await harness.members(run)
    assert member.phase.value == phase
    assert member.publication is not None and member.publication.model_dump(exclude_defaults=True) == {
        "status": HelixJobStatus.COMPLETED,
        "evaluation_id": "eval-1",
        "trial_count": 2,
    }


@pytest.mark.parametrize("reported", [None, {"status": "completed"}], ids=["not reported", "invalid"])
async def test_a_publication_not_reported_or_unreadable_is_none_and_the_task_still_settles(
    harness, harbor_plan, jobs, reported
):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    if reported is not None:
        published(jobs, task(run, 0), reported)  # no evaluation_id: doesn't validate
    jobs.finish(task(run, 0), "completed")
    await harness.cycle()
    (member,) = await harness.members(run)
    assert member.phase is MemberPhase.SUCCEEDED and member.publication is None


async def test_a_task_settled_under_an_unreadable_plan_records_what_its_job_published(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    harness.plan_errors[run.name] = ValueError("invalid plan")
    published(jobs, task(run, 0))
    jobs.finish(task(run, 0), "completed")
    await harness.cycle()
    (member,) = await harness.members(run)
    assert member.phase is MemberPhase.FAILED and member.publication is not None
    assert member.publication.evaluation_id == "eval-1"


async def test_a_cycle_reads_each_runs_jobs_with_one_list(make_harness, harbor_plan, jobs):
    harness = make_harness(max_cluster_concurrent_jobs=15)
    runs = [await harness.submit(sized(harbor_plan, 5), name=f"run-{n}") for n in "abc"]
    await harness.cycle()
    jobs.finish(task(runs[0], 0), "completed")
    jobs.calls.clear()
    report = await harness.cycle()
    assert jobs.calls.count("list") == 3 and "get" not in jobs.calls
    assert report.jobs_reads == 4  # 3 lists and the completed Job's result
    assert (await harness.phases(runs[0]))[0] == "succeeded"


async def test_a_failed_list_reads_the_runs_jobs_one_at_a_time_until_every_one_answers(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 3), name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "completed")
    jobs.broken[task(run, 1)] = http_error(InternalServerError, 500)  # fails its list, then its own GET
    jobs.calls.clear()
    await harness.cycle()
    reads = [call for call in jobs.calls if call in ("list", "get")]
    assert reads == ["list", "get", "get", "get"]  # the same cycle reads them one at a time
    assert await harness.phases(run) == ["succeeded", "registered", "registered"]  # task 1 keeps its slot
    jobs.calls.clear()
    await harness.cycle()
    assert "list" not in jobs.calls  # task 1 still didn't answer: one at a time again
    del jobs.broken[task(run, 1)]
    await harness.cycle()  # every Job answers
    jobs.calls.clear()
    await harness.cycle()
    assert jobs.calls == ["list"]


async def test_a_list_skipped_by_another_runs_timeout_keeps_its_run_on_one_list(make_harness, harbor_plan, jobs):
    harness = make_harness(settle_concurrency=1)
    for name in ("run-a", "run-b"):
        await harness.submit(sized(harbor_plan, 1), name=name)
    await harness.cycle()
    jobs.script("list", timeout())  # the first run's list times out; the second run's is never sent
    jobs.calls.clear()
    await harness.cycle()
    assert jobs.calls.count("list") == 1
    jobs.calls.clear()
    await harness.cycle()
    # Only the run whose list timed out reads one at a time; the skipped run lists again.
    assert sorted(call for call in jobs.calls if call in ("list", "get")) == ["get", "list"]


async def test_the_guarded_list_sends_at_most_100_names_per_call_and_finds_every_job(harbor_plan, harbor_run, jobs):
    base = await task_job_request(harbor_plan, harbor_run, 0, harbor_plan.task_environments[0])
    requests = [base.model_copy(update={"name": f"run-a-task-{n}"}) for n in range(150)]
    for request in requests:
        jobs.put(request, "active")
    jobs.finish("run-a-task-0", "completed")
    # Jobs deletes an ended Job between the two calls: with offset pages, that would shift a running Job off both.
    jobs.script("list", None, lambda: jobs.jobs.pop("run-a-task-0"))
    listed = await GuardedRunJobs(jobs, JobsBreaker()).list_named([r.name for r in requests if r.name])
    assert jobs.calls == ["list", "list"]
    assert set(listed) == {f"run-a-task-{n}" for n in range(150)}  # task 0 was read before it was deleted


async def test_a_failing_second_chunk_fails_the_whole_list(jobs):
    names = [f"run-a-task-{n}" for n in range(150)]
    jobs.script("list", None, http_error(InternalServerError, 500))
    with pytest.raises(InternalServerError):
        await GuardedRunJobs(jobs, JobsBreaker()).list_named(names)


async def test_another_runs_timeout_while_a_chunk_is_in_flight_stops_the_next_chunk(jobs):
    breaker = JobsBreaker()
    jobs.script("list", breaker.trip)  # another run's read times out while chunk 1 is in flight
    with pytest.raises(JobsUnavailableError):
        await GuardedRunJobs(jobs, breaker).list_named([f"run-a-task-{n}" for n in range(150)])
    assert jobs.calls == ["list"]


async def test_a_jobs_timeout_in_phase_1_stops_its_reads_but_not_the_grants(make_harness, harbor_plan, jobs):
    harness = make_harness(max_cluster_concurrent_jobs=4)
    run = await harness.submit(sized(harbor_plan, 3), name="run-a")
    await harness.cycle()
    jobs.finish_all()
    later = await harness.submit(sized(harbor_plan, 1), name="run-b")
    jobs.script("list", timeout())
    jobs.calls.clear()
    report = await harness.cycle()
    # One list, then the cutoff; the grant phase bounds itself, so a hanging read doesn't stop the free slot's grant.
    assert jobs.calls == ["list", "create"] and report.jobs_timeouts == 1 and report.grant_skipped is None
    assert await harness.phases(run) == ["registered"] * 3  # members keep their state
    assert await harness.phases(later) == ["registered"]


async def test_a_hanging_read_doesnt_starve_another_runs_finished_tasks(harness, harbor_plan, jobs):
    a = await harness.submit(sized(harbor_plan, 3), name="run-a")
    b = await harness.submit(sized(harbor_plan, 3), name="run-b")
    await harness.cycle()
    jobs.finish(task(b, 0), "completed")
    jobs.finish(task(b, 2), "completed")
    jobs.broken[task(a, 2)] = timeout()  # every read of these two times out
    jobs.broken[task(b, 1)] = timeout()
    # A list another read's timeout skips doesn't demote its run; once b lists first, its own hanging list does.
    # From then on each run's reads resume just past the one that tripped the cutoff: 3 rotations of [a, b, stuck].
    for _ in range(9):
        await harness.cycle()
    assert await harness.phases(b) == ["succeeded", "registered", "succeeded"]
    assert await harness.phases(a) == ["registered"] * 3


async def test_a_job_that_took_an_ended_jobs_name_is_never_read_for_a_result_counted_or_cancelled(
    make_harness, harbor_plan, jobs
):
    harness = make_harness(max_cluster_concurrent_jobs=1)
    run = await harness.submit(sized(harbor_plan, 2), name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "error")
    jobs.replace(task(run, 0))  # ours ended and was deleted; a new Job runs the same work under its name
    jobs.finish(task(run, 0), "completed")  # ...and has a result
    jobs.calls.clear()
    report = await harness.cycle()
    m0, m1 = await harness.members(run)
    assert (m0.phase, m0.error, m0.bundle_ref) == (MemberPhase.FAILED, "job_missing", None)
    assert "result" not in jobs.calls[: jobs.calls.index("create")] and not jobs.cancelled
    assert m1.phase is MemberPhase.REGISTERED and report.used == 1  # the slot went to task 1, not the newcomer


async def test_a_result_saved_under_another_job_is_never_used(harness, harbor_plan, jobs):
    """The read matched our Job, but the name changed hands before its result was read."""
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "completed")

    def replaced_and_finished():
        jobs.replace(task(run, 0))
        jobs.finish(task(run, 0), "completed")

    jobs.script("result", replaced_and_finished)
    await harness.cycle()
    (member,) = await harness.members(run)
    assert member.phase is MemberPhase.FAILED and member.bundle_ref is None
    assert member.error == "no_result"  # the retained ID cannot read the replacement's result
    await harness.cycle()
    (member,) = await harness.members(run)
    assert (member.phase, member.error) == (MemberPhase.FAILED, "no_result")


async def test_spec_drift_keeps_registered_jobs_and_settles_them_by_their_end_state(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    name = task(run, 0)
    jobs.jobs[name] = jobs.jobs[name].model_copy(update={"spec": {"changed": True}})  # a redeploy's compiler
    jobs.finish(name, "completed")
    await harness.cycle()
    assert await harness.phases(run) == ["succeeded"]


# ---- stops ------------------------------------------------------------------------------------------------


async def test_the_deadline_expires_queued_tasks_at_once_and_running_ones_when_their_jobs_end(
    make_harness, harbor_plan, jobs
):
    harness = make_harness(max_cluster_concurrent_jobs=2)
    run = await harness.submit(sized(harbor_plan, 4), name="run-a")
    await harness.cycle()
    report = await harness.cycle(at=AFTER_EXECUTION)
    assert sorted(jobs.cancelled) == [task(run, 0), task(run, 1)]
    assert await harness.phases(run) == ["registered", "registered", "expired", "expired"]
    assert report.used == 2 and report.created == 0  # slots held until the Jobs end
    await harness.cycle()
    assert jobs.cancelled.count(task(run, 0)) == 1  # already cancelling: not cancelled again
    jobs.finish(task(run, 0), "cancelled")
    jobs.finish(task(run, 1), "completed")  # finished just before the deadline
    await harness.cycle()
    assert await harness.phases(run) == ["expired", "succeeded", "expired", "expired"]
    # The task that finished is bundled: a partial result over it, and the run stays expired.
    bundle = jobs.created[-1]
    assert bundle.name == f"{run.name}-bundle-1"
    assert [a.task_index for a in TasksetBundleSpec.model_validate(bundle.spec).accepted] == [1]
    jobs.finish(bundle.name, "completed")
    await harness.cycle()
    (record,) = jobs.records
    assert record.name == run.name and record.job_id == bundle.name
    run = await harness.run(run)
    assert run.phase is TasksetRunPhase.EXPIRED and run.result_state is ResultState.READY
    assert run.error == (
        "3 of 4 tasks expired at the execution deadline, 2 of them still queued; the result covers 1 of 4 tasks"
    )


# ---- partial results of a stopped run --------------------------------------------------------------------


async def stopped_with_one_finished(harness, harbor_plan, jobs, stop: str) -> TasksetRunEntity:
    """A 2-task run: task 1 completed, then ``stop`` ("expired" or "cancelled"); its bundle Job is created."""
    run = await harness.submit(sized(harbor_plan, 2), name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 1), "completed")
    if stop == "cancelled":
        await harness.cancel(run, BEFORE_DEADLINE)
        await harness.cycle(at=BEFORE_DEADLINE)
    else:
        await harness.cycle(at=AFTER_EXECUTION)
    jobs.finish(task(run, 0), "cancelled")
    await harness.cycle()  # every member settled: the bundle Job is created
    assert await harness.phases(run) == [stop, "succeeded"]
    assert jobs.created[-1].name == f"{run.name}-bundle-1"
    return run


STOP_ERRORS = {
    "expired": "1 of 2 tasks expired at the execution deadline; the result covers 1 of 2 tasks",
    "cancelled": "1 of 2 tasks cancelled; the result covers 1 of 2 tasks",
}


@pytest.mark.parametrize("stop", ["expired", "cancelled"])
async def test_a_stopped_run_keeps_its_phase_and_a_result_over_the_tasks_that_finished(
    harness, harbor_plan, jobs, stop
):
    run = await stopped_with_one_finished(harness, harbor_plan, jobs, stop)
    assert (await harness.run(run)).phase is TasksetRunPhase.RUNNING  # open while it bundles
    jobs.finish(f"{run.name}-bundle-1", "completed")
    await harness.cycle()
    stored = await harness.run(run)
    assert (stored.phase.value, stored.result_state) == (stop, ResultState.READY)
    assert stored.error == STOP_ERRORS[stop]


async def test_a_stopped_run_with_no_finished_task_has_no_result(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    await harness.cycle(at=AFTER_EXECUTION)
    jobs.finish(task(run, 0), "cancelled")
    await harness.cycle()
    stored = await harness.run(run)
    assert (stored.phase, stored.result_state) == (TasksetRunPhase.EXPIRED, ResultState.NONE)
    assert stored.error == "1 of 1 tasks expired at the execution deadline"
    assert not any(r.name.startswith(f"{run.name}-bundle") for r in jobs.created)


async def test_a_stopped_runs_failed_bundles_fail_its_result_and_keep_its_stop(harness, harbor_plan, jobs):
    run = await stopped_with_one_finished(harness, harbor_plan, jobs, "expired")
    for attempt in (1, 2, 3):
        jobs.finish(f"{run.name}-bundle-{attempt}", "error")
        await harness.cycle()
    stored = await harness.run(run)
    assert (stored.phase, stored.result_state) == (TasksetRunPhase.EXPIRED, ResultState.FAILED)
    assert stored.error == f"{STOP_ERRORS['expired']}; bundle Job {run.name}-bundle-3 ended error"


async def test_a_stopped_run_past_its_finalization_deadline_fails_its_result_and_keeps_its_stop(
    harness, harbor_plan, jobs
):
    run = await stopped_with_one_finished(harness, harbor_plan, jobs, "expired")
    await harness.cycle(at=AFTER_FINALIZATION)
    stored = await harness.run(run)
    assert (stored.phase, stored.result_state) == (TasksetRunPhase.EXPIRED, ResultState.FAILED)
    assert stored.error == f"{STOP_ERRORS['expired']}; finalization deadline passed before the result was saved"
    assert f"{run.name}-bundle-1" in jobs.cancelled


@pytest.mark.parametrize("stop", ["expired", "cancelled"])
@pytest.mark.parametrize("retry_after_the_deadline", [False, True])
async def test_a_saved_result_whose_terminal_write_failed_keeps_the_stop(
    harness, harbor_plan, jobs, monkeypatch, stop, retry_after_the_deadline
):
    """The record is saved, then the run's write fails; the next pass ends the run with the stop, ready, its error.

    Before the finalization deadline the record's create conflicts and is adopted; after it, ``_miss_finalization``
    finds it. Both write the same phase and error as the first attempt.
    """
    run = await stopped_with_one_finished(harness, harbor_plan, jobs, stop)
    jobs.finish(f"{run.name}-bundle-1", "completed")
    real = harness.store.set_state

    async def lost(*args, **kwargs):
        raise RuntimeError("the run's write failed")

    monkeypatch.setattr(harness.store, "set_state", lost)
    await harness.cycle()
    assert len(jobs.records) == 1 and (await harness.run(run)).result_state is ResultState.PENDING
    monkeypatch.setattr(harness.store, "set_state", real)
    await harness.cycle(at=AFTER_FINALIZATION if retry_after_the_deadline else None)
    stored = await harness.run(run)
    assert (stored.phase.value, stored.result_state, stored.error) == (stop, ResultState.READY, STOP_ERRORS[stop])
    assert len(jobs.records) == 1


async def test_an_error_while_cancelling_is_cancelled_and_past_the_deadline_stays_failed(harness, harbor_plan, jobs):
    cancelled = await harness.submit(sized(harbor_plan, 1), name="run-a")
    expired = await harness.submit(sized(harbor_plan, 1), name="run-b")
    await harness.cycle()
    await harness.cancel(cancelled, BEFORE_DEADLINE)
    await harness.cycle(at=AFTER_EXECUTION)
    jobs.finish_all("error")
    await harness.cycle()
    assert await harness.phases(cancelled) == ["cancelled"] and await harness.phases(expired) == ["failed"]
    assert (await harness.run(cancelled)).phase is TasksetRunPhase.CANCELLED
    assert (await harness.run(expired)).phase is TasksetRunPhase.FAILED


async def test_a_stop_cancels_only_jobs_this_pass_read_as_its_own(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 3), name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "error")
    jobs.replace(task(run, 0))  # a new Job under task 0's name, running
    jobs.broken[task(run, 1)] = http_error(InternalServerError, 500)  # task 1's Job can't be read this pass
    await harness.cancel(run, BEFORE_DEADLINE)
    await harness.cycle(at=BEFORE_DEADLINE)
    assert jobs.cancelled == [task(run, 2)]  # never the newcomer, nor a Job this pass didn't read
    m0, m1, _ = await harness.members(run)
    assert (m0.phase, m0.error) == (MemberPhase.CANCELLED, "job_missing") and m1.phase is MemberPhase.REGISTERED
    del jobs.broken[task(run, 1)]
    await harness.cycle()
    assert sorted(jobs.cancelled) == [task(run, 1), task(run, 2)]
    assert jobs.jobs[task(run, 0)].status is HelixJobStatus.ACTIVE


async def test_a_cancel_after_every_member_settled_still_finalizes(harness, harbor_plan, jobs):
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all()
    await harness.cycle()
    await harness.cancel(run, harness.clock.now)
    await harness.cycle()
    jobs.finish(f"{run.name}-bundle-1", "completed")
    await harness.cycle()
    run = await harness.run(run)
    assert run.phase is TasksetRunPhase.COMPLETED and run.cancel_requested_at is not None
    assert f"{run.name}-bundle-1" not in jobs.cancelled


async def test_a_stop_that_crashed_before_the_runs_write_keeps_its_outcome(harness, harbor_plan, jobs, monkeypatch):
    run = await harness.submit(sized(harbor_plan, 2), name="run-a")
    late = await harness.submit(harbor_plan, name="run-b")
    await harness.cycle()
    jobs.finish(task(late, 0), "completed")
    jobs.finish(task(late, 1), "completed")
    await harness.cycle()  # late: every member settled
    await harness.cancel(run, BEFORE_DEADLINE)
    await harness.cancel(late, BEFORE_DEADLINE)
    await harness.cycle()
    jobs.finish_all("cancelled")
    real = harness.store.set_state

    async def lost(*args, **kwargs):
        raise RuntimeError("entity store unavailable")

    monkeypatch.setattr(harness.store, "set_state", lost)
    await harness.cycle()
    assert await harness.phases(run) == ["cancelled", "cancelled"]
    monkeypatch.setattr(harness.store, "set_state", real)
    await harness.cycle()
    assert (await harness.run(run)).phase is TasksetRunPhase.CANCELLED
    assert (await harness.run(late)).phase is TasksetRunPhase.RUNNING  # a late cancel finalizes (bundling)


async def test_stop_settles_an_intent_with_no_job_only_past_grace(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    jobs.script("create", timeout())
    await harness.cycle(at=T0)
    await harness.cancel(run, T0)
    await harness.cycle(at=T0 + CYCLE)
    assert await harness.phases(run) == ["image_ready"]  # 404 within grace: may still be saving
    assert jobs.creates == [task(run, 0)]  # a stopping run gets no retry
    await harness.cycle(at=T0 + GRACE)
    assert await harness.phases(run) == ["cancelled"] and not jobs.cancelled
    assert (await harness.run(run)).phase is TasksetRunPhase.CANCELLED


async def test_a_job_refusing_to_cancel_is_settled_at_the_finalization_deadline_and_stays_counted(
    make_harness, harbor_plan, jobs
):
    harness = make_harness(max_cluster_concurrent_jobs=1)
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    jobs.script("cancel", *[http_error(ConflictError, 409, "rerun")] * 100)
    await harness.cycle(at=AFTER_EXECUTION)
    assert await harness.phases(run) == ["registered"]
    await harness.cycle(at=AFTER_FINALIZATION)
    assert await harness.phases(run) == ["expired"]
    assert (await harness.run(run)).phase is TasksetRunPhase.EXPIRED
    later = await harness.submit(sized(harbor_plan, 1), name="run-b", accepted_at=AFTER_FINALIZATION)
    report = await harness.cycle()
    assert report.used == 1 and report.created == 0  # the stuck Job still holds the only slot
    jobs.finish(task(run, 0), "completed")
    report = await harness.cycle()
    assert report.created == 1 and not harness.reconciler.stuck and await harness.phases(later) == ["registered"]


async def test_a_jobs_outage_spanning_the_finalization_deadline_still_ends_every_run(harness, harbor_plan, jobs):
    bundling = await harness.submit(sized(harbor_plan, 1), name="run-a")
    running = await harness.submit(sized(harbor_plan, 1), name="run-b")
    await harness.cycle()
    jobs.finish(task(bundling, 0), "completed")
    await harness.cycle()
    await harness.cycle()  # run-a's bundle Job created
    jobs.script("get", *[timeout()] * 100)
    jobs.script("cancel", *[timeout()] * 100)
    await harness.cycle(at=AFTER_FINALIZATION)
    await harness.cycle()
    bundling, running = await harness.run(bundling), await harness.run(running)
    assert (bundling.phase, bundling.result_state) == (TasksetRunPhase.COMPLETED, ResultState.FAILED)
    assert running.phase is TasksetRunPhase.EXPIRED and await harness.phases(running) == ["expired"]
    assert set(harness.reconciler.stuck) == {("default", task(running, 0))}


async def test_finished_tasks_are_bundled_after_the_execution_deadline(harness, harbor_plan, jobs):
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all()
    await harness.cycle(at=AFTER_EXECUTION)
    await harness.cycle()
    assert not jobs.cancelled and any(r.name == f"{run.name}-bundle-1" for r in jobs.created)
    assert (await harness.run(run)).phase is TasksetRunPhase.RUNNING


# ---- the execution clock -------------------------------------------------------------------------------


async def test_the_first_grant_starts_the_clock_and_later_grants_keep_it(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 2, cap=1), name="run-a")
    assert run.started_at is None and run.execution_deadline_at == run.accepted_at + timedelta(hours=1)
    started = T0 + timedelta(minutes=20)  # queued until now: none of it comes out of the budget
    await harness.cycle(at=started)
    stored = await harness.run(run)
    assert stored.phase is TasksetRunPhase.RUNNING and stored.started_at == started
    assert stored.execution_deadline_at == started + timedelta(seconds=stored.timeout_seconds)
    assert stored.finalization_deadline_at == stored.execution_deadline_at + timedelta(hours=1)  # submit's grace
    assert jobs.created == [await harness.request(stored, 0)]  # the Job carries the started deadline
    jobs.finish(task(run, 0), "completed")
    await harness.cycle()
    await harness.cycle()
    later = await harness.run(run)
    assert jobs.created[1] == await harness.request(later, 1)
    assert (later.started_at, later.execution_deadline_at) == (started, stored.execution_deadline_at)


async def test_the_queue_timeout_expires_a_run_that_never_started(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 2), name="run-a")  # its queue timeout ends at 13:00
    await harness.cycle(at=AFTER_EXECUTION)
    stored = await harness.run(run)
    assert not jobs.created and await harness.phases(run) == ["expired", "expired"]
    assert stored.phase is TasksetRunPhase.EXPIRED and stored.result_state is ResultState.NONE
    assert stored.started_at is None
    assert stored.error == "no task started within the queue timeout (1 h)"


async def test_a_failed_start_write_creates_nothing_and_the_next_cycle_starts_the_run(
    harness, harbor_plan, jobs, monkeypatch
):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    real = harness.store.start

    async def crash(*args, **kwargs):
        raise RuntimeError("crashed")

    monkeypatch.setattr(harness.store, "start", crash)
    await harness.cycle()
    assert not jobs.created and [m.task_job for m in await harness.members(run)] == [None]
    assert (await harness.run(run)).phase is TasksetRunPhase.ACCEPTED
    monkeypatch.setattr(harness.store, "start", real)
    await harness.cycle()
    stored = await harness.run(run)
    assert stored.started_at == T0 + CYCLE and jobs.created == [await harness.request(stored, 0)]


async def test_a_start_whose_reply_was_lost_is_never_written_again(harness, harbor_plan, jobs, monkeypatch):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    real = harness.store.start
    starts = []

    async def commit_then_lose_the_reply(run, **kwargs):
        starts.append(run.name)
        await real(run, **kwargs)
        raise httpx.ReadTimeout("reply lost")

    monkeypatch.setattr(harness.store, "start", commit_then_lose_the_reply)
    await harness.cycle()
    assert not jobs.created
    committed = await harness.run(run)
    assert committed.started_at == T0
    await harness.cycle()
    stored = await harness.run(run)
    assert starts == [run.name]  # the next cycle read started_at: no second start
    assert (stored.started_at, stored.execution_deadline_at) == (T0, committed.execution_deadline_at)
    assert jobs.created == [await harness.request(stored, 0)]


async def test_a_crash_after_the_start_creates_the_job_with_the_same_deadline(harness, harbor_plan, jobs, monkeypatch):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")

    async def crash(*args, **kwargs):
        raise RuntimeError("crashed")

    monkeypatch.setattr(controller_module, "register_member", crash)
    await harness.cycle()
    started = await harness.run(run)
    assert started.phase is TasksetRunPhase.RUNNING and await harness.phases(run) == ["image_ready"]
    monkeypatch.undo()
    await harness.cycle()
    stored = await harness.run(run)
    assert stored.execution_deadline_at == started.execution_deadline_at
    assert jobs.created == [await harness.request(stored, 0)]


async def test_a_start_write_slower_than_the_budget_sends_no_job(harness, harbor_plan, jobs, monkeypatch):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a", timeout_seconds=5)
    real = harness.store.start

    async def slow(run, **kwargs):
        written = await real(run, **kwargs)
        harness.clock.now += timedelta(seconds=10)  # the write outlasts the 5 s budget it just started
        return written

    monkeypatch.setattr(harness.store, "start", slow)
    await harness.cycle()
    assert not jobs.created and [m.task_job for m in await harness.members(run)] == [None]
    await harness.cycle()
    stored = await harness.run(run)
    assert stored.phase is TasksetRunPhase.EXPIRED
    assert stored.error == "1 of 1 tasks expired at the execution deadline, 1 of them still queued"


# ---- 20 open runs: runs settle concurrently, the grant phase spends one create budget ------------------------

CONFLICT = http_error(ConflictError, 409, "scripted conflict")  # with no Job under the name: the create stays pending


async def pending_intents(harness: Harness, run: TasksetRunEntity, jobs: FakeRunJobs, count: int) -> None:
    """``count`` create intents of ``run`` whose Job isn't there: each create answered 409, then GET 404."""
    jobs.script("create", *[CONFLICT] * count)
    await harness.cycle()
    assert [m.phase for m in await harness.members(run)][:count] == [MemberPhase.IMAGE_READY] * count
    assert all(m.task_job for m in (await harness.members(run))[:count])


def budget(harness: Harness, creates: int, **caps: Any) -> None:
    harness.reconciler.config = config(max_creates_per_cycle=creates, **caps)


async def test_settle_phase_settles_up_to_settle_concurrency_runs_at_once(make_harness, harbor_plan, jobs):
    harness = make_harness(settle_concurrency=4)
    for n in range(20):
        await harness.submit(sized(harbor_plan, 1), name=f"run-{n:02}")
    settle = harness.reconciler._settle
    running, most = 0, 0

    async def counted(run, now, breaker, layer_breaker):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.001)  # every run's records take a moment, as over HTTP
        try:
            return await settle(run, now, breaker, layer_breaker)
        finally:
            running -= 1

    harness.reconciler._settle = counted
    report = await harness.cycle()
    assert most == 4 and report.open_runs == 20 and report.created == 20


async def test_one_runs_hanging_list_never_starves_the_others_finished_jobs(make_harness, harbor_plan, jobs):
    harness = make_harness(settle_concurrency=8)
    runs = [await harness.submit(sized(harbor_plan, 1), name=f"run-{n:02}") for n in range(20)]
    await harness.cycle()
    bad, others = runs[0], runs[1:]
    jobs.broken[task(bad, 0)] = timeout()  # every read of its Job times out: its list, then its own GET
    for run in others:
        jobs.finish(task(run, 0), "completed")
    for _ in range(21):  # one full rotation of 20 runs and the stuck-Job reads
        await harness.cycle()
    assert [await harness.phases(run) for run in others] == [["succeeded"]] * len(others)
    assert await harness.phases(bad) == ["registered"]


async def test_workers_take_runs_in_a_rotation_that_moves_by_one_each_cycle(make_harness, harbor_plan, jobs):
    harness = make_harness(settle_concurrency=1)
    runs = [await harness.submit(sized(harbor_plan, 1), name=f"run-{n}") for n in range(3)]
    taken: list[list[str]] = []
    settle, refresh = harness.reconciler._settle, harness.reconciler._refresh_stuck

    async def recorded(run, now, breaker, layer_breaker):
        taken[-1].append(run.name)
        return await settle(run, now, breaker, layer_breaker)

    async def recorded_refresh(breaker):
        taken[-1].append("stuck")
        await refresh(breaker)

    harness.reconciler._settle = recorded
    harness.reconciler._refresh_stuck = recorded_refresh
    for _ in range(4):
        taken.append([])
        await harness.cycle()
    r0, r1, r2 = (run.name for run in runs)
    # [*runs, the stuck-Job reads] starting one later each cycle: no run, and not the stuck reads, always goes first.
    assert taken == [[r1, r2, "stuck", r0], [r2, "stuck", r0, r1], ["stuck", r0, r1, r2], [r0, r1, r2, "stuck"]]


async def test_a_shutdown_while_the_first_runs_settle_starts_no_other_run(entity_store, store, jobs, harbor_plan):
    stopping = False
    harness = Harness(entity_store, store, jobs, config(settle_concurrency=2))
    harness.reconciler._stop_requested = lambda: stopping
    for n in range(5):
        await harness.submit(sized(harbor_plan, 1), name=f"run-{n}")
    settle = harness.reconciler._settle
    started: list[str] = []

    async def stopped_midway(run, now, breaker, layer_breaker):
        nonlocal stopping
        started.append(run.name)
        await asyncio.sleep(0)  # let the second worker take its run
        stopping = True  # the controller is told to stop while the first two runs settle
        await asyncio.sleep(0.001)
        return await settle(run, now, breaker, layer_breaker)

    harness.reconciler._settle = stopped_midway  # ty: ignore[invalid-assignment]
    report = await harness.cycle()
    assert len(started) == 2 and report.created == 0 and not jobs.created


async def test_a_stuck_entry_put_back_while_the_refresh_reads_it_is_kept(harness, harbor_plan, harbor_run, jobs):
    request = await task_job_request(harbor_plan, harbor_run, 0, harbor_plan.task_environments[0])
    job = jobs.put(request, "active")
    jobs.finish(job.name, "cancelled")
    key = ("default", job.name)
    old = StuckJob("default", job.name, "user:alice", job_id=job.id)
    new = StuckJob("default", job.name, "user:alice", sent_at=T0)  # a force settle re-adds the name meanwhile
    harness.reconciler.stuck[key] = old
    jobs.script("get", lambda: harness.reconciler.stuck.__setitem__(key, new))
    await harness.reconciler._refresh_stuck(JobsBreaker())
    assert harness.reconciler.stuck[key] is new


async def test_a_cycle_makes_at_most_its_budget_of_grants_alternating_creators(make_harness, harbor_plan, jobs):
    harness = make_harness(max_cluster_concurrent_jobs=25, max_creates_per_cycle=10)
    for n, creator in enumerate(["user:a", "user:b", "user:c", "user:d"]):
        await harness.submit(sized(harbor_plan, 7), name=f"run-{n}", creator=creator)
    created = []
    for _ in range(4):
        created.append((await harness.cycle()).created)
    assert created == [10, 10, 5, 0]
    first = [job.name.rsplit("-task-", 1)[0] for job in jobs.created[:4]]
    assert first == ["run-0", "run-1", "run-2", "run-3"]  # one per creator, then round again


async def test_retries_rotate_so_every_pending_create_is_tried_within_three_cycles(make_harness, harbor_plan, jobs):
    harness = make_harness(max_cluster_concurrent_jobs=25)
    run = await harness.submit(sized(harbor_plan, 25), name="run-a")
    await pending_intents(harness, run, jobs, 25)  # nothing left to grant
    budget(harness, 10, max_cluster_concurrent_jobs=25)
    tried: list[list[str]] = []
    for _ in range(3):
        before = len(jobs.creates)
        jobs.script("create", *[CONFLICT] * 10)
        await harness.cycle()
        tried.append(jobs.creates[before:])
    assert [len(names) for names in tried] == [10, 10, 10]
    assert {name for names in tried for name in names} == {task(run, n) for n in range(25)}
    assert all(m.task_job and m.phase is MemberPhase.IMAGE_READY for m in await harness.members(run))


@pytest.mark.parametrize(("pending", "queued", "grants", "retries"), [(3, 40, 7, 3), (25, 25, 5, 5), (25, 4, 4, 6)])
async def test_retries_get_up_to_half_the_budget_and_whatever_grants_leave(
    make_harness, harbor_plan, jobs, pending, queued, grants, retries
):
    harness = make_harness(max_cluster_concurrent_jobs=200)
    old = await harness.submit(sized(harbor_plan, pending), name="run-a")
    await pending_intents(harness, old, jobs, pending)
    new = await harness.submit(sized(harbor_plan, queued), name="run-b", creator="user:bob")
    budget(harness, 10, max_cluster_concurrent_jobs=200)
    before = len(jobs.creates)
    jobs.script("create", *[None] * grants, *[CONFLICT] * retries)  # grants are made first, then retries
    report = await harness.cycle()
    names = jobs.creates[before:]
    assert [name.startswith(new.name) for name in names] == [True] * grants + [False] * retries
    assert report.created == grants


async def test_an_ambiguous_retry_still_moves_the_rotation_on(make_harness, harbor_plan, jobs):
    harness = make_harness(max_cluster_concurrent_jobs=10)
    run = await harness.submit(sized(harbor_plan, 3), name="run-a")
    await pending_intents(harness, run, jobs, 3)
    budget(harness, 10, max_cluster_concurrent_jobs=10)
    tried = []
    for _ in range(3):
        before = len(jobs.creates)
        jobs.script("create", timeout())  # every retry times out: it ends its drain after one attempt
        report = await harness.cycle()
        tried += jobs.creates[before:]
        assert report.jobs_timeouts == 1
    assert sorted(tried) == [task(run, n) for n in range(3)]  # each once, not the first three times


async def test_both_drains_end_at_their_own_timeout_within_the_budget(make_harness, harbor_plan, jobs):
    harness = make_harness(max_cluster_concurrent_jobs=10)
    old = await harness.submit(sized(harbor_plan, 2), name="run-a")
    await pending_intents(harness, old, jobs, 2)
    await harness.submit(sized(harbor_plan, 3), name="run-b", creator="user:bob")
    budget(harness, 10, max_cluster_concurrent_jobs=10)
    before = len(jobs.creates)
    jobs.script("create", timeout(), timeout())  # the first grant, then the first retry
    report = await harness.cycle()
    assert len(jobs.creates) - before == 2 and report.jobs_timeouts == 2 and report.created == 0


# ---- unreadable plans and isolation ---------------------------------------------------------------------


async def test_an_unreadable_plan_with_no_jobs_fails_in_one_pass_without_a_jobs_call(harness, harbor_plan, jobs):
    run = await harness.submit(harbor_plan, name="run-a")
    harness.plan_errors[run.name] = PlanDigestMismatchError("ref", "a", "b")
    await harness.cycle()
    run = await harness.run(run)
    assert run.phase is TasksetRunPhase.FAILED and run.error is not None and run.error.startswith("plan_unreadable")
    assert not jobs.calls


async def test_an_unreadable_plan_cancels_registered_jobs_and_never_an_intent(make_harness, harbor_plan, jobs):
    harness = make_harness(max_cluster_concurrent_jobs=3)
    run = await harness.submit(sized(harbor_plan, 4), name="run-a")
    jobs.script("create", None, None, timeout())
    await harness.cycle(at=T0)  # task 0, 1 registered; task 2 an intent; task 3 queued
    harness.plan_errors[run.name] = ValueError("invalid plan")
    report = await harness.cycle()
    assert sorted(jobs.cancelled) == [task(run, 0), task(run, 1)]
    assert await harness.phases(run) == ["registered", "registered", "failed", "failed"]
    assert report.used == 3  # two Jobs held by their members, the intent by the stuck set
    jobs.finish_all("cancelled")
    report = await harness.cycle()
    assert (await harness.run(run)).phase is TasksetRunPhase.FAILED
    assert report.used == 1  # the intent's entry, until create_grace proves no Job is coming
    await harness.cycle(at=T0 + GRACE)
    assert not harness.reconciler.stuck


async def test_an_unreadable_plan_never_cancels_or_counts_a_job_that_took_a_members_name(
    make_harness, harbor_plan, jobs
):
    harness = make_harness(max_cluster_concurrent_jobs=2)
    run = await harness.submit(sized(harbor_plan, 2), name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "error")
    jobs.replace(task(run, 0))
    harness.plan_errors[run.name] = ValueError("invalid plan")
    report = await harness.cycle()
    assert jobs.cancelled == [task(run, 1)]
    m0, m1 = await harness.members(run)
    assert m0.phase is MemberPhase.FAILED and m0.error == "plan_unreadable: invalid plan; job_missing"
    assert m1.phase is MemberPhase.REGISTERED and report.used == 1
    # Task 1's Job doesn't end by the finalization deadline: settled anyway, and counted until it ends...
    report = await harness.cycle(at=AFTER_FINALIZATION)
    assert await harness.phases(run) == ["failed", "expired"]
    assert (await harness.run(run)).phase is TasksetRunPhase.EXPIRED
    assert report.used == 1 and set(harness.reconciler.stuck) == {("default", task(run, 1))}
    # ...or until another Job shows under its name: then ours ended, and the newcomer is never counted.
    jobs.finish(task(run, 1), "cancelled")
    jobs.replace(task(run, 1))
    report = await harness.cycle()
    assert not harness.reconciler.stuck and report.used == 0
    assert jobs.cancelled == [task(run, 1)]


async def test_a_files_outage_never_fails_a_run_until_its_finalization_deadline(harness, harbor_plan, jobs):
    run = await harness.submit(harbor_plan, name="run-a")
    other = await harness.submit(harbor_plan, name="run-b")
    await harness.cycle()
    harness.plan_errors[run.name] = http_error(InternalServerError, 500, "files down")
    report = await harness.cycle()
    assert report.used == 4 and (await harness.run(run)).phase is TasksetRunPhase.RUNNING
    jobs.finish_all("completed", prefix=other.name)
    jobs.finish_all("cancelled", prefix=run.name)
    await harness.cycle(at=AFTER_FINALIZATION)
    run = await harness.run(run)
    assert run.phase is TasksetRunPhase.EXPIRED and (run.error or "").startswith("plan_unreadable")
    gone = await harness.submit(harbor_plan, name="run-c", accepted_at=AFTER_FINALIZATION)
    harness.plan_errors[gone.name] = http_error(NotFoundError, 404, "plan gone")
    await harness.cycle()
    assert (await harness.run(gone)).phase is TasksetRunPhase.FAILED  # a Files 404: unreadable at once


async def test_a_409_on_one_runs_start_skips_only_its_grants(harness, harbor_plan, jobs, monkeypatch):
    first = await harness.submit(sized(harbor_plan, 2), name="run-a")
    second = await harness.submit(sized(harbor_plan, 2), name="run-b")
    real = harness.store.start

    async def lose_first(run, **kwargs):
        if run.name == first.name:
            raise NemoEntityConflictError("a cancel landed")
        return await real(run, **kwargs)

    monkeypatch.setattr(harness.store, "start", lose_first)
    report = await harness.cycle()
    # The start comes before the first intent, so the run that lost it has no Job at all.
    assert not jobs.active(first.name) and len(jobs.active(second.name)) == 2
    assert report.created == 2
    assert (await harness.run(first)).started_at is None


async def test_a_member_listing_failure_skips_phase_2(harness, harbor_plan, jobs, monkeypatch):
    run = await harness.submit(harbor_plan, name="run-a")
    other = await harness.submit(harbor_plan, name="run-b")
    real = harness.store.list_all_members

    async def broken(r):
        if r.name == run.name:
            raise RuntimeError("entity store")
        return await real(r)

    monkeypatch.setattr(harness.store, "list_all_members", broken)
    report = await harness.cycle()
    assert report.grant_skipped and not jobs.created
    assert len(await real(await harness.run(other))) == 2  # the settle phase still settled the other run


# ---- the real Jobs adapter ------------------------------------------------------------------------------

JOBS_PATH = "/apis/jobs/v2/workspaces/default/jobs/"


@pytest.fixture
async def conflicting_jobs(harbor_plan, harbor_run) -> AsyncIterator[tuple[JobsServiceRunJobs, FakeRunJobs, list[str]]]:
    """JobsServiceRunJobs over a Jobs API that answers every cancel with 409, as for a finished, rerun or pausing Job."""
    fake = FakeRunJobs()
    name = fake.put(await task_job_request(harbor_plan, harbor_run, 0, harbor_plan.task_environments[0]), "active").name
    requests: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert path.startswith(JOBS_PATH) and name in path, path
        requests.append(f"{request.method} {path}")
        if request.method == "POST":
            return httpx.Response(409, json={"detail": f"Cannot cancel job '{name}' from its current state."})
        return httpx.Response(200, json=fake.jobs[name].model_dump(mode="json"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
        async with AsyncNemoClient(base_url="http://platform.test", http_client=http_client) as client:
            yield JobsServiceRunJobs(client, client, "default"), fake, requests


async def test_a_cancel_conflict_on_a_running_job_is_raised_and_on_a_finished_one_ignored(conflicting_jobs):
    adapter, fake, requests = conflicting_jobs
    name = next(iter(fake.jobs))
    with pytest.raises(ConflictError):
        await adapter.cancel(name)  # e.g. a rerun replaced its step mid-cancel
    assert requests == [f"POST {JOBS_PATH}{name}/cancel", f"GET {JOBS_PATH}{name}"]
    fake.finish(name, "completed")
    await adapter.cancel(name)


async def test_the_controllers_store_never_retries_an_entity_store_call():
    from contextlib import asynccontextmanager as context

    from nemo_evals.taskset_runs.controller import EvaluatorRunController
    from nemo_helix_plugin.client.types import PLATFORM_DEFAULT_RETRY_POLICY

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(503)))

    @context
    async def provider(on_behalf_of):  # the platform's provider sets a retrying policy
        yield AsyncNemoClient(
            base_url="http://platform.test", http_client=http_client, retry=PLATFORM_DEFAULT_RETRY_POLICY
        )

    controller = EvaluatorRunController(provider, config=RunControllerConfig())
    await controller.on_startup()
    retry = controller.store.entity_client._client.retry  # ty: ignore[unresolved-attribute]
    assert retry is not None and retry.max_retries == 0
    await controller.on_shutdown()
    await http_client.aclose()


async def test_the_controllers_clients_never_retry_a_jobs_call(harbor_plan, harbor_run):
    from nemo_helix_plugin.client.types import PLATFORM_DEFAULT_RETRY_POLICY

    posts: list[str] = []

    def unavailable(request: httpx.Request) -> httpx.Response:
        posts.append(request.method)
        return httpx.Response(503, json={"detail": "busy"})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(unavailable))
    # The platform's client provider sets a retry policy that retries 5xx, timeouts and 409.
    client = AsyncNemoClient(
        base_url="http://platform.test", http_client=http_client, retry=PLATFORM_DEFAULT_RETRY_POLICY
    )
    request = await task_job_request(harbor_plan, harbor_run, 0, harbor_plan.task_environments[0])
    with pytest.raises(InternalServerError):
        await JobsServiceRunJobs(client, client, "default").create(request)
    assert posts == ["POST"]  # one attempt: a retry's refusal could be mistaken for the first POST's
    await http_client.aclose()


async def test_creates_and_the_intake_stamp_act_for_the_creator_and_reads_as_the_service(harbor_plan, harbor_run):
    seen: list[tuple[str, str]] = []

    def client(who: str) -> AsyncNemoClient:
        def handle(request: httpx.Request) -> httpx.Response:
            seen.append((who, f"{request.method} {request.url.path.removeprefix(JOBS_PATH)}"))
            if request.method == "POST":
                return httpx.Response(201, json=job.model_dump(mode="json"))
            return httpx.Response(200, json=job.model_dump(mode="json"))

        return AsyncNemoClient(
            base_url="http://platform.test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle))
        )

    request = await task_job_request(harbor_plan, harbor_run, 0, harbor_plan.task_environments[0])
    job = FakeRunJobs().put(request, "created")
    adapter = JobsServiceRunJobs(client("service"), client("creator"), "default")
    await adapter.create(request)
    await adapter.get(job.name)
    await adapter.cancel(job.name)
    with pytest.raises(Exception):
        await adapter.evaluations.get("default", "run-a")  # the fake answers a Job, not an Evaluation
    assert [who for who, _ in seen] == ["creator", "service", "service", "creator"]
    assert [call for _, call in seen[:3]] == [
        "POST /apis/jobs/v2/workspaces/default/jobs",
        f"GET {job.name}",
        f"POST {job.name}/cancel",
    ]
    assert "/apis/intake/" in seen[3][1]


def test_the_controller_creates_on_behalf_of_the_stored_principal(harbor_run):
    from nemo_evals.taskset_runs.controller import on_behalf_of
    from nemo_helix_plugin.auth import AuthContext

    assert on_behalf_of(harbor_run) == "user:development"  # auth off: no creator, no snapshot
    harbor_run._created_by = "user:alice"
    assert on_behalf_of(harbor_run) == "user:alice"
    snapshot = AuthContext(principal_id="user:bob", principal_email="bob@ac9.test", principal_groups=["ac9-users"])
    principal = on_behalf_of(harbor_run.with_auth_context(snapshot))
    assert not isinstance(principal, str)
    assert (principal.id, principal.email, list(principal.groups or [])) == ("user:bob", "bob@ac9.test", ["ac9-users"])


async def test_the_jobs_adapter_lists_up_to_100_names_in_one_request(harbor_plan, harbor_run):
    fake = FakeRunJobs()
    names = []
    for index in range(2):
        request = await task_job_request(harbor_plan, harbor_run, index, harbor_plan.task_environments[index])
        names.append(fake.put(request, "active").name)
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        asked = json.loads(request.url.params["filter"])["name"]["$in"]
        data = [fake.jobs[name].model_dump(mode="json") for name in asked if name in fake.jobs]
        pagination = {"page": 1, "page_size": LIST_CHUNK, "current_page_size": len(data), "total_pages": 1}
        return httpx.Response(200, json={"data": data, "pagination": pagination | {"total_results": len(data)}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
        async with AsyncNemoClient(base_url="http://platform.test", http_client=http_client) as client:
            adapter = JobsServiceRunJobs(client, client, "default")
            listed = await adapter.list_named([*names, "run-gone-task-9"])
            with pytest.raises(ValueError, match="at most 100"):
                await adapter.list_named([f"n-{n}" for n in range(LIST_CHUNK + 1)])
    assert set(listed) == set(names) and all(listed[name].id == fake.jobs[name].id for name in names)
    (request,) = seen  # the 101-name call never reached Jobs
    assert request.url.path == "/apis/jobs/v2/workspaces/default/jobs"
    assert request.url.params["page_size"] == str(LIST_CHUNK)
    assert json.loads(request.url.params["filter"]) == {"name": {"$in": [*names, "run-gone-task-9"]}}


# ---- agent layers ----------------------------------------------------------------------------------------

LAYER_REF = "registry.invalid/default/harbor-agent-1/main@sha256:" + "c" * 64
WAIT_UNTIL = T0 + timedelta(minutes=30)


def layered(plan: TasksetRunPlan) -> TasksetRunPlan:
    """``plan`` with its tasks waiting for agent layers of install key ``k`` until ``WAIT_UNTIL``."""
    return plan.model_copy(update={"agent_layers": PlannedAgentLayers(key="k", wait_until=WAIT_UNTIL)})


def revision(plan: TasksetRunPlan, index: int) -> tuple[str, str]:
    provenance = plan.spec.tasks[index].spec.provenance
    assert provenance is not None
    return provenance.entity_name, provenance.revision_digest


def agent_layer(
    plan: TasksetRunPlan, index: int, status: BuildStatus = "ready", *, expires_at: datetime | None = None
) -> AgentLayerEntity:
    task, digest = revision(plan, index)
    image = BuildImage(type="main", source="dockerfile", status="ready" if status == "ready" else "building")
    if status == "ready":
        image.image_ref = LAYER_REF
        image.builder_image = "harbor-agent-1-1"
    return AgentLayerEntity(
        name=f"agent-layer.{index}",
        workspace="default",
        task=task,
        revision_digest=digest,
        agent_key="k",
        agent=AgentLayerRequest(name="codex"),
        attempt=1,
        status=status,
        job="agent-layer-build-1",
        image=image,
        error="install failed" if status == "failed" else None,
        environment_digest=image_digest(plan.task_environments[index].agent.image_ref),
        expires_at=expires_at,
    )


async def test_a_layer_on_another_environment_image_than_the_runs_isnt_used(harness, harbor_plan, jobs):
    plan = layered(harbor_plan)
    moved = agent_layer(plan, 0).model_copy(update={"environment_digest": "sha256:" + "f" * 64})
    harness.layers = {revision(plan, 0): moved, revision(plan, 1): agent_layer(plan, 1)}
    run = await harness.submit(plan, name="run-a")
    await harness.cycle()
    members = await harness.members(run)
    environments = [member_environment(harness.plans[run.name], member) for member in members]
    assert [environment.agent_preinstalled for environment in environments] == [False, True]
    assert environments[0].agent == plan.task_environments[0].agent


def with_task_network(plan: TasksetRunPlan, index: int, environment: dict[str, Any]) -> TasksetRunPlan:
    """``plan`` with task ``index``'s ``[environment]`` network settings set to ``environment``."""
    tasks = list(plan.spec.tasks)
    spec = tasks[index].spec
    assert isinstance(spec, ResolvedHarborTaskDefinition)
    config = {**spec.config, "environment": {**spec.config.get("environment", {}), **environment}}
    tasks[index] = tasks[index].model_copy(update={"spec": spec.model_copy(update={"config": config})})
    return plan.model_copy(update={"spec": plan.spec.model_copy(update={"tasks": tasks})})


async def test_a_task_whose_setup_network_isnt_public_never_runs_on_a_layer(harness, harbor_plan, jobs):
    """Not even a ready one built for its revision: a layer installs with more network than its setup gets."""
    plan = with_task_network(layered(harbor_plan), 0, {"network_mode": "no-network"})
    harness.layers = {revision(plan, 0): agent_layer(plan, 0), revision(plan, 1): agent_layer(plan, 1)}
    run = await harness.submit(plan, name="run-a")
    await harness.cycle()
    members = await harness.members(run)
    environments = [member_environment(harness.plans[run.name], member) for member in members]
    assert [environment.agent_preinstalled for environment in environments] == [False, True]
    assert environments[0].agent == plan.task_environments[0].agent


async def test_tasks_wait_for_their_agent_layers_then_run_on_them(harness, harbor_plan, jobs):
    plan = layered(harbor_plan)
    harness.layers = {revision(plan, 0): agent_layer(plan, 0, "running"), revision(plan, 1): agent_layer(plan, 1)}
    run = await harness.submit(plan, name="run-a")
    await harness.cycle()
    # Task 1's layer is ready: it runs on it. Task 0's is still building: it waits, holding no slot and no Job.
    assert await harness.phases(run) == ["image_preparing", "registered"]
    assert [r.name for r in jobs.created] == [task(run, 1)]
    harness.layers[revision(plan, 0)] = agent_layer(plan, 0)
    await harness.cycle()
    assert await harness.phases(run) == ["registered", "registered"]
    members = await harness.members(run)
    for member, request in zip(members, sorted(jobs.created, key=lambda r: r.name or ""), strict=True):
        environment = member_environment(harness.plans[run.name], member)
        assert environment.agent.image_ref == LAYER_REF and environment.agent_preinstalled
        assert environment.verifier == plan.task_environments[member.task_index].verifier
        assert request == await task_job_request(harness.plans[run.name], run, member.task_index, environment)
        assert request.spec["environment"]["agent_preinstalled"] is True


@pytest.mark.parametrize(
    "answer",
    [None, "failed", "expired"],
    ids=["no-layer", "failed-layer", "expired-layer"],
)
async def test_a_task_without_a_usable_layer_runs_on_its_own_image(harness, harbor_plan, jobs, answer):
    plan = layered(harbor_plan)
    if answer == "failed":
        harness.layers = {revision(plan, 0): agent_layer(plan, 0, "failed")}
    elif answer == "expired":
        harness.layers = {revision(plan, 0): agent_layer(plan, 0, expires_at=T0)}
    run = await harness.submit(sized(plan, 1), name="run-a")
    await harness.cycle()
    (member,) = await harness.members(run)
    assert member.phase is MemberPhase.REGISTERED and member.agent_layer is None
    assert jobs.created == [await harness.request(run, 0)]


async def test_a_layer_still_building_at_the_wait_deadline_is_given_up(harness, harbor_plan, jobs):
    plan = layered(harbor_plan)
    harness.layers = {revision(plan, 0): agent_layer(plan, 0, "running")}
    run = await harness.submit(sized(plan, 1), name="run-a")
    await harness.cycle()
    assert await harness.phases(run) == ["image_preparing"]
    await harness.cycle(at=WAIT_UNTIL)
    (member,) = await harness.members(run)
    assert member.phase is MemberPhase.REGISTERED and member.agent_layer is None


async def test_a_layers_job_is_checked_only_until_the_wait_deadline(harness, harbor_plan, jobs):
    """Past the wait, the member queues whatever the Job did: the Job read would only delay the cycle."""
    plan = layered(harbor_plan)
    harness.layers = {revision(plan, 0): agent_layer(plan, 0, "running")}
    await harness.submit(sized(plan, 1), name="run-a")
    await harness.cycle()
    await harness.cycle(at=WAIT_UNTIL)
    assert harness.layer_job_checks == [True, False]


async def test_a_layer_job_check_that_times_out_doesnt_stop_the_runs_task_job_reads(harness, harbor_plan, jobs):
    """Layer checks are optional; a timed-out one trips only their own breaker, so the task Jobs are still read."""
    plan = layered(harbor_plan)
    harness.layers = {revision(plan, 0): agent_layer(plan, 0, "running"), revision(plan, 1): agent_layer(plan, 1)}
    run = await harness.submit(plan, name="run-a")
    await harness.cycle()
    assert [r.name for r in jobs.created] == [task(run, 1)]
    jobs.finish(task(run, 1), "completed")
    harness.layer_job_check_times_out = True

    report = await harness.cycle()

    assert harness.layer_job_checks[-1] is True  # the check ran, and timed out
    assert (await harness.phases(run))[0] == "image_preparing"
    assert (await harness.phases(run))[1] != "registered"  # its Job was read and settled
    assert report.jobs_reads > 0


async def test_a_failed_layer_read_keeps_the_task_waiting_until_the_deadline(harness, harbor_plan, jobs):
    plan = layered(harbor_plan)
    harness.layers = {revision(plan, 0): InternalServerError(httpx.Response(500, json={"detail": "entities down"}))}
    run = await harness.submit(sized(plan, 1), name="run-a")
    await harness.cycle()
    await harness.cycle()
    assert await harness.phases(run) == ["image_preparing"] and jobs.created == []
    await harness.cycle(at=WAIT_UNTIL)
    assert await harness.phases(run) == ["registered"]


async def test_tasks_of_one_revision_read_its_layer_once_a_cycle(harness, harbor_plan, jobs):
    plan = layered(sized(harbor_plan, 3))
    harness.layers = {revision(plan, 0): agent_layer(plan, 0, "running")}
    await harness.submit(plan, name="run-a")
    await harness.cycle()
    assert harness.layer_reads == [(*revision(plan, 0), "k")]


async def test_a_run_stopped_while_its_tasks_wait_for_layers_settles_them(harness, harbor_plan, jobs):
    plan = layered(harbor_plan)
    harness.layers = {revision(plan, i): agent_layer(plan, i, "running") for i in range(2)}
    run = await harness.submit(plan, name="run-a")
    await harness.cycle()
    await harness.cancel(run, at=harness.clock.now)
    await harness.cycle()
    members = await harness.members(run)
    assert [m.phase for m in members] == [MemberPhase.CANCELLED, MemberPhase.CANCELLED]
    assert all(m.error == "run cancelled before it started" for m in members)
    assert jobs.created == []
    assert (await harness.run(run)).phase is TasksetRunPhase.CANCELLED


async def test_stalled_detection_uses_current_attempt_without_changing_job_wide_steps():
    from datetime import timedelta

    from nemo_evals.taskset_runs.controller import STALLED_CREATE_SECONDS, _stalled

    jobs = FakeRunJobs()
    request = CreateHelixJobRequest(
        name="bundle-history",
        source="test",
        spec={},
        platform_spec={"steps": [{"name": "run", "executor": {"provider": "cpu", "container": {"image": "test"}}}]},
    )
    job = jobs.put(request, "created")
    assert job.attempt_id is not None
    jobs.stepless_attempts.add(job.attempt_id)
    assert await jobs.has_job_steps(job.id)
    assert await _stalled(job, jobs, job.created_at + timedelta(seconds=STALLED_CREATE_SECONDS + 1))


@pytest.mark.parametrize("outcome", ["history", "missing_job", "missing_attempt", "forbidden"])
async def test_job_step_lookup_uses_only_id_and_preserves_attempt_history(harbor_plan, harbor_run, outcome):
    fake = FakeRunJobs()
    body = await task_job_request(harbor_plan, harbor_run, 0, harbor_plan.task_environments[0])
    job = fake.put(body, "created")
    from nemo_helix_plugin.jobs.types import HelixJobAttemptResponse, HelixJobStepWithContext

    seen: list[str] = []

    def page(data):
        return {
            "data": data,
            "pagination": {
                "page": 1,
                "page_size": 100,
                "current_page_size": len(data),
                "total_pages": 1,
                "total_results": len(data),
            },
        }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        root = f"/apis/jobs/v2/workspaces/default/jobs/{job.id}/attempts"
        assert request.url.path.startswith(root)
        if request.url.path == root:
            if outcome in {"missing_job", "forbidden"}:
                return httpx.Response(404 if outcome == "missing_job" else 403, json={"detail": outcome})
            attempts = [
                HelixJobAttemptResponse(
                    id=identifier,
                    name=identifier,
                    job=job.id,
                    workspace="default",
                    seq=seq,
                    platform_spec=job.platform_spec,
                    status=job.status,
                    created_at=T0,
                    updated_at=T0,
                ).model_dump(mode="json")
                for seq, identifier in enumerate(["current-attempt", "older-attempt"])
            ]
            return httpx.Response(200, json=page(attempts))
        assert request.url.params["page_size"] == "1"
        if outcome == "missing_attempt":
            return httpx.Response(404, json={"detail": "Attempt disappeared"})
        if request.url.path == root + "/current-attempt/steps":
            return httpx.Response(200, json=page([]))
        assert request.url.path == root + "/older-attempt/steps"
        step = HelixJobStepWithContext(
            id="step-original",
            name="run",
            job=job.name,
            job_id=job.id,
            fileset=job.fileset,
            attempt_id="older-attempt",
            workspace="default",
            created_at=T0,
            updated_at=T0,
        )
        return httpx.Response(200, json=page([step.model_dump(mode="json")]))

    async with AsyncNemoClient(
        base_url="http://platform.test",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    ) as client:
        jobs = JobsServiceRunJobs(client, None, "default")
        if outcome in {"missing_attempt", "forbidden"}:
            with pytest.raises(NotFoundError if outcome == "missing_attempt" else PermissionDeniedError):
                await jobs.has_job_steps(job.id)
        else:
            assert await jobs.has_job_steps(job.id) is (outcome == "history")
    assert seen
    assert all(f"/jobs/{job.id}/attempts" in path for path in seen)


# ---- the result checks ---------------------------------------------------------------------------------


def refuse(jobs: FakeRunJobs, name: str, **changes: Any) -> None:
    """Job ``name``'s result with ``changes``: what a ``jobs:write`` caller can post for one of its attempts."""
    key = (name, "agent-eval-results")
    jobs.results[key] = jobs.results[key].model_copy(update=changes)


def _refusals(name: str) -> list[tuple[dict[str, Any], str]]:
    own = f"job-fileset-{name}"
    return [
        ({"attempt_id": "older"}, "stale_result"),
        ({"attempt_id": None}, "stale_result"),
        ({"artifact_url": f"other/{own}#results/a/agent-eval-results"}, "foreign_result"),
        ({"artifact_url": "default/another-fileset#results/a/agent-eval-results"}, "foreign_result"),
        ({"artifact_url": f"default/{own}#base/results/a/agent-eval-results"}, "foreign_result"),
        ({"artifact_url": f"default/{own}#results/older/agent-eval-results"}, "foreign_result"),
        ({"artifact_url": f"default/{own}#results/a/other-result"}, "foreign_result"),
        ({"artifact_url": f"{own}#results/a/agent-eval-results"}, "invalid_result"),
        ({"artifact_url": ""}, "invalid_result"),
    ]


@pytest.mark.parametrize("case", range(len(_refusals("x"))))
async def test_a_refused_task_result_fails_the_task_without_its_bundle(harness, harbor_plan, jobs, case):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    changes, refusal = _refusals(task(run, 0))[case]
    jobs.finish(task(run, 0), "completed")
    refuse(jobs, task(run, 0), **changes)
    await harness.cycle()
    (member,) = await harness.members(run)
    assert (member.phase, member.error) == (MemberPhase.FAILED, refusal)
    assert member.bundle_ref is None
    run = await harness.run(run)
    assert run.phase is TasksetRunPhase.FAILED and run.result_state is ResultState.NONE  # no task to bundle
    assert not jobs.summaries


async def test_a_rerun_completed_before_the_error_was_read_is_a_stale_result(harness, harbor_plan, jobs):
    """Attempt ``a`` saved its result, then errored; a rerun completed before the controller read the error.

    Jobs returns attempt ``a``'s result under its Job-wide name, so the task fails rather than taking it.
    """
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "completed")  # attempt a's result
    rerun = jobs.jobs[task(run, 0)].model_copy(update={"attempt_id": "b"})
    jobs.jobs[task(run, 0)] = rerun
    await harness.cycle()
    (member,) = await harness.members(run)
    assert (member.phase, member.error, member.bundle_ref) == (MemberPhase.FAILED, "stale_result", None)


async def test_a_refused_result_under_a_cancel_settles_cancelled_and_the_run_still_ends(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    await harness.cancel(run, BEFORE_DEADLINE)
    jobs.finish(task(run, 0), "completed")
    refuse(jobs, task(run, 0), attempt_id="older")
    await harness.cycle(at=BEFORE_DEADLINE)
    (member,) = await harness.members(run)
    assert (member.phase, member.error) == (MemberPhase.CANCELLED, "stale_result")
    assert (await harness.run(run)).phase is TasksetRunPhase.CANCELLED  # _stop and _end ran in the same pass


async def test_an_own_result_with_a_trailing_slash_is_stored_without_it(harness, harbor_plan, jobs):
    """The bundle Job appends file names to the stored ref: a trailing ``/`` would make ``…//trials.jsonl``."""
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    own = f"default/job-fileset-{task(run, 0)}#results/a/agent-eval-results"
    jobs.finish(task(run, 0), "completed")
    refuse(jobs, task(run, 0), artifact_url=f"{own}/")
    await harness.cycle()
    (member,) = await harness.members(run)
    assert (member.phase, member.bundle_ref) == (MemberPhase.SUCCEEDED, own)


async def test_a_job_under_a_tasks_name_writing_to_a_chosen_fileset_is_not_adopted(harness, harbor_plan, jobs):
    run = await harness.submit(sized(harbor_plan, 1), name="run-a")
    jobs.put(chosen_output(await harness.request(run, 0)), "active")
    await harness.cycle()
    await harness.cycle()
    (member,) = await harness.members(run)
    assert member.phase is MemberPhase.FAILED and (member.error or "").startswith("job_name_conflict")


@pytest.mark.parametrize(
    "changes",
    [
        {"artifact_url": "other/job-fileset-{bundle}#results/a/agent-eval-results"},
        {"artifact_url": "default/another-fileset#results/a/agent-eval-results"},
        {"attempt_id": "older"},
    ],
    ids=["another workspace", "another fileset", "earlier attempt"],
)
async def test_a_refused_bundle_result_fails_the_runs_result_without_reading_it(harness, harbor_plan, jobs, changes):
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all()
    await harness.cycle()
    await harness.cycle()
    bundle = jobs.created[-1].name
    assert bundle is not None
    jobs.finish(bundle, "completed")
    refuse(jobs, bundle, **{k: v.format(bundle=bundle) if isinstance(v, str) else v for k, v in changes.items()})
    await harness.cycle()
    run = await harness.run(run)
    assert run.phase is TasksetRunPhase.COMPLETED and run.result_state is ResultState.FAILED
    assert "was refused" in (run.error or "")
    assert not jobs.summaries and not jobs.records


async def test_read_summary_reads_one_file_and_only_from_the_runs_workspace():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=SUMMARY.model_dump_json().encode())

    async with AsyncNemoClient(
        base_url="http://platform.test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ) as client:
        jobs = JobsServiceRunJobs(client, None, "default")
        with pytest.raises(ValueError, match="isn't in workspace default"):
            await jobs.read_summary("other/job-fileset-x#results/a/agent-eval-results")
        assert not requests
        assert await jobs.read_summary("default/job-fileset-x#results/a/agent-eval-results") == SUMMARY
        assert await jobs.read_summary("default/job-fileset-x#results/a/agent-eval-results/") == SUMMARY
    first, trailing_slash = requests  # one download each, no listing of the bundle first
    assert first.url.path == trailing_slash.url.path
    assert first.url.path.endswith("/results/a/agent-eval-results/summary.json")


# ---- the stored progress snapshot ------------------------------------------------------------------------


def snapshot_of(run: TasksetRunEntity) -> TasksetRunProgress:
    """The snapshot on ``run`` as read; it must have one."""
    assert run.progress is not None
    return run.progress


async def stored_progress(harness: Harness, run: TasksetRunEntity):
    """The run's stored snapshot, checked against a fresh count of its stored members."""
    stored = await harness.run(run)
    assert stored.progress is not None and stored.progress.changed_at is not None
    assert stored.progress.model_copy(update={"changed_at": None}) == build_progress(await harness.members(run))
    return stored.progress


@pytest.fixture
def run_writes(entity_store, monkeypatch) -> list[TasksetRunEntity]:
    """Every run record the entity store was asked to write, in order."""
    writes: list[TasksetRunEntity] = []
    real = entity_store.update

    async def update(entity):
        if isinstance(entity, TasksetRunEntity):
            writes.append(entity.model_copy(deep=True))
        return await real(entity)

    monkeypatch.setattr(entity_store, "update", update)
    return writes


async def test_the_first_cycle_stores_a_snapshot_that_counts_its_grants(make_harness, harbor_plan, run_writes):
    harness = make_harness(max_cluster_concurrent_jobs=2)
    run = await harness.submit(sized(harbor_plan, 4), name="run-a")
    assert run.progress is None  # an accepted run has no members to count yet

    report = await harness.cycle()

    progress = await stored_progress(harness, run)
    assert progress.model_dump(mode="json", exclude_none=True) == {
        "tasks": 4,
        "members": {"registered": 2, "image_ready": 2},
        "queued": 2,
        "task_jobs": {"created": 2},
        "trial_counts": {"total": 4, "phases": {"pending": 4}, "rewarded": 0, "errors": {}, "completed": 0},
        "changed_at": "2026-10-15T12:00:30Z",  # the cycle's time
    }
    assert report.progress_writes == 1
    # The run's start, which carries its queued tasks, then one snapshot write after the grants: none per
    # member, none per grant.
    assert [(write.phase.value, write.progress and write.progress.queued) for write in run_writes] == [
        ("running", 4),
        ("running", 2),
    ]


async def test_an_unchanged_snapshot_is_not_written_again(harness, harbor_plan, jobs, run_writes):
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    written = len(run_writes)
    version = (await harness.run(run)).db_version

    reports = [await harness.cycle() for _ in range(3)]

    assert [report.progress_writes for report in reports] == [0, 0, 0]
    assert len(run_writes) == written and (await harness.run(run)).db_version == version
    unchanged = (await harness.run(run)).progress
    assert unchanged is not None and unchanged.changed_at == T0  # three cycles later, still the first cycle's time
    jobs.finish(task(run, 0), "active")  # one member changed: one more run write
    assert (await harness.cycle()).progress_writes == 1
    assert len(run_writes) == written + 1
    assert (await stored_progress(harness, run)).changed_at == T0 + 4 * CYCLE
    assert (await stored_progress(harness, run)).task_jobs == {HelixJobStatus.ACTIVE: 1, HelixJobStatus.CREATED: 1}


async def test_the_snapshot_carries_trial_counts_and_the_mean_of_task_means(harness, harbor_plan, jobs):
    attempts = harbor_plan.spec.target.model_copy(update={"n_attempts": 3})
    plan = harbor_plan.model_copy(update={"spec": harbor_plan.spec.model_copy(update={"target": attempts})})
    run = await harness.submit(plan, name="run-a")
    await harness.cycle()
    planned = (await stored_progress(harness, run)).trial_counts
    assert planned == TrialCounts(total=6, phases={TrialPhase.PENDING: 6})  # before any Job reports

    jobs.finish(task(run, 0), "active")
    jobs.finish(task(run, 1), "active")
    reports_trials(jobs, task(run, 0), "succeeded", "succeeded", "succeeded", reward=1.0)
    reports_trials(jobs, task(run, 1), "succeeded", reward=0.0)
    await harness.cycle()

    counts = (await stored_progress(harness, run)).trial_counts
    assert counts is not None and counts.total == 4 and counts.phases == {TrialPhase.SUCCEEDED: 4}
    assert counts.reward == 0.5  # each task counts once: (1.0 + 0.0) / 2, not 3 of 4 trials


async def ends_completed(harness, harbor_plan, jobs) -> TasksetRunEntity:
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all()
    await harness.cycle()
    await harness.cycle()
    jobs.finish(f"{run.name}-bundle-1", "completed")
    await harness.cycle()
    return run


async def ends_failed(harness, harbor_plan, jobs) -> TasksetRunEntity:
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all("error")
    await harness.cycle()
    return run


async def ends_cancelled(harness, harbor_plan, jobs) -> TasksetRunEntity:
    run = await stopped_with_one_finished(harness, harbor_plan, jobs, "cancelled")
    jobs.finish(f"{run.name}-bundle-1", "completed")
    await harness.cycle()
    return run


async def ends_expired_in_the_queue(harness, harbor_plan, jobs) -> TasksetRunEntity:
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle(at=AFTER_EXECUTION)  # members created, expired and the run ended, all in one pass
    return run


async def ends_unreadable(harness, harbor_plan, jobs) -> TasksetRunEntity:
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    harness.plan_errors[run.name] = PlanDigestMismatchError("ref", "a", "b")
    await harness.cycle()  # cancels both Jobs
    jobs.finish_all("cancelled")
    await harness.cycle()
    return run


async def ends_past_finalization(harness, harbor_plan, jobs) -> TasksetRunEntity:
    run = await stopped_with_one_finished(harness, harbor_plan, jobs, "expired")
    await harness.cycle(at=AFTER_FINALIZATION)
    return run


async def ends_with_every_bundle_attempt_failed(harness, harbor_plan, jobs) -> TasksetRunEntity:
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all()
    await harness.cycle()
    for attempt in (1, 2, 3):
        await harness.cycle()
        jobs.finish(f"{run.name}-bundle-{attempt}", "error")
    await harness.cycle()
    return run


async def ends_on_a_result_saved_before_the_deadline(harness, harbor_plan, jobs) -> TasksetRunEntity:
    """The result record is saved but the run's write fails; past the finalization deadline the record is found."""
    run = await stopped_with_one_finished(harness, harbor_plan, jobs, "expired")
    jobs.finish(f"{run.name}-bundle-1", "completed")
    real = harness.store.set_state

    async def lost(*args, **kwargs):
        raise RuntimeError("the run's write failed")

    harness.store.set_state = lost
    await harness.cycle()
    harness.store.set_state = real
    await harness.cycle(at=AFTER_FINALIZATION)
    return run


@pytest.mark.parametrize("earlier_snapshots_fail", [False, True])
@pytest.mark.parametrize(
    "ends,phase,result_state",
    [
        (ends_completed, "completed", ResultState.READY),
        (ends_failed, "failed", ResultState.NONE),
        (ends_cancelled, "cancelled", ResultState.READY),
        (ends_expired_in_the_queue, "expired", ResultState.NONE),
        (ends_unreadable, "failed", ResultState.NONE),
        (ends_past_finalization, "expired", ResultState.FAILED),
        (ends_with_every_bundle_attempt_failed, "completed", ResultState.FAILED),
        (ends_on_a_result_saved_before_the_deadline, "expired", ResultState.READY),
    ],
)
async def test_the_final_snapshot_is_written_with_the_terminal_phase(
    make_harness, store, harbor_plan, jobs, run_writes, monkeypatch, ends, phase, result_state, earlier_snapshots_fail
):
    """The run's last write carries its terminal phase and its members' final counts together, and nothing
    writes it afterwards: a restarted controller never lists an ended run, so it needs no later pass.

    With ``earlier_snapshots_fail`` no end-of-cycle snapshot was ever stored, so the terminal write is the only
    one that can carry the counts: every path that ends a run has to pass them.
    """
    if earlier_snapshots_fail:
        monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    harness = make_harness()
    run = await ends(harness, harbor_plan, jobs)
    if earlier_snapshots_fail:
        # Nothing before the last write carried more than the start's queued tasks.
        assert all(w.progress is None or set(w.progress.members) == {MemberPhase.IMAGE_READY} for w in run_writes[:-1])

    stored = await harness.run(run)
    assert (stored.phase.value, stored.result_state) == (phase, result_state)
    final = await stored_progress(harness, run)
    assert final is not None and sum(final.members.values()) == final.tasks == 2
    assert not final.queued and not final.task_jobs  # every member settled
    last = run_writes[-1]
    assert (last.phase.value, last.progress) == (phase, final)
    assert [write.phase.value for write in run_writes].count(phase) == 1

    restarted = make_harness()  # a new process: nothing in memory
    restarted.plans = harness.plans
    report = await restarted.cycle()
    assert report.open_runs == 0 and report.progress_writes == 0
    assert (await harness.run(run)).db_version == stored.db_version


async def test_a_run_that_ends_in_its_first_pass_gets_its_only_snapshot_with_its_phase(
    harness, harbor_plan, jobs, run_writes
):
    run = await ends_expired_in_the_queue(harness, harbor_plan, jobs)
    assert [(write.phase.value, write.progress) for write in run_writes] == [
        ("expired", build_progress(await harness.members(run)).model_copy(update={"changed_at": AFTER_EXECUTION}))
    ]


async def test_a_run_without_members_stores_no_snapshot(harness, harbor_plan, run_writes):
    """Its plan can't be loaded yet, so it has no members: None, never a snapshot of zero tasks."""
    run = await harness.submit(harbor_plan, name="run-a")
    harness.plan_errors[run.name] = RuntimeError("Files is down")

    report = await harness.cycle()

    assert report.progress_writes == 0 and not run_writes
    assert (await harness.run(run)).progress is None


async def test_a_cancel_that_lands_before_the_snapshot_write_is_kept(harness, store, harbor_plan, monkeypatch):
    """The snapshot write carries the version the cycle read, so it loses to the cancel instead of erasing it."""
    run = await harness.submit(harbor_plan, name="run-a")
    real = store.write_progress

    async def cancel_first(stale, progress):
        await store.request_cancel(stale.workspace, stale.name, now=harness.clock.now)
        return await real(stale, progress)

    monkeypatch.setattr(store, "write_progress", cancel_first)
    report = await harness.cycle()

    stored = await harness.run(run)
    assert stored.cancel_requested_at == T0 and report.progress_writes == 0
    assert stored.progress is not None and stored.progress.members == {MemberPhase.IMAGE_READY: 2}  # the start's
    assert report.progress_behind == 1  # the run shows counts this cycle couldn't bring up to date

    monkeypatch.setattr(store, "write_progress", real)
    report = await harness.cycle()  # re-reads the run: acts on the cancel and stores the snapshot

    assert report.progress_writes == 1
    assert (await harness.run(run)).cancel_requested_at == T0
    assert (await stored_progress(harness, run)).tasks == 2


async def test_a_cancel_that_beats_the_runs_start_is_kept_and_no_snapshot_lands_that_cycle(
    harness, store, harbor_plan, jobs, monkeypatch, run_writes
):
    """The start's write loses to the cancel, so the cycle's run record is out of date: its snapshot write is
    refused too, and the cancel stays."""
    run = await harness.submit(harbor_plan, name="run-a")
    real = store.start

    async def cancel_first(stale, **kwargs):
        await store.request_cancel(stale.workspace, stale.name, now=harness.clock.now)
        return await real(stale, **kwargs)

    monkeypatch.setattr(store, "start", cancel_first)
    report = await harness.cycle()

    assert report.progress_writes == 0 and not jobs.created
    assert report.progress_behind == 1  # it shows no counts yet, and the cycle still couldn't bring it up to date
    # The cancel's write, then the start and the snapshot the store refused: both carried the version read before.
    assert [write.phase.value for write in run_writes] == ["accepted", "running", "accepted"]
    assert (await harness.run(run)).db_version == 1  # only the cancel was written
    assert (await harness.run(run)).progress is None

    await harness.cycle()

    stored = await harness.run(run)
    assert stored.phase is TasksetRunPhase.CANCELLED and stored.cancel_requested_at == T0
    assert (await stored_progress(harness, run)).members == {MemberPhase.CANCELLED: 2}


async def test_a_crash_between_the_member_writes_and_the_snapshot_recovers_without_double_counting(
    make_harness, store, harbor_plan, monkeypatch
):
    harness = make_harness()
    run = await harness.submit(harbor_plan, name="run-a")
    real = store.write_progress

    async def crash(*args, **kwargs):
        raise RuntimeError("the process died here")

    monkeypatch.setattr(store, "write_progress", crash)
    report = await harness.cycle()
    assert await harness.phases(run) == ["registered", "registered"]  # the members were written
    behind = (await harness.run(run)).progress  # the start's snapshot, from before the registrations
    assert behind is not None and behind.members == {MemberPhase.IMAGE_READY: 2} and report.progress_writes == 0

    monkeypatch.setattr(store, "write_progress", real)
    restarted = make_harness()
    restarted.plans = harness.plans
    report = await restarted.cycle()

    progress = await stored_progress(harness, run)
    assert report.progress_writes == 1
    assert progress.tasks == 2 and progress.members == {MemberPhase.REGISTERED: 2}  # counted once, not added to


async def test_a_failed_snapshot_write_is_caught_up_while_the_plan_is_unavailable(
    harness, store, harbor_plan, jobs, monkeypatch
):
    """A Files outage stops the run's settling, not its snapshot: the run already has one, so its listed members
    are known to be all of its tasks, and the counts a failed write left behind are stored."""
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "active")
    real = store.write_progress
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    await harness.cycle()  # the member's new Job status is stored; its snapshot is not
    monkeypatch.setattr(store, "write_progress", real)
    harness.plan_errors[run.name] = RuntimeError("Files is down")

    report = await harness.cycle()

    assert report.progress_writes == 1
    assert (await stored_progress(harness, run)).task_jobs == {HelixJobStatus.ACTIVE: 1, HelixJobStatus.CREATED: 1}


async def test_members_created_only_partway_are_never_stored_as_a_smaller_run(
    harness, store, harbor_plan, monkeypatch, run_writes
):
    """The second of three member creates fails, then Files goes down. The run has one member and no snapshot;
    without its plan nothing says one member isn't all of it, so it stays without one until the plan is read."""
    run = await harness.submit(sized(harbor_plan, 3), name="run-a")
    real = store.create_member
    creates = 0

    async def fail_the_second(*args, **kwargs):
        nonlocal creates
        creates += 1
        if creates == 2:
            raise RuntimeError("the Entity Store dropped the request")
        return await real(*args, **kwargs)

    monkeypatch.setattr(store, "create_member", fail_the_second)
    report = await harness.cycle()
    assert len(await harness.members(run)) == 1
    assert report.progress_writes == 0 and (await harness.run(run)).progress is None

    harness.plan_errors[run.name] = RuntimeError("Files is down")
    report = await harness.cycle()
    assert report.progress_writes == 0 and (await harness.run(run)).progress is None and not run_writes

    del harness.plan_errors[run.name]
    await harness.cycle()
    assert (await stored_progress(harness, run)).tasks == 3


async def test_a_shutdown_stores_no_snapshot_and_the_next_process_does(entity_store, store, jobs, harbor_plan):
    harness = Harness(entity_store, store, jobs, config())
    run = await harness.submit(harbor_plan, name="run-a")
    stopping = iter([False, False, True, True])
    harness.reconciler._stop_requested = lambda: next(stopping, True)

    await harness.cycle()

    assert await harness.phases(run) == ["image_ready", "image_ready"]
    assert (await harness.run(run)).progress is None

    harness.reconciler._stop_requested = lambda: False
    await harness.cycle()
    assert (await stored_progress(harness, run)).members == {MemberPhase.REGISTERED: 2}


@pytest.mark.parametrize("open_runs", [20, 100])
async def test_a_cycle_adds_one_run_write_per_run_whose_members_changed(
    make_harness, harbor_plan, jobs, run_writes, open_runs
):
    """The controller's added cost for a page of open runs: one snapshot write per changed run per cycle, none
    otherwise, and no member read beyond the one list per run it already makes."""
    harness = make_harness(max_cluster_concurrent_jobs=1000)
    runs = [await harness.submit(sized(harbor_plan, 5), name=f"run-{n:03d}") for n in range(open_runs)]
    member_lists = AsyncMock(wraps=harness.store.list_all_members)
    harness.store.list_all_members = member_lists

    first = await harness.cycle()
    assert first.progress_writes == open_runs and member_lists.await_count == open_runs
    # Each run's start, which it made before and now carries its queued tasks, then its one snapshot write.
    assert len(run_writes) == 2 * open_runs

    idle = await harness.cycle()
    assert idle.progress_writes == 0 and len(run_writes) == 2 * open_runs
    assert member_lists.await_count == 2 * open_runs

    for run in runs[:3]:
        jobs.finish(task(run, 0), "active")
    changed = await harness.cycle()
    assert changed.progress_writes == 3 and len(run_writes) == 2 * open_runs + 3
    assert member_lists.await_count == 3 * open_runs
    for run in runs:
        await stored_progress(harness, run)


async def test_a_shutdown_during_the_snapshot_writes_sends_no_more_of_them(
    entity_store, store, jobs, harbor_plan, monkeypatch
):
    harness = Harness(entity_store, store, jobs, config())
    runs = [await harness.submit(harbor_plan, name=f"run-{n}") for n in range(3)]
    stopping = False
    harness.reconciler._stop_requested = lambda: stopping
    real = store.write_progress

    async def write_then_stop(run, progress):
        nonlocal stopping
        written = await real(run, progress)
        stopping = True  # SIGTERM arrives after the first snapshot write
        return written

    monkeypatch.setattr(store, "write_progress", write_then_stop)
    report = await harness.cycle()

    assert report.progress_writes == 1
    registered = {MemberPhase.REGISTERED: 2}  # the others still hold their start's snapshot
    assert [snapshot_of(await harness.run(run)).members == registered for run in runs].count(True) == 1

    stopping = False
    monkeypatch.setattr(store, "write_progress", real)
    assert (await harness.cycle()).progress_writes == 2  # the next cycle stores the rest
    for run in runs:
        await stored_progress(harness, run)


@pytest.mark.parametrize("failing", ["create", "get"])
async def test_a_run_whose_finalization_keeps_failing_still_shows_the_tasks_that_settled(
    harness, harbor_plan, jobs, run_writes, failing
):
    """The bundle Job's lookup or create fails every cycle after both tasks succeeded. Every member write
    succeeded, so the members in hand are what is stored: the snapshot is counted from them, with no second list."""
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all()
    jobs.script(failing, *[RuntimeError("Jobs is down")] * 3)
    member_lists = AsyncMock(wraps=harness.store.list_all_members)
    harness.store.list_all_members = member_lists

    report = await harness.cycle()

    assert member_lists.await_count == 1  # the cycle's own list: none is made for the snapshot
    assert await harness.phases(run) == ["succeeded", "succeeded"]
    assert (await harness.run(run)).phase is TasksetRunPhase.RUNNING
    assert report.progress_writes == 1
    assert (await stored_progress(harness, run)).members == {MemberPhase.SUCCEEDED: 2}

    written, listed = len(run_writes), member_lists.await_count
    assert (await harness.cycle()).progress_writes == 0 and len(run_writes) == written  # still failing: unchanged
    assert member_lists.await_count == listed + 1


async def test_a_terminal_write_that_fails_still_leaves_the_settled_counts(
    harness, store, harbor_plan, jobs, monkeypatch
):
    """Both tasks failed and the write that ends the run is refused outright. The members were written, so the
    snapshot is stored on the open run; the next cycle ends the run with the same counts."""
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all("error")
    real = store.set_state
    monkeypatch.setattr(store, "set_state", AsyncMock(side_effect=RuntimeError("the run's write failed")))

    report = await harness.cycle()

    stored = await harness.run(run)
    assert stored.phase is TasksetRunPhase.RUNNING and report.progress_writes == 1
    settled = await stored_progress(harness, run)
    assert settled.members == {MemberPhase.FAILED: 2}

    monkeypatch.setattr(store, "set_state", real)
    await harness.cycle()
    ended = await harness.run(run)
    assert ended.phase is TasksetRunPhase.FAILED and ended.progress == settled  # the same counts and stamp


async def test_a_terminal_write_whose_reply_was_lost_is_not_overwritten_by_the_snapshot_write(
    harness, store, harbor_plan, jobs, monkeypatch, run_writes
):
    """The write that ends the run is stored but its reply is lost, so the cycle still holds the open run. Its
    snapshot write carries that old version and is refused: the ended run and its final snapshot stay as written."""
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all("error")
    real = store.set_state

    async def commit_then_lose_the_reply(*args, **kwargs):
        await real(*args, **kwargs)
        raise httpx.ReadTimeout("reply lost")

    monkeypatch.setattr(store, "set_state", commit_then_lose_the_reply)
    report = await harness.cycle()

    stored = await harness.run(run)
    assert stored.phase is TasksetRunPhase.FAILED and report.progress_writes == 0
    assert (await stored_progress(harness, run)).members == {MemberPhase.FAILED: 2}
    assert [write.phase.value for write in run_writes[-2:]] == ["failed", "running"]  # stored, then refused
    monkeypatch.setattr(store, "set_state", real)
    await harness.cycle()
    assert (await harness.run(run)).db_version == stored.db_version


def fail_one_member_write(store, monkeypatch, *, when: Callable[..., bool], error, stored):
    """The first member write ``when(member, changes)`` selects raises ``error``, after being stored when
    ``stored`` is set."""
    real = store.update_member
    failed = False

    async def update_member(member, **changes):
        nonlocal failed
        if failed or not when(member, changes):
            return await real(member, **changes)
        failed = True
        if stored:
            await real(member, **changes)
        raise error

    monkeypatch.setattr(store, "update_member", update_member)


MEMBER_WRITE_FAILURES = [
    pytest.param(RuntimeError("not stored"), False, id="not-stored"),
    pytest.param(httpx.ReadTimeout("reply lost"), True, id="stored-reply-lost"),
    pytest.param(NemoEntityConflictError("lost to another write"), False, id="conflict"),
]


@pytest.mark.parametrize("error,stored", MEMBER_WRITE_FAILURES)
async def test_a_member_write_that_fails_mid_settle_withholds_that_cycles_snapshot(
    harness, store, harbor_plan, jobs, monkeypatch, run_writes, error, stored
):
    """Three tasks' Jobs completed; the second member's write raises. Whether it was stored isn't known, so the
    members in hand may be behind the store: no snapshot is counted from them, and none is listed for it."""
    run = await harness.submit(sized(harbor_plan, 3), name="run-a")
    await harness.cycle()
    before = (await harness.run(run)).progress
    jobs.finish_all()
    fail_one_member_write(store, monkeypatch, when=lambda m, _: m.task_index == 1, error=error, stored=stored)
    written = len(run_writes)
    member_lists = AsyncMock(wraps=harness.store.list_all_members)
    harness.store.list_all_members = member_lists

    report = await harness.cycle()

    assert member_lists.await_count == 1
    assert report.progress_writes == 0 and len(run_writes) == written  # not even attempted
    assert report.progress_behind == 1
    assert (await harness.run(run)).progress == before
    assert (await harness.phases(run))[1] == ("succeeded" if stored else "registered")

    assert (await harness.cycle()).progress_writes == 1  # the next cycle lists the members again
    assert (await stored_progress(harness, run)).members == {MemberPhase.SUCCEEDED: 3}


async def test_a_failed_member_write_withholds_only_its_own_runs_snapshot(
    harness, store, harbor_plan, jobs, monkeypatch
):
    failing = await harness.submit(harbor_plan, name="run-a")
    other = await harness.submit(harbor_plan, name="run-b")
    await harness.cycle()
    before = (await harness.run(failing)).progress
    jobs.finish(task(failing, 0), "active")
    jobs.finish(task(failing, 1), "active")
    jobs.finish(task(other, 0), "active")
    # Task 0's write is stored and applied first, so the members in hand have changed when task 1's raises:
    # only the withholding keeps a snapshot of them from being written.
    fail_one_member_write(
        store,
        monkeypatch,
        when=lambda m, _: m.task_job == task(failing, 1),
        error=RuntimeError("write failed"),
        stored=True,
    )

    report = await harness.cycle()

    assert report.progress_writes == 1
    assert (await harness.run(failing)).progress == before
    assert (await stored_progress(harness, other)).task_jobs == {HelixJobStatus.ACTIVE: 1, HelixJobStatus.CREATED: 1}
    assert (await harness.cycle()).progress_writes == 1
    await stored_progress(harness, failing)


async def test_a_settle_that_fails_after_a_member_was_written_still_counts_that_member(
    harness, harbor_plan, jobs, monkeypatch
):
    """Task 0 settles, then building task 1's Job request raises. That isn't a member write, so the snapshot
    counts the member that was just written."""
    run = await harness.submit(harbor_plan, name="run-a")
    jobs.script("create", None, timeout())  # task 1's create is left pending: an intent
    await harness.cycle()
    assert await harness.phases(run) == ["registered", "image_ready"]
    jobs.finish(task(run, 0), "completed")

    async def broken(*args, **kwargs):
        raise RuntimeError("the Job request can't be built")

    monkeypatch.setattr(controller_module, "task_job_request", broken)
    report = await harness.cycle()

    assert report.progress_writes == 1
    assert (await stored_progress(harness, run)).members == {MemberPhase.SUCCEEDED: 1, MemberPhase.IMAGE_READY: 1}


async def test_a_run_that_ends_before_it_has_members_keeps_no_snapshot(harness, harbor_plan, run_writes):
    """Its plan is unreadable on its first pass, so no member is ever created: it ends failed with no progress,
    never a snapshot of zero tasks."""
    run = await harness.submit(harbor_plan, name="run-a")
    harness.plan_errors[run.name] = PlanDigestMismatchError("ref", "a", "b")

    await harness.cycle()

    stored = await harness.run(run)
    assert stored.phase is TasksetRunPhase.FAILED and stored.progress is None
    assert not await harness.members(run)
    assert [(write.phase.value, write.progress) for write in run_writes] == [("failed", None)]


# ---- when a snapshot is published within a cycle ---------------------------------------------------------


async def test_a_runs_first_slot_stores_its_queued_tasks_before_its_first_create(make_harness, harbor_plan, jobs):
    """The start write carries the snapshot, so the run shows its tasks while its creates are still going."""
    harness = make_harness(max_cluster_concurrent_jobs=2)
    run = await harness.submit(sized(harbor_plan, 4), name="run-a")
    seen: list[TasksetRunEntity] = []

    async def at_the_first_create() -> None:
        seen.append(await harness.run(run))

    jobs.script("create", at_the_first_create)
    await harness.cycle()

    (during,) = seen
    assert during.phase is TasksetRunPhase.RUNNING and during.progress is not None
    assert (during.progress.tasks, during.progress.queued) == (4, 4)
    assert during.progress.members == {MemberPhase.IMAGE_READY: 4} and during.progress.changed_at == T0
    assert (await stored_progress(harness, run)).queued == 2


async def test_a_queued_run_starts_without_restamping_its_snapshot(make_harness, harbor_plan, jobs, run_writes):
    """A run that waited a cycle already shows its queued tasks; its start changes no count, so the stamp stays."""
    harness = make_harness(max_cluster_concurrent_jobs=1)
    first = await harness.submit(sized(harbor_plan, 1), name="run-a")
    waiting = await harness.submit(sized(harbor_plan, 1), name="run-b")
    await harness.cycle()
    queued = await stored_progress(harness, waiting)
    assert (queued.queued, queued.changed_at) == (1, T0)

    jobs.finish(task(first, 0), "completed")  # frees the slot
    await harness.cycle()

    start = next(write for write in run_writes if write.name == waiting.name and write.started_at is not None)
    assert start.progress == queued
    assert (await stored_progress(harness, waiting)).changed_at == T0 + CYCLE  # registered: a count changed


async def while_a_call_is_out() -> None:
    """A create is a network call: whatever else the cycle has under way runs while it is out."""
    for _ in range(5):
        await asyncio.sleep(0)


async def test_a_run_the_grant_phase_cant_touch_is_published_while_the_first_create_is_out(
    make_harness, harbor_plan, jobs
):
    """Run a only has a Job status to record and run c only waits for a slot: neither waits for run b's create."""
    harness = make_harness(max_cluster_concurrent_jobs=3)
    a = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish(task(a, 0), "active")
    b = await harness.submit(sized(harbor_plan, 1), name="run-b", creator="user:bob")
    c = await harness.submit(sized(harbor_plan, 1), name="run-c", creator="user:carol")
    seen: dict[str, TasksetRunEntity] = {}

    async def at_the_first_create() -> None:
        await while_a_call_is_out()
        for run in (a, b, c):
            seen[run.name] = await harness.run(run)

    jobs.script("create", at_the_first_create)
    report = await harness.cycle()

    assert report.grants == ["run-b"] and report.progress_writes == 3
    assert snapshot_of(seen["run-a"]).task_jobs == {HelixJobStatus.ACTIVE: 1, HelixJobStatus.CREATED: 1}
    assert snapshot_of(seen["run-c"]).queued == 1
    assert snapshot_of(seen["run-b"]).members == {MemberPhase.IMAGE_READY: 1}  # its start's; registered comes after
    assert (await stored_progress(harness, b)).members == {MemberPhase.REGISTERED: 1}
    for run in (a, c):
        assert (await harness.run(run)).progress == seen[run.name].progress  # not written again


async def test_a_slow_snapshot_write_never_delays_another_runs_slots(
    make_harness, store, harbor_plan, jobs, monkeypatch
):
    """Run a's snapshot write takes ten seconds and times out. Run b, in another workspace, has five seconds left
    to start. Its slots are handed out while that write is still out, so it starts instead of expiring."""
    harness = make_harness()
    slow = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish(task(slow, 0), "active")  # run a's counts changed and it takes no part in the grants
    waiting = await harness.submit(
        harbor_plan,
        name="run-b",
        workspace="other",
        creator="user:bob",
        execution_deadline_at=harness.clock.now + timedelta(seconds=5),
    )
    creating = asyncio.Event()
    jobs.script("create", creating.set)
    real = store.write_progress

    async def times_out(run, progress):
        if run.name != slow.name:
            return await real(run, progress)
        await creating.wait()  # still out when the first create is sent
        harness.clock.now += timedelta(seconds=10)
        raise httpx.ReadTimeout("the snapshot write timed out")

    monkeypatch.setattr(store, "write_progress", times_out)

    report = await asyncio.wait_for(harness.cycle(), timeout=2)  # a cycle that waited for the write never ends

    assert report.grants == ["run-b", "run-b"] and report.created == 2
    assert report.progress_behind == 1  # run a's snapshot: retried next cycle
    assert (await stored_progress(harness, waiting)).members == {MemberPhase.REGISTERED: 2}
    await harness.cycle()
    assert (await harness.run(waiting)).phase is TasksetRunPhase.RUNNING


async def test_a_cycle_that_dies_while_handing_out_slots_leaves_no_snapshot_write_running(
    make_harness, store, harbor_plan, jobs, monkeypatch
):
    """The early snapshots run beside the grants. When the grants end the cycle abruptly, nothing of that cycle
    may still be writing when the next one starts."""

    class Died(BaseException):
        pass

    harness = make_harness()
    changed = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish(task(changed, 0), "active")  # run a's snapshot is due and it takes no part in the grants
    await harness.submit(harbor_plan, name="run-b", workspace="other", creator="user:bob")
    released = asyncio.Event()
    written: list[str] = []

    async def held(run, progress):
        await released.wait()
        written.append(run.name)
        return run

    async def dies() -> None:
        await while_a_call_is_out()  # the early snapshot write is out by now
        raise Died

    monkeypatch.setattr(store, "write_progress", held)
    jobs.script("create", dies)

    with pytest.raises(Died):
        await harness.cycle()
    released.set()
    await while_a_call_is_out()

    assert written == []


async def test_counting_the_runs_never_uses_up_the_time_for_writing_their_snapshots(
    harness, store, harbor_plan, jobs, monkeypatch
):
    """Counting every open run's members takes time too, and with enough runs more than a pass may spend on
    writes. The budget is for the writes: a run whose counts changed still gets its write, in every cycle."""
    elapsed = 0.0
    monkeypatch.setattr(controller_module, "_monotonic", lambda: elapsed)
    runs = [await harness.submit(sized(harbor_plan, 1), name=f"run-{n}") for n in range(3)]
    await harness.cycle()
    count = controller_module.progress_snapshot

    def slow_count(members, **kwargs):
        nonlocal elapsed
        elapsed += 6.0  # three runs: 18 s of counting before the first write
        return count(members, **kwargs)

    monkeypatch.setattr(controller_module, "progress_snapshot", slow_count)
    for status in ("pending", "active"):
        jobs.finish(task(runs[0], 0), status)
        report = await harness.cycle()
        assert (report.progress_writes, report.progress_behind) == (1, 0), status
    assert (await stored_progress(harness, runs[0])).task_jobs == {HelixJobStatus.ACTIVE: 1}


async def test_a_granted_run_publishes_its_registrations_while_other_runs_writes_keep_failing(
    make_harness, store, harbor_plan, jobs, monkeypatch
):
    """One write at a time. Three runs' snapshot writes each fail after seven seconds, cycle after cycle, in
    the pass that runs beside the grants. The run being given slots writes in the pass after them, and must
    not find the time for it already spent by the other pass: it publishes its registrations all the same."""
    elapsed = 0.0
    monkeypatch.setattr(controller_module, "_monotonic", lambda: elapsed)
    harness = make_harness(settle_concurrency=1, max_creates_per_cycle=2)
    failing = [await harness.submit(sized(harbor_plan, 1), name=f"run-a{n}") for n in range(3)]
    for _ in range(3):
        await harness.cycle()
    for run in failing:
        jobs.finish(task(run, 0), "active")
    real = store.write_progress

    async def fails_after_seven_seconds(run, progress):
        nonlocal elapsed
        if run.name not in {r.name for r in failing}:
            return await real(run, progress)
        await while_a_call_is_out()
        elapsed += 7.0
        raise httpx.ReadTimeout("the snapshot write timed out")

    monkeypatch.setattr(store, "write_progress", fails_after_seven_seconds)
    granted = await harness.submit(sized(harbor_plan, 6), name="run-b", workspace="other", creator="user:bob")
    for _ in range(3):
        jobs.script("create", while_a_call_is_out)  # a create is a call: the early writes are out by then
        await harness.cycle()

    assert await harness.phases(granted) == ["registered"] * 6
    assert (await stored_progress(harness, granted)).members == {MemberPhase.REGISTERED: 6}
    for run in failing:  # their writes never got through
        assert HelixJobStatus.ACTIVE not in snapshot_of(await harness.run(run)).task_jobs


async def test_a_run_left_behind_is_still_reported_when_its_members_cant_be_listed_next_cycle(
    harness, store, harbor_plan, jobs, monkeypatch
):
    """Run a's snapshot write fails, so its stored counts are behind. In the next cycle its members can't even
    be listed: nothing was learned about it, so it is still behind, and the cycle's report must say so."""
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "active")
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    assert (await harness.cycle()).progress_behind == 1

    monkeypatch.setattr(store, "list_all_members", AsyncMock(side_effect=RuntimeError("the member list failed")))
    for _ in range(2):
        assert (await harness.cycle()).progress_behind == 1


async def test_counting_other_runs_snapshots_never_keeps_a_planned_grant_waiting(
    make_harness, store, harbor_plan, jobs, monkeypatch
):
    """Two runs are due slots. The first create is a call, and while it is out the other pass counts the
    snapshots of three unrelated runs, four seconds each. The second run has five seconds left to start: its
    slot must not wait for all that counting, which is not I/O and would otherwise hold the loop to the end."""
    harness = make_harness()
    unrelated = [await harness.submit(sized(harbor_plan, 1), name=f"run-a{n}") for n in range(3)]
    await harness.cycle()
    for run in unrelated:
        jobs.finish(task(run, 0), "active")
    first = await harness.submit(sized(harbor_plan, 1), name="run-b", workspace="other", creator="user:bob")
    second = await harness.submit(
        sized(harbor_plan, 1),
        name="run-c",
        workspace="third",
        creator="user:carol",
        execution_deadline_at=harness.clock.now + timedelta(seconds=5),
    )
    count = controller_module.progress_snapshot

    def slow_count(members, **kwargs):
        harness.clock.now += timedelta(seconds=4)
        return count(members, **kwargs)

    async def the_create_is_out() -> None:
        monkeypatch.setattr(controller_module, "progress_snapshot", slow_count)
        loop = asyncio.get_running_loop()
        answered = loop.create_future()
        loop.call_soon(answered.set_result, None)
        await answered  # the loop runs whatever else is ready, more than once, before the create returns

    jobs.script("create", the_create_is_out)
    report = await harness.cycle()
    monkeypatch.setattr(controller_module, "progress_snapshot", count)

    assert report.grants == ["run-b", "run-c"] and report.created == 2
    assert await harness.phases(first) == ["registered"] and await harness.phases(second) == ["registered"]
    await harness.cycle()
    assert (await harness.run(second)).phase is TasksetRunPhase.RUNNING


async def test_counting_other_runs_snapshots_never_keeps_a_running_runs_grant_waiting(
    make_harness, entity_store, store, harbor_plan, jobs, monkeypatch
):
    """Two running runs are each due one more slot, and the second has five seconds left of its execution
    time. While the first create is out, the other pass must not count three unrelated runs' snapshots, four
    seconds each: the second run's task would be past its deadline before it was registered."""
    harness = make_harness()
    unrelated = [await harness.submit(sized(harbor_plan, 1), name=f"run-a{n}") for n in range(3)]
    first = await harness.submit(sized(harbor_plan, 2, cap=1), name="run-b", workspace="other", creator="user:bob")
    second = await harness.submit(sized(harbor_plan, 2, cap=1), name="run-c", workspace="third", creator="user:carol")
    await harness.cycle()
    for run in unrelated:
        jobs.finish(task(run, 0), "active")
    for run in (first, second):
        jobs.finish(task(run, 0), "completed")  # frees each run's one slot
    running = await harness.run(second)
    await entity_store.update(
        running.model_copy(update={"execution_deadline_at": harness.clock.now + timedelta(seconds=5)})
    )
    count = controller_module.progress_snapshot

    def slow_count(members, **kwargs):
        harness.clock.now += timedelta(seconds=4)
        return count(members, **kwargs)

    async def the_create_is_out() -> None:
        monkeypatch.setattr(controller_module, "progress_snapshot", slow_count)
        loop = asyncio.get_running_loop()
        answered = loop.create_future()
        loop.call_soon(answered.set_result, None)
        await answered

    jobs.script("create", the_create_is_out)
    report = await harness.cycle()
    monkeypatch.setattr(controller_module, "progress_snapshot", count)

    assert report.grants == ["run-b", "run-c"] and report.created == 2
    assert await harness.phases(second) == ["succeeded", "registered"]


async def test_a_run_whose_jobs_client_cant_be_opened_never_holds_back_the_other_runs_snapshots(
    make_harness, store, harbor_plan, jobs, monkeypatch
):
    """Run b is close to its queue timeout, so the other pass waits for its grant before it counts anything.
    Its Jobs client can't be opened and it is skipped for the cycle: nothing is left to wait for, and run a's
    changed snapshot is published while run c's creates are still going."""
    harness = make_harness()
    changed = await harness.submit(sized(harbor_plan, 1), name="run-a")
    await harness.cycle()
    jobs.finish(task(changed, 0), "active")
    skipped = await harness.submit(
        sized(harbor_plan, 1),
        name="run-b",
        workspace="broken",
        creator="user:bob",
        execution_deadline_at=harness.clock.now + timedelta(seconds=30),
    )
    healthy = await harness.submit(harbor_plan, name="run-c", workspace="third", creator="user:carol")
    jobs_for = harness.reconciler._jobs_for

    opened = 0

    def broken_for_b(workspace, run):
        nonlocal opened
        opened += workspace == "broken"
        if workspace == "broken" and opened > 1:  # the settle phase opened it; the grant phase can't
            raise RuntimeError("the Jobs client could not be opened")
        return jobs_for(workspace, run)

    monkeypatch.setattr(harness.reconciler, "_jobs_for", broken_for_b)
    seen: list[TasksetRunEntity] = []

    async def at_the_first_create() -> None:
        await while_a_call_is_out()
        seen.append(await harness.run(changed))

    jobs.script("create", at_the_first_create)
    report = await harness.cycle()

    assert report.created == 2 and await harness.phases(skipped) == ["image_ready"]
    assert await harness.phases(healthy) == ["registered", "registered"]
    assert snapshot_of(seen[0]).task_jobs == {HelixJobStatus.ACTIVE: 1}  # published during run c's first create


async def test_a_restarted_controller_reports_a_run_it_cant_list_as_unverified(
    entity_store, store, jobs, harbor_plan, monkeypatch
):
    """Run a's snapshot write failed, then the controller restarted, and the new process can't list run a's
    members. It never settled the run, so it can't say whether its stored progress is current: the report
    counts it as unverified, from what the cycle already has, without reading anything more."""
    harness = Harness(entity_store, store, jobs, config())
    run = await harness.submit(harbor_plan, name="run-a")
    other = await harness.submit(harbor_plan, name="run-b")
    await harness.cycle()
    jobs.finish(task(run, 0), "active")
    write = store.write_progress
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    assert (await harness.cycle()).progress_behind == 1

    restarted = Harness(entity_store, store, jobs, config())
    restarted.plans, restarted.clock.now = harness.plans, harness.clock.now
    monkeypatch.setattr(store, "write_progress", write)
    list_members = store.list_all_members

    async def fails_for_a(listed):
        if listed.name == run.name:
            raise RuntimeError("the member list failed")
        return await list_members(listed)

    monkeypatch.setattr(store, "list_all_members", fails_for_a)
    reads = AsyncMock(wraps=entity_store.get)
    monkeypatch.setattr(entity_store, "get", reads)
    for _ in range(2):
        report = await restarted.cycle()
        assert (report.progress_behind, report.progress_unverified) == (0, 1)
    # Nothing is read for the listing that failed. A new process reads the cycle record once when it starts.
    assert [call.args[0] for call in reads.await_args_list] == [TasksetRunControllerEntity]

    monkeypatch.setattr(store, "list_all_members", list_members)
    report = await restarted.cycle()
    assert (report.progress_writes, report.progress_unverified) == (1, 0)
    assert (await stored_progress(restarted, other)).members == {MemberPhase.REGISTERED: 2}


async def test_a_run_waiting_for_its_bundle_counts_its_members_once_a_cycle(harness, harbor_plan, jobs, monkeypatch):
    """Every task has settled and the bundle Job is still running: the run stays open, cycle after cycle. Its
    final counts are needed by the write that ends it, not by a pass that only waits."""
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish_all("completed")
    await harness.cycle()  # the bundle Job is created
    assert (await harness.run(run)).phase is TasksetRunPhase.RUNNING
    count = Mock(wraps=controller_module.progress_snapshot)
    monkeypatch.setattr(controller_module, "progress_snapshot", count)

    report = await harness.cycle()

    assert (await harness.run(run)).phase is TasksetRunPhase.RUNNING and report.progress_writes == 0
    assert count.call_count <= 1


async def test_no_run_gets_two_snapshot_writes_in_a_cycle(harness, store, harbor_plan, jobs, monkeypatch):
    """Granted runs, a run with a create to retry and a run that only changed are each written at most once."""
    cycle = 0
    writes: dict[tuple[int, str], int] = {}
    real = store.write_progress

    async def counted(run, progress):
        writes[(cycle, run.name)] = writes.get((cycle, run.name), 0) + 1
        return await real(run, progress)

    monkeypatch.setattr(store, "write_progress", counted)
    a = await harness.submit(harbor_plan, name="run-a")
    jobs.script("create", None, timeout())  # run a's second create is left pending: retried later
    runs = [a]
    for cycle, name in enumerate(["run-b", "run-c", "run-d"], start=1):
        await harness.cycle()
        jobs.finish(task(a, 0), "active" if cycle == 1 else "completed")
        runs.append(await harness.submit(sized(harbor_plan, 1), name=name))
    cycle = 4
    await harness.cycle()

    assert writes and max(writes.values()) == 1
    assert {name for _, name in writes} == {run.name for run in runs}
    for run in runs:
        await stored_progress(harness, run)


async def test_a_shutdown_before_the_slots_are_handed_out_starts_no_create_and_no_snapshot_write(
    entity_store, store, jobs, harbor_plan, monkeypatch
):
    harness = Harness(entity_store, store, jobs, config())
    running = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish(task(running, 0), "active")
    queued = await harness.submit(harbor_plan, name="run-b")
    created = len(jobs.creates)
    stopping = False
    harness.reconciler._stop_requested = lambda: stopping
    plan_grants = harness.reconciler._plan_grants

    def planned_then_stopped(*args):
        nonlocal stopping
        stopping = True  # SIGTERM arrives once the runs have settled, before any slot is handed out
        return plan_grants(*args)

    monkeypatch.setattr(harness.reconciler, "_plan_grants", planned_then_stopped)
    report = await harness.cycle()

    assert report.grant_skipped == "shutting down" and report.grants == [] and len(jobs.creates) == created
    assert report.progress_writes == 0
    assert (await harness.run(queued)).progress is None


async def test_a_member_listing_failure_still_stores_the_other_runs_snapshots(harness, harbor_plan, jobs, monkeypatch):
    unlisted = await harness.submit(harbor_plan, name="run-a")
    listed = await harness.submit(harbor_plan, name="run-b")
    await harness.cycle()
    jobs.finish(task(listed, 0), "active")
    real = harness.store.list_all_members

    async def broken(run):
        if run.name == unlisted.name:
            raise RuntimeError("the member list failed")
        return await real(run)

    monkeypatch.setattr(harness.store, "list_all_members", broken)
    report = await harness.cycle()

    assert report.grant_skipped is not None and report.progress_writes == 1
    monkeypatch.setattr(harness.store, "list_all_members", real)
    assert (await stored_progress(harness, listed)).task_jobs == {HelixJobStatus.ACTIVE: 1, HelixJobStatus.CREATED: 1}


@pytest.mark.parametrize("failing_write", ["intent", "registered"])
async def test_a_registration_whose_member_write_fails_withholds_the_snapshot(
    harness, store, harbor_plan, jobs, monkeypatch, failing_write
):
    """The intent's write, or the registered write after the Job was created, raises without being stored. The
    run keeps its start's snapshot for the cycle; the next cycle lists the members and stores the counts."""
    run = await harness.submit(harbor_plan, name="run-a")
    fail_one_member_write(
        store,
        monkeypatch,
        # The registered write of task 0, or the intent of task 1 once task 0 is registered: either way a
        # member write has already been applied, so the members in hand differ from the start's snapshot.
        when=lambda member, changes: (
            "phase" in changes if failing_write == "registered" else "phase" not in changes and member.task_index == 1
        ),
        error=RuntimeError("write failed"),
        stored=False,
    )
    report = await harness.cycle()

    assert report.progress_writes == 0 and report.progress_behind == 1
    behind = (await harness.run(run)).progress
    assert behind is not None and behind.members == {MemberPhase.IMAGE_READY: 2} and behind.queued == 2
    assert jobs.creates == [task(run, 0)]
    if failing_write == "registered":
        assert report.used == 1  # the stored intent holds its slot

    await harness.cycle()

    assert jobs.creates.count(task(run, 0)) == 1  # adopted, never created twice
    assert (await stored_progress(harness, run)).members == {MemberPhase.REGISTERED: 2}


@pytest.mark.parametrize("failing", ["start", "job request"])
async def test_a_registration_that_fails_before_any_member_write_still_shows_the_queued_tasks(
    harness, store, harbor_plan, monkeypatch, failing
):
    """Nothing was written to a member, so the members in hand are what is stored: the run's queued tasks are
    published, by the end-of-cycle write when the start failed, by the start write when the Job request did."""
    run = await harness.submit(harbor_plan, name="run-a")
    if failing == "start":
        monkeypatch.setattr(store, "start", AsyncMock(side_effect=RuntimeError("the run's write failed")))
    else:
        broken = AsyncMock(side_effect=RuntimeError("the Job request can't be built"))
        monkeypatch.setattr("nemo_evals.taskset_runs.task_jobs.task_job_request", broken)

    report = await harness.cycle()

    assert report.progress_writes == (1 if failing == "start" else 0)
    progress = await stored_progress(harness, run)
    assert progress.members == {MemberPhase.IMAGE_READY: 2} and progress.queued == 2


async def test_a_start_whose_reply_was_lost_keeps_its_snapshot_and_refuses_the_later_one(
    harness, store, harbor_plan, monkeypatch, run_writes
):
    """The start is stored, snapshot included, but the cycle still holds the accepted run. Its end-of-cycle write
    carries that old version and is refused; the next cycle stores the registrations."""
    run = await harness.submit(harbor_plan, name="run-a")
    real = store.start

    async def commit_then_lose_the_reply(*args, **kwargs):
        await real(*args, **kwargs)
        raise httpx.ReadTimeout("reply lost")

    monkeypatch.setattr(store, "start", commit_then_lose_the_reply)
    report = await harness.cycle()

    stored = await harness.run(run)
    assert stored.phase is TasksetRunPhase.RUNNING and report.progress_writes == 0
    assert (await stored_progress(harness, run)).members == {MemberPhase.IMAGE_READY: 2}
    assert [write.phase.value for write in run_writes] == ["running", "accepted"]  # stored, then refused

    monkeypatch.setattr(store, "start", real)
    await harness.cycle()
    assert (await stored_progress(harness, run)).members == {MemberPhase.REGISTERED: 2}


# ---- the controller's cycle record -------------------------------------------------------------------------


async def test_every_finished_cycle_records_itself_with_one_write(
    harness, harbor_plan, jobs, entity_store, monkeypatch
):
    """One write a cycle for the whole controller, whatever the number of runs or changes. It is read once when
    the process starts, and once more before the first write on a platform that has no record yet."""
    writes: list[TasksetRunControllerEntity] = []
    reads = 0
    create, update, get = entity_store.create, entity_store.update, entity_store.get

    async def counted_create(entity):
        if isinstance(entity, TasksetRunControllerEntity):
            writes.append(entity.model_copy(deep=True))
        return await create(entity)

    async def counted_update(entity, **kwargs):
        if isinstance(entity, TasksetRunControllerEntity):
            writes.append(entity.model_copy(deep=True))
        return await update(entity, **kwargs)

    async def counted_get(entity_type, *args, **kwargs):
        nonlocal reads
        reads += entity_type is TasksetRunControllerEntity
        return await get(entity_type, *args, **kwargs)

    monkeypatch.setattr(entity_store, "create", counted_create)
    monkeypatch.setattr(entity_store, "update", counted_update)
    monkeypatch.setattr(entity_store, "get", counted_get)

    await harness.cycle()  # no runs at all
    assert [(w.cycle_started_at, w.cycle_finished_at, w.interval_seconds) for w in writes] == [(T0, T0, 20.0)]

    for n in range(20):
        await harness.submit(harbor_plan, name=f"run-{n:02d}")
    await harness.cycle()  # 20 runs start
    await harness.cycle()  # nothing changes
    jobs.finish("run-00-task-0", "active")
    await harness.cycle()  # one run changes

    assert len(writes) == 4 and reads == 2
    assert [w.cycle_finished_at for w in writes] == [T0 + n * CYCLE for n in range(4)]
    stored = await harness.store.find_controller()
    assert stored is not None and stored.cycle_finished_at == T0 + 3 * CYCLE


async def test_a_cycle_that_cant_list_its_runs_records_nothing(harness, harbor_plan, monkeypatch):
    """A controller that can't read its runs must look stopped: its last record stays as it was."""
    await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    monkeypatch.setattr(harness.store, "list_open_runs", AsyncMock(side_effect=RuntimeError("Entity Store is down")))

    await harness.cycle()
    await harness.cycle()

    stored = await harness.store.find_controller()
    assert stored is not None and stored.cycle_finished_at == T0


@pytest.mark.parametrize("stops_after", [0, 2])
async def test_a_cycle_cut_short_by_a_shutdown_records_nothing(entity_store, store, jobs, harbor_plan, stops_after):
    """Cut short while settling, or after it: either way the cycle didn't finish its snapshots."""
    harness = Harness(entity_store, store, jobs, config())
    await harness.submit(harbor_plan, name="run-a")
    asked = 0

    def stop_requested() -> bool:
        nonlocal asked
        asked += 1
        return asked > stops_after

    harness.reconciler._stop_requested = stop_requested
    await harness.cycle()

    assert await store.find_controller() is None


async def test_a_failed_cycle_record_never_fails_the_cycle_and_the_next_one_writes_it(
    harness, store, harbor_plan, jobs, monkeypatch
):
    run = await harness.submit(harbor_plan, name="run-a")
    real = store.record_cycle
    monkeypatch.setattr(store, "record_cycle", AsyncMock(side_effect=RuntimeError("Entity Store is down")))

    report = await harness.cycle()

    assert report.created == 2 and report.progress_writes == 1  # the cycle did all its work
    assert await store.find_controller() is None
    await stored_progress(harness, run)

    monkeypatch.setattr(store, "record_cycle", real)
    await harness.cycle()
    stored = await store.find_controller()
    assert stored is not None and stored.cycle_finished_at == T0 + CYCLE


async def test_a_cycle_record_another_controller_wrote_is_read_again(harness, store, entity_store):
    """Two controllers overlap during a restart. This one's write is refused once; it then reads the record
    again and carries on, instead of losing every cycle."""
    await harness.cycle()
    theirs = await store.find_controller()
    assert theirs is not None
    await entity_store.update(theirs)  # the other controller's write: this one's copy is now old

    await harness.cycle()  # refused, and only logged
    assert (await store.find_controller()).cycle_finished_at == T0

    await harness.cycle()
    assert (await store.find_controller()).cycle_finished_at == T0 + 2 * CYCLE


async def test_the_cycle_record_holds_the_cycles_own_start_finish_and_interval(make_harness, harbor_plan, jobs):
    """The cycle spends 40 s creating task Jobs: its record says when it finished, not when it began."""
    harness = make_harness(interval_seconds=7.5)
    await harness.submit(harbor_plan, name="run-a")
    jobs.script("create", lambda: setattr(harness.clock, "now", T0 + timedelta(seconds=40)))

    await harness.cycle()

    record = await harness.store.find_controller()
    assert record is not None
    assert (record.cycle_started_at, record.cycle_finished_at) == (T0, T0 + timedelta(seconds=40))
    assert record.interval_seconds == 7.5


async def test_a_cycle_that_cant_list_a_runs_members_records_nothing(harness, harbor_plan, monkeypatch):
    """The controller isn't watching that run, and grants nothing while it can't: it must come to look stopped."""
    unlisted = await harness.submit(harbor_plan, name="run-a")
    await harness.submit(harbor_plan, name="run-b")
    await harness.cycle()
    real = harness.store.list_all_members

    async def broken(run):
        if run.name == unlisted.name:
            raise RuntimeError("the member list failed")
        return await real(run)

    monkeypatch.setattr(harness.store, "list_all_members", broken)
    await harness.cycle()
    await harness.cycle()
    stored = await harness.store.find_controller()
    assert stored is not None and stored.cycle_finished_at == T0

    monkeypatch.setattr(harness.store, "list_all_members", real)
    await harness.cycle()
    stored = await harness.store.find_controller()
    assert stored is not None and stored.cycle_finished_at == T0 + 3 * CYCLE


async def test_a_failed_snapshot_write_is_counted_behind_and_the_cycle_still_records_itself(
    harness, store, harbor_plan, jobs, monkeypatch
):
    """A failed snapshot write leaves the run showing last cycle's counts until the next cycle stores them. The
    cycle counts it for its log line and still records that it finished, naming the run as behind."""
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "active")
    real = store.write_progress
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))

    report = await harness.cycle()

    assert (report.progress_writes, report.progress_behind) == (0, 1)
    record = await store.find_controller()
    assert record is not None and record.cycle_finished_at == T0 + CYCLE
    assert record.behind == {"default": {"run-a": T0 + CYCLE}}

    monkeypatch.setattr(store, "write_progress", real)
    report = await harness.cycle()
    assert (report.progress_writes, report.progress_behind) == (1, 0)
    await stored_progress(harness, run)


async def test_a_run_that_was_already_going_gets_its_first_snapshot_in_an_idle_cycle(
    harness, harbor_plan, entity_store
):
    """A run from before snapshots were stored: started, its tasks registered, no snapshot, and nothing changing.
    The first cycle after the upgrade stores one all the same."""
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    await entity_store.update((await harness.run(run)).model_copy(update={"progress": None}))

    report = await harness.cycle()  # no Job changed

    assert report.progress_writes == 1 and report.progress_behind == 0
    assert (await stored_progress(harness, run)).members == {MemberPhase.REGISTERED: 2}


# ---- a snapshot that can't be counted or stored must not stop the cycle -------------------------------------


async def test_rewards_too_large_to_add_still_average_and_never_stop_another_runs_grants(
    make_harness, harbor_plan, jobs
):
    """Two tasks each report the finite reward 1e308. Their sum overflows a float; their mean does not.

    The run's snapshot is counted before the grant phase, so a failure to count it used to end the cycle
    there, and a run in another workspace got no slot."""
    harness = make_harness()
    big = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    for index in (0, 1):
        jobs.finish(task(big, index), "active")
        reports_trials(jobs, task(big, index), "succeeded", reward=1e308)
    waiting = await harness.submit(harbor_plan, name="run-b", workspace="other", creator="user:bob")

    report = await harness.cycle()

    assert report.created == 2 and report.grants == ["run-b", "run-b"]  # the other workspace's run got its slots
    counts = (await stored_progress(harness, big)).trial_counts
    assert counts is not None and counts.reward == 1e308
    assert (await stored_progress(harness, waiting)).members == {MemberPhase.REGISTERED: 2}


@pytest.mark.parametrize("cycles", [1, 2])
async def test_a_snapshot_that_cant_be_counted_costs_only_its_own_run(
    make_harness, harbor_plan, jobs, monkeypatch, cycles
):
    """Counting one run's snapshot raises, every cycle. That run shows its last snapshot and is reported behind;
    the cycle still grants, stores the other runs' snapshots and records itself."""
    harness = make_harness()
    broken = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    before = (await harness.run(broken)).progress
    jobs.finish(task(broken, 0), "active")
    real = controller_module.progress_snapshot

    def failing(members, **kwargs):
        if any(member.parent == broken.id for member in members):
            raise OverflowError("the counts can't be added")
        return real(members, **kwargs)

    monkeypatch.setattr(controller_module, "progress_snapshot", failing)
    other = await harness.submit(harbor_plan, name="run-b", workspace="other", creator="user:bob")

    for _ in range(cycles):
        report = await harness.cycle()

    assert report.progress_behind == 1
    assert (await harness.run(broken)).progress == before
    assert (await stored_progress(harness, other)).members == {MemberPhase.REGISTERED: 2}
    record = await harness.store.find_controller()
    assert record is not None and record.cycle_finished_at == T0 + cycles * CYCLE


async def test_a_run_whose_final_snapshot_cant_be_counted_ends_without_one(
    harness, harbor_plan, jobs, monkeypatch, run_writes
):
    """The snapshot is for display; the run's outcome must not wait on it. But no cycle comes after the end, so
    the counts stored while its tasks were registered would say so for good: the write that ends the run
    removes them, and the run reads as having no progress to show."""
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    assert snapshot_of(await harness.run(run)).members == {MemberPhase.REGISTERED: 2}
    jobs.finish_all("error")
    monkeypatch.setattr(controller_module, "progress_snapshot", Mock(side_effect=OverflowError("can't be added")))
    written = len(run_writes)

    await harness.cycle()

    ended = await harness.run(run)
    assert ended.phase is TasksetRunPhase.FAILED and ended.progress is None
    assert len(run_writes) == written + 1  # one write ended the run and removed the snapshot


async def test_a_run_whose_plan_cant_be_read_still_ends_when_its_final_snapshot_cant_be_counted(
    harness, harbor_plan, jobs, monkeypatch
):
    """The plan-free ending makes its own terminal write: it too must not wait on the count."""
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    assert (await harness.run(run)).progress is not None
    jobs.finish_all("error")
    harness.plan_errors[run.name] = PlanDigestMismatchError("ref", "a", "b")
    monkeypatch.setattr(controller_module, "progress_snapshot", Mock(side_effect=OverflowError("can't be added")))

    await harness.cycle()

    ended = await harness.run(run)
    assert ended.phase is TasksetRunPhase.FAILED and ended.progress is None
    assert ended.error is not None and ended.error.startswith("plan_unreadable")


async def test_a_run_whose_first_snapshot_cant_be_counted_still_starts(harness, harbor_plan, jobs, monkeypatch):
    run = await harness.submit(harbor_plan, name="run-a")
    monkeypatch.setattr(controller_module, "progress_snapshot", Mock(side_effect=OverflowError("can't be added")))

    report = await harness.cycle()

    assert report.created == 2 and (await harness.run(run)).phase is TasksetRunPhase.RUNNING
    assert await harness.phases(run) == ["registered", "registered"]


@pytest.mark.parametrize(
    "passes",
    [
        [RuntimeError("unexpected"), RuntimeError("unexpected")],
        [RuntimeError("unexpected"), None],  # only the pass before the grants
        [None, RuntimeError("unexpected")],  # only the pass after them
    ],
    ids=["both", "before-the-grants", "after-the-grants"],
)
async def test_a_snapshot_pass_that_fails_outright_never_stops_the_grants_and_isnt_recorded(
    make_harness, harbor_plan, monkeypatch, passes
):
    """Not one run's failure, which the pass handles itself, but the pass raising as a whole: a defect. The
    cycle still hands out its slots, in every workspace. It is not recorded as finished, whichever of its two
    passes failed: a controller that stores no snapshots must come to look stale, not vouch for them."""
    harness = make_harness()
    await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    waiting = await harness.submit(harbor_plan, name="run-b", workspace="other", creator="user:bob")
    monkeypatch.setattr(harness.reconciler, "_write_snapshots", AsyncMock(side_effect=passes))

    report = await harness.cycle()

    assert report.created == 2 and report.grants == ["run-b", "run-b"]
    assert await harness.phases(waiting) == ["registered", "registered"]
    record = await harness.store.find_controller()
    assert record is not None and record.cycle_finished_at == T0  # the cycle before it, still


async def test_trials_that_cant_be_counted_never_keep_a_task_from_settling_or_its_run_from_ending(
    harness, harbor_plan, jobs, monkeypatch
):
    """Trial counts are for display, and they are read while a task settles. A report the controller can't
    count leaves the task its last counts; the task still settles and the run still ends."""
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    before = [member.trial_counts for member in await harness.members(run)]
    for index in (0, 1):
        reports_trials(jobs, task(run, index), "errored", reward=1.0)
    jobs.finish_all("error")
    monkeypatch.setattr(controller_module, "count_trials", Mock(side_effect=ValueError("-inf + inf in fsum")))

    await harness.cycle()

    assert await harness.phases(run) == ["failed", "failed"]
    assert [member.trial_counts for member in await harness.members(run)] == before
    assert (await harness.run(run)).phase is TasksetRunPhase.FAILED


# ---- what the cycle record says ----------------------------------------------------------------------------


async def test_a_queued_run_whose_first_snapshot_write_failed_is_reported_behind(
    make_harness, store, harbor_plan, monkeypatch
):
    """The run has members and shows no progress at all, because the write that would have stored its first
    snapshot failed. The cycle counts it as a run it could not bring up to date, shown or not."""
    harness = make_harness(max_cluster_concurrent_jobs=2)
    await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()  # run a holds both slots
    queued = await harness.submit(harbor_plan, name="run-b")
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))

    report = await harness.cycle()

    assert await harness.phases(queued) == ["image_ready", "image_ready"]
    assert (await harness.run(queued)).progress is None
    assert report.progress_behind == 1
    record = await store.find_controller()
    assert record is not None and record.behind == {}  # it shows nothing yet: unavailable, not stale


async def test_a_run_waiting_for_its_plan_to_get_a_first_snapshot_is_reported_behind(harness, harbor_plan):
    """Its members exist but its first snapshot is withheld until its plan is read: that too is a run the cycle
    could not bring up to date."""
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    await harness.entity_store.update((await harness.run(run)).model_copy(update={"progress": None}))
    harness.plan_errors[run.name] = RuntimeError("Files is down")

    report = await harness.cycle()

    assert (await harness.run(run)).progress is None and report.progress_behind == 1


async def test_a_snapshot_that_keeps_failing_is_named_stale_while_the_controller_keeps_finishing_cycles(
    make_harness, store, harbor_plan, jobs, monkeypatch
):
    """Run a's snapshot write fails in six cycles running, 90 seconds. The controller is alive, so ``stale``
    stays false; but run a's counts stopped moving, and it is named once that has lasted three intervals, in
    its own workspace only. The first write that succeeds takes it off the list."""
    harness = make_harness()
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.submit(harbor_plan, name="run-b", workspace="other", creator="user:bob")
    await harness.cycle()
    before = (await harness.run(run)).progress
    jobs.finish(task(run, 0), "active")  # run a's counts change; run b's don't
    real = store.write_progress
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    failing_since = harness.clock.now

    statuses = []
    for _ in range(6):
        await harness.cycle()
        record = await store.find_controller()
        statuses.append(to_controller_status(record, workspace="default", now=harness.clock.now))

    assert (await harness.run(run)).progress == before  # the counts never moved
    assert record is not None and record.behind == {"default": {"run-a": failing_since}}
    assert [status.stale for status in statuses] == [False] * 6  # every cycle finished and was recorded
    assert [status.stale_runs for status in statuses] == [[], [], [], [], ["run-a"], ["run-a"]]  # 75 s, 90 s
    elsewhere = to_controller_status(record, workspace="other", now=harness.clock.now)
    assert (elsewhere.stale, elsewhere.stale_runs) == (False, [])

    monkeypatch.setattr(store, "write_progress", real)
    await harness.cycle()
    record = await store.find_controller()
    assert record is not None and record.behind == {}
    assert to_controller_status(record, workspace="default", now=harness.clock.now).stale_runs == []
    assert (await stored_progress(harness, run)).task_jobs[HelixJobStatus.ACTIVE] == 1


@pytest.mark.parametrize("unrecorded", ["another run's members can't be listed", "the record can't be written"])
async def test_a_run_behind_through_cycles_that_record_nothing_is_stale_once_recording_resumes(
    make_harness, store, harbor_plan, jobs, monkeypatch, unrecorded
):
    """Run a's snapshot write fails in every cycle while, for another reason, no cycle is recorded. When that
    other failure ends, run a has still been behind since its first failure: the first recorded cycle must
    name it stale, not start its clock again."""
    harness = make_harness()
    behind = await harness.submit(harbor_plan, name="run-a")
    other = await harness.submit(harbor_plan, name="run-b", workspace="other", creator="user:bob")
    await harness.cycle()
    before = (await harness.run(behind)).progress
    jobs.finish(task(behind, 0), "active")
    failing_since = harness.clock.now
    write, list_members, record_cycle = store.write_progress, store.list_all_members, store.record_cycle

    async def fails_for_a(run, progress):
        if run.name == behind.name:
            raise RuntimeError("write failed")
        return await write(run, progress)

    async def fails_for_b(run):
        if run.name == other.name:
            raise RuntimeError("the member list failed")
        return await list_members(run)

    monkeypatch.setattr(store, "write_progress", fails_for_a)
    if unrecorded.startswith("another run"):
        monkeypatch.setattr(store, "list_all_members", fails_for_b)
    else:
        monkeypatch.setattr(store, "record_cycle", AsyncMock(side_effect=RuntimeError("Entity Store refused it")))
    for _ in range(5):
        await harness.cycle()
    unrecorded_for = to_controller_status(await store.find_controller(), workspace="default", now=harness.clock.now)
    assert unrecorded_for.stale is True  # no cycle has been recorded for 75 s

    monkeypatch.setattr(store, "list_all_members", list_members)
    monkeypatch.setattr(store, "record_cycle", record_cycle)
    await harness.cycle()

    record = await store.find_controller()
    assert record is not None and record.behind == {"default": {"run-a": failing_since}}
    status = to_controller_status(record, workspace="default", now=harness.clock.now)
    assert (status.stale, status.stale_runs) == (False, ["run-a"])
    assert (await harness.run(behind)).progress == before


async def test_a_run_that_first_fails_after_a_wide_failure_cleared_is_not_stale(
    harness, store, harbor_plan, jobs, monkeypatch
):
    """More runs were behind than the record names, for longer than three intervals; then all of them
    recovered. A different run that now misses one write has been behind for one cycle, whatever the record
    said about runs it could not name."""
    monkeypatch.setattr(store_module, "MAX_BEHIND_LISTED", 2)
    wide = [await harness.submit(harbor_plan, name=f"run-{name}") for name in "abc"]
    newcomer = await harness.submit(harbor_plan, name="run-d")
    await harness.cycle()
    for run in wide:
        jobs.finish(task(run, 0), "active")
    real = store.write_progress
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    for _ in range(5):
        await harness.cycle()
    record = await store.find_controller()
    assert record is not None and record.more_behind_since == T0 + CYCLE
    assert to_controller_status(record, workspace="default", now=harness.clock.now).stale is True

    jobs.finish(task(newcomer, 0), "active")

    async def fails_for_the_newcomer(run, progress):
        if run.name == newcomer.name:
            raise RuntimeError("write failed")
        return await real(run, progress)

    monkeypatch.setattr(store, "write_progress", fails_for_the_newcomer)
    first_failure = harness.clock.now
    await harness.cycle()  # the three recover in the very cycle the newcomer first fails

    record = await store.find_controller()
    assert record is not None and record.behind == {"default": {"run-d": first_failure}}
    assert record.more_behind_since is None
    status = to_controller_status(record, workspace="default", now=harness.clock.now)
    assert (status.stale, status.stale_runs) == (False, [])


async def test_a_restarted_controller_dates_a_run_the_last_record_does_not_name_from_its_own_first_cycle(
    entity_store, store, jobs, harbor_plan, monkeypatch
):
    """A new process has no history. A run the last record names keeps the time recorded for it; one it does
    not name is behind since the new process's first cycle, the first that saw it fail."""
    harness = Harness(entity_store, store, jobs, config())
    named = await harness.submit(harbor_plan, name="run-a")
    unnamed = await harness.submit(harbor_plan, name="run-b")
    await harness.cycle()
    last_recorded = harness.clock.now
    jobs.finish(task(named, 0), "active")
    real = store.write_progress
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    await harness.cycle()  # recorded: names run a
    jobs.finish(task(unnamed, 0), "active")
    harness.clock.now += timedelta(seconds=90)  # the old process is gone

    restarted = Harness(entity_store, store, jobs, config())
    restarted.plans, restarted.clock.now = harness.plans, harness.clock.now
    restarted_at = restarted.clock.now
    await restarted.cycle()

    record = await store.find_controller()
    assert record is not None
    assert record.behind == {"default": {"run-a": last_recorded, "run-b": restarted_at}}
    monkeypatch.setattr(store, "write_progress", real)


async def test_progress_writes_that_time_out_never_hold_a_cycle_past_their_budget(
    make_harness, store, harbor_plan, jobs, monkeypatch
):
    """Twelve runs have a snapshot due, beside four that changed nothing, and every write times out. A pass
    spends its budget on them and no more, so the next cycle, and the slots it hands out to a run submitted
    meanwhile, are not kept waiting for all twelve. The ones a pass had no time for are counted behind, and
    the next pass starts with them."""
    elapsed = 0.0
    monkeypatch.setattr(controller_module, "PROGRESS_WRITE_BUDGET_SECONDS", 25.0)
    monkeypatch.setattr(controller_module, "_monotonic", lambda: elapsed)
    harness = make_harness(settle_concurrency=2)
    unchanged = [await harness.submit(sized(harbor_plan, 1), name=f"run-a{n}") for n in range(4)]
    runs = [await harness.submit(sized(harbor_plan, 1), name=f"run-b{n:02d}") for n in range(12)]
    await harness.cycle()
    for run in runs:
        jobs.finish(task(run, 0), "active")
    passes: list[list[str]] = [[]]

    async def times_out(run, progress):
        nonlocal elapsed
        passes[-1].append(run.name)
        await asyncio.sleep(0)
        elapsed += 10.0  # the client's timeout
        raise httpx.ReadTimeout("the snapshot write timed out")

    monkeypatch.setattr(store, "write_progress", times_out)
    report = await harness.cycle()

    # Two at a time: two time out at 10 s and 20 s, two more at 30 s and 40 s, and by then the budget is spent.
    assert passes[-1] == ["run-b00", "run-b01", "run-b02", "run-b03"] and report.progress_behind == 12
    submitted = await harness.submit(sized(harbor_plan, 1), name="run-new", workspace="other", creator="user:bob")
    passes.append([])
    report = await harness.cycle()
    assert report.grants == ["run-new"] and await harness.phases(submitted) == ["registered"]
    for _ in range(4):
        await harness.cycle()
    attempted = [name for name in passes[-1] if name != "run-new"]
    # Each pass starts with the runs the one before it left out: every run gets its turn before any gets two.
    assert attempted[:12] == [f"run-b{n:02d}" for n in range(4, 12)] + [f"run-b{n:02d}" for n in range(4)]
    assert not {run.name for run in unchanged} & set(passes[0] + passes[-1])


async def test_a_restarted_controller_keeps_the_time_the_last_record_names_for_a_run(
    entity_store, store, jobs, harbor_plan, monkeypatch
):
    """Run a has been behind through five recorded cycles when the controller restarts. The record names it
    since the first of them, well before the last recorded cycle began: that is still its time, so it stays in
    the stale runs instead of dropping out for three intervals after every restart."""
    harness = Harness(entity_store, store, jobs, config())
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "active")
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    failing_since = harness.clock.now
    for _ in range(5):
        await harness.cycle()

    restarted = Harness(entity_store, store, jobs, config())
    restarted.plans, restarted.clock.now = harness.plans, harness.clock.now
    await restarted.cycle()

    record = await store.find_controller()
    assert record is not None and record.behind == {"default": {"run-a": failing_since}}
    assert record.cycle_started_at > failing_since + 3 * CYCLE  # not the fallback: the record's own start is later
    status = to_controller_status(record, workspace="default", now=restarted.clock.now)
    assert status.stale_runs == ["run-a"]


async def test_a_restarted_controller_keeps_the_time_of_runs_the_last_record_could_not_name(
    entity_store, store, jobs, harbor_plan, monkeypatch
):
    """More runs are behind than the record names when the controller restarts, and every write keeps
    failing. The new process can't tell which runs the record left out, so the record's time for them stands:
    the status stays stale instead of reading current for three intervals. It is dropped with the first
    record that names every run behind."""
    monkeypatch.setattr(store_module, "MAX_BEHIND_LISTED", 2)
    harness = Harness(entity_store, store, jobs, config())
    runs = [await harness.submit(harbor_plan, name=f"run-{name}") for name in "abc"]
    await harness.cycle()
    for run in runs:
        jobs.finish(task(run, 0), "active")
    real = store.write_progress
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    for _ in range(5):
        await harness.cycle()
    last = await store.find_controller()
    assert last is not None and last.more_behind_since is not None

    restarted = Harness(entity_store, store, jobs, config())
    restarted.plans, restarted.clock.now = harness.plans, harness.clock.now
    await restarted.cycle()

    record = await store.find_controller()
    assert record is not None and record.more_behind_since == last.more_behind_since
    assert to_controller_status(record, workspace="default", now=restarted.clock.now).stale is True

    async def fails_for_one(run, progress):
        if run.name == "run-c":
            raise RuntimeError("write failed")
        return await real(run, progress)

    monkeypatch.setattr(store, "write_progress", fails_for_one)
    await restarted.cycle()

    record = await store.find_controller()
    assert record is not None and list(record.behind["default"]) == ["run-c"]
    assert record.more_behind_since is None
    monkeypatch.setattr(store, "write_progress", real)


async def test_a_run_a_restarted_controller_has_seen_current_starts_its_own_clock(
    entity_store, store, jobs, harbor_plan, monkeypatch
):
    """Only a failure whose age the new process can't know is dated from the last record. Once it has seen a
    run current, a later failure of that run is dated from the cycle that failed it, however old the record."""
    harness = Harness(entity_store, store, jobs, config())
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()

    restarted = Harness(entity_store, store, jobs, config())
    restarted.plans, restarted.clock.now = harness.plans, harness.clock.now
    await restarted.cycle()  # run a is current
    restarted.clock.now += timedelta(hours=1)
    jobs.finish(task(run, 0), "active")
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    first_failure = restarted.clock.now
    await restarted.cycle()

    record = await store.find_controller()
    assert record is not None and record.behind == {"default": {"run-a": first_failure}}
    assert to_controller_status(record, workspace="default", now=restarted.clock.now).stale_runs == []


async def test_failures_seen_while_the_cycle_record_cant_be_read_keep_their_age(
    entity_store, store, jobs, harbor_plan, monkeypatch
):
    """A new process can't read the cycle record for 75 seconds, and all that time run a's snapshot write
    fails. What it saw itself does not depend on that read: when the read works again, run a has been behind
    since its first failure, not since the read recovered."""
    harness = Harness(entity_store, store, jobs, config())
    find_controller = store.find_controller
    monkeypatch.setattr(store, "find_controller", AsyncMock(side_effect=RuntimeError("Entity Store timed out")))
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "active")
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    failing_since = harness.clock.now
    for _ in range(5):
        await harness.cycle()

    monkeypatch.setattr(store, "find_controller", find_controller)
    assert await store.find_controller() is None  # nothing could be recorded meanwhile
    await harness.cycle()

    record = await store.find_controller()
    assert record is not None and record.behind == {"default": {"run-a": failing_since}}
    status = to_controller_status(record, workspace="default", now=harness.clock.now)
    assert (status.stale, status.stale_runs) == (False, ["run-a"])


async def test_a_run_newer_than_the_last_record_is_never_dated_before_it_was_last_current(
    entity_store, store, jobs, harbor_plan, monkeypatch
):
    """The last record is an hour old when a new process starts. A run submitted since then misses its first
    snapshot write. Whatever the record can't rule out, the run was current when its stored snapshot was
    written, and it did not exist an hour ago: it has been behind since this cycle, and is not stale."""
    harness = Harness(entity_store, store, jobs, config())
    await harness.cycle()  # records a cycle, with no run
    harness.clock.now += timedelta(hours=1)
    restarted = Harness(entity_store, store, jobs, config())
    restarted.clock.now = harness.clock.now
    await restarted.submit(harbor_plan, name="run-new", accepted_at=restarted.clock.now)
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    first_failure = restarted.clock.now

    await restarted.cycle()  # its start stores its queued tasks; the write of its registrations fails

    record = await store.find_controller()
    assert record is not None and record.behind == {"default": {"run-new": first_failure}}
    assert to_controller_status(record, workspace="default", now=restarted.clock.now).stale_runs == []


async def test_a_run_reusing_the_name_of_a_deleted_one_gets_its_own_time(
    harness, entity_store, store, harbor_plan, jobs, monkeypatch
):
    """Run a has been behind for a while. It is deleted, and a new run reuses its name. The new run shares
    nothing with the old one: when it falls behind it is recorded from its own first failure."""
    old = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish(task(old, 0), "active")
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    old_failure = harness.clock.now
    for _ in range(3):
        await harness.cycle()
    record = await store.find_controller()
    assert record is not None and record.behind == {"default": {"run-a": old_failure}}

    for member in await harness.members(old):
        await entity_store.delete(TasksetRunMemberEntity, member.name, workspace=member.workspace, parent=member.parent)
    await entity_store.delete(TasksetRunEntity, old.name, workspace=old.workspace)
    jobs.jobs.clear()
    new = await harness.submit(harbor_plan, name="run-a")
    assert new.id != old.id
    new_failure = harness.clock.now
    await harness.cycle()  # its start stores its queued tasks; the write of its registrations fails

    record = await store.find_controller()
    assert record is not None and record.behind == {"default": {"run-a": new_failure}}


async def test_a_snapshot_stored_late_in_a_long_cycle_is_not_behind_since_the_cycle_began(
    harness, store, harbor_plan, monkeypatch
):
    """Listing the open runs takes 58 seconds. The run then starts, which stores its queued tasks, and the
    write of its registrations fails. Its stored counts were written two seconds ago, not when the cycle
    began: it has been behind since then, and is not stale."""
    await harness.submit(harbor_plan, name="run-a")
    real = harness.store.list_open_runs

    async def slow():
        runs = await real()
        harness.clock.now += timedelta(seconds=58)
        return runs

    monkeypatch.setattr(harness.store, "list_open_runs", slow)
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    await harness.cycle()

    record = await store.find_controller()
    assert record is not None and record.cycle_started_at == T0
    assert record.behind == {"default": {"run-a": T0 + timedelta(seconds=58)}}
    two_seconds_later = T0 + timedelta(seconds=60)
    assert to_controller_status(record, workspace="default", now=two_seconds_later).stale_runs == []


async def test_a_restarted_controller_keeps_a_recorded_run_its_first_listing_misses(
    entity_store, store, jobs, harbor_plan, monkeypatch
):
    """Run a is recorded as behind when the controller restarts. The new process's first listing of open runs
    misses it, as a paged listing can. The new process has not seen the run current, so when the run is
    listed again and its write fails again it still has the time the last process recorded for it."""
    harness = Harness(entity_store, store, jobs, config())
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "active")
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    failing_since = harness.clock.now
    await harness.cycle()
    recorded = await store.find_controller()
    assert recorded is not None and recorded.behind == {"default": {"run-a": failing_since}}

    restarted = Harness(entity_store, store, jobs, config())
    restarted.plans, restarted.clock.now = harness.plans, harness.clock.now
    list_open_runs = store.list_open_runs
    monkeypatch.setattr(store, "list_open_runs", AsyncMock(return_value=[]))  # the scan skipped it
    await restarted.cycle()

    monkeypatch.setattr(store, "list_open_runs", list_open_runs)
    await restarted.cycle()
    record = await store.find_controller()
    assert record is not None and record.behind == {"default": {"run-a": failing_since}}


async def test_a_snapshot_write_that_fails_once_is_never_named_stale(harness, store, harbor_plan, jobs, monkeypatch):
    """One failed write is inside the documented bound: the next cycle stores the snapshot."""
    run = await harness.submit(harbor_plan, name="run-a")
    await harness.cycle()
    jobs.finish(task(run, 0), "active")
    real = store.write_progress
    monkeypatch.setattr(store, "write_progress", AsyncMock(side_effect=RuntimeError("write failed")))
    await harness.cycle()
    record = await store.find_controller()
    assert record is not None and record.behind == {"default": {"run-a": T0 + CYCLE}}
    assert to_controller_status(record, workspace="default", now=harness.clock.now).stale_runs == []

    monkeypatch.setattr(store, "write_progress", real)
    await harness.cycle()

    record = await store.find_controller()
    assert record is not None and record.behind == {}


async def test_the_cycle_record_starts_before_the_open_runs_are_listed(harness, harbor_plan, monkeypatch):
    """Listing the open runs is part of the cycle: a list that takes 30 s shows as 30 s of cycle."""
    await harness.submit(harbor_plan, name="run-a")
    real = harness.store.list_open_runs

    async def slow():
        runs = await real()
        harness.clock.now += timedelta(seconds=30)
        return runs

    monkeypatch.setattr(harness.store, "list_open_runs", slow)
    await harness.cycle()

    record = await harness.store.find_controller()
    assert record is not None
    assert (record.cycle_started_at, record.cycle_finished_at) == (T0, T0 + timedelta(seconds=30))
