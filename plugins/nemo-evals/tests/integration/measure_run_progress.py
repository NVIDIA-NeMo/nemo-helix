# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Measure what the stored run-progress snapshot costs and how fresh it is, against a running platform.

Not a test and never collected: it takes minutes and prints numbers instead of asserting a budget. Start an
auth-off platform that does not run the taskset-run controller, then point this script at it, from the
repository root::

    uv run python plugins/nemo-evals/tests/integration/launch_test_platform.py --port 18094
    uv run python plugins/nemo-evals/tests/integration/measure_run_progress.py --base-url http://localhost:18094

``--polling`` measures a dashboard's run-page poll over the real Entity Store, for each ``--runs`` page size with
``--members`` members per run and each ``--viewers`` count polling at once:

- before: the read the run list made on every ``progress=true`` request until snapshots were stored, which lists
  the runs and then every member page of every run, ten runs at a time;
- after: the same request now, one run list, and the evals route end to end.

It reports the Entity Store requests, member records and response bytes behind one poll, and the poll's latency.

``--poll-route WORKSPACE`` only times the run-list route for a workspace ``--polling`` seeded. Serve the same data
directory from a checkout of another revision and run it there for a like-for-like latency of the route itself.

``--freshness`` and ``--load`` run the real reconciler against the real Entity Store with a stand-in Jobs service
whose creates take ``--create-seconds`` each, on the controller's own schedule (a cycle every
``interval_seconds``, or at once after a longer one; ``max_creates_per_cycle`` creates in a cycle).

- ``--freshness``: a run being started beside one that is already running. It reports, per cycle, how long after
  each member write the snapshot that counts it was stored, how long after a task Job changed status a client
  polling the evals route once a second saw it, the delay a failed snapshot write adds, and when the
  run-controller route turns stale once the controller stops.
- ``--load``: ``--load-runs`` runs of ``--members`` tasks each under steady work, where every cycle some task Jobs
  finish, the rest change status and the freed slots are refilled. It reports each cycle's duration, member lists
  and snapshot writes, and the snapshot's lag for runs that were and weren't being given slots.

Every run is created in a new workspace, so nothing here touches another workspace's records. One record is
platform-wide: ``--freshness`` writes the controller's cycle record while it runs, although its controller reads
only its own workspace, and puts it back as it found it at the end. ``--load`` writes none. Use a platform nobody
else is reading.
"""

import argparse
import asyncio
import importlib.util
import statistics
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import httpx
from nemo_evals.api.taskset_run_schemas import to_status
from nemo_evals.config import RunControllerConfig
from nemo_evals.jobs.agent_evaluate import DEFAULT_RESULT_NAME
from nemo_evals.taskset_runs.controller import NO_RETRY, TERMINAL_JOB_STATUSES, TasksetRunReconciler
from nemo_evals.taskset_runs.entities import (
    TERMINAL_RUN_PHASES,
    MemberPhase,
    TasksetRunControllerEntity,
    TasksetRunEntity,
    TasksetRunMemberEntity,
    TasksetRunProgress,
)
from nemo_evals.taskset_runs.progress import build_progress, progress_snapshot
from nemo_evals.taskset_runs.specs import TasksetRunPlan
from nemo_evals.taskset_runs.store import TasksetRunStore
from nemo_evals.taskset_runs.trials import TrialCounts, TrialPhase
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import ConflictError
from nemo_helix_plugin.client_provider import get_async_nemo_client, get_forwarding_headers
from nemo_helix_plugin.entities import EntityClientProtocol
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entity_client import NemoEntityConflictError, NemoEntityNotFoundError
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.jobs.schemas import FileStorageType, HelixJobResultResponse, HelixJobStatus
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest, HelixJobResponse
from nemo_helix_plugin.workspaces.client import AsyncWorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceRequest

RUN_CONTROLLER = "evals-taskset-runs"
ADMIN = "service:platform"
RUN_PAGE = 100
"""Runs on the page every poll here asks for; a seed larger than a page would never be listed whole."""
CYCLE_RECORD_FIELDS = (
    "cycle_started_at",
    "cycle_finished_at",
    "interval_seconds",
    "behind",
    "more_behind_since",
    "behind_workspaces",
)
"""What a controller writes to the platform's cycle record, and so what putting one back restores."""
#: Runs whose members the removed read path listed at once (``MAX_CONCURRENT_PROGRESS_READS``).
BEFORE_CONCURRENT_RUNS = 10
SEED_CONCURRENCY = 32


def _unit_test_helpers() -> ModuleType:
    """The unit tests' ``conftest.py``, loaded by path for its plan builders: it is not an importable module."""
    path = Path(__file__).parents[1] / "conftest.py"
    spec = importlib.util.spec_from_file_location("evals_unit_test_helpers", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@dataclass
class Meter:
    """The Entity Store responses one client received."""

    run_lists: int = 0
    member_lists: int = 0
    other: int = 0
    member_bytes: int = 0
    run_bytes: int = 0

    async def record(self, response: httpx.Response) -> None:
        body = await response.aread()
        url = str(response.request.url)
        if response.request.method != "GET":
            self.other += 1
        elif "taskset_run_member" in url:
            self.member_lists += 1
            self.member_bytes += len(body)
        elif "taskset_run" in url:
            self.run_lists += 1
            self.run_bytes += len(body)
        else:
            self.other += 1

    def reset(self) -> None:
        self.__dict__.update(Meter().__dict__)


@asynccontextmanager
async def service_client(base_url: str, meter: Meter | None = None) -> AsyncGenerator[AsyncNemoClient]:
    """The run controller's undelegated ``service:evals`` client, aimed at ``base_url`` and metered."""
    async with get_async_nemo_client(as_service="evals", internal=True) as template:
        headers = get_forwarding_headers(template)
    hooks: dict[str, list[Callable[..., Any]]] = {"response": [meter.record]} if meter is not None else {}
    async with (
        httpx.AsyncClient(event_hooks=hooks, timeout=120) as http,
        AsyncNemoClient(base_url=base_url, default_headers=headers, retry=NO_RETRY, http_client=http) as client,
    ):
        yield client


def run_store(client: AsyncNemoClient) -> TasksetRunStore:
    return TasksetRunStore(AsyncEntitiesClient.from_client(client), AsyncFilesClient.from_client(client))


async def check_platform(base_url: str) -> None:
    async with httpx.AsyncClient(base_url=base_url, timeout=10) as http:
        (await http.get("/health/ready")).raise_for_status()
        if (await http.get("/apis/auth/discovery")).raise_for_status().json()["auth_enabled"]:
            raise SystemExit(f"{base_url} has auth on; this script needs an auth-off platform")
        controllers = (await http.get("/status")).raise_for_status().json()["controllers"]["status"]
        if RUN_CONTROLLER in controllers:
            raise SystemExit(f"{base_url} runs {RUN_CONTROLLER}: it would act on the runs this script creates")


async def new_workspace(base_url: str, prefix: str) -> str:
    name = f"{prefix}-{uuid.uuid4().hex[:8]}"
    headers = {"X-NHX-Principal-Id": ADMIN, "X-NHX-Actor-Aliases": ADMIN, "X-NHX-Internal": "true"}
    async with AsyncWorkspacesClient(base_url=base_url, default_headers=headers, retry=NO_RETRY) as admin:
        await admin.create_workspace(body=CreateWorkspaceRequest(name=name))
    return name


def new_run(workspace: str) -> TasksetRunEntity:
    now = datetime.now(UTC)
    name = f"run-{uuid.uuid4().hex[:16]}"
    return TasksetRunEntity(
        name=name,
        workspace=workspace,
        plan_ref=f"{workspace}/{name}-plan#plan.json",
        # As an accepted run has: without it every run write would first look the plan's fileset up in Files.
        plan_fileset_id=f"fileset-{uuid.uuid4().hex}",
        plan_digest="0" * 64,
        taskset_ref=f"{workspace}/suite#1",
        request_digest="digest",
        accepted_at=now,
        timeout_seconds=3600,
        execution_deadline_at=now + timedelta(hours=1),
        finalization_deadline_at=now + timedelta(hours=2),
    )


def runs_url(base_url: str, workspace: str) -> str:
    return f"{base_url}/apis/evals/v2/workspaces/{workspace}/agent-evaluate/runs"


def _ms(seconds: Sequence[float]) -> str:
    ordered = sorted(seconds)
    p95 = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    return f"median {statistics.median(ordered) * 1000:.0f} ms, p95 {p95 * 1000:.0f} ms"


# ---- polling ------------------------------------------------------------------------------------------------


def _member(run: TasksetRunEntity, index: int) -> TasksetRunMemberEntity:
    """A member as a run in flight holds them: 40% succeeded, 35% registered with an active Job, 25% queued."""
    phase = (
        MemberPhase.SUCCEEDED
        if index % 20 < 8
        else MemberPhase.REGISTERED
        if index % 20 < 15
        else MemberPhase.IMAGE_READY
    )
    started = phase is not MemberPhase.IMAGE_READY
    member = TasksetRunMemberEntity(
        name=f"task-{index}",
        workspace=run.workspace,
        task_index=index,
        task_name=f"suite/task-{index}",
        phase=phase,
        task_job=f"{run.name}-task-{index}" if started else None,
        job_id=f"job-{uuid.uuid4().hex}" if started else None,
        job_status=(
            HelixJobStatus.COMPLETED if phase is MemberPhase.SUCCEEDED else HelixJobStatus.ACTIVE if started else None
        ),
        bundle_ref=f"{run.workspace}/job-fileset-{index}#results/a/agent-eval-results"
        if phase is MemberPhase.SUCCEEDED
        else None,
        create_sent_at=datetime.now(UTC) if started else None,
        trial_counts=(
            TrialCounts(total=1, phases={TrialPhase.SUCCEEDED: 1}, rewarded=1, reward=float(index % 2))
            if phase is MemberPhase.SUCCEEDED
            else TrialCounts(total=1, phases={TrialPhase.PENDING: 1})
        ),
    )
    member._parent = run.id
    return member


async def seed_page(store: TasksetRunStore, workspace: str, runs: int, members: int) -> None:
    """``runs`` running runs of ``members`` members each, with the snapshot the controller would have stored."""
    limit = asyncio.Semaphore(SEED_CONCURRENCY)

    async def create(member: TasksetRunMemberEntity) -> TasksetRunMemberEntity:
        async with limit:
            return await cast(EntityClientProtocol[TasksetRunMemberEntity], store.entity_client).create(member)

    for number in range(runs):
        run = await store.entity_client.create(new_run(workspace))
        created = await asyncio.gather(*(create(_member(run, index)) for index in range(members)))
        snapshot = progress_snapshot(created, stored=None, now=datetime.now(UTC))
        assert snapshot is not None
        await store.write_progress(run, snapshot)
        print(f"  seeded run {number + 1}/{runs}", end="\r", flush=True)
    print()


async def read_as_before(store: TasksetRunStore, workspace: str) -> list[TasksetRunProgress]:
    """The removed read: the run page, then every member page of every run, ten runs at a time."""
    page = await store.list_runs(workspace, page=1, page_size=RUN_PAGE)
    limit = asyncio.Semaphore(BEFORE_CONCURRENT_RUNS)

    async def count(run: TasksetRunEntity) -> TasksetRunProgress:
        async with limit:
            return build_progress(await store.list_all_members(run))

    return list(await asyncio.gather(*(count(run) for run in page.data)))


async def read_as_now(store: TasksetRunStore, workspace: str) -> list[TasksetRunProgress | None]:
    """What ``TasksetRunService.list_runs(progress=True)`` asks of the store now: the run page."""
    page = await store.list_runs(workspace, page=1, page_size=RUN_PAGE)
    return [to_status(run, progress=True).progress for run in page.data]


async def _poll[T](viewers: int, polls: int, read: Callable[[], Awaitable[T]]) -> tuple[list[float], T]:
    """``viewers`` clients polling at once, ``polls`` times each; every poll's latency and the last answer."""

    async def viewer() -> tuple[list[float], T]:
        latencies = []
        for _ in range(polls):
            started = time.perf_counter()
            answer = await read()
            latencies.append(time.perf_counter() - started)
        return latencies, answer

    results = await asyncio.gather(*(viewer() for _ in range(viewers)))
    return [latency for latencies, _ in results for latency in latencies], results[0][1]


async def measure_polling(base_url: str, runs: int, members: int, viewers: Sequence[int], polls: int) -> None:
    workspace = await new_workspace(base_url, f"poll-{runs}")
    meter = Meter()
    print(f"\n== Polling: {runs} runs x {members} members (workspace {workspace}) ==")
    async with service_client(base_url, meter) as client, httpx.AsyncClient(timeout=120) as http:
        store = run_store(client)
        await seed_page(store, workspace, runs, members)

        async def route() -> list[dict[str, Any]]:
            response = await http.get(runs_url(base_url, workspace), params={"progress": "true", "page_size": RUN_PAGE})
            return response.raise_for_status().json()["data"]

        for count in viewers:
            requests = count * polls
            meter.reset()
            before, counted = await _poll(count, polls, lambda: read_as_before(store, workspace))
            cost = Meter(**meter.__dict__)
            meter.reset()
            after, stored = await _poll(count, polls, lambda: read_as_now(store, workspace))
            now = Meter(**meter.__dict__)
            end_to_end, listed = await _poll(count, polls, route)
            unstamped = [snapshot and snapshot.model_copy(update={"changed_at": None}) for snapshot in stored]
            assert unstamped == counted, "the stored snapshots don't say what counting the members says"
            assert len(listed) == runs and all(run["progress"]["tasks"] == members for run in listed)
            print(f"-- {count} viewer(s), {polls} polls each --")
            print(
                f"  before, per poll: {(cost.run_lists + cost.member_lists) / requests:.0f} Entity Store requests, "
                f"{requests and runs * members} member records, {cost.member_bytes / requests / 1e6:.1f} MB of "
                f"members + {cost.run_bytes / requests / 1e3:.0f} kB of runs; {_ms(before)}"
            )
            print(
                f"  after, per poll:  {(now.run_lists + now.member_lists) / requests:.0f} Entity Store request, "
                f"0 member records, {now.member_bytes / requests / 1e6:.1f} MB of members + "
                f"{now.run_bytes / requests / 1e3:.0f} kB of runs; {_ms(after)}"
            )
            print(f"  after, GET runs?progress=true through the evals route: {_ms(end_to_end)}")
            assert now.member_lists == 0 and now.other == 0, "the read path listed members or wrote"


async def poll_route(base_url: str, workspace: str, viewers: Sequence[int], polls: int) -> None:
    """Time ``GET …/runs?progress=true`` for a workspace seeded earlier, through whatever code the platform runs.

    For a like-for-like comparison of the route before and after the change: seed with ``--polling``, then serve
    the same data directory from a checkout of each revision and run this against both.
    """
    print(f"\n== Route latency: GET runs?progress=true&page_size={RUN_PAGE} for workspace {workspace} ==")
    async with httpx.AsyncClient(timeout=600) as http:

        async def route() -> httpx.Response:
            response = await http.get(runs_url(base_url, workspace), params={"progress": "true", "page_size": RUN_PAGE})
            return response.raise_for_status()

        for count in viewers:
            latencies, last = await _poll(count, polls, route)
            listed = last.json()["data"]
            counted = sum("progress" in run for run in listed)
            print(
                f"  {count} viewer(s), {polls} polls each: {_ms(latencies)}; {len(listed)} runs, {counted} with "
                f"progress, {len(last.content) / 1e3:.0f} kB per response"
            )


# ---- freshness ----------------------------------------------------------------------------------------------


class SlowJobs:
    """A stand-in Jobs service for one workspace: creates take ``create_seconds``; Jobs change only when told to."""

    def __init__(self, workspace: str, create_seconds: float) -> None:
        self.workspace = workspace
        self.create_seconds = create_seconds
        self.jobs: dict[str, HelixJobResponse] = {}
        self.results: dict[str, HelixJobResultResponse] = {}
        self.first_create: float | None = None  # when this cycle's first create was sent
        self.evaluations: Any = None

    def running(self, prefix: str = "") -> list[str]:
        return [
            name
            for name, job in self.jobs.items()
            if name.startswith(prefix) and job.status.value not in TERMINAL_JOB_STATUSES
        ]

    def set_status(self, status: HelixJobStatus, names: Sequence[str]) -> None:
        for name in names:
            self.jobs[name] = self.jobs[name].model_copy(update={"status": status})

    def complete(self, names: Sequence[str]) -> None:
        """End ``names`` with a result, as a task Job that ran its trials does."""
        for name in names:
            job = self.jobs[name].model_copy(update={"status": HelixJobStatus.COMPLETED})
            self.jobs[name] = job
            self.results[name] = HelixJobResultResponse(
                name=DEFAULT_RESULT_NAME,
                job=job.id,
                workspace=self.workspace,
                attempt_id="a",
                artifact_url=f"{self.workspace}/job-fileset-{name}#results/a/{DEFAULT_RESULT_NAME}",
                artifact_storage_type=FileStorageType.FILESET,
            )

    def _name(self, reference: str) -> str:
        return next((job.name for job in self.jobs.values() if job.id == reference), reference)

    async def get(self, name: str) -> HelixJobResponse | None:
        return self.jobs.get(self._name(name))

    async def list_named(self, names: Sequence[str]) -> dict[str, HelixJobResponse]:
        return {name: self.jobs[name] for name in names if name in self.jobs}

    async def result(self, job: str, name: str) -> HelixJobResultResponse | None:
        return self.results.get(self._name(job))

    async def create(self, request: CreateHelixJobRequest) -> HelixJobResponse:
        assert request.name is not None
        self.first_create = self.first_create or time.monotonic()
        await asyncio.sleep(self.create_seconds)
        if request.name in self.jobs:
            raise ConflictError(
                httpx.Response(409, json={"detail": "exists"}, request=httpx.Request("POST", "http://jobs.invalid"))
            )
        self.jobs[request.name] = HelixJobResponse(
            id=f"id-{request.name}",
            attempt_id="a",
            name=request.name,
            workspace=self.workspace,
            source=request.source,
            spec=request.spec,
            platform_spec=request.platform_spec,
            fileset=f"{self.workspace}/job-fileset-{request.name}",
            status=HelixJobStatus.CREATED,
        )
        return self.jobs[request.name]

    async def has_job_steps(self, job_id: str) -> bool:
        return True

    async def has_attempt_steps(self, job_id: str, attempt_id: str) -> bool:
        return True

    async def cancel(self, name: str) -> None:
        name = self._name(name)
        if name in self.jobs and self.jobs[name].status.value not in TERMINAL_JOB_STATUSES:
            self.jobs[name] = self.jobs[name].model_copy(update={"status": HelixJobStatus.CANCELLED})

    async def read_summary(self, bundle_ref: str) -> Any:
        raise AssertionError("these runs are never bundled")

    async def save_record(self, entity: Any) -> None:
        raise AssertionError("these runs save no result")

    async def get_record(self, name: str) -> None:
        return None


class Pacer:
    """The platform's loop pacing (``TimedLoopWaiter``): a cycle starts every interval, or at once after a longer one."""

    def __init__(self, interval: float) -> None:
        self._interval = interval
        self._next = 0.0

    async def wait(self) -> None:
        now = time.monotonic()
        if self._next > now:
            await asyncio.sleep(self._next - now)
            self._next += self._interval
        else:
            self._next = now + self._interval


@dataclass
class CycleLog:
    """One cycle's writes, on one monotonic clock."""

    started: float = 0.0
    ended: float = 0.0
    first_create: float | None = None
    member_writes: list[tuple[str, float]] = field(default_factory=list)  # (run id, when stored)
    snapshots: list[tuple[str, float]] = field(default_factory=list)  # (run id, when a write carrying one returned)
    failed: int = 0

    def lags(self, runs: Collection[str] | None = None) -> list[float]:
        """For each member write, how long until a snapshot of its run was stored this cycle; unpublished ones left out."""
        waits = []
        for run_id, written in self.member_writes:
            stored = [when for name, when in self.snapshots if name == run_id and when >= written]
            if stored and (runs is None or run_id in runs):
                waits.append(min(stored) - written)
        return waits


class Recorder:
    """Times the store's member and snapshot writes for the cycle in ``cycle``; can make a snapshot write fail."""

    def __init__(self, store: TasksetRunStore) -> None:
        self.cycle = CycleLog()
        self.fail_snapshots = 0  # snapshot-only writes still to fail
        update_member, create_member = store.update_member, store.create_member
        write_progress, start, set_state = store.write_progress, store.start, store.set_state

        async def timed_update(member: TasksetRunMemberEntity, **changes: object) -> TasksetRunMemberEntity:
            written = await update_member(member, **changes)
            self.cycle.member_writes.append((str(member.parent), time.monotonic()))
            return written

        async def timed_create(run: TasksetRunEntity, *args: Any, **kwargs: Any) -> TasksetRunMemberEntity | None:
            created = await create_member(run, *args, **kwargs)
            self.cycle.member_writes.append((run.id, time.monotonic()))
            return created

        async def timed_snapshot(run: TasksetRunEntity, progress: TasksetRunProgress) -> TasksetRunEntity:
            if self.fail_snapshots:
                self.fail_snapshots -= 1
                self.cycle.failed += 1
                raise httpx.ReadTimeout("injected: the snapshot write timed out")
            written = await write_progress(run, progress)
            self.cycle.snapshots.append((run.id, time.monotonic()))
            return written

        async def timed_start(run: TasksetRunEntity, **kwargs: Any) -> TasksetRunEntity:
            written = await start(run, **kwargs)
            if kwargs.get("progress") is not None:
                self.cycle.snapshots.append((run.id, time.monotonic()))
            return written

        async def timed_state(run: TasksetRunEntity, **changes: Any) -> TasksetRunEntity:
            written = await set_state(run, **changes)
            if written.phase in TERMINAL_RUN_PHASES:
                self.cycle.snapshots.append((run.id, time.monotonic()))
            return written

        store.update_member = timed_update  # ty: ignore[invalid-assignment]
        store.create_member = timed_create  # ty: ignore[invalid-assignment]
        store.write_progress = timed_snapshot  # ty: ignore[invalid-assignment]
        store.start = timed_start  # ty: ignore[invalid-assignment]
        store.set_state = timed_state  # ty: ignore[invalid-assignment]


def harbor_plans(helpers: ModuleType, runs: Sequence[TasksetRunEntity], tasks: int) -> dict[str, TasksetRunPlan]:
    """One frozen Harbor plan of ``tasks`` tasks per run, built with the unit tests' plan helpers."""
    planned = [helpers.harbor_resolved_task(f"task-{index}") for index in range(tasks)]
    harbor = helpers.harbor_task_jobs_config()
    target = helpers.HarborRunnerTarget(source=helpers.HarborBuiltinAgentSource(name="oracle"))
    spec = helpers.AgentEvalSpec(tasks=planned, target=target)
    policy = helpers.resolve_sandbox_policy(harbor, helpers.sandbox_platform_config())
    environments = [helpers.prepared_environment(task.id) for task in planned]
    return {
        run.name: TasksetRunPlan(
            run_id=run.name,
            workspace=run.workspace,
            taskset_ref=run.taskset_ref,
            spec=spec,
            max_concurrent_task_jobs=None,
            sandbox_policy=policy,
            dispatcher_image=harbor.dispatcher_image,
            dispatcher_profile="k8s-cpu",
            task_environments=environments,
        )
        for run in runs
    }


def controller_over(
    store: TasksetRunStore,
    workspace: str,
    plans: dict[str, TasksetRunPlan],
    jobs: SlowJobs,
    config: RunControllerConfig,
    *,
    records_cycles: bool,
) -> TasksetRunReconciler:
    """The real reconciler over ``store``, seeing only ``workspace``'s runs, their plans in hand and ``jobs`` as Jobs.

    It reads one workspace, so the platform's cycle record, which speaks for every open run on the platform, is
    not its to write: with ``records_cycles`` off it writes none. ``measure_freshness`` turns it on to show the
    status route going stale, and puts the record back afterwards (``cycle_record_restored``).
    """

    @asynccontextmanager
    async def jobs_for(_workspace: str, _run: TasksetRunEntity | None) -> AsyncGenerator[SlowJobs]:
        yield jobs

    async def load_plan(run: TasksetRunEntity) -> TasksetRunPlan:
        return plans[run.name]

    async def open_runs() -> list[TasksetRunEntity]:
        page = await store.list_runs(workspace, active=True, page=1, page_size=1000)
        return sorted(page.data, key=lambda run: run.created_at or run.accepted_at)  # oldest first, as the store lists

    async def no_record(known: TasksetRunControllerEntity | None, **cycle: Any) -> None:
        return None

    store.load_plan = load_plan  # ty: ignore[invalid-assignment]
    store.list_open_runs = open_runs  # ty: ignore[invalid-assignment]
    if not records_cycles:
        store.record_cycle = no_record  # ty: ignore[invalid-assignment]
    return TasksetRunReconciler(store, jobs_for, config)


class AnotherControllerError(RuntimeError):
    """Another controller writes the platform's cycle record: this platform is not the measurement's alone."""


def ownership_lost(store: TasksetRunStore) -> bool:
    """Whether ``store``, inside ``cycle_record_restored``, has seen another writer of the cycle record."""
    return bool(getattr(store.record_cycle, "taken", False))


@asynccontextmanager
async def cycle_record_restored(store: TasksetRunStore) -> AsyncGenerator[TasksetRunStore]:
    """Undo what ``store`` wrote to the platform's cycle record inside the block: put it back, or remove it.

    Yields ``store``: only writes made through that very object are seen, so the measurement's controller must
    be built over it.

    Left in place, a record written by a controller that read one workspace would say the platform's controller
    had just finished a cycle over every open run. Only this store's own writes are undone. When it wrote
    nothing, or someone else has written the record at any time since the block was entered (a controller
    started on the platform meanwhile), the record is theirs and is left as it is: every write this store makes
    with or without a known version, is checked against the record as it last left it, a write that loses to another
    marks the record theirs for good, and the undo is a versioned write of the very version this store last
    wrote, by the record's ID, which gives way to any write that gets there first. Where there was no record,
    this store's first write can only create one, and fails on a record that appeared meanwhile. Once another
    writer is seen, this store writes nothing more to the record. A record already gone at the undo is left at
    that, so an error raised inside the block is the one that is reported.
    """
    before = await store.find_controller()
    record_cycle = store.record_cycle
    last: TasksetRunControllerEntity | None = None
    theirs = False  # someone else wrote the record between entry and this store's first write: nothing to undo

    def version(record: TasksetRunControllerEntity | None) -> tuple[str, int] | None:
        return (record.id, record.db_version) if record is not None else None

    async def recorded(known: TasksetRunControllerEntity | None, **cycle: Any) -> TasksetRunControllerEntity:
        nonlocal last, theirs
        # Every write must land on the record as this store last left it (as found, before its first write),
        # whether the caller passed the version it knows or left it to be read: a controller reads the record
        # itself and passes on whatever it found. Written over anything newer, this write would make that
        # writer's record look like this store's own, and the undo would then remove it.
        if known is None and not theirs:
            known = await store.find_controller()
        if theirs or version(known) != version(last if last is not None else before):
            # Another writer owns the record: this store writes nothing more to it, and undoes nothing.
            theirs, last = True, None
            recorded.taken = True  # ty: ignore[unresolved-attribute]
            raise NemoEntityConflictError("another controller writes the cycle record; the measurement leaves it alone")
        absent, find_controller = known is None, store.find_controller

        async def nothing_there() -> None:
            return None

        try:
            if absent:
                # No record was there, so this write may only create one. ``record_cycle`` reads again before
                # it writes and would update a record that appeared in between: it is told there is none, so
                # it creates, and the create fails on a record that is there after all.
                store.find_controller = nothing_there  # ty: ignore[invalid-assignment]
            last = await record_cycle(known, **cycle)
        except NemoEntityConflictError:
            theirs, last = True, None  # someone wrote between two of this store's writes
            recorded.taken = True  # ty: ignore[unresolved-attribute]
            raise
        finally:
            store.find_controller = find_controller  # ty: ignore[invalid-assignment]
        return last

    store.record_cycle = recorded  # ty: ignore[invalid-assignment]
    failed = False
    try:
        yield store
    except BaseException:
        failed = True
        raise
    finally:
        store.record_cycle = record_cycle  # ty: ignore[invalid-assignment]
        try:
            current = await store.find_controller() if last is not None else None
        except Exception as exc:
            if not failed:
                raise  # the measurement worked and its record is still there: that must not pass for success
            # The block's own error is the one to report.
            print(f"  !! the cycle record could not be read to undo the measurement's writes: {exc}")
            current = None
        if last is not None and current is not None and (current.id, current.db_version) == (last.id, last.db_version):
            try:
                if before is not None:
                    found = {name: getattr(before, name) for name in CYCLE_RECORD_FIELDS}
                    await cast(Any, store.entity_client).update(current.model_copy(update=found))
                else:
                    # By its ID as well as its version: a record deleted and created again under the same name
                    # is not the one this store wrote.
                    await cast(Any, store.entity_client).delete_by_id(
                        TasksetRunControllerEntity, current.id, expected_db_version=current.db_version
                    )
            except (NemoEntityConflictError, NemoEntityNotFoundError):
                pass  # someone wrote or removed it between the read and the undo: not this store's any more


def _span(seconds: Sequence[float]) -> str:
    return f"median {statistics.median(seconds):.1f} s, max {max(seconds):.1f} s" if seconds else "none"


async def measure_freshness(base_url: str, tasks: int, create_seconds: float, config: RunControllerConfig) -> None:
    """One run being started, beside one that is already running: when each one's snapshot is stored and seen."""
    helpers = _unit_test_helpers()
    workspace = await new_workspace(base_url, "fresh")
    print(
        f"\n== Freshness: a {tasks}-task run starting beside a 5-task run, interval {config.interval_seconds:.0f} s, "
        f"{config.max_creates_per_cycle} creates per cycle at {create_seconds:.0f} s each (workspace {workspace}) =="
    )
    async with (
        service_client(base_url) as client,
        httpx.AsyncClient(timeout=30) as http,
        cycle_record_restored(run_store(client)) as store,  # the controller below records its cycles through it
    ):
        steady = await store.entity_client.create(new_run(workspace))  # older: its 5 tasks start first
        run = await store.entity_client.create(new_run(workspace))
        plans = harbor_plans(helpers, [run], tasks) | harbor_plans(helpers, [steady], 5)
        jobs = SlowJobs(workspace, create_seconds)
        recorder = Recorder(store)
        reconciler = controller_over(store, workspace, plans, jobs, config, records_cycles=True)

        seen: dict[str, float] = {}  # a snapshot's JSON -> when a one-second poller of the route first saw it
        polling = True

        async def poller() -> None:
            while polling:
                response = await http.get(f"{runs_url(base_url, workspace)}/{run.name}")
                progress = response.raise_for_status().json().get("progress")
                if progress is not None:
                    seen.setdefault(str(progress), time.monotonic())
                await asyncio.sleep(1)

        poll = asyncio.create_task(poller())
        pacer = Pacer(config.interval_seconds)
        lags: list[float] = []
        early: list[float] = []  # the steady run's, in cycles where the other run was being granted slots
        observed: list[tuple[str, float, float]] = []  # what changed, seconds from the change, from the next cycle
        changed: tuple[str, float] | None = None
        next_cycle: float | None = None  # when the first cycle after the change began
        controller = f"{base_url}/apis/evals/v2/workspaces/{workspace}/agent-evaluate/run-controller"
        script = iter(["fail", "active", "cancel"])
        number = 0
        try:
            while True:
                await pacer.wait()
                number += 1
                if changed is not None and next_cycle is None:
                    next_cycle = time.monotonic()
                jobs.first_create = None
                recorder.cycle = cycle = CycleLog(started=time.monotonic())
                await reconciler.reconcile()
                if ownership_lost(store):
                    # The reconciler only logs the lost write and goes on. Nothing measured from here would be
                    # this controller's alone, and the status would never turn stale under the other one.
                    raise AnotherControllerError("another controller took over the cycle record; stopping")
                cycle.ended, cycle.first_create = time.monotonic(), jobs.first_create
                stored = await store.find(workspace, run.name)
                other = await store.find(workspace, steady.name)
                assert stored is not None and other is not None
                waits = cycle.lags({run.id})
                lags += waits
                line = (
                    f"cycle {number}: {cycle.ended - cycle.started:5.1f} s, {len(cycle.member_writes):3d} member writes"
                )
                if cycle.failed:
                    line += f", {cycle.failed} snapshot write FAILED (injected)"
                if waits:
                    line += f"; the starting run's snapshot stored {min(waits):.1f} to {max(waits):.1f} s after them"
                steady_waits = cycle.lags({steady.id})
                if steady_waits and cycle.first_create is not None and number > 1:
                    early += steady_waits
                    before_creates = [when for name, when in cycle.snapshots if name == steady.id]
                    line += (
                        f"; the running run's stored {max(steady_waits):.1f} s after its writes, "
                        f"{cycle.ended - min(before_creates):.1f} s before the cycle's creates ended"
                    )
                print(
                    f"  {line}; progress {stored.progress and {p.value: n for p, n in stored.progress.members.items()}}"
                )
                if changed is not None and any(name == run.id for name, _ in cycle.snapshots):
                    key = str(stored.model_dump(mode="json", exclude_none=True)["progress"])
                    deadline = time.monotonic() + 10
                    while key not in seen and not poll.done() and time.monotonic() < deadline:
                        await asyncio.sleep(0.1)  # until the one-second poller has read it
                    label, at = changed
                    if key in seen and next_cycle is not None:
                        observed.append((label, seen[key] - at, seen[key] - next_cycle))
                    else:
                        print(f"  !! the poller never saw the snapshot for: {label}")
                    changed = next_cycle = None
                if stored.phase in TERMINAL_RUN_PHASES and other.phase in TERMINAL_RUN_PHASES:
                    break
                if number == 1:  # the running run's Jobs change while the other run is still being given slots
                    jobs.set_status(HelixJobStatus.ACTIVE, jobs.running(steady.name))
                granting = stored.progress is None or stored.progress.queued > 0 or cycle.failed
                if not granting and changed is None and stored.phase not in TERMINAL_RUN_PHASES:
                    step = next(script)
                    if step == "fail":
                        recorder.fail_snapshots = 1
                        jobs.set_status(HelixJobStatus.PENDING, jobs.running(run.name))
                        changed = ("a Job status change whose first snapshot write failed", time.monotonic())
                    elif step == "active":
                        jobs.set_status(HelixJobStatus.ACTIVE, jobs.running(run.name))
                        changed = ("a Job status change", time.monotonic())
                    else:
                        for name in (run.name, steady.name):
                            await store.request_cancel(workspace, name, now=datetime.now(UTC))
                        changed = ("a cancel request, to the run's final snapshot", time.monotonic())
                    print(f"  -> right after cycle {number}: {changed[0]}")
        finally:
            polling = False
            await poll
        last_cycle = cycle.ended  # the record's cycle_finished_at was written just before the cycle returned
        final = (await http.get(f"{runs_url(base_url, workspace)}/{run.name}")).raise_for_status().json()
        print(f"  ended {final['phase']} with progress {final['progress']['members']}")
        print(f"  the starting run: member write -> snapshot stored, same cycle: {_span(lags)}")
        print(
            f"  the running run, while the other was being given slots: member write -> snapshot stored: {_span(early)}"
        )
        for label, lag, from_cycle in observed:
            print(
                f"  {label} -> visible to a 1 s poller of the evals route: {lag:.1f} s after the change, "
                f"{from_cycle:.1f} s after the next cycle began"
            )

        # The controller has stopped cycling: its record, not the runs' progress, is what says so.
        status = (await http.get(controller)).raise_for_status().json()
        print(
            f"  run-controller right after the last cycle: stale={status['stale']}, after {status['stale_after_seconds']:.0f} s"
        )
        # Bounded: a controller that started on the platform meanwhile keeps the record fresh for ever.
        give_up = time.monotonic() + 2 * status["stale_after_seconds"] + 30
        while not status["stale"]:
            if time.monotonic() >= give_up:
                raise AnotherControllerError("the cycle record never turned stale: another controller is writing it")
            await asyncio.sleep(0.5)
            status = (await http.get(controller)).raise_for_status().json()
        print(f"  run-controller turned stale {time.monotonic() - last_cycle:.0f} s after the controller's last cycle")


async def measure_freshness_under_load(
    base_url: str, runs: int, members: int, cycles: int, create_seconds: float, config: RunControllerConfig
) -> None:
    """A page of large runs under steady work: every cycle some tasks finish, the rest change status, slots refill."""
    helpers = _unit_test_helpers()
    workspace = await new_workspace(base_url, f"load-{runs}")
    print(
        f"\n== Freshness under load: {runs} runs x {members} tasks, interval {config.interval_seconds:.0f} s, "
        f"{config.max_cluster_concurrent_jobs} task Jobs at once, {config.max_creates_per_cycle} creates per cycle at "
        f"{create_seconds:.0f} s each (workspace {workspace}) =="
    )
    meter = Meter()
    async with service_client(base_url, meter) as client:
        store = run_store(client)
        created = [await store.entity_client.create(new_run(workspace)) for _ in range(runs)]
        by_id = {run.id: run for run in created}
        jobs = SlowJobs(workspace, create_seconds)
        recorder = Recorder(store)
        plans = harbor_plans(helpers, created, members)
        reconciler = controller_over(store, workspace, plans, jobs, config, records_cycles=False)
        pacer = Pacer(config.interval_seconds)
        early: list[float] = []
        late: list[float] = []
        durations: list[float] = []
        for number in range(1, cycles + 1):
            await pacer.wait()
            # Until the cluster is full the Jobs only move on. Once it is, a cycle's worth of work happens before
            # each cycle: the oldest Jobs finish and free their slots, and every other Job changes status.
            running = jobs.running()
            full = len(running) >= config.max_cluster_concurrent_jobs
            done = running[: config.max_creates_per_cycle] if full else []
            jobs.complete(done)
            jobs.set_status(HelixJobStatus.ACTIVE if number % 2 else HelixJobStatus.PENDING, running[len(done) :])
            jobs.first_create = None
            meter.reset()
            recorder.cycle = cycle = CycleLog(started=time.monotonic())
            report = await reconciler.reconcile()
            cycle.ended, cycle.first_create = time.monotonic(), jobs.first_create
            granted = {run.id for run in created if run.name in set(report.grants)}
            not_granted = set(by_id) - granted
            now_early, now_late = cycle.lags(not_granted), cycle.lags(granted)
            settle = (cycle.first_create or cycle.ended) - cycle.started
            if full:  # a steady cycle: the cluster's slots are all held, some are freed and refilled
                early += now_early
                late += now_late
                durations.append(cycle.ended - cycle.started)
            changed = {run_id for run_id, _ in cycle.member_writes}
            print(
                f"  cycle {number}{'' if full else ' (filling)'}: {cycle.ended - cycle.started:5.1f} s "
                f"({settle:4.1f} s before its first create), "
                f"{meter.member_lists} member lists, {report.created} creates, {len(cycle.member_writes)} member writes "
                f"over {len(changed)} runs, {report.progress_writes} snapshot writes; snapshot stored after its run's "
                f"member writes: not granted {_span(now_early)}; granted {_span(now_late)}"
            )
        print(f"  steady cycles, with every slot held: {_span(durations)}")
        print(f"  runs not being given slots: member write -> snapshot stored: {_span(early)}")
        print(f"  runs being given slots:     member write -> snapshot stored: {_span(late)}")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", required=True, help="an auth-off platform that doesn't run the run controller")
    parser.add_argument("--polling", action="store_true", help="measure only the polling cost")
    parser.add_argument("--freshness", action="store_true", help="measure only one run's snapshot freshness")
    parser.add_argument("--load", action="store_true", help="measure only freshness under load")
    parser.add_argument("--poll-route", metavar="WORKSPACE", help="only time the run-list route for a seeded workspace")
    parser.add_argument("--runs", type=int, nargs="+", default=[20, 100], help="run-page sizes to poll")
    parser.add_argument("--members", type=int, default=1000, help="members per run")
    parser.add_argument("--viewers", type=int, nargs="+", default=[1, 5], help="clients polling at once")
    parser.add_argument("--polls", type=int, default=5, help="polls per viewer")
    parser.add_argument(
        "--tasks", type=int, default=20, help="tasks of the starting run; more than a run may hold never all start"
    )
    parser.add_argument("--load-runs", type=int, default=20, help="open runs in the load measurement")
    parser.add_argument(
        "--load-cycles", type=int, default=12, help="cycles of the load measurement; the first 5 fill the cluster"
    )
    parser.add_argument("--create-seconds", type=float, default=3.0, help="how long each task Job create takes")
    args = parser.parse_args()
    if max(args.runs) > RUN_PAGE:
        parser.error(f"--runs takes at most {RUN_PAGE}: that is the run page every poll here asks for")
    run_cap = RunControllerConfig().default_max_concurrent_task_jobs
    if run_cap is not None and args.tasks > run_cap:
        parser.error(f"--tasks {args.tasks} is more than a run may hold at once ({run_cap}): its tasks never all start")
    base_url = args.base_url.rstrip("/")
    await check_platform(base_url)
    if args.poll_route:
        await poll_route(base_url, args.poll_route, args.viewers, args.polls)
        return
    everything = not (args.polling or args.freshness or args.load)
    if args.polling or everything:
        for runs in args.runs:
            await measure_polling(base_url, runs, args.members, args.viewers, args.polls)
    if args.freshness or everything:
        await measure_freshness(base_url, args.tasks, args.create_seconds, RunControllerConfig())
    if args.load or everything:
        await measure_freshness_under_load(
            base_url, args.load_runs, args.members, args.load_cycles, args.create_seconds, RunControllerConfig()
        )


if __name__ == "__main__":
    asyncio.run(main())
