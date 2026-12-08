# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Evaluator run controller: start each run's task Jobs under the caps, settle them, merge their bundles.

Submit only accepts a run (its images are built and frozen in the plan); this
controller does the rest, in cycles of two phases:

- **The settle phase** settles every open run, oldest first: it creates the run's members (one per task, queued in
  ``image_ready``), resolves create intents, settles members whose Job ended, stops a cancelled or expired run,
  and once every member has settled ends the run or finalizes it (bundle Job, result record). Each run reports
  a :class:`RunTally`: the task-Job slots it holds and the tasks it has queued.
- **The grant phase** hands out the free slots (:func:`allocate`): each goes to the creator holding the fewest, and
  within that creator to its oldest run below its caps. It registers in grant order, then retries pending
  creates, which already hold a slot.

Each cycle stores a progress snapshot (:func:`progress_snapshot`) on every open run whose members changed: the
run's counts, taken from the members the cycle already holds. The run API serves them as stored, so readers
never count members themselves. A run the grant phase won't touch gets its snapshot as soon as the settle
phase is over; a run that is granted slots, or has creates to retry, gets it after the grant phase, so it
counts those registrations. A
run's first slot writes its queued tasks with its start, and its final snapshot is written with its terminal
phase, each in that one write.

A snapshot is rewritten only when a count changes, so by itself it can't tell a quiet run from a controller that
stopped. Each finished cycle therefore ends with one write for the whole controller, its cycle record
(``TasksetRunControllerEntity``), which the API serves beside the runs.

A task holds a slot from its create intent (``task_job`` written before the create) until its member settles,
so timeouts and crashes never push the cluster over ``max_cluster_concurrent_jobs``. Jobs that refused to
cancel at the finalization deadline, and intents settled without a Job read, stay counted in an in-memory set
of stuck Jobs until they end.

Ending never depends on the creator: records are written, and Jobs read and cancelled, as the evals service.
The controller acts for the run's creator only to create things (task and bundle Jobs, the Intake stamp).

Task and bundle Job names are predictable, so a Job under one counts only when it runs exactly what this
run would create there: someone else's Job is never adopted, bundled or cancelled. A registered task's Job is
known by its id (``job_id``): a Job under the name with another id took it after ours ended and was deleted,
so it is never read for a result, counted or cancelled.

A run that expires or is cancelled keeps its phase and still bundles the tasks that finished: a partial result
over them, ``result_state=ready``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import ClassVar, Protocol

import httpx
from filesets import AsyncFilesetFileSystem, parse_fileset_ref
from nemo_evals.agent_layers.models import AgentLayerEntity
from nemo_evals.agent_layers.run_agents import setup_network_is_public
from nemo_evals.agent_layers.service import expired, newest_layer
from nemo_evals.api.task_definitions.harbor import ResolvedHarborTaskDefinition
from nemo_evals.config import RunControllerConfig
from nemo_evals.entities import AgentEvalResultEntity
from nemo_evals.jobs.agent_evaluate import DEFAULT_RESULT_NAME, SUMMARY_FILE_NAME
from nemo_evals.jobs.agent_spec import HarborRunnerTarget
from nemo_evals.jobs.publication import PublicationOutcome
from nemo_evals.jobs.result_persistence import agent_eval_result_entity
from nemo_evals.jobs.run_outcome import PUBLICATION_STATUS_KEY
from nemo_evals.jobs.taskset_bundle import BUNDLE_JOB_SOURCE, TasksetBundleJob
from nemo_evals.revisions import RevisionNotFoundError
from nemo_evals.taskset_runs.entities import (
    SETTLED_MEMBER_PHASES,
    TERMINAL_RUN_PHASES,
    MemberPhase,
    ResultState,
    TasksetRunControllerEntity,
    TasksetRunEntity,
    TasksetRunMemberEntity,
    TasksetRunPhase,
    TasksetRunProgress,
    holds_slot,
    is_queued,
)
from nemo_evals.taskset_runs.identifiers import bundle_job_name
from nemo_evals.taskset_runs.progress import progress_snapshot
from nemo_evals.taskset_runs.run_evaluation import IntakeRunEvaluations, RunEvaluations, stamp_run_evaluation
from nemo_evals.taskset_runs.slots import RunTally, allocate, run_cap, task_slots
from nemo_evals.taskset_runs.specs import AcceptedTaskOutput, TasksetBundleSpec, TasksetRunPlan
from nemo_evals.taskset_runs.store import PlanDigestMismatchError, TasksetRunStore
from nemo_evals.taskset_runs.task_jobs import (
    Registration,
    adoption,
    member_environment,
    past_grace,
    register_member,
    runs_request,
    task_job_request,
)
from nemo_evals.taskset_runs.trials import TrialCounts, count_trials, reported_trials
from nemo_helix_plugin.auth import RuntimePrincipal
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import ConflictError, NemoTransportError, NotFoundError
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.controller import NemoController
from nemo_helix_plugin.entities import EntityBase, EntityClient
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entity_client import NemoEntityConflictError, NemoEntityNotFoundError
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.intake.client import AsyncIntakeClient
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.file_manager import AsyncFilesetFileManager
from nemo_helix_plugin.jobs.schemas import HelixJobResultResponse, HelixJobStatus
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest, HelixJobResponse
from nhx_evals_sdk.agent_eval.results import AgentEvalSummary
from pydantic import ValidationError

logger = logging.getLogger(__name__)

TERMINAL_JOB_STATUSES = frozenset({"completed", "error", "cancelled"})
NOT_STARTED = " before it started"
"""Ends the error of a member a stop settled while it was still queued."""
FAILED_JOB_STATUSES = frozenset({"error", "cancelled"})
MAX_BUNDLE_ATTEMPTS = 3
STALLED_CREATE_SECONDS = 60
"""A bundle Job still ``created`` without a step this long after it was saved will never run.

Jobs saves a Job, then its attempt, then the attempt's first step, with no rollback, and schedules only steps.
A create that failed after the first write leaves a Job that either shows no step or isn't shown at all.
"""
DEVELOPMENT_CALLER = "user:development"
READ_TIMEOUT_SECONDS = 10.0
"""Client timeout for Jobs reads and cancels, Intake, Entity Store and Files: one hung call can't hold a cycle."""
PROGRESS_WRITE_BUDGET_SECONDS = 10.0
"""How long one snapshot pass keeps starting progress writes, from its first. They are for display, and the cycle ends only when
they are done: a store that times out on each of hundreds of them must not keep the next cycle, and the slots it
would hand out, waiting for all of them. Past the budget the rest are left for the next cycle, which starts with
them; a write already out still runs to its own timeout."""
UNNAMED_CARRIED_CYCLES = 3
"""Recorded cycles for which a new process keeps the last record's time for runs it could not name. It can't
tell which runs they were, and the paged listing of open runs can miss one that is still behind: clearing the
marker on the strength of one listing could report progress as current that is not."""
DEADLINE_GUARD_SECONDS = 120.0
"""A planned grant of a run whose deadline is nearer than this is attempted before the early snapshot pass counts
anything. Counting holds the event loop, and a run that close to its queue timeout or the end of its execution
time must not miss its slot to it. Runs with more time than this are not held up by a few seconds of counting."""
_monotonic = time.monotonic  # bound here so a test can pace the write budget without patching the shared clock
CREATE_TIMEOUT_SECONDS = 30.0
"""Client timeout for Job creates (the SDK default is 60 s)."""
NO_RETRY = RetryPolicy(max_retries=0)
"""The controller's clients never retry: the platform's default retries timeouts, 5xx and 409, so a hung Jobs
call would hold a cycle for three timeouts, and a create retried after an ambiguous attempt could be refused
and read as a refusal of the first POST."""
LIST_CHUNK = 100
"""Names per Jobs list. Jobs pages by offset, so a Job deleted between two pages would shift a running Job off
both and read as missing; names are unique in a workspace, so a list of at most this many names is one page."""


class RunJobs(Protocol):
    """The Jobs, Files and record operations one run needs.

    Creates and the Intake stamp act for the run's creator; every read, cancel and record write acts as the
    evals service, so ending a run never depends on the creator's access.
    """

    async def get(self, name: str) -> HelixJobResponse | None: ...

    async def list_named(self, names: Sequence[str]) -> dict[str, HelixJobResponse]:
        """The Jobs now under ``names`` (at most :data:`LIST_CHUNK`), by name: one call, the answer a GET of each
        would give. A name with no Job (or one saved without its attempt) is left out."""
        ...

    async def result(self, job: str, name: str) -> HelixJobResultResponse | None:
        """Result ``name`` of the Job now under name ``job``; its ``job`` field is that Job's id."""
        ...

    async def create(self, request: CreateHelixJobRequest) -> HelixJobResponse: ...

    async def has_job_steps(self, job_id: str) -> bool:
        """True when the selected Job has a step in any attempt."""
        ...

    async def has_attempt_steps(self, job_id: str, attempt_id: str) -> bool: ...

    async def read_summary(self, bundle_ref: str) -> AgentEvalSummary: ...

    async def save_record(self, entity: EntityBase) -> None: ...

    async def get_record(self, name: str) -> AgentEvalResultEntity | None: ...

    async def cancel(self, name: str) -> None:
        """Cancel Job ``name``; a missing or already finished Job is not an error."""
        ...

    @property
    def evaluations(self) -> RunEvaluations:
        """The run's Intake Evaluation, which the controller stamps once at the end."""
        ...


JobsFor = Callable[[str, TasksetRunEntity | None], AbstractAsyncContextManager[RunJobs]]
"""``jobs_for(workspace, run)``: a run's :class:`RunJobs`, creating for its creator; ``run=None`` reads only."""


class JobsUnavailableError(Exception):
    """A Jobs call was skipped: an earlier one this cycle (or drain) timed out or couldn't connect."""


class JobsBreaker:
    """The first Jobs timeout or connection error ends the Jobs calls it guards, until the next cycle.

    Settling and the stuck-Job reads share one; each grant-phase drain has its own. A fast 5xx is an answer, not a
    timeout, and doesn't trip it.
    """

    def __init__(self) -> None:
        self.tripped = False
        self.timeouts = 0
        self.reads = 0  # Jobs read requests it let through: lists, GETs, results, step listings

    def trip(self) -> None:
        self.tripped = True
        self.timeouts += 1


class GuardedRunJobs:
    """:class:`RunJobs` whose Jobs calls stop once ``breaker`` trips; Files, records and Intake pass through."""

    def __init__(self, inner: RunJobs, breaker: JobsBreaker) -> None:
        self._inner = inner
        self._breaker = breaker

    async def _jobs_call[T](self, call: Callable[[], Awaitable[T]], *, read: bool = False) -> T:
        if self._breaker.tripped:
            raise JobsUnavailableError("an earlier Jobs call timed out this cycle")
        self._breaker.reads += read
        try:
            return await call()
        except (NemoTransportError, httpx.TransportError, TimeoutError):
            self._breaker.trip()
            raise

    @property
    def evaluations(self) -> RunEvaluations:
        return self._inner.evaluations

    async def get(self, name: str) -> HelixJobResponse | None:
        return await self._jobs_call(lambda: self._inner.get(name), read=True)

    async def list_named(self, names: Sequence[str]) -> dict[str, HelixJobResponse]:
        """Any number of names, :data:`LIST_CHUNK` per call; each call checks the breaker, so once another run's
        timeout trips it, no later chunk is sent. Any chunk failing fails the whole list."""
        listed: dict[str, HelixJobResponse] = {}
        for start in range(0, len(names), LIST_CHUNK):
            chunk = names[start : start + LIST_CHUNK]
            listed |= await self._jobs_call(lambda chunk=chunk: self._inner.list_named(chunk), read=True)
        return listed

    async def result(self, job: str, name: str) -> HelixJobResultResponse | None:
        return await self._jobs_call(lambda: self._inner.result(job, name), read=True)

    async def create(self, request: CreateHelixJobRequest) -> HelixJobResponse:
        return await self._jobs_call(lambda: self._inner.create(request))

    async def has_job_steps(self, job_id: str) -> bool:
        return await self._jobs_call(lambda: self._inner.has_job_steps(job_id), read=True)

    async def has_attempt_steps(self, job_id: str, attempt_id: str) -> bool:
        return await self._jobs_call(lambda: self._inner.has_attempt_steps(job_id, attempt_id), read=True)

    async def cancel(self, name: str) -> None:
        await self._jobs_call(lambda: self._inner.cancel(name))

    async def read_summary(self, bundle_ref: str) -> AgentEvalSummary:
        return await self._inner.read_summary(bundle_ref)

    async def save_record(self, entity: EntityBase) -> None:
        await self._inner.save_record(entity)

    async def get_record(self, name: str) -> AgentEvalResultEntity | None:
        return await self._inner.get_record(name)


@dataclass(frozen=True)
class StuckJob:
    """A Job counted against the caps although no open run's member holds it.

    Either a Job that refused to cancel when its run was forced to end at ``finalization_deadline_at``
    (``sent_at`` None, ``job_id`` its id), or a create intent settled without a Job read (``sent_at`` its
    ``create_sent_at``): its Job may exist. The Job is never cancelled here; it only stays counted until it
    ends, until another id shows under the name (ours ended), or until a 404 (an intent's only past
    ``create_grace``) or a stepless read past it.
    """

    workspace: str
    name: str
    creator: str
    sent_at: datetime | None = None
    job_id: str | None = None


@dataclass
class _BehindRun:
    """An open run whose stored progress snapshot the controller has not been able to bring up to date."""

    name: str
    since: datetime
    """The start of the first cycle that left it behind, never before its stored snapshot was written."""
    workspace: str = ""
    """The name of its workspace, to read the run again when the open-run listing does not return it."""
    placed: bool = False
    """Whether its workspace's ID has been read and the run found still there; only then is it recorded."""
    workspace_id: str | None = None
    """That ID; None once placed means the workspace, or the run in it, is gone: it has no reader."""


@dataclass
class _RunState:
    """One open run through one cycle: what settling learned, and what the grant phase needs to register its tasks."""

    run: TasksetRunEntity
    creator: str
    members: list[TasksetRunMemberEntity]
    store: TasksetRunStore
    plan: TasksetRunPlan | None = None
    cap: int | None = 0
    no_grant: bool = True  # stopping, finalizing, plan unavailable, or an error: the grant phase skips the run
    missing: set[str] = field(default_factory=set)  # intents whose Job read 404 this cycle: granting retries them
    matched: set[str] = field(default_factory=set)  # members whose running Job read as theirs (job_id) this pass
    action: str = "waiting"
    # A member write raised this cycle. It may have been stored anyway (a lost reply) or have lost to another
    # write, so ``members`` is no longer known to be what is stored and this cycle's snapshot is withheld; the next
    # cycle lists the members again. Every other failure leaves ``members`` exactly as stored, because each
    # successful write is applied to them at once.
    members_unconfirmed: bool = False

    def tally(self) -> RunTally:
        held = sum(holds_slot(m) for m in self.members)
        if self.no_grant:
            return RunTally(run=self.run, creator=self.creator, held=held, queued=0, cap=0)
        queued = sum(is_queued(m) for m in self.members)
        return RunTally(run=self.run, creator=self.creator, held=held, queued=queued, cap=self.cap)

    def replace(self, member: TasksetRunMemberEntity) -> TasksetRunMemberEntity:
        self.members = [member if m.task_index == member.task_index else m for m in self.members]
        return member

    async def update_member(self, member: TasksetRunMemberEntity, **changes: object) -> TasksetRunMemberEntity:
        """Write ``changes`` to ``member`` and apply the stored result to ``members`` at once.

        Every member write of a cycle goes through here (``register_member`` takes the state as its
        ``MemberWrites``), so ``members`` is what is stored unless a write raised.
        """
        try:
            written = await self.store.update_member(member, **changes)
        except Exception:
            self.members_unconfirmed = True
            raise
        return self.replace(written)


@dataclass
class CycleReport:
    """What one cycle did, for its log line and for tests."""

    open_runs: int = 0
    used: int = 0
    cap: int = 0
    queued: int = 0
    held_by_creator: dict[str, int] = field(default_factory=dict)
    oldest_queued_wait: timedelta | None = None
    jobs_timeouts: int = 0
    jobs_reads: int = 0  # Jobs read requests: lists, GETs, results, step listings
    created: int = 0
    # Runs whose changed snapshot was stored by a write of its own; one carried by a start or terminal write
    # isn't counted.
    progress_writes: int = 0
    # Open runs the cycle could not bring up to date, so their stored snapshot may be behind their members or
    # still missing: its write failed or lost a race, it could not be counted, a member write raised, or it is a
    # first snapshot waiting for the run's plan.
    progress_behind: int = 0
    # Those of them that show a stored snapshot, as (workspace, run name): the ones whose counts may be stale
    # rather than unavailable. The cycle record names them.
    snapshots_behind: list[str] = field(default_factory=list)  # by run ID
    behind: list[tuple[str, str]] = field(default_factory=list)  # which ones, as (workspace, run name)
    # Open runs this cycle learned nothing about (their members couldn't be listed) and that it doesn't know to
    # be behind: their stored progress may or may not be current. A new process knows none to be behind.
    progress_unverified: int = 0
    grant_skipped: str | None = None
    grants: list[str] = field(default_factory=list)  # run names in grant order, as allocate() returned them


@dataclass(frozen=True)
class _GrantPlan:
    """What the grant phase will attempt, fixed before its first create."""

    grants: list[str]  # run ids, in allocate()'s grant order
    pending: list[tuple[_RunState, TasksetRunMemberEntity]]  # creates to retry, in rotation order

    def run_ids(self) -> set[str]:
        """The only runs whose record or members the grant phase can write: ``_register`` runs for no other."""
        return {*self.grants, *(state.run.id for state, _ in self.pending)}


class MemberListingIncompleteError(RuntimeError):
    """A member create found its name taken: the run's listing missed a member, so its held count is unknown."""


#: Agent layer reads a run's settle sends at once.
_LAYER_READS = 8

#: A task revision's newest agent layer for an install key: ``(task entity name, revision digest, key)``.
AgentLayerLookup = Callable[[str, str, str], Awaitable["AgentLayerEntity | None"]]


def _task_revision(plan: TasksetRunPlan, index: int) -> tuple[str, str] | None:
    """Task ``index``'s ``(entity name, revision digest)``, the revision its agent layer belongs to; None for a task
    that has none: one that isn't stored, or one whose setup network isn't public, which a layer may not serve even
    when one was built for its revision before that rule."""
    spec = plan.spec.tasks[index].spec
    provenance = spec.provenance
    if provenance is None or not isinstance(spec, ResolvedHarborTaskDefinition):
        return None
    if not setup_network_is_public(spec.config):
        return None
    return (provenance.entity_name, provenance.revision_digest)


def _waiting(member: TasksetRunMemberEntity) -> bool:
    """Holds no Job and no slot: queued, or waiting for its agent layer."""
    return member.phase is MemberPhase.IMAGE_PREPARING or is_queued(member)


def _settled(member: TasksetRunMemberEntity) -> bool:
    return member.phase in SETTLED_MEMBER_PHASES


def _retry_key(item: tuple[_RunState, TasksetRunMemberEntity]) -> tuple[str, int]:
    """Where a pending create sits in the retry rotation: its run, then its task."""
    state, member = item
    return state.run.id, member.task_index


def _rotated[T](items: Sequence[T], offset: int) -> list[T]:
    """``items`` starting at ``offset``: a call that always times out can't keep the ones after it from running."""
    if not items:
        return []
    k = offset % len(items)
    return [*items[k:], *items[:k]]


def _from_cursor[T, K: (int, tuple[str, str])](items: Sequence[T], key: Callable[[T], K], cursor: K | None) -> list[T]:
    """``items`` in ``key`` order, starting at the first whose key is ``cursor`` or after, then wrapping around."""
    ordered = sorted(items, key=key)
    if cursor is None:
        return ordered
    k = next((i for i, item in enumerate(ordered) if key(item) >= cursor), 0)
    return [*ordered[k:], *ordered[:k]]


def stop_phase(run: TasksetRunEntity, now: datetime) -> TasksetRunPhase | None:
    """The run's stop, if any: a cancel wins over expiry."""
    if run.cancel_requested_at is not None:
        return TasksetRunPhase.CANCELLED
    if now >= _utc(run.execution_deadline_at):
        return TasksetRunPhase.EXPIRED
    return None


def _stopped(run: TasksetRunEntity, members: list[TasksetRunMemberEntity]) -> tuple[TasksetRunPhase, str] | None:
    """The stop that ended ``members``, with the run's error; None when no member was stopped.

    Only a stop writes a member ``cancelled`` or ``expired``, so a stop that crashed before the run's write still
    ends ``cancelled`` (cancel wins) or ``expired``; a late cancel leaves none, and the run completes.
    """
    for phase, member_phase, what in (
        (TasksetRunPhase.CANCELLED, MemberPhase.CANCELLED, "cancelled"),
        (TasksetRunPhase.EXPIRED, MemberPhase.EXPIRED, "expired at the execution deadline"),
    ):
        stopped = sum(m.phase is member_phase for m in members)
        if not stopped:
            continue
        if phase is TasksetRunPhase.EXPIRED and run.started_at is None:
            # Its deadline was the queue timeout from acceptance: no task ever got a slot.
            waited = _utc(run.execution_deadline_at) - _utc(run.accepted_at)
            return phase, f"no task started within the queue timeout ({_duration(waited)})"
        # Say how many never got a slot before the stop.
        queued = sum(m.phase is member_phase and (m.error or "").endswith(NOT_STARTED) for m in members)
        return phase, f"{stopped} of {len(members)} tasks {what}" + (
            f", {queued} of them still queued" if queued else ""
        )
    return None


def _join(*parts: str | None) -> str | None:
    """The non-empty parts of a run's error, joined with ``"; "``; None when there are none."""
    return "; ".join(part for part in parts if part) or None


def _member_phase(stop: TasksetRunPhase | None) -> MemberPhase:
    """A settle that isn't ``succeeded`` takes the stop's phase; without a stop, ``failed``."""
    if stop is TasksetRunPhase.CANCELLED:
        return MemberPhase.CANCELLED
    if stop is TasksetRunPhase.EXPIRED:
        return MemberPhase.EXPIRED
    return MemberPhase.FAILED


def _ended_phase(stop: TasksetRunPhase | None, status: str) -> MemberPhase:
    """A Job that ended without a result, mapped by the run's stop.

    Under a cancel, ``cancelled``: a Job that fails while being torn down must not fail a cancelled run.
    Past the deadline with no cancel, only a cancelled Job is ``expired``: a Job that failed before the
    deadline, seen after it, must not expire a run whose tasks all finished.
    """
    if stop is TasksetRunPhase.CANCELLED:
        return MemberPhase.CANCELLED
    if stop is TasksetRunPhase.EXPIRED and status == "cancelled":
        return MemberPhase.EXPIRED
    return MemberPhase.FAILED


def _ours(job: HelixJobResponse | None, member: TasksetRunMemberEntity) -> HelixJobResponse | None:
    """``job`` when it is the one ``member`` registered (its ``job_id``); None for a missing or later Job."""
    return job if job is not None and job.id == member.job_id else None


def _job_error(job: HelixJobResponse) -> str:
    details = job.error_details or {}
    message = details.get("message") or details.get("detail") or ""
    return f"job_failed: {str(message)[:500]}" if message else "job_failed"


class TasksetRunReconciler:
    """The controller's cycle (see module docstring), over injected records, Jobs and clock.

    One instance per controller process: its stuck-Job set lives in memory, and the caps assume a single
    writer (one replica, ``Recreate``). ``reconcile`` is sequential.
    """

    def __init__(
        self,
        store: TasksetRunStore,
        jobs_for: JobsFor,
        config: RunControllerConfig,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        stop_requested: Callable[[], bool] = lambda: False,
        agent_layers: AgentLayerLookup | None = None,
    ) -> None:
        self.store = store
        self._agent_layers = agent_layers
        self._jobs_for = jobs_for
        self.config = config
        self._clock = clock
        self._stop_requested = stop_requested
        self.stuck: dict[tuple[str, str], StuckJob] = {}
        self._cycle = 0
        # Where each run's Job reads (and the stuck-Job reads) start next cycle: just past the read that last
        # tripped the cutoff, so one Job whose GET always hangs can't keep the others from ever being read.
        self._read_cursor: dict[str, int] = {}  # run id -> task index
        # Runs whose last Jobs list failed: read one Job at a time from the cursor until a pass reads every one,
        # so one Job that can't be read never keeps the run's other Jobs from being read.
        self._read_one_by_one: set[str] = set()
        self._stuck_cursor: tuple[str, str] | None = None
        self._retry_last: tuple[str, int] | None = None  # (run id, task index) of the last retried create
        self._cycle_record: TasksetRunControllerEntity | None = None  # as last written; None: read it first
        # Open runs whose stored snapshot is behind, by run ID: since which cycle's start, and the ID of the
        # workspace the run was found in. By the run's own ID, not its name: a workspace can be deleted and
        # another created under its name with a run of the same name, which shares nothing with the first.
        # Kept here, not derived from the record, so the times survive cycles that record nothing. None until
        # this process's first cycle (``_track_behind``).
        self._behind: dict[str, _BehindRun] | None = None
        # What the last process recorded, for runs this one has not yet seen current: their failure may be older
        # than this process. (workspace ID -> run name -> since), and the time to assume for any other of them.
        self._inherited: set[str] = set()
        self._inherited_named: dict[str, dict[str, datetime]] = {}
        self._inherited_since: datetime | None = None
        self._record_read = False  # whether this process has read what the last one recorded
        self._adopted: set[tuple[str, str]] = set()  # the runs that record names, by workspace ID, already taken over
        # Since when runs the last record could not name had been behind, and for how many more recorded cycles
        # this process keeps saying so: it can't tell which runs they were, and one listing can miss a run.
        self._unnamed_since: datetime | None = None
        self._unnamed_cycles = 0
        # Planned grants, per run, of runs close to a deadline that this cycle's grant phase has yet to attempt,
        # and the event set once none is left: the early snapshot pass counts from then.
        self._urgent_grants: Counter[str] = Counter()
        self._urgent_settled = asyncio.Event()
        self._left_behind: set[tuple[str, str]] = set()  # runs the last cycle left with a snapshot that may be behind
        # The run each of a cycle's two snapshot passes last began a write for: where its next one starts.
        self._progress_after: dict[bool, tuple[str, str]] = {}

    @property
    def grace(self) -> timedelta:
        return timedelta(seconds=self.config.create_grace_seconds)

    async def reconcile(self) -> CycleReport:
        """One cycle: settle every open run, then hand out the free slots. Logs one line."""
        started = time.monotonic()
        cycle_started_at = self._clock()  # before the open runs are listed: listing them is part of the cycle
        report = CycleReport()
        self._cycle += 1
        try:
            runs = await self.store.list_open_runs()
        except Exception:
            logger.exception("Listing open taskset runs failed; skipping this cycle")
            report.grant_skipped = "open runs couldn't be listed"
            return report
        now = self._clock()
        breaker = JobsBreaker()
        states: dict[str, _RunState] = {}
        listing_failed: list[str] = []
        # Workers take runs, and the stuck-Job reads, in a rotation that starts one later each cycle: the breaker
        # is shared, so a run whose reads always hang must not always go first and cut off the runs after it.
        items = iter(_rotated([*runs, None], self._cycle))
        stopped = False

        async def worker() -> None:
            nonlocal stopped
            for run in items:  # shared: each run is taken once, in rotated order
                if self._stop_requested():
                    stopped = True
                    return
                if run is None:
                    await self._refresh_stuck(breaker)
                    continue
                try:
                    state = await self._settle(run, now, breaker)
                except Exception:
                    logger.exception(
                        "Run %s/%s: listing its members failed; no grants this cycle", run.workspace, run.name
                    )
                    listing_failed.append(run.name)
                    continue
                states[run.id] = state
                if state.action not in {"waiting", "bundling"}:
                    logger.info("Run %s/%s: %s", run.workspace, run.name, state.action)

        await asyncio.gather(*(worker() for _ in range(self.config.settle_concurrency)))
        if stopped:
            return report
        ordered = [states[run.id] for run in runs if run.id in states]  # oldest first, as listed
        tallies = [state.tally() for state in ordered]
        stuck_by_creator = Counter(entry.creator for entry in self.stuck.values())
        free = task_slots(tallies, stuck_by_creator, self.config)
        plan = None if listing_failed else self._plan_grants(ordered, tallies, free, stuck_by_creator)
        granting = plan.run_ids() if plan is not None else set()
        writes = asyncio.Semaphore(self.config.settle_concurrency)  # both snapshot passes together
        # Every other run's members are final for this cycle. Their snapshots are written while the slots are
        # handed out: they don't wait for the creates, and none of this cycle's creates waits for them, so a
        # snapshot write that hangs can't hold up a slot this cycle hands out, least of all for a run whose
        # queue timeout is about to pass. The cycle still ends only when they are done, as it does for the
        # settle phase's own writes.
        # Counting those snapshots is not I/O: it holds the loop. So that pass waits until every planned grant
        # of a run close to its deadline (its queue timeout, or its execution time once started) has been
        # attempted: counting must not be what makes such a run miss a slot that was ready for it.
        guard = self._clock() + timedelta(seconds=DEADLINE_GUARD_SECONDS)
        deadlines = {s.run.id: _utc(s.run.execution_deadline_at) for s in ordered}
        planned = [*plan.grants, *(state.run.id for state, _ in plan.pending)] if plan else []  # grants, then retries
        self._urgent_grants = Counter(run_id for run_id in planned if deadlines[run_id] <= guard)
        self._urgent_settled = asyncio.Event()
        if not self._urgent_grants:
            self._urgent_settled.set()
        early = asyncio.ensure_future(
            self._store_progress([s for s in ordered if s.run.id not in granting], report, writes, early=True)
        )
        try:
            if plan is None:
                report.grant_skipped = f"members of {', '.join(listing_failed)} couldn't be listed"
            # A tripped breaker doesn't skip granting: it bounds itself (each drain ends at its first ambiguous
            # create), and a single Job whose GET hangs must not stop every grant in the cluster.
            elif self._stop_requested():
                report.grant_skipped = "shutting down"
            else:
                await self._hand_out(ordered, plan, report)
            self._urgent_settled.set()  # whatever the grant phase did not reach gets nothing this cycle
            # After the grants, so these snapshots count this cycle's create intents and registrations.
            stored = await self._store_progress(
                [s for s in ordered if s.run.id in granting], report, writes, early=False
            )
        except BaseException:
            early.cancel()  # the cycle is over: nothing of it may still be writing when the next one starts
            await asyncio.gather(early, return_exceptions=True)  # and its cancellation is done before it ends
            raise
        stored = await early and stored
        # A run left behind stays behind while nothing is learned about it: one whose members couldn't be listed
        # this cycle was not settled, so its snapshot was not retried either.
        unsettled = {(run.workspace, run.name) for run in runs} - {(s.run.workspace, s.run.name) for s in ordered}
        still_behind = self._left_behind & unsettled
        report.progress_behind += len(still_behind)
        report.progress_unverified = len(unsettled - still_behind)
        self._left_behind = set(report.behind) | still_behind
        # Which runs are behind is kept up in every cycle whose passes ran, recorded or not: a cycle that can't
        # be recorded (another run's members couldn't be listed) must not make a run's failure look new later.
        if stored and not self._stop_requested() and await self._track_behind(runs, ordered, report, cycle_started_at):
            if not listing_failed:
                await self._record_cycle(cycle_started_at)
        self._report(report, ordered, stuck_by_creator, breaker, now, started, runs)
        return report

    # ---- settle phase -----------------------------------------------------------------------------------

    async def _settle(self, run: TasksetRunEntity, now: datetime, breaker: JobsBreaker) -> _RunState:
        """Settle one run. Raises only when its members can't all be listed; every other exit reports a tally."""
        members = await self.store.list_all_members(run)
        state = _RunState(run=run, creator=run.created_by or DEVELOPMENT_CALLER, members=members, store=self.store)
        try:
            await self._settle_run(state, now, breaker)
        except MemberListingIncompleteError:
            raise
        except NemoEntityConflictError:
            logger.debug("Run %s changed during the pass; next pass re-reads it", run.name)
            state.no_grant, state.action = True, "conflict"
        except Exception as exc:
            logger.exception("Run %s/%s: settling failed; no grants this cycle", run.workspace, run.name)
            state.no_grant, state.action = True, f"error: {type(exc).__name__}"
        return state

    async def _settle_run(self, state: _RunState, now: datetime, breaker: JobsBreaker) -> None:
        run = state.run
        try:
            plan = await self.store.load_plan(run)
        except (PlanDigestMismatchError, ValueError, NotFoundError) as exc:
            await self._fail_unreadable(state, now, breaker, reason=str(exc) or type(exc).__name__)
            return
        except Exception as exc:
            if now >= _utc(run.finalization_deadline_at):
                await self._fail_unreadable(state, now, breaker, reason=f"still unreadable at the deadline: {exc}")
                return
            logger.warning("Run %s: loading its plan failed (%s); counted, no grant this cycle", run.name, exc)
            state.action = "plan_unavailable"
            return
        state.plan, state.cap = plan, run_cap(plan, self.config)
        await self._ensure_members(state, plan)
        stop = stop_phase(run, now)
        if stop is None:
            await self._await_layers(state, plan, now)
        async with self._jobs_for(run.workspace, run) as inner:
            jobs = GuardedRunJobs(inner, breaker)
            await self._read_jobs(state, plan, jobs, breaker, now, stop)
            if stop is not None and not all(_settled(m) for m in state.members):
                await self._stop(state, jobs, now, stop)
            if all(_settled(m) for m in state.members):
                state.action = await self._end(state, plan, jobs, now)
                return
        if stop is not None:
            state.action = f"stopping ({stop.value})"
            return
        state.no_grant = False

    async def _ensure_members(self, state: _RunState, plan: TasksetRunPlan) -> None:
        """Create the run's missing members, only when fewer than its tasks exist: queued in ``image_ready``, or in
        ``image_preparing`` when the run's tasks wait for agent layers."""
        if len(state.members) >= len(plan.spec.tasks):
            return
        have = {m.task_index for m in state.members}
        phase = MemberPhase.IMAGE_PREPARING if plan.agent_layers is not None else MemberPhase.IMAGE_READY
        for index in range(len(plan.spec.tasks)):
            if index in have:
                continue
            try:
                created = await self.store.create_member(
                    state.run, index, plan.spec.tasks[index].id, planned_trials=_planned_trials(plan), phase=phase
                )
            except Exception:
                state.members_unconfirmed = True  # it may have been created: no snapshot of a partial listing
                raise
            if created is None:
                raise MemberListingIncompleteError(
                    f"run {state.run.name}: member task-{index} exists but wasn't listed"
                )
            state.members.append(created)
        state.members.sort(key=lambda m: m.task_index)

    async def _await_layers(self, state: _RunState, plan: TasksetRunPlan, now: datetime) -> None:
        """Queue each member waiting for its agent layer once the layer is ready, failed, gone or overdue.

        A ready, unexpired layer becomes the member's agent image; any other outcome queues the member on the plan's
        image, so its trials install the agent in setup. Reads each task revision's layer once a cycle; a read that
        fails leaves its members waiting until the next cycle, or until ``wait_until``.
        """
        waiting = [m for m in state.members if m.phase is MemberPhase.IMAGE_PREPARING]
        if not waiting:
            return
        layers, lookup = plan.agent_layers, self._agent_layers
        overdue = layers is None or now >= _utc(layers.wait_until)
        revisions = {m.task_index: _task_revision(plan, m.task_index) for m in waiting}
        read: dict[tuple[str, str], AgentLayerEntity | None | Exception] = {}
        if layers is not None and lookup is not None:
            limit = asyncio.Semaphore(_LAYER_READS)

            async def fetch(revision: tuple[str, str]) -> None:
                async with limit:
                    try:
                        read[revision] = await lookup(*revision, layers.key)
                    except Exception as exc:
                        read[revision] = exc

            unique = dict.fromkeys(revision for revision in revisions.values() if revision is not None)
            await asyncio.gather(*(fetch(revision) for revision in unique))
        for member in waiting:
            revision = revisions[member.task_index]
            layer = read.get(revision) if revision is not None else None
            if isinstance(layer, Exception):
                logger.debug("Run %s: reading %s's agent layer failed: %s", state.run.name, member.name, layer)
                if not overdue:
                    continue
                layer = None
            if layer is not None and layer.status in ("pending", "running") and not overdue:
                continue
            image = None
            if layer is not None and not expired(layer, now):
                image = layer.agent_image(plan.task_environments[member.task_index].agent)
            if image is None:
                why = layer.error or layer.status if layer is not None else "no layer"
                logger.info(
                    "Run %s: %s runs without an agent layer (%s); its trials install the agent",
                    state.run.name,
                    member.name,
                    f"overdue, {why}" if overdue else why,
                )
            await state.update_member(member, phase=MemberPhase.IMAGE_READY, agent_layer=image)

    async def _read_jobs(
        self,
        state: _RunState,
        plan: TasksetRunPlan,
        jobs: RunJobs,
        breaker: JobsBreaker,
        now: datetime,
        stop: TasksetRunPhase | None,
    ) -> None:
        """P3 and P4 over the run's members with a Job name: one Jobs list, then a pass from the run's read cursor.

        The list answers what a GET of each name would, in one call per :data:`LIST_CHUNK` names. When it fails,
        nothing it would have read is used; the run's Jobs are read one at a time instead, from this cycle until a
        pass reads every one, so a Job whose read always fails or hangs can't keep the others from being read.
        A timeout (of the list, a GET or a result read) ends the cycle's Jobs calls, and the next cycle starts just
        past the member whose read was cut off.
        """
        run_id = state.run.id
        named = [m for m in state.members if m.task_job is not None and not _settled(m)]
        if not named:
            self._read_one_by_one.discard(run_id)
            return
        listed: dict[str, HelixJobResponse] | None = None
        if run_id not in self._read_one_by_one:
            try:
                listed = await jobs.list_named([m.task_job for m in named if m.task_job is not None])
            except JobsUnavailableError:
                pass  # not sent: another read's timeout tripped the breaker, and the loop below stops at once
            except Exception as exc:
                logger.info("Run %s: listing its Jobs failed (%s); reading them one at a time", state.run.name, exc)
                self._read_one_by_one.add(run_id)
        every_read = True
        for member in _from_cursor(named, lambda m: m.task_index, self._read_cursor.get(run_id)):
            if breaker.tripped:
                self._read_cursor[run_id] = member.task_index
                every_read = False
                break
            assert member.task_job is not None
            if listed is not None:
                job = listed.get(member.task_job)  # None: no Job under the name, as a GET's 404
            else:
                try:
                    job = await jobs.get(member.task_job)
                except Exception as exc:
                    logger.debug("Run %s: reading Job %s failed: %s", state.run.name, member.task_job, exc)
                    every_read = False
                    continue  # keeps its slot and its last job_status
            if member.phase is MemberPhase.IMAGE_READY:
                member, job = await self._resolve_intent(state, plan, member, job, jobs, now, stop)
            if member.phase is MemberPhase.REGISTERED:
                await self._settle_registered(state, member, job, jobs, stop)
        if listed is None and every_read:
            self._read_one_by_one.discard(run_id)  # every Job answered: back to one list next cycle

    async def _resolve_intent(
        self,
        state: _RunState,
        plan: TasksetRunPlan,
        member: TasksetRunMemberEntity,
        job: HelixJobResponse | None,
        jobs: RunJobs,
        now: datetime,
        stop: TasksetRunPhase | None,
    ) -> tuple[TasksetRunMemberEntity, HelixJobResponse | None]:
        """P3: a create intent's Job, as the run's Jobs list read it: ours → registered; foreign → failed.

        Returns the member as last written and, when it was adopted, the Job just read.
        """
        index = member.task_index
        request = await task_job_request(plan, state.run, index, member_environment(plan, member))
        assert request.name is not None
        try:
            found = await adoption(job, request, jobs) if job is not None else None
        except Exception as exc:
            logger.debug("Run %s: reading intent %s failed: %s", state.run.name, request.name, exc)
            return member, None
        if job is None:
            state.missing.add(member.name)  # pending; the grant phase retries the create, a stop may settle it
        elif found == "ours":
            registered = await state.update_member(
                member, phase=MemberPhase.REGISTERED, job_id=job.id, job_status=job.status
            )
            return registered, job
        elif found == "foreign":
            error = f"job_name_conflict: Job {request.name} exists and runs something else"
            return await state.update_member(member, phase=_member_phase(stop), error=error), None
        elif past_grace(member.create_sent_at, now, self.grace):  # stepless
            error = f"job_name_conflict: Job {request.name} was saved without its first step and will never run"
            return await state.update_member(member, phase=_member_phase(stop), error=error), None
        return member, None

    async def _settle_registered(
        self,
        state: _RunState,
        member: TasksetRunMemberEntity,
        job: HelixJobResponse | None,
        jobs: RunJobs,
        stop: TasksetRunPhase | None,
    ) -> None:
        """P4: settle a registered member whose Job ended; record a changed ``job_status`` or trial counts otherwise.

        ``job`` is what the run's Jobs list read under the member's name (None: no Job there). Ours only when its
        id is ``member.job_id``: Jobs deletes only ended Jobs, so another id under the name means ours ended and
        was deleted (``job_missing``). A result counts only when it names that id too.
        """
        assert member.task_job is not None
        try:
            job = _ours(job, member)
            status = _status(job) if job is not None else None
            result = (
                await jobs.result(job.id, DEFAULT_RESULT_NAME) if job is not None and status == "completed" else None
            )
        except Exception as exc:
            logger.debug("Run %s: reading Job %s failed: %s", state.run.name, member.task_job, exc)
            return  # keeps its slot and its last job_status
        if job is None:
            phase = MemberPhase.CANCELLED if stop is TasksetRunPhase.CANCELLED else MemberPhase.FAILED
            await state.update_member(member, phase=phase, error="job_missing")
        elif status not in TERMINAL_JOB_STATUSES:
            state.matched.add(member.name)
            counts = _trial_counts(job) or member.trial_counts
            if job.status != member.job_status or counts != member.trial_counts:
                await state.update_member(member, job_status=job.status, trial_counts=counts)
        elif result is not None and result.job != member.job_id:
            # The name changed hands between the two reads; the next read sees the other id and settles it.
            logger.info("Run %s: Job %s was replaced before its result was read", state.run.name, member.task_job)
        elif result is not None:
            await state.update_member(
                member,
                phase=MemberPhase.SUCCEEDED,
                bundle_ref=result.artifact_url,
                job_status=job.status,
                publication=_publication(job),
                trial_counts=_trial_counts(job) or member.trial_counts,
            )
        else:
            assert status is not None
            error = {"completed": "no_result", "cancelled": "job_cancelled"}.get(status) or _job_error(job)
            # A cancelled or expired task may have published before its Job ended (AC 9 issue 19): record it too.
            await state.update_member(
                member,
                phase=_ended_phase(stop, status),
                error=error,
                job_status=job.status,
                publication=_publication(job),
                trial_counts=_trial_counts(job) or member.trial_counts,
            )

    async def _stop(self, state: _RunState, jobs: RunJobs, now: datetime, stop: TasksetRunPhase) -> None:
        """Cancel the task Jobs this pass proved ours and settle the members that hold no Job.

        Runs after this pass settled the Jobs that already finished. Jobs are read and cancelled as the evals
        service. Registered members keep their slots: P4 settles each one when its Job ends, mapped to the
        stop's reason, and the all-settled branch then ends the run. Stop never writes the run's phase.
        An unreadable plan never reaches _stop: _fail_unreadable ends that run without the plan.
        A Job still refusing to cancel at finalization_deadline_at is logged and its member settled anyway.

        TODO: delete the run's sandboxes by their ``nemo-run`` label. A dispatcher that is
        cancelled, OOM-killed or evicted leaves its sandboxes until OpenSandbox's ``max_sandbox_lifetime_s`` TTL.
        """
        phase = _member_phase(stop)
        forced = now >= _utc(state.run.finalization_deadline_at)
        reason = "run cancelled" if stop is TasksetRunPhase.CANCELLED else "execution deadline passed"
        for member in _rotated([m for m in state.members if not _settled(m)], self._cycle):
            if _waiting(member):
                await state.update_member(member, phase=phase, error=f"{reason}{NOT_STARTED}")
            elif member.phase is MemberPhase.IMAGE_READY:  # an intent: its Job wasn't proven ours this pass
                if member.name in state.missing and past_grace(member.create_sent_at, now, self.grace):
                    await state.update_member(member, phase=phase, error=f"{reason}; no Job")
                elif forced:
                    await self._force_settle(state, member, phase, f"{reason}; its create's outcome is unknown")
            else:
                await self._cancel(state, member, jobs, phase, reason, forced=forced)

    async def _cancel(
        self,
        state: _RunState,
        member: TasksetRunMemberEntity,
        jobs: RunJobs,
        phase: MemberPhase,
        reason: str,
        *,
        forced: bool,
    ) -> None:
        """Cancel a registered member's Job; it keeps its slot until the Job ends.

        Only a Job this pass read as the member's (``matched``) is cancelled, unless already ``cancelling``: a
        Job that took the name since must never be. At the finalization deadline the member is settled anyway,
        and its Job stays counted in the stuck set.
        """
        assert member.task_job is not None
        if member.name in state.matched and member.job_status is not HelixJobStatus.CANCELLING:
            assert member.job_id is not None
            try:
                await jobs.cancel(member.job_id)
            except Exception as exc:
                logger.info("Run %s: cancelling Job %s failed: %s", state.run.name, member.task_job, exc)
        if forced:
            await self._force_settle(state, member, phase, f"{reason}; its Job didn't end by the deadline")

    async def _force_settle(
        self, state: _RunState, member: TasksetRunMemberEntity, phase: MemberPhase, error: str
    ) -> None:
        """Settle ``member`` without a Job read at the finalization deadline; its Job, if any, stays counted."""
        assert member.task_job is not None
        logger.warning(
            "Run %s/%s: settling %s at the finalization deadline; Job %s stays counted until it ends",
            state.run.workspace,
            state.run.name,
            member.name,
            member.task_job,
        )
        # Counted first: a write that commits and then errors must not drop the Job from the count.
        self._add_stuck(state, member)
        await state.update_member(member, phase=phase, error=error)

    def _add_stuck(self, state: _RunState, member: TasksetRunMemberEntity) -> None:
        """Count ``member``'s Job until it ends; call before the member's settle is written."""
        assert member.task_job is not None
        # An intent's entry keeps its window: past it, a 404 or a stepless Job drops it. A refusing Job's has none.
        window = (member.create_sent_at or self._clock()) if member.phase is MemberPhase.IMAGE_READY else None
        entry = StuckJob(state.run.workspace, member.task_job, state.creator, window, member.job_id)
        self.stuck[(entry.workspace, entry.name)] = entry

    async def _end(self, state: _RunState, plan: TasksetRunPlan, jobs: RunJobs, now: datetime) -> str:
        """Every member has settled: finalize the run (bundle Job, result record), keeping a stop's phase."""
        stopped = _stopped(state.run, state.members)
        outcome = await finalize_run(state.run, plan, state.members, jobs, self.store, now=now, stopped=stopped)
        if outcome.run is not None:
            state.run = outcome.run
        return f"{outcome.action} {outcome.detail}".strip()

    async def _fail_unreadable(self, state: _RunState, now: datetime, breaker: JobsBreaker, *, reason: str) -> None:
        """The plan-free path for a run whose plan can't be read: end it ``failed`` (or by its stop).

        Each pass, until the run ends: settle members with no Job and intents at once (intents are never
        cancelled: their names are unverified; they join the stuck set). Cancel registered members' Jobs,
        proven ours at create or adoption; each settles when its Job ends, and holds its slot until then, or
        until ``finalization_deadline_at``. Once every member has settled, write the run. No bundle, no Intake
        stamp: both need the plan. The run's final progress snapshot rides in that write; if it can't be counted
        the run still ends, without one.
        """
        run = state.run
        stop = stop_phase(run, now)
        phase = _member_phase(stop)
        error = f"plan_unreadable: {reason}"[:1000]
        forced = now >= _utc(run.finalization_deadline_at)
        logger.warning("Run %s/%s: plan unreadable (%s)", run.workspace, run.name, reason)
        async with self._jobs_for(run.workspace, run) as inner:
            jobs = GuardedRunJobs(inner, breaker)
            for member in _rotated([m for m in state.members if not _settled(m)], self._cycle):
                if _waiting(member):
                    await state.update_member(member, phase=phase, error=error)
                elif member.phase is MemberPhase.IMAGE_READY:
                    logger.warning(
                        "Run %s: intent %s settled without a Job read; never cancelled", run.name, member.task_job
                    )
                    self._add_stuck(state, member)
                    await state.update_member(member, phase=phase, error=error)
                else:
                    await self._settle_unreadable_registered(state, member, jobs, phase, error, forced)
        if all(_settled(m) for m in state.members):
            run_phase = stop or TasksetRunPhase.FAILED
            final = _final_progress(run, state.members, now)
            state.run = await self.store.set_state(
                run,
                phase=run_phase,
                result_state=ResultState.NONE,
                error=error,
                progress=final.snapshot,
                clear_progress=final.uncounted,
            )
            state.action = f"{run_phase.value}: {error}"
        else:
            state.action = "plan_unreadable: waiting for its Jobs to end"

    async def _settle_unreadable_registered(
        self,
        state: _RunState,
        member: TasksetRunMemberEntity,
        jobs: RunJobs,
        phase: MemberPhase,
        error: str,
        forced: bool,
    ) -> None:
        assert member.task_job is not None
        try:
            job = _ours(await jobs.get(member.task_job), member)
        except Exception as exc:
            logger.debug("Run %s: reading Job %s failed: %s", state.run.name, member.task_job, exc)
        else:
            if job is None:
                await state.update_member(member, phase=phase, error=f"{error}; job_missing")
                return
            if _status(job) in TERMINAL_JOB_STATUSES:
                ended = f"{error}; its Job ended {_status(job)}"
                await state.update_member(
                    member,
                    phase=phase,
                    error=ended,
                    job_status=job.status,
                    publication=_publication(job),
                    trial_counts=_trial_counts(job) or member.trial_counts,
                )
                return
            state.matched.add(member.name)
            if job.status != member.job_status:
                member = await state.update_member(member, job_status=job.status)
        await self._cancel(state, member, jobs, phase, error, forced=forced)

    async def _refresh_stuck(self, breaker: JobsBreaker) -> None:
        """Read each stuck Job as the evals service; drop it once it ended, or when a read proves there is none."""
        now = self._clock()
        for key, entry in _from_cursor(list(self.stuck.items()), lambda item: item[0], self._stuck_cursor):
            if breaker.tripped:
                self._stuck_cursor = key  # next cycle starts just past the read that tripped the cutoff
                break
            try:
                async with self._jobs_for(entry.workspace, None) as inner:
                    jobs = GuardedRunJobs(inner, breaker)
                    job = await jobs.get(entry.name)
                    conclusive = past_grace(entry.sent_at, now, self.grace)  # a refusing Job's entry: always
                    if job is not None and entry.job_id is not None and job.id != entry.job_id:
                        gone = True  # ours ended and was deleted; the Job under the name now isn't ours
                    elif job is None:
                        gone = conclusive
                    elif _status(job) in TERMINAL_JOB_STATUSES:
                        gone = True
                    else:
                        gone = entry.sent_at is not None and conclusive and not await jobs.has_job_steps(job.id)
            except Exception as exc:
                logger.debug("Reading stuck Job %s/%s failed: %s", entry.workspace, entry.name, exc)
                continue
            # Runs settle while this reads: a force settle may have put a new entry under the key since.
            if gone and self.stuck.get(key) is entry:
                logger.info("Stuck Job %s/%s ended or is gone; no longer counted", entry.workspace, entry.name)
                del self.stuck[key]

    # ---- grant phase ------------------------------------------------------------------------------------

    def _plan_grants(
        self, ordered: list[_RunState], tallies: list[RunTally], free: int, stuck_by_creator: Counter[str]
    ) -> _GrantPlan:
        """Decide the cycle's grants and the creates to retry, before any is attempted.

        Retries get up to half of the create budget while grants are due, and start just past the intent the last
        cycle tried, so the same ones failing again can't keep the others waiting.
        """
        budget = self.config.max_creates_per_cycle
        pending = sorted(
            (
                (state, member)
                for state in ordered
                for member in state.members
                if member.name in state.missing and member.phase is MemberPhase.IMAGE_READY and not state.no_grant
            ),
            key=_retry_key,
        )
        if self._retry_last is not None:  # start just past the intent tried last
            k = next((i for i, item in enumerate(pending) if _retry_key(item) > self._retry_last), 0)
            pending = [*pending[k:], *pending[:k]]
        reserve = min(len(pending), budget // 2)
        grants = allocate(
            tallies, min(free, budget - reserve), self.config.max_concurrent_task_jobs_per_creator, stuck_by_creator
        )
        return _GrantPlan(grants=list(grants), pending=pending)

    async def _hand_out(self, ordered: list[_RunState], plan: _GrantPlan, report: CycleReport) -> None:
        """The grant phase: register in ``allocate()``'s grant order, then retry pending creates, within one budget.

        Every create attempt, a grant or a retry, spends one of ``max_creates_per_cycle``: creates are sequential
        (~3 s each in AC 9.2), so the budget bounds the cycle. Retries get up to half of it while grants are due
        (reserved by ``_plan_grants``) and whatever the grants leave: grants can't starve them even when finished
        tasks free slots every cycle, and a burst of retries can't stop every grant.

        Two drains, each ending at its first ambiguous create (a timeout or 5xx may still be saving): an
        ambiguous grant doesn't stop the retries, and an ambiguous retry doesn't stop the grants. The clock is
        read again before each create, and a run gets nothing past its ``execution_deadline_at``. An error for
        one run (a 409 on its ``running`` write after a cancel landed) ends only that run's creates this cycle.
        """
        budget = self.config.max_creates_per_cycle
        by_id = {state.run.id: state for state in ordered}
        grants, pending = plan.grants, plan.pending
        report.grants = [by_id[run_id].run.name for run_id in grants]
        granted = ((by_id[run_id], next((m for m in by_id[run_id].members if is_queued(m)), None)) for run_id in grants)
        attempts = 0
        async with AsyncExitStack() as stack:
            opened: dict[str, RunJobs] = {}
            # granted is lazy: each run's next queued member is read after the creates before it.
            for drain, retrying in ((granted, False), (iter(pending), True)):
                breaker = JobsBreaker()
                for state, member in drain:
                    if attempts >= budget:
                        break
                    if state.no_grant or member is None:
                        self._grant_settled(state.run.id)  # skipped: nothing of it is left to wait for
                        continue
                    if state.run.id not in opened:
                        try:
                            opened[state.run.id] = await stack.enter_async_context(
                                self._jobs_for(state.run.workspace, state.run)
                            )
                        except Exception:
                            # Like a failed registration: this run gets no creates this cycle; the others still do.
                            logger.exception(
                                "Run %s/%s: opening its Jobs client failed", state.run.workspace, state.run.name
                            )
                            state.no_grant = True
                            self._grant_settled(state.run.id)
                            continue
                    if retrying:
                        self._retry_last = _retry_key((state, member))  # before the attempt: an ambiguous one too
                    attempts += 1
                    jobs = GuardedRunJobs(opened[state.run.id], breaker)
                    if not await self._register(state, member, jobs, report):
                        break
                report.jobs_timeouts += breaker.timeouts
                report.jobs_reads += breaker.reads

    async def _register(
        self, state: _RunState, member: TasksetRunMemberEntity, jobs: RunJobs, report: CycleReport
    ) -> bool:
        """Create ``member``'s task Job; False when its drain must end (an ambiguous create).

        The run's first grant starts its execution clock (``TasksetRunStore.start``) before the create intent, so
        every create, retry and adoption of its Jobs carries the same deadline. A run past its execution deadline,
        or one whose start or registration failed (a 409 after a cancel landed), gets no more creates this cycle.
        """
        now = self._clock()
        if now >= _utc(state.run.execution_deadline_at):  # the queue timeout until it starts, its budget after
            state.no_grant = True
            self._grant_settled(state.run.id)
            return True
        assert state.plan is not None
        settled = False
        try:
            if state.run.started_at is None:
                # The start write carries the members as stored now, before the first intent: the run's queued
                # tasks show at once, not when the cycle's creates are over.
                queued = _snapshot_or_stored(state.run, state.members, now)
                now = self._clock()  # counting takes time too: the queue timeout may have passed meanwhile
                if now >= _utc(state.run.execution_deadline_at):
                    state.no_grant = True
                    return True
                state.run = await self.store.start(state.run, now=now, progress=queued)
                now = self._clock()  # a slow write must not send a Job already past the deadline it just set
                if now >= _utc(state.run.execution_deadline_at):
                    state.no_grant = True
                    return True
            self._grant_settled(state.run.id)  # past its deadline checks: the create is all that is left
            settled = True
            # The state takes the member writes, so each one is in ``state.members`` as soon as it is stored.
            outcome, _ = await register_member(member, state.run, state.plan, jobs, state, now=now, grace=self.grace)
            if outcome is Registration.REGISTERED:
                report.created += 1
        except Exception:
            logger.exception("Run %s/%s: registering %s failed", state.run.workspace, state.run.name, member.name)
            state.no_grant = True
            return True
        finally:
            if not settled:
                self._grant_settled(state.run.id)
        return outcome is not Registration.AMBIGUOUS

    def _grant_settled(self, run_id: str) -> None:
        """One planned grant or retry of ``run_id`` is past its deadline checks, or won't be made this cycle.

        Once no grant of a run close to its deadline is left, the early snapshot pass may count.
        """
        if self._urgent_grants[run_id] > 0:
            self._urgent_grants[run_id] -= 1
        if not +self._urgent_grants:
            self._urgent_settled.set()

    async def _store_progress(
        self, states: list[_RunState], report: CycleReport, writes: asyncio.Semaphore, *, early: bool
    ) -> bool:
        """Store ``states``' changed progress snapshots; never raises. False when the pass itself failed.

        The snapshots are for display, and the first pass of a cycle runs beside the grant phase: nothing that
        goes wrong here keeps a run from being given its slots, in any workspace, and nothing that takes long
        delays a slot this cycle hands out. The cycle waits for the pass before it ends, so writes that hang
        still lengthen it, by one client timeout for each ``settle_concurrency`` of them. One run's failure is
        handled inside the pass and costs that run alone. A pass that fails as a whole is a defect: the cycle
        goes on, but it is not recorded as finished, so the controller status turns stale rather than vouch for
        snapshots nobody stored.
        """
        try:
            await self._write_snapshots(states, report, writes, early=early)
        except Exception:
            logger.exception("Storing taskset run progress failed; the cycle goes on and is not recorded")
            return False
        return True

    async def _write_snapshots(
        self, states: list[_RunState], report: CycleReport, writes: asyncio.Semaphore, *, early: bool
    ) -> None:
        """Store each of ``states``' progress snapshots when it changed this cycle, counting the writes in ``report``.

        Called twice a cycle over disjoint runs: beside the grant phase for the runs it can't touch, and after it
        for the rest, so no run gets more than one snapshot write a cycle. ``writes`` bounds the two together.

        Counted from the members the cycle already holds, as the settle and grant phases last wrote them: no
        member is read for it, and a run whose counts didn't change gets no write. Skipped for a run that ended
        this cycle (its final snapshot went with its phase) and one without members.

        Two more runs get none this cycle, because their members aren't known to be the whole stored set:

        - one whose member write raised (``members_unconfirmed``): the write may have been stored anyway. A
          failure anywhere else (a Jobs call, the bundle Job, the run's own write) leaves the members as
          stored, so a run whose finalization keeps failing still shows the tasks that settled;
        - one with no snapshot yet whose plan wasn't read this cycle: its members may be fewer than its tasks
          (a creation that failed partway), and a first snapshot of them would read as a smaller run.

        A snapshot that can't be counted, or a write that fails or loses to a cancel request, is only logged:
        one run's display counts must never cost another run its slots. In each of these cases every later
        cycle re-reads the run and its members and tries again, so the run's counts stay behind until one of
        them stores the snapshot. Every run the cycle left with a snapshot that may be behind its members, or
        still without one, is counted in ``report.progress_behind``, which the cycle's log line reports; those
        that show a stored snapshot are also named in ``report.snapshots_behind``, for the cycle record. A
        stored snapshot's ``changed_at`` is this cycle's time, and stays until its counts change again. A
        shutdown requested meanwhile sends no further write: the next process stores the rest in its first
        cycle.
        """
        if early:
            await self._urgent_settled.wait()
        now = self._clock()
        deadline: float | None = None  # set when the pass begins its first write

        def left_behind(state: _RunState) -> None:
            report.progress_behind += 1
            if state.run.progress is not None:  # one that shows nothing yet reads as unavailable, not stale
                report.snapshots_behind.append(state.run.id)
            report.behind.append((state.run.workspace, state.run.name))

        def failed(state: _RunState, exc: Exception) -> None:
            logger.warning(
                "Run %s/%s: counting or storing its progress failed (%s: %s); each later cycle retries it",
                state.run.workspace,
                state.run.name,
                type(exc).__name__,
                exc,
            )
            left_behind(state)

        async def write(state: _RunState, progress: TasksetRunProgress) -> None:
            async with writes:
                if self._stop_requested():
                    return
                nonlocal deadline
                if deadline is None:
                    # From the first write, not from the start of the pass: counting the runs, and waiting for
                    # the other pass's writes, must not use up the time before this pass has written anything.
                    deadline = _monotonic() + PROGRESS_WRITE_BUDGET_SECONDS
                elif _monotonic() >= deadline:
                    left_behind(state)  # out of time for display writes: the next pass starts with it
                    return
                self._progress_after[early] = (state.run.workspace, state.run.name)
                try:
                    state.run = await self.store.write_progress(state.run, progress)
                except NemoEntityConflictError:
                    logger.debug("Run %s changed before its progress was stored; next cycle retries it", state.run.name)
                    left_behind(state)
                    return
                except Exception as exc:
                    failed(state, exc)
                    return
            report.progress_writes += 1

        due: list[tuple[_RunState, TasksetRunProgress]] = []
        for state in states:
            if state.run.phase in TERMINAL_RUN_PHASES:
                continue
            if state.members_unconfirmed or (state.run.progress is None and state.plan is None and state.members):
                left_behind(state)  # withheld: its members aren't known to be the whole stored set
            elif state.members:
                try:
                    progress = progress_snapshot(state.members, stored=state.run.progress, now=now)
                except Exception as exc:
                    failed(state, exc)
                    continue
                if progress is not None and progress != state.run.progress:
                    due.append((state, progress))
                # Counting is not I/O: without this the loop would count every run before it could hand out
                # the next slot of the grant phase running beside this pass.
                await asyncio.sleep(0)
        # Only runs that need a write, in a fixed order, starting just past the last one a pass began a write
        # for: the runs a pass ran out of time for go first in the next, and are not always the same ones.
        due.sort(key=lambda item: (item[0].run.workspace, item[0].run.name))
        after = self._progress_after.get(early)
        first = next(
            (n for n, (state, _) in enumerate(due) if after and (state.run.workspace, state.run.name) > after), 0
        )
        await asyncio.gather(*(write(state, progress) for state, progress in [*due[first:], *due[:first]]))

    async def _track_behind(
        self, runs: list[TasksetRunEntity], ordered: list[_RunState], report: CycleReport, started_at: datetime
    ) -> bool:
        """Keep, for each open run whose stored snapshot this cycle left behind, when that began; False if it can't.

        Called in every cycle whose snapshot passes ran, whether or not the cycle is recorded, so a run's time
        runs from the first cycle that failed it. What this process saw itself never waits on a read: a run new
        to the map gets this cycle's start, or the time its stored snapshot was written when that is later (a
        long cycle can store a snapshot well after it began). A run this cycle brought up to date, or one that
        is no longer open, drops out. A run whose members couldn't be listed this cycle keeps what it had.

        A process has no history of the runs that were open before it started. Until it has seen such a run
        current, the run's failure may be older than the process: it takes the time the last process recorded
        for it, else the earliest time that record can't rule out (since when its unnamed runs had been behind,
        or its own cycle start), but never a time before its stored snapshot was written. Until the record has
        been read, a failure of such a run can't be dated, so the cycle records nothing.

        The record keeps runs by workspace ID. For each run new to the map the workspace now under its name is
        read, once per workspace, and then the run itself: it is recorded under that ID only if the run this
        cycle settled is still there, by its own ID. A run whose workspace is gone, or no longer holds it, has
        no reader and is not recorded. These reads share one snapshot pass's budget; the ones that finish in
        time are kept, and the rest are made again next cycle. False while the last record, or any run's
        place, is still unknown: the cycle then records nothing, as it must not vouch for a run it could not
        name.
        """
        open_runs = {run.id for run in runs}
        if self._behind is None:
            self._behind, self._inherited = {}, set(open_runs)
        if not self._record_read:
            try:
                record = self._cycle_record or await self.store.find_controller()
            except Exception as exc:
                logger.warning("Reading the run controller's cycle record failed (%s); the next cycle reads it", exc)
            else:
                self._cycle_record = record
                self._record_read = record is None or await self._adopt_recorded(record)
                if record is not None:
                    oldest_unknown = record.more_behind_since or record.cycle_started_at
                    if record.more_behind_since is not None and self._unnamed_since is None:
                        self._unnamed_since = _utc(record.more_behind_since)
                        self._unnamed_cycles = UNNAMED_CARRIED_CYCLES
                    self._inherited_named = record.behind
                    self._inherited_since = min(_utc(oldest_unknown), _utc(record.cycle_started_at))
        settled = {state.run.id: state.run for state in ordered}
        now_behind = set(report.snapshots_behind)
        # The open runs are listed in pages by offset: a run removed mid-scan shifts the later pages, and one
        # that is still open can be missed. A run that is behind is not dropped on the listing's word alone.
        missed = await self._missed_by_the_listing(open_runs)
        open_runs |= missed
        behind = {
            run_id: entry for run_id, entry in self._behind.items() if run_id in open_runs and run_id not in settled
        }
        for run_id in now_behind:
            run = settled[run_id]
            entry = self._behind.get(run_id) or _BehindRun(run.name, started_at, run.workspace)
            entry.since = max(entry.since, _snapshot_written(run))
            behind[run_id] = entry
        self._inherited = (self._inherited & open_runs) - (settled.keys() - now_behind)  # seen current: ours
        self._behind = behind

        unplaced = [settled[run_id] for run_id, entry in behind.items() if not entry.placed and run_id in settled]
        workspaces: dict[str, asyncio.Future[str | None]] = {}
        # A wide snapshot failure places many runs at once: their reads go ``settle_concurrency`` at a time.
        reads = asyncio.Semaphore(self.config.settle_concurrency)

        async def workspace_id(name: str) -> str | None:
            async with reads:
                try:
                    return await self.store.workspace_id(name)
                except NotFoundError:
                    return None

        async def place(run: TasksetRunEntity) -> None:
            if run.workspace not in workspaces:  # once per workspace, whoever asks first
                workspaces[run.workspace] = asyncio.ensure_future(workspace_id(run.workspace))
            found = await asyncio.shield(workspaces[run.workspace])
            # After the ID: a run that is still there belongs to the workspace the ID was read for.
            there = None
            if found is not None:
                async with reads:
                    there = await self.store.find(run.workspace, run.name)
            entry = behind[run.id]
            entry.workspace_id = found if there is not None and there.id == run.id else None
            if run.id in self._inherited and entry.workspace_id is not None:
                if not self._record_read:
                    return  # its age depends on the record: placed once that has been read
                named = self._inherited_named.get(entry.workspace_id, {}).get(run.name)
                inherited = _utc(named) if named is not None else self._inherited_since
                if inherited is not None:
                    entry.since = max(min(entry.since, inherited), _snapshot_written(run))
            self._inherited.discard(run.id)
            entry.placed = True

        if unplaced:
            tasks = [asyncio.ensure_future(place(run)) for run in unplaced]
            _, late = await asyncio.wait(tasks, timeout=PROGRESS_WRITE_BUDGET_SECONDS)
            for task in [*late, *workspaces.values()]:
                task.cancel()  # out of time: what finished is kept, the rest is read again next cycle
            await asyncio.gather(*tasks, *workspaces.values(), return_exceptions=True)
            for run, task in zip(unplaced, tasks, strict=True):
                if not task.cancelled() and task.exception() is not None:
                    logger.warning(
                        "Placing run %s/%s failed (%s); it is recorded behind later",
                        run.workspace,
                        run.name,
                        task.exception(),
                    )
        # A run the listing missed was not settled either: this cycle did not cover every open run.
        return self._record_read and not missed and all(entry.placed for entry in behind.values())

    async def _adopt_recorded(self, record: TasksetRunControllerEntity) -> bool:
        """Take over the runs the last process recorded as behind, with their times; False until all are read.

        A new process learns of a run only by listing it, and the listing can miss a run that is still open.
        Missed in the first cycle, a run the record names would be dropped from the next record and its time
        would start over when it was listed again. So each named run is read here by the name its workspace
        had: one that is still open, in the workspace the record names by ID, is tracked from the start like
        any run this process saw fall behind.

        Each named run is taken over once. One whose read worked is not read again in a later attempt: if it
        has recovered meanwhile, its old time must not come back. The reads share one snapshot pass's budget
        a cycle, so a long list can't hold the cycle; what is left is read next cycle, and until every named
        run has been read no cycle is recorded.
        """
        assert self._behind is not None
        pending = [
            (workspace_id, name, since)
            for workspace_id, runs in record.behind.items()
            for name, since in runs.items()
            if (workspace_id, name) not in self._adopted
        ]
        current: dict[str, str | None] = {}  # workspace name -> the ID it has now; None: gone
        try:
            async with asyncio.timeout(PROGRESS_WRITE_BUDGET_SECONDS):
                for workspace_id, name, since in pending:
                    workspace = record.behind_workspaces.get(workspace_id)
                    if workspace is not None and workspace not in current:
                        try:
                            current[workspace] = await self.store.workspace_id(workspace)
                        except NotFoundError:
                            current[workspace] = None
                    # Recorded before names were kept, or another workspace has the name now: not ours to find.
                    if workspace is not None and current[workspace] == workspace_id:
                        found = await self.store.find(workspace, name)
                        if found is not None and found.phase not in TERMINAL_RUN_PHASES:
                            # A cycle that could not read this may already have seen the run fail, and dated
                            # it from then: the recorded time is the earlier one, and it is the one that stands.
                            seen = self._behind.get(found.id)
                            earliest = min(seen.since, _utc(since)) if seen is not None else _utc(since)
                            self._behind[found.id] = _BehindRun(
                                name, earliest, workspace, placed=True, workspace_id=workspace_id
                            )
                            self._inherited.discard(found.id)
                    self._adopted.add((workspace_id, name))
        except (Exception, TimeoutError) as exc:
            logger.warning(
                "Reading the runs the last cycle record names failed (%s: %s); the next cycle reads the rest",
                type(exc).__name__,
                exc,
            )
            return False
        return True

    async def _missed_by_the_listing(self, listed: set[str]) -> set[str]:
        """The runs known to be behind that the open-run listing did not return but that are still open.

        Read only for runs that are behind and missing: usually none. After a wide failure it can be many, so
        the reads run ``settle_concurrency`` at a time and share one snapshot pass's budget: they can't hold
        the next cycle. A run that can't be read, or isn't read in time, counts as still open: its time is
        kept, it is read again next cycle, and this cycle is not recorded on a guess.
        """
        missing = {run_id: entry for run_id, entry in (self._behind or {}).items() if run_id not in listed}
        if not missing:
            return set()
        reads = asyncio.Semaphore(self.config.settle_concurrency)

        async def still_open(run_id: str, entry: _BehindRun) -> bool:
            async with reads:
                try:
                    found = await self.store.find(entry.workspace, entry.name)
                except Exception as exc:
                    logger.warning(
                        "Reading run %s/%s failed (%s); it is kept as behind", entry.workspace, entry.name, exc
                    )
                    return True
            return found is not None and found.id == run_id and found.phase not in TERMINAL_RUN_PHASES

        tasks = [asyncio.ensure_future(still_open(run_id, entry)) for run_id, entry in missing.items()]
        _, late = await asyncio.wait(tasks, timeout=PROGRESS_WRITE_BUDGET_SECONDS)
        for task in late:
            task.cancel()  # out of time: not read, so not known to have ended
        await asyncio.gather(*tasks, return_exceptions=True)
        if late:
            logger.warning("%d runs that are behind were not read in time; they are kept as behind", len(late))
        return {run_id for run_id, task in zip(missing, tasks, strict=True) if task.cancelled() or task.result()}

    async def _record_cycle(self, started_at: datetime) -> None:
        """Record that this cycle finished: the one write that says the controller is watching its runs.

        Written after the snapshots, so a reader who sees it knows a cycle listed every open run's members and
        stored the snapshots that had changed, except those of the runs it names: the ones that show a stored
        snapshot the controller could not count or store (``_track_behind``), each with since when. So a
        snapshot that keeps failing shows as stale instead of current; each later cycle retries it.
        ``started_at`` is from before the open runs were listed. Not written when the open runs, or
        any run's members, couldn't be listed, when a snapshot pass failed as a whole, or when a shutdown cut the
        cycle short: a controller that can't read its runs or store their snapshots must look stopped. A failure
        is only logged; it never fails the cycle.
        """
        placed = [(e.workspace_id, e) for e in (self._behind or {}).values() if e.workspace_id is not None]
        behind = {(workspace_id, entry.name): entry.since for workspace_id, entry in placed}
        workspaces = {workspace_id: entry.workspace for workspace_id, entry in placed}
        try:
            self._cycle_record = await self.store.record_cycle(
                self._cycle_record,
                started_at=started_at,
                finished_at=self._clock(),
                interval_seconds=self.config.interval_seconds,
                behind=behind,
                workspaces=workspaces,
                unnamed_since=self._unnamed_since if self._unnamed_cycles > 0 else None,
            )
            self._unnamed_cycles = max(0, self._unnamed_cycles - 1)
        except Exception as exc:
            self._cycle_record = None  # read it again next cycle: another controller may have written it
            logger.warning("Recording the run controller's finished cycle failed (%s); the next cycle records it", exc)

    def _report(
        self,
        report: CycleReport,
        ordered: list[_RunState],
        stuck_by_creator: Counter[str],
        breaker: JobsBreaker,
        now: datetime,
        started: float,
        runs: list[TasksetRunEntity],
    ) -> None:
        """Log the cycle's line: task slots used/cap, queued tasks, open runs, wait, per creator, duration."""
        held_by_creator = Counter(stuck_by_creator)
        queued, oldest = 0, None
        for state in ordered:
            held_by_creator[state.creator] += sum(holds_slot(m) for m in state.members)
            waiting = sum(is_queued(m) for m in state.members)
            queued += waiting
            if waiting:
                wait = now - _utc(state.run.accepted_at)
                oldest = wait if oldest is None else max(oldest, wait)
        report.open_runs = len(runs)
        report.used = held_by_creator.total()
        report.cap = self.config.max_cluster_concurrent_jobs
        report.queued = queued
        report.held_by_creator = dict(held_by_creator)
        report.oldest_queued_wait = oldest
        report.jobs_timeouts += breaker.timeouts
        report.jobs_reads += breaker.reads
        logger.info(
            "Taskset runs: task slots %d/%d, queued tasks %d, open runs %d, oldest queued run waited %s, "
            "held per creator %s, stuck Jobs %d, created %d, progress writes %d, progress behind %d, "
            "progress unverified %d, cycle %.1fs, "
            "Jobs timeouts %d, Jobs reads %d%s",
            report.used,
            report.cap,
            report.queued,
            report.open_runs,
            f"{oldest.total_seconds():.0f}s" if oldest is not None else "-",
            dict(sorted(report.held_by_creator.items())),
            len(self.stuck),
            report.created,
            report.progress_writes,
            report.progress_behind,
            report.progress_unverified,
            time.monotonic() - started,
            report.jobs_timeouts,
            report.jobs_reads,
            f", grant phase skipped: {report.grant_skipped}" if report.grant_skipped else "",
        )


@dataclass(frozen=True)
class PassOutcome:
    """What finalization did, for logs and tests."""

    action: str  # failed | bundling | completed | cancelled | expired | bundle_failed | finalization_missed
    detail: str = ""
    run: TasksetRunEntity | None = None  # the run as its final state was written; None while it stays open


async def finalize_run(
    run: TasksetRunEntity,
    plan: TasksetRunPlan,
    members: list[TasksetRunMemberEntity],
    jobs: RunJobs,
    store: TasksetRunStore,
    *,
    now: datetime,
    stopped: tuple[TasksetRunPhase, str] | None = None,
) -> PassOutcome:
    """Every member has settled: bundle the succeeded tasks and save the run's result; safe to repeat.

    The run ends ``completed``, or with its stop's phase and error (``stopped``, from ``_stopped``):

    - none succeeded → ``failed`` (a stopped run: its stop's phase), ``result_state=none``;
    - otherwise → create (or adopt) the bundle Job; once it completes, save the run's result record
      (name = run id) and end the run, ``result_state=ready``. A stopped run's result covers the tasks that
      finished, and its error says how many;
    - no result saved by ``finalization_deadline_at`` → cancel the bundle Job; ``result_state=failed``.

    Runs even after ``execution_deadline_at``: a run whose tasks all finished isn't expired while it bundles.
    A bundle Job whose create failed midway never runs, so the next attempt's name is used (see
    ``STALLED_CREATE_SECONDS``).

    The write that ends the run carries its final progress snapshot, counted from ``members``: an ended run is
    never reconciled again, so a snapshot left for later would never be written. If the count itself fails the
    run still ends, and that write removes its stored snapshot (``_final_progress``).
    """
    ending, error = stopped or (TasksetRunPhase.COMPLETED, None)
    succeeded = [m for m in members if m.phase is MemberPhase.SUCCEEDED]
    accepted = [
        AcceptedTaskOutput(task_index=m.task_index, job=m.task_job, bundle_ref=m.bundle_ref)
        for m in succeeded
        if m.task_job is not None and m.bundle_ref is not None
    ]
    if not accepted:
        phase, why = stopped or (TasksetRunPhase.FAILED, "no task succeeded")
        ended = await _finish(run, plan, jobs, store, now, phase, ResultState.NONE, error=why, members=members)
        return PassOutcome(phase.value, why, ended)
    if stopped is not None:
        error = f"{error}; the result covers {len(accepted)} of {len(members)} tasks"
    if now >= _utc(run.finalization_deadline_at):
        return await _miss_finalization(
            run, plan, accepted, jobs, store, now, ending=ending, error=error, members=members
        )
    # Fixed once the members settle, so the bundle request is the same on every pass and adoption still matches.
    finished_at = max(_utc(m.updated_at or run.accepted_at) for m in succeeded)
    try:
        bundle = await _ensure_bundle_job(run, plan, accepted, finished_at, jobs, now)
    except ForeignBundleJobError as exc:
        # Left open, not failed: deleting the Job lets the next pass bundle; the finalization deadline caps the wait.
        logger.warning("Run %s: %s", run.name, exc)
        return PassOutcome("bundling", str(exc))
    if bundle is None or _status(bundle) not in TERMINAL_JOB_STATUSES:
        return PassOutcome("bundling", bundle.name if bundle else "")
    if _status(bundle) == "completed":
        result = await jobs.result(bundle.id, DEFAULT_RESULT_NAME)
        if result is not None and result.job != bundle.id:
            # The name changed hands between the two reads; the next pass sees the other Job and refuses it.
            return PassOutcome("bundling", f"{bundle.name} was replaced before its result was read")
        bundle_ref = result.artifact_url if result is not None else None
        if bundle_ref is None:
            return PassOutcome("bundling", f"{bundle.name} completed without {DEFAULT_RESULT_NAME}")
        summary = await jobs.read_summary(bundle_ref)
        record = agent_eval_result_entity(
            summary,
            name=run.name,
            workspace=run.workspace,
            job_id=bundle.name,
            target=plan.spec.target,
            bundle_ref=bundle_ref,
        )
        try:
            await jobs.save_record(record)
        except NemoEntityConflictError:
            # An earlier pass saved this bundle's record, then failed before marking the run done.
            existing = await jobs.get_record(run.name)
            if existing is None or existing.job_id != bundle.name:
                raise
        ended = await _finish(run, plan, jobs, store, now, ending, ResultState.READY, error=error, members=members)
        return PassOutcome(ending.value, bundle_ref, ended)
    # The newest attempt failed and no further attempt is allowed.
    failed = f"bundle Job {bundle.name} ended {_status(bundle)}"
    ended = await _finish(
        run, plan, jobs, store, now, ending, ResultState.FAILED, error=_join(error, failed), members=members
    )
    return PassOutcome("bundle_failed", failed, ended)


def _snapshot_written(run: TasksetRunEntity) -> datetime:
    """When ``run`` was last known current: when its stored snapshot was written, else when it was accepted."""
    written = run.progress.changed_at if run.progress is not None else None
    return _utc(written or run.accepted_at)


def _snapshot_or_stored(
    run: TasksetRunEntity, members: list[TasksetRunMemberEntity], now: datetime
) -> TasksetRunProgress | None:
    """The snapshot to carry in the write that starts ``run``; the stored one when it can't be counted.

    The snapshot is for display. A failure to count it must not keep the run from starting, so the write goes
    ahead and leaves the stored snapshot as it is: the run stays open, and every later cycle counts it again.
    """
    try:
        return progress_snapshot(members, stored=run.progress, now=now)
    except Exception as exc:
        logger.warning(
            "Run %s/%s: counting its progress failed (%s: %s); its stored snapshot is kept",
            run.workspace,
            run.name,
            type(exc).__name__,
            exc,
        )
        return run.progress


@dataclass(frozen=True)
class _FinalProgress:
    """What the write that ends a run does to its progress snapshot: store ``snapshot``, or remove the stored one."""

    snapshot: TasksetRunProgress | None
    uncounted: bool = False


def _final_progress(run: TasksetRunEntity, members: list[TasksetRunMemberEntity], now: datetime) -> _FinalProgress:
    """The run's final snapshot, for the write that ends it; its removal when the final counts can't be taken.

    The snapshot is for display, so a failure to count it must not keep the run from ending. But no pass runs
    after a terminal phase: counts stored before the run ended would show tasks as queued or running for good.
    Such a run ends with no snapshot instead, which reads as unavailable, and the warning below names it. No
    reward a task Job can report makes the count fail (``mean_reward``).
    """
    try:
        return _FinalProgress(progress_snapshot(members, stored=run.progress, now=now))
    except Exception as exc:
        logger.warning(
            "Run %s/%s: counting its final progress failed (%s: %s); it ends without a progress snapshot",
            run.workspace,
            run.name,
            type(exc).__name__,
            exc,
        )
        return _FinalProgress(None, uncounted=True)


async def _finish(
    run: TasksetRunEntity,
    plan: TasksetRunPlan,
    jobs: RunJobs,
    store: TasksetRunStore,
    now: datetime,
    phase: TasksetRunPhase,
    result_state: ResultState,
    *,
    error: str | None = None,
    members: list[TasksetRunMemberEntity],
) -> TasksetRunEntity:
    """End the run: stamp its Intake Evaluation (when it publishes), then write its final state and its final
    progress snapshot, counted from ``members`` (or the removal of the stored one), in one write. Returns the run
    as written.

    Stamps first: no pass runs after the final state, so a stamp after it that failed would never be retried.
    A stamp is best effort and never stops the state write.

    Relies on this controller being the only writer of a terminal phase, one pass at a time (one replica,
    ``Recreate``; ``reconcile`` is sequential). If ``set_state`` loses to another write (the cancel route's
    ``cancel_requested_at``), the run stays open and the next pass stamps again before its own write, so the
    last stamp matches the state that wins.
    """
    if plan.intake is not None:
        await stamp_run_evaluation(jobs.evaluations, run, plan, phase=phase, result_state=result_state, now=now)
    # Counted here, by the write that needs it: a pass that only waits for the bundle Job counts nothing.
    final = _final_progress(run, members, now)
    return await store.set_state(
        run,
        phase=phase,
        result_state=result_state,
        error=error,
        progress=final.snapshot,
        clear_progress=final.uncounted,
    )


async def _miss_finalization(
    run: TasksetRunEntity,
    plan: TasksetRunPlan,
    accepted: list[AcceptedTaskOutput],
    jobs: RunJobs,
    store: TasksetRunStore,
    now: datetime,
    *,
    ending: TasksetRunPhase,
    error: str | None,
    members: list[TasksetRunMemberEntity],
) -> PassOutcome:
    """Past the finalization deadline without a saved result: cancel the bundle Job and fail the result.

    The run ends ``ending`` (``completed``, or a stop's phase) with ``error`` first, in both branches.

    The bundle Job GETs and cancels are best effort, so a Jobs outage that spans the deadline can't keep the
    run open. Residual: a bundle Job that couldn't be cancelled may still finish, with no one to save its record.
    """
    names = [bundle_job_name(run.name, n) for n in range(1, MAX_BUNDLE_ATTEMPTS + 1)]
    record = await jobs.get_record(run.name)
    if record is not None and record.job_id in names:
        # An earlier pass saved the result, then failed before marking the run done.
        ended = await _finish(run, plan, jobs, store, now, ending, ResultState.READY, error=error, members=members)
        return PassOutcome(ending.value, record.bundle_ref, ended)
    for name in names:
        try:
            bundle = await jobs.get(name)
            if bundle is None or _status(bundle) in TERMINAL_JOB_STATUSES:
                continue
            await _own_bundle_job(bundle, run, plan, accepted)
            await jobs.cancel(bundle.id)
        except ForeignBundleJobError as exc:
            logger.warning("Run %s: not cancelling: %s", run.name, exc)
        except Exception as exc:
            logger.warning("Run %s: bundle Job %s couldn't be read or cancelled: %s", run.name, name, exc)
    missed = "finalization deadline passed before the result was saved"
    ended = await _finish(
        run, plan, jobs, store, now, ending, ResultState.FAILED, error=_join(error, missed), members=members
    )
    return PassOutcome("finalization_missed", missed, ended)


class ForeignBundleJobError(Exception):
    """A Job under a bundle Job's name runs something other than this run's bundle."""

    def __init__(self, name: str) -> None:
        super().__init__(f"Job {name} exists and runs something else; delete it with `nemo jobs delete`")


async def _ensure_bundle_job(
    run: TasksetRunEntity,
    plan: TasksetRunPlan,
    accepted: list[AcceptedTaskOutput],
    finished_at: datetime,
    jobs: RunJobs,
    now: datetime,
) -> HelixJobResponse | None:
    """The newest bundle Job; a new attempt starts only when there is none or the newest failed or never runs.

    Bundle Job names are predictable, so a Job found under one is adopted only when it runs this run's
    bundle: anyone who can create Jobs in the workspace could otherwise supply the run's result.

    A name whose create failed midway is skipped: its Job is stalled without a step, or Jobs answers its
    create with 409 yet doesn't show it.

    Why: Jobs saves a Job, its attempt and the attempt's first step as separate writes, with no rollback,
    and schedules only steps. A failure after the first write leaves the name taken by a Job that never runs:

    - attempt not saved or not linked: GET answers 404, yet every create of the name answers 409;
    - first step not saved: the Job stays ``created`` forever.

    Adopting such a Job would keep the run ``bundling`` until its finalization deadline and fail its result
    although every task completed, so the next attempt's name is used instead.

    TODO: AIRCORE-1379 makes Jobs create atomic. Once it ships, remove these workarounds: the stalled and
    unreadable-name skips here, ``_stalled``, ``STALLED_CREATE_SECONDS``, and the stepless checks in
    ``task_jobs.adoption`` and ``create_grace``.

    Raises:
        ForeignBundleJobError: A Job under a bundle Job's name runs something else.
    """
    newest: HelixJobResponse | None = None
    for n in range(1, MAX_BUNDLE_ATTEMPTS + 1):
        name = bundle_job_name(run.name, n)
        found = await jobs.get(name)
        if found is None:
            found = await _create_bundle_job(run, plan, accepted, finished_at, jobs, name)
            if found is not None:
                return await _own_bundle_job(found, run, plan, accepted)
            # 409 on create, 404 on GET: Jobs saved the Job but not its attempt, so the name is lost for good.
            logger.warning("Run %s: bundle Job %s exists but can't be read; trying the next attempt", run.name, name)
            continue
        newest = await _own_bundle_job(found, run, plan, accepted)
        # Saved without its first step, so nothing will ever schedule it: treat it like a failed attempt.
        if await _stalled(newest, jobs, now):
            logger.warning("Run %s: bundle Job %s was saved without a step; trying the next attempt", run.name, name)
        elif _status(newest) not in FAILED_JOB_STATUSES:
            return newest
    return newest


async def _create_bundle_job(
    run: TasksetRunEntity,
    plan: TasksetRunPlan,
    accepted: list[AcceptedTaskOutput],
    finished_at: datetime,
    jobs: RunJobs,
    name: str,
) -> HelixJobResponse | None:
    """Create bundle Job ``name``; return the Job now under that name, if Jobs shows one."""
    request = await _bundle_request(run, plan, accepted, name, finished_at)
    try:
        created = await jobs.create(request)
        logger.info("Created bundle Job %s for run %s (%d tasks)", name, run.name, len(accepted))
        return created
    except ConflictError:
        pass  # another pass created it, or someone else did; the caller checks
    return await jobs.get(name)


async def _stalled(job: HelixJobResponse, jobs: RunJobs, now: datetime) -> bool:
    """True when ``job`` is still ``created`` without a step ``STALLED_CREATE_SECONDS`` after it was saved."""
    return (
        _status(job) == "created"
        and now - _utc(job.created_at) >= timedelta(seconds=STALLED_CREATE_SECONDS)
        and (job.attempt_id is None or not await jobs.has_attempt_steps(job.id, job.attempt_id))
    )


async def _bundle_request(
    run: TasksetRunEntity,
    plan: TasksetRunPlan,
    accepted: list[AcceptedTaskOutput],
    name: str,
    finished_at: datetime,
) -> CreateHelixJobRequest:
    """The create request for bundle Job ``name``."""
    spec = TasksetBundleSpec(
        run_id=run.name,
        workspace=run.workspace,
        plan_ref=run.plan_ref,
        plan_digest=run.plan_digest,
        accepted=accepted,
        started_at=run.accepted_at,
        finished_at=finished_at,
    )
    return CreateHelixJobRequest(
        name=name,
        description=f"Merged result bundle of taskset run {run.name}",
        spec=spec.model_dump(mode="json"),
        platform_spec=await TasksetBundleJob.compile(
            spec=spec, profile=plan.dispatcher_profile, image=plan.dispatcher_image
        ),
        source=BUNDLE_JOB_SOURCE,
    )


async def _own_bundle_job(
    job: HelixJobResponse, run: TasksetRunEntity, plan: TasksetRunPlan, accepted: list[AcceptedTaskOutput]
) -> HelixJobResponse:
    """``job`` when it is the bundle Job this run would create under its name.

    ``finished_at`` comes from the Job itself, so a Job differing only there still merges exactly this run's
    accepted tasks.

    Raises:
        ForeignBundleJobError: ``job`` runs something else.
    """
    finished_at = job.spec.get("finished_at")
    if not isinstance(finished_at, str):
        raise ForeignBundleJobError(job.name)
    try:
        expected = await _bundle_request(run, plan, accepted, job.name, datetime.fromisoformat(finished_at))
    except ValueError as exc:
        raise ForeignBundleJobError(job.name) from exc
    if not runs_request(job, expected):
        raise ForeignBundleJobError(job.name)
    return job


def _duration(value: timedelta) -> str:
    """``value`` in whole hours when it is one ("48 h"), else in seconds ("90 s")."""
    seconds = int(value.total_seconds())
    return f"{seconds // 3600} h" if seconds % 3600 == 0 else f"{seconds} s"


def _utc(value: datetime) -> datetime:
    """Jobs returns naive timestamps; they are UTC."""
    return value if value.utcoffset() is not None else value.replace(tzinfo=timezone.utc)


def _status(job: HelixJobResponse) -> str:
    status = job.status
    return status.value if hasattr(status, "value") else str(status)


def _publication(job: HelixJobResponse) -> PublicationOutcome | None:
    """What an ended task Job reported publishing; None when it reported nothing or a shape we can't read.

    The dispatcher reports it best effort, and an older one may report another shape: neither may block a settle.
    """
    reported = (job.status_details or {}).get(PUBLICATION_STATUS_KEY)
    if reported is None:
        return None
    try:
        return PublicationOutcome.model_validate(reported)
    except ValidationError as exc:
        logger.warning("Job %s reported a publication that doesn't validate: %s", job.name, exc)
        return None


def _planned_trials(plan: TasksetRunPlan) -> int | None:
    """Trials each task Job runs: one task, ``n_attempts`` times; None for a target that isn't a Harbor runner."""
    target = plan.spec.target
    return target.n_attempts if isinstance(target, HarborRunnerTarget) else None


def _trial_counts(job: HelixJobResponse) -> TrialCounts | None:
    """The Job's trials counted by phase, as it last reported them; None when it reported none we can read or count.

    The counts are for display, and every caller reads them while settling the Job's task: a report that can't
    be counted must never keep that task from settling, or its run from stopping or ending.
    """
    trials = reported_trials(job.status_details)
    if not trials:
        return None
    try:
        return count_trials(trials)
    except Exception as exc:
        logger.warning("Job %s reported trials that can't be counted (%s: %s)", job.name, type(exc).__name__, exc)
        return None


class JobsServiceRunJobs:
    """:class:`RunJobs` over the platform: reads, cancels and records as the evals service; creates for the creator.

    ``creating`` is None for a read-only adapter (stuck-Job reads), whose ``create`` raises.
    """

    def __init__(self, service: AsyncNemoClient, creating: AsyncNemoClient | None, workspace: str) -> None:
        self._jobs = AsyncJobsClient.from_client(service.with_options(timeout=READ_TIMEOUT_SECONDS, retry=NO_RETRY))
        self._files = AsyncFilesClient.from_client(service.with_options(timeout=READ_TIMEOUT_SECONDS, retry=NO_RETRY))
        self._entities = EntityClient(
            AsyncEntitiesClient.from_client(service.with_options(timeout=READ_TIMEOUT_SECONDS, retry=NO_RETRY))
        )
        self._creating_jobs = (
            AsyncJobsClient.from_client(creating.with_options(timeout=CREATE_TIMEOUT_SECONDS, retry=NO_RETRY))
            if creating is not None
            else None
        )
        self._evaluations = IntakeRunEvaluations(
            AsyncIntakeClient.from_client(
                (creating or service).with_options(timeout=READ_TIMEOUT_SECONDS, retry=NO_RETRY)
            )
        )
        self._workspace = workspace

    @property
    def evaluations(self) -> RunEvaluations:
        return self._evaluations

    async def get(self, name: str) -> HelixJobResponse | None:
        try:
            return (await self._jobs.get_job(workspace=self._workspace, name=name)).data()
        except NotFoundError:
            return None

    async def list_named(self, names: Sequence[str]) -> dict[str, HelixJobResponse]:
        if len(names) > LIST_CHUNK:
            raise ValueError(f"at most {LIST_CHUNK} names per Jobs list, got {len(names)}: more could span pages")
        if not names:
            return {}
        response = await self._jobs.list_jobs(
            workspace=self._workspace,
            query_params={"filter": {"name": {"$in": list(names)}}, "page_size": LIST_CHUNK},
        )
        return {job.name: job for job in response.page().items if job.name in names}

    async def result(self, job: str, name: str) -> HelixJobResultResponse | None:
        try:
            return (await self._jobs.get_job_result(workspace=self._workspace, job=job, name=name)).data()
        except NotFoundError:
            return None

    async def create(self, request: CreateHelixJobRequest) -> HelixJobResponse:
        if self._creating_jobs is None:
            raise RuntimeError("this Jobs adapter only reads")
        return (await self._creating_jobs.create_job(workspace=self._workspace, body=request)).data()

    async def has_job_steps(self, job_id: str) -> bool:
        attempts = await self._jobs.list_job_attempts(workspace=self._workspace, job=job_id)
        if attempts.http_response.status_code == 404:
            return False
        async for attempt in attempts.items():
            if await self.has_attempt_steps(job_id, attempt.id):
                return True
        return False

    async def has_attempt_steps(self, job_id: str, attempt_id: str) -> bool:
        page = (
            await self._jobs.list_attempt_steps(
                workspace=self._workspace, job=job_id, attempt=attempt_id, query_params={"page_size": 1}
            )
        ).page()
        return bool(page.items)

    async def read_summary(self, bundle_ref: str) -> AgentEvalSummary:
        import tempfile

        workspace, fileset, _ = parse_fileset_ref(bundle_ref, workspace_fallback=self._workspace)
        manager = AsyncFilesetFileManager(
            workspace=workspace or self._workspace,
            fileset_name=fileset or "",
            filesystem=AsyncFilesetFileSystem(client=self._files),
            ensure_fileset_exists=False,
        )
        with tempfile.TemporaryDirectory(prefix="run-summary-") as scratch:
            path = (await manager.download_from_url(f"{bundle_ref}/{SUMMARY_FILE_NAME}", local_dir=scratch)).path
            return AgentEvalSummary.model_validate_json(path.read_text(encoding="utf-8"))

    async def save_record(self, entity: EntityBase) -> None:
        await self._entities.save(entity)

    async def get_record(self, name: str) -> AgentEvalResultEntity | None:
        try:
            return await self._entities.get(AgentEvalResultEntity, name=name, workspace=self._workspace)
        except NemoEntityNotFoundError:
            return None

    async def cancel(self, name: str) -> None:
        try:
            await self._jobs.cancel_job(workspace=self._workspace, name=name)
        except NotFoundError:
            pass
        except ConflictError:
            # 409 also covers a Job still running: a rerun replaced its step, or it is pausing. Raise for
            # those so the run stays open and the next pass cancels again; a Job that finished is done.
            job = await self.get(name)
            if job is not None and _status(job) not in TERMINAL_JOB_STATUSES:
                raise


ClientFactory = Callable[[str | RuntimePrincipal | None], AbstractAsyncContextManager[AsyncNemoClient]]


def on_behalf_of(run: TasksetRunEntity) -> str | RuntimePrincipal:
    """Whom the controller creates for: the run's stored principal snapshot, else (auth off) its creator id."""
    if run.auth_context is not None:
        return run.auth_context.to_principal()  # id, email, account id, groups, aliases
    return run.created_by or DEVELOPMENT_CALLER


@asynccontextmanager
async def _service_client(on_behalf_of: str | RuntimePrincipal | None) -> AsyncGenerator[AsyncNemoClient]:
    from nemo_helix_plugin.client_provider import get_async_nemo_client

    async with get_async_nemo_client(as_service="evals", internal=True, on_behalf_of=on_behalf_of) as client:
        yield client


class EvaluatorRunController(NemoController):
    """Start, throttle and settle Kubernetes taskset runs' task Jobs (see module docstring)."""

    name: ClassVar[str] = "evals-taskset-runs"
    dependencies: ClassVar[list[str]] = ["entities", "files", "jobs"]

    def __init__(
        self, client_factory: ClientFactory = _service_client, config: RunControllerConfig | None = None
    ) -> None:
        super().__init__()
        self._client_factory = client_factory
        self._config = config
        self._reconciler: TasksetRunReconciler | None = None
        self._service_context: AbstractAsyncContextManager[AsyncNemoClient] | None = None
        self._service: AsyncNemoClient | None = None

    @property
    def config(self) -> RunControllerConfig:
        if self._config is None:
            from nemo_evals.config import config

            self._config = config.runs.controller
        return self._config

    @property
    def interval_seconds(self) -> float:
        return self.config.interval_seconds

    async def on_startup(self) -> None:
        self._service_context = self._client_factory(None)
        self._service = (await self._service_context.__aenter__()).with_options(
            timeout=READ_TIMEOUT_SECONDS, retry=NO_RETRY
        )
        store = TasksetRunStore(
            AsyncEntitiesClient.from_client(self._service), AsyncFilesClient.from_client(self._service), retry=NO_RETRY
        )
        entities = EntityClient(AsyncEntitiesClient.from_client(self._service).with_retry(NO_RETRY))

        async def agent_layer(task: str, revision: str, key: str) -> AgentLayerEntity | None:
            workspace, _, name = task.partition("/")
            try:
                return await newest_layer(entities, workspace, name, revision, key)
            except (NemoEntityNotFoundError, RevisionNotFoundError):
                return None  # the task or revision is gone: its members run on the plan's image

        self._reconciler = TasksetRunReconciler(
            store, self._jobs_for, self.config, stop_requested=self.stop_requested, agent_layers=agent_layer
        )

    async def on_shutdown(self) -> None:
        if self._service_context is not None:
            await self._service_context.__aexit__(None, None, None)

    @asynccontextmanager
    async def _jobs_for(self, workspace: str, run: TasksetRunEntity | None) -> AsyncGenerator[RunJobs]:
        """Reads, cancels and records as the evals service; creates for ``run``'s creator."""
        assert self._service is not None
        if run is None:
            yield JobsServiceRunJobs(self._service, None, workspace)
            return
        async with self._client_factory(on_behalf_of(run)) as creating:
            yield JobsServiceRunJobs(self._service, creating, workspace)

    @property
    def reconciler(self) -> TasksetRunReconciler:
        if self._reconciler is None:
            raise RuntimeError("EvaluatorRunController used before on_startup()")
        return self._reconciler

    @property
    def store(self) -> TasksetRunStore:
        return self.reconciler.store

    async def reconcile(self) -> None:
        await self.reconciler.reconcile()

    async def list_objects(self) -> list:
        raise NotImplementedError("reconcile() runs both phases")

    async def reconcile_one(self, obj: object) -> None:
        raise NotImplementedError("reconcile() runs both phases")
