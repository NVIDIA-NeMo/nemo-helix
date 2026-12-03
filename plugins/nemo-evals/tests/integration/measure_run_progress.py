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

``--freshness`` runs the real reconciler against the real Entity Store with a stand-in Jobs service whose creates
take ``--create-seconds`` each, on the controller's own schedule (``interval_seconds`` between cycles,
``max_creates_per_cycle`` creates in a cycle). It reports, per cycle, how long after each member write the
snapshot that counts it was stored, and how long after a task Job changed status a client polling the evals
route once a second saw it. One snapshot write is made to fail, to show the delay a failed write adds.

Every run is created in a new workspace, so nothing here touches another workspace's records.
"""

import argparse
import asyncio
import importlib.util
import statistics
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import httpx
from nemo_evals.api.taskset_run_schemas import to_status
from nemo_evals.config import RunControllerConfig
from nemo_evals.taskset_runs.controller import NO_RETRY, TERMINAL_JOB_STATUSES, TasksetRunReconciler
from nemo_evals.taskset_runs.entities import (
    TERMINAL_RUN_PHASES,
    MemberPhase,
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
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest, HelixJobResponse
from nemo_helix_plugin.workspaces.client import AsyncWorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceRequest

RUN_CONTROLLER = "evals-taskset-runs"
ADMIN = "service:platform"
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
    page = await store.list_runs(workspace, page=1, page_size=100)
    limit = asyncio.Semaphore(BEFORE_CONCURRENT_RUNS)

    async def count(run: TasksetRunEntity) -> TasksetRunProgress:
        async with limit:
            return build_progress(await store.list_all_members(run))

    return list(await asyncio.gather(*(count(run) for run in page.data)))


async def read_as_now(store: TasksetRunStore, workspace: str) -> list[TasksetRunProgress | None]:
    """What ``TasksetRunService.list_runs(progress=True)`` asks of the store now: the run page."""
    page = await store.list_runs(workspace, page=1, page_size=100)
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
            response = await http.get(runs_url(base_url, workspace), params={"progress": "true", "page_size": 100})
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


# ---- freshness ----------------------------------------------------------------------------------------------


class SlowJobs:
    """A stand-in Jobs service for one workspace: creates take ``create_seconds``; nothing ever runs."""

    def __init__(self, workspace: str, create_seconds: float) -> None:
        self.workspace = workspace
        self.create_seconds = create_seconds
        self.jobs: dict[str, HelixJobResponse] = {}
        self.evaluations: Any = None

    def set_status(self, status: HelixJobStatus) -> None:
        for name, job in self.jobs.items():
            if job.status.value not in TERMINAL_JOB_STATUSES:
                self.jobs[name] = job.model_copy(update={"status": status})

    def _name(self, reference: str) -> str:
        return next((job.name for job in self.jobs.values() if job.id == reference), reference)

    async def get(self, name: str) -> HelixJobResponse | None:
        return self.jobs.get(self._name(name))

    async def list_named(self, names: Sequence[str]) -> dict[str, HelixJobResponse]:
        return {name: self.jobs[name] for name in names if name in self.jobs}

    async def result(self, job: str, name: str) -> None:
        return None

    async def create(self, request: CreateHelixJobRequest) -> HelixJobResponse:
        assert request.name is not None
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
        raise AssertionError("no task succeeds here, so nothing is bundled")

    async def save_record(self, entity: Any) -> None:
        raise AssertionError("no task succeeds here, so no result is saved")

    async def get_record(self, name: str) -> None:
        return None


@dataclass
class CycleTiming:
    """One cycle's writes, on one monotonic clock."""

    started: float = 0.0
    ended: float = 0.0
    member_writes: list[float] = field(default_factory=list)
    stored: float | None = None  # when the run write carrying this cycle's snapshot returned
    failed: bool = False


async def measure_freshness(base_url: str, tasks: int, create_seconds: float, config: RunControllerConfig) -> None:
    helpers = _unit_test_helpers()
    workspace = await new_workspace(base_url, "fresh")
    print(
        f"\n== Freshness: 1 run x {tasks} tasks, interval {config.interval_seconds:.0f} s, "
        f"{config.max_creates_per_cycle} creates per cycle at {create_seconds:.0f} s each (workspace {workspace}) =="
    )
    async with service_client(base_url) as client, httpx.AsyncClient(timeout=30) as http:
        store = run_store(client)
        run = await store.entity_client.create(new_run(workspace))
        planned = [helpers.harbor_resolved_task(f"task-{index}") for index in range(tasks)]
        harbor = helpers.harbor_task_jobs_config()
        target = helpers.HarborRunnerTarget(source=helpers.HarborBuiltinAgentSource(name="oracle"))
        plan = TasksetRunPlan(
            run_id=run.name,
            workspace=workspace,
            taskset_ref=run.taskset_ref,
            spec=helpers.AgentEvalSpec(tasks=planned, target=target),
            max_concurrent_task_jobs=None,
            sandbox_policy=helpers.resolve_sandbox_policy(harbor, helpers.sandbox_platform_config()),
            dispatcher_image=harbor.dispatcher_image,
            dispatcher_profile="k8s-cpu",
            task_environments=[helpers.prepared_environment(task.id) for task in planned],
        )
        jobs = SlowJobs(workspace, create_seconds)

        @asynccontextmanager
        async def jobs_for(_workspace: str, _run: TasksetRunEntity | None) -> AsyncGenerator[SlowJobs]:
            yield jobs

        async def load_plan(_run: TasksetRunEntity) -> TasksetRunPlan:
            return plan

        async def only_this_run() -> list[TasksetRunEntity]:
            found = await store.find(workspace, run.name)
            return [found] if found is not None and found.phase not in TERMINAL_RUN_PHASES else []

        cycle = CycleTiming()
        fail_next_snapshot = False
        update_member, create_member = store.update_member, store.create_member
        write_progress, set_state = store.write_progress, store.set_state

        async def timed_member_write[T](call: Awaitable[T]) -> T:
            written = await call
            cycle.member_writes.append(time.monotonic())
            return written

        async def timed_snapshot(run: TasksetRunEntity, progress: TasksetRunProgress) -> TasksetRunEntity:
            nonlocal fail_next_snapshot
            if fail_next_snapshot:
                fail_next_snapshot, cycle.failed = False, True
                raise httpx.ReadTimeout("injected: the snapshot write timed out")
            written = await write_progress(run, progress)
            cycle.stored = time.monotonic()
            return written

        async def timed_state(run: TasksetRunEntity, **changes: Any) -> TasksetRunEntity:
            written = await set_state(run, **changes)
            if written.phase in TERMINAL_RUN_PHASES:
                cycle.stored = time.monotonic()
            return written

        store.load_plan = load_plan  # ty: ignore[invalid-assignment]
        store.list_open_runs = only_this_run  # ty: ignore[invalid-assignment]
        store.update_member = lambda member, **changes: timed_member_write(update_member(member, **changes))  # ty: ignore[invalid-assignment]
        store.create_member = lambda *args, **kwargs: timed_member_write(create_member(*args, **kwargs))  # ty: ignore[invalid-assignment]
        store.write_progress = timed_snapshot  # ty: ignore[invalid-assignment]
        store.set_state = timed_state  # ty: ignore[invalid-assignment]
        reconciler = TasksetRunReconciler(store, jobs_for, config)

        seen: dict[str, float] = {}  # a snapshot's JSON -> when a one-second poller first saw it
        polling = True

        async def poller() -> None:
            while polling:
                response = await http.get(f"{runs_url(base_url, workspace)}/{run.name}")
                progress = response.raise_for_status().json().get("progress")
                if progress is not None:
                    seen.setdefault(str(progress), time.monotonic())
                await asyncio.sleep(1)

        poll = asyncio.create_task(poller())
        lags: list[float] = []
        status_lags: list[tuple[str, float]] = []
        status_changed: tuple[str, float] | None = None
        script = iter(
            [
                ("fail", "the next snapshot write fails"),
                ("active", "every task Job turns active"),
                ("cancel", "the run is cancelled"),
            ]
        )
        number = 0
        try:
            while True:
                number += 1
                cycle = CycleTiming(started=time.monotonic())
                await reconciler.reconcile()
                cycle.ended = time.monotonic()
                stored = await store.find(workspace, run.name)
                assert stored is not None
                what = (
                    f"cycle {number}: {cycle.ended - cycle.started:5.1f} s, {len(cycle.member_writes):3d} member writes"
                )
                if cycle.failed:
                    what += ", snapshot write FAILED (injected)"
                elif cycle.stored is not None and cycle.member_writes:
                    waits = [cycle.stored - written for written in cycle.member_writes]
                    lags += waits
                    what += f", snapshot stored {min(waits):.1f} to {max(waits):.1f} s after them"
                elif cycle.stored is not None:
                    what += ", snapshot stored (catching up a failed write)"
                else:
                    what += ", no snapshot write"
                print(f"  {what}; progress {stored.progress and dict(stored.progress.members)}")
                if status_changed is not None and cycle.stored is not None:
                    await asyncio.sleep(1.5)  # let the poller see it
                    label, changed = status_changed
                    visible = seen[str(stored.model_dump(mode="json", exclude_none=True)["progress"])]
                    status_lags.append((label, visible - changed))
                    status_changed = None
                if stored.phase in TERMINAL_RUN_PHASES:
                    break
                granting = stored.progress is None or stored.progress.queued > 0 or cycle.failed
                if not granting and status_changed is None:
                    step, label = next(script)
                    if step == "fail":
                        fail_next_snapshot = True
                        jobs.set_status(HelixJobStatus.PENDING)
                        status_changed = ("a Job status change whose first snapshot write failed", time.monotonic())
                    elif step == "active":
                        jobs.set_status(HelixJobStatus.ACTIVE)
                        status_changed = ("a Job status change", time.monotonic())
                    else:
                        await store.request_cancel(workspace, run.name, now=datetime.now(UTC))
                        status_changed = ("a cancel request, to the run's final snapshot", time.monotonic())
                    print(f"  -> right after cycle {number}: {label}")
                await asyncio.sleep(config.interval_seconds)
        finally:
            polling = False
            await poll
        final = (await http.get(f"{runs_url(base_url, workspace)}/{run.name}")).raise_for_status().json()
        print(f"  ended {final['phase']} with progress {final['progress']['members']}")
        print(
            f"  member write -> snapshot stored (same cycle): median {statistics.median(lags):.1f} s, max {max(lags):.1f} s"
        )
        for label, lag in status_lags:
            print(f"  {label} -> visible to a 1 s poller of the evals route: {lag:.1f} s")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", required=True, help="an auth-off platform that doesn't run the run controller")
    parser.add_argument("--polling", action="store_true", help="measure only the polling cost")
    parser.add_argument("--freshness", action="store_true", help="measure only the snapshot's freshness")
    parser.add_argument("--runs", type=int, nargs="+", default=[20, 100], help="run-page sizes to poll")
    parser.add_argument("--members", type=int, default=1000, help="members per run")
    parser.add_argument("--viewers", type=int, nargs="+", default=[1, 5], help="clients polling at once")
    parser.add_argument("--polls", type=int, default=5, help="polls per viewer")
    parser.add_argument(
        "--tasks",
        type=int,
        default=20,
        help="tasks of the freshness run; more than a run may hold at once never all start",
    )
    parser.add_argument("--create-seconds", type=float, default=3.0, help="how long each task Job create takes")
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")
    await check_platform(base_url)
    both = not (args.polling or args.freshness)
    if args.polling or both:
        for runs in args.runs:
            await measure_polling(base_url, runs, args.members, args.viewers, args.polls)
    if args.freshness or both:
        await measure_freshness(base_url, args.tasks, args.create_seconds, RunControllerConfig())


if __name__ == "__main__":
    asyncio.run(main())
