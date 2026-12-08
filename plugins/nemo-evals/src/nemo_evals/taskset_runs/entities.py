# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Mutable taskset run records, independent of their frozen execution plans."""

from datetime import datetime
from enum import StrEnum
from typing import ClassVar, Self

from nemo_evals.harbor.remote.images import PreparedImage
from nemo_evals.jobs.publication import PublicationOutcome
from nemo_evals.taskset_runs.trials import TrialCounts
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.entities import EntityBase
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from pydantic import BaseModel, Field, PrivateAttr


class TasksetRunPhase(StrEnum):
    """Encode execution progress as stable string values for persisted run records.

    Controllers move from accepted to running or a terminal phase; result
    finalization is tracked separately by ``ResultState`` so execution completion
    does not imply that combined results are already available.
    """

    ACCEPTED = "accepted"  # Created by submit with its plan; no task Job started yet. There is no earlier phase.
    RUNNING = "running"  # The run's first task got a slot; its execution clock started (started_at).
    COMPLETED = "completed"  # Every task settled and at least one succeeded, within the failure tolerance.
    FAILED = (
        "failed"  # The run could not proceed, e.g. too many failed tasks, no task succeeded, or a plan digest mismatch.
    )
    CANCELLED = "cancelled"  # A caller cancelled the run; remaining task Jobs are cancelled, finished tasks bundled.
    EXPIRED = "expired"  # execution_deadline_at passed before every task settled; finished tasks are bundled.


TERMINAL_RUN_PHASES = frozenset(
    {
        TasksetRunPhase.COMPLETED,
        TasksetRunPhase.FAILED,
        TasksetRunPhase.CANCELLED,
        TasksetRunPhase.EXPIRED,
    }
)


class ResultState(StrEnum):
    """Encode result availability independently of the run's execution phase.

    Persisted values distinguish pending finalization, ready results, failed
    finalization, and no result, allowing readers to interpret terminal runs.
    """

    PENDING = "pending"  # Combined results are not finalized yet.
    READY = "ready"  # Combined results are saved and readable; for an expired or cancelled run, the finished tasks'.
    FAILED = "failed"  # The finalization deadline passed before the result was saved.
    NONE = "none"  # Nothing to combine, e.g. no task succeeded.


class MemberPhase(StrEnum):
    """Encode preparation and execution progress for an individual run member.

    String values persist image preparation, Job registration, and settled task
    outcomes so controllers can track each task without changing the run's plan.
    """

    IMAGE_PREPARING = "image_preparing"  # Waiting for the task's agent layer; holds no slot.
    IMAGE_READY = "image_ready"  # The image exists; the task Job is not registered yet.
    REGISTERED = "registered"  # The task Job is registered with the Jobs Service (see task_job).
    SUCCEEDED = "succeeded"  # The task Job finished and its outputs were collected.
    FAILED = "failed"  # The task could not run or its Job failed; see error.
    CANCELLED = "cancelled"  # The task was cancelled with its run.
    EXPIRED = "expired"  # The run's execution deadline passed before this task settled.


SETTLED_MEMBER_PHASES = frozenset(
    {
        MemberPhase.SUCCEEDED,
        MemberPhase.FAILED,
        MemberPhase.CANCELLED,
        MemberPhase.EXPIRED,
    }
)


class TasksetRunProgress(BaseModel):
    """How far a run's tasks got: the controller's snapshot of its members, stored on the run."""

    tasks: int = Field(
        description=(
            "Members created. On an open run this is the plan's task count: its first snapshot is taken only in "
            "a cycle that read the plan and created every member. A run that ended on an unreadable plan counts "
            "the members it had."
        )
    )
    members: dict[MemberPhase, int] = Field(
        description="Members by phase, settled phases included; a phase with no members is left out."
    )
    queued: int = Field(description="Members waiting for a task-Job slot: image_ready without a create intent.")
    task_jobs: dict[HelixJobStatus, int] = Field(
        description=(
            "Registered members by their task Job's status as the controller last read it, "
            'for example {"active": 18, "pending": 2}.'
        )
    )
    trial_counts: TrialCounts | None = Field(
        default=None,
        description=(
            "Trial counts summed across the run's tasks. The reward is the mean of each task's mean reward, so "
            "every task counts equally regardless of how many trials it ran. None when any task has no counts, "
            "as in a run that was already going when trial counts were added: a total over only some of its "
            "tasks would read as the whole run's."
        ),
    )
    changed_at: datetime | None = Field(
        default=None,
        description=(
            "When the controller last saw these counts change: the time of the cycle that stored them. It moves "
            "only when one of the counts here changes, so an old value means the totals have not changed since, "
            "not that no task did (two tasks can swap states and leave every count as it was), and not that the "
            "controller stopped. None on a count that was never stored."
        ),
    )


class TasksetRunEntity(EntityBase):
    """Persist mutable run progress separately from its accepted execution plan.

    Construction takes the inherited name/workspace, a plan ref and byte digest,
    a pinned taskset ref, the logical request digest, and precomputed acceptance
    and deadline timestamps. An optional idempotency key identifies keyed submits.
    Named creation makes these bindings authoritative for later retries.

    The record starts accepted with a pending result. Controllers can update
    execution phase, result state, cancellation time, error, and the progress
    snapshot independently, while readers retrieve the original plan through its
    integrity-checked ref.
    Entity Store supplies inherited creator, parent, and version metadata.
    """

    __entity_type__: ClassVar[str] = "taskset_run"

    plan_fileset_id: str | None = Field(
        default=None, description="Immutable Files allocation ID; absent on legacy runs."
    )
    plan_ref: str = Field(
        description=(
            "Files ref (workspace/fileset#plan.json) of the frozen execution plan. "
            "Set by the run's create and never updated."
        )
    )
    plan_digest: str = Field(
        description=(
            "sha256 of the stored plan bytes, set with plan_ref. "
            "Every plan load re-hashes the bytes and rejects a mismatch."
        )
    )
    idempotency_key: str | None = Field(
        default=None,
        description=(
            "Key that, with workspace and caller, derives the run name, so retries of the same submit "
            "return this run: the caller's, or one submit generated when the request omitted it."
        ),
    )
    request_digest: str = Field(
        description=(
            "Digest of the logical submit request. A retry with the same idempotency key "
            "but a different digest is rejected as a conflict."
        )
    )
    taskset_ref: str = Field(
        description="Pinned taskset revision this run evaluates (for example default/sort-suite#3); filterable."
    )
    # A run record only comes into existence at the moment it's accepted, so it always starts as accepted / pending
    phase: TasksetRunPhase = Field(
        default=TasksetRunPhase.ACCEPTED,
        description="Execution progress. Starts accepted; terminal phases never change.",
    )
    result_state: ResultState = Field(
        default=ResultState.PENDING,
        description="Availability of the combined results, tracked independently of phase.",
    )
    accepted_at: datetime = Field(description="When submit accepted the run.")
    timeout_seconds: int = Field(gt=0, description="Execution budget in seconds, counted from started_at.")
    started_at: datetime | None = Field(
        default=None,
        description="When the run's first task got a slot and its execution clock started; None until then.",
    )
    execution_deadline_at: datetime = Field(
        description=(
            "Unfinished tasks expire then. Until the run starts, accepted_at plus the queue timeout; from its "
            "first slot, started_at plus timeout_seconds. Fixed before the run's first task Job; retries do not "
            "reset it."
        )
    )
    finalization_deadline_at: datetime = Field(
        description=(
            "execution_deadline_at plus the operator grace at submit; the final result must be saved by then. "
            "Starting the run keeps that grace."
        )
    )
    cancel_requested_at: datetime | None = Field(
        default=None,
        description="When a caller requested cancellation; None if never requested.",
    )
    error: str | None = Field(default=None, description="Why the run failed or expired; None otherwise.")
    progress: TasksetRunProgress | None = Field(
        default=None,
        description=(
            "The controller's snapshot of the run's members, rewritten in a cycle that changed it: once the run "
            "is settled, or after the cycle's task Job creates when the run takes part in them. Also written "
            "with the run's first slot and, as its final counts, with its terminal phase; when the final counts "
            "can't be taken, that write removes it instead. None until a cycle that read the run's plan has "
            "created its members, on a run that ended before any was created, on runs that ended before "
            "snapshots were stored, and on a run whose final counts could not be taken when it ended."
        ),
    )

    # The submitter's full principal (id, email, account id, groups, aliases), for the run controller to create
    # task Jobs on the creator's behalf: the platform can't look a user's groups up later. Stored with the
    # record; EntityClient gives it back only to a service-principal client, so a delegated read sees None and
    # must never write the run back. None with auth off.
    _auth_context: AuthContext | None = PrivateAttr(default=None)

    @property
    def auth_context(self) -> AuthContext | None:
        return self._auth_context

    def with_auth_context(self, auth_context: AuthContext | None) -> Self:
        """Set the creator's principal snapshot (in place); submit calls it once, before the run's create."""
        self._auth_context = auth_context
        return self


class TasksetRunControllerEntity(EntityBase):
    """The run controller's last finished cycle: one record for the whole platform, written once a cycle.

    A run's progress snapshot is rewritten only when a count changes, so it can't show whether the controller is
    still watching the run. This record can: the controller finished a cycle at ``cycle_finished_at`` that
    listed every open run's members and stored the snapshots that had changed, except for the runs it names in
    ``behind``. A run whose snapshot write keeps failing can't be marked on the run, since that is the write
    that fails, so it is named here. One write a cycle, whatever the number of runs.
    """

    __entity_type__: ClassVar[str] = "taskset_run_controller"

    cycle_started_at: datetime = Field(description="When the controller's last finished cycle began.")
    cycle_finished_at: datetime = Field(
        description="When that cycle finished, after its progress snapshots were written."
    )
    interval_seconds: float = Field(
        gt=0, description="The controller's own time between cycle starts; the API's configuration may differ."
    )
    behind: dict[str, dict[str, datetime]] = Field(
        default_factory=dict,
        description=(
            "Open runs whose stored progress snapshot the controller has not been able to bring up to date, by "
            "workspace ID then run name, each with the start of the first cycle that left it behind, recorded "
            "or not. By ID, not name: a workspace created under a deleted one's name never sees that one's "
            "runs. The longest behind first, up to a fixed number; empty when none is behind. A run with no "
            "stored snapshot is never here: it reads as unavailable, not stale."
        ),
    )
    more_behind_since: datetime | None = Field(
        default=None,
        description=(
            "Set when more runs are behind than ``behind`` names: since when the earliest of the unnamed ones "
            "has been. None when every run that is behind is named."
        ),
    )
    behind_workspaces: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "The name each workspace ID in ``behind`` had when it was read. A new controller process uses it to "
            "find the named runs again, so one it can't list at once is not dropped. Never returned to readers."
        ),
    )


class TasksetRunMemberEntity(EntityBase):
    """Persist one task's progress beneath its run's inherited parent entity ID.

    Inputs are the inherited name/workspace, a nonnegative resolved task index,
    and its current phase; task Job ref and error are optional until known.
    The controller uses the resulting ``task-N`` record to track preparation and
    execution independently of other members (tasks) and the frozen run plan.
    """

    __entity_type__: ClassVar[str] = "taskset_run_member"

    task_index: int = Field(ge=0, description="Zero-based index of the task in the run's resolved task list.")
    task_name: str | None = Field(
        default=None,
        description="The task's id in the plan (a Harbor task's native id), copied when the member is created.",
    )
    phase: MemberPhase = Field(description="Image preparation and execution progress of this task.")
    task_job: str | None = Field(
        default=None,
        description=(
            "Name of this task's Jobs Service Job (<run_id>-task-<index>). Written before the create (the create "
            "intent: the task holds a slot from then on) and never changed after; None while queued."
        ),
    )
    job_id: str | None = Field(
        default=None,
        description=(
            "Id of the Job registered under task_job (created, or adopted as ours); written with registered and "
            "never changed. A Job under task_job with another id isn't ours: ours ended and was deleted."
        ),
    )
    error: str | None = Field(default=None, description="Why this task failed or expired; None otherwise.")
    agent_layer: PreparedImage | None = Field(
        default=None,
        description=(
            "The task's agent layer, its agent image with the run's agent installed, which its Job runs on instead of "
            "the plan's agent image. Written when the member leaves image_preparing and never changed after; None: "
            "the task runs on the plan's image and installs the agent in setup."
        ),
    )
    bundle_ref: str | None = Field(
        default=None, description="The task's agent-eval-results bundle; set when the member succeeds."
    )
    job_status: HelixJobStatus | None = Field(
        default=None,
        description="The task Job's status as the controller last read it; display only, at most one cycle old.",
    )
    publication: PublicationOutcome | None = Field(
        default=None,
        description=(
            "What the task published to Intake, as its ended Job reported it when the member settled; None when "
            "the Job reported nothing or the member settled without reading an ended Job."
        ),
    )
    trial_counts: TrialCounts | None = Field(
        default=None,
        description=(
            "The task Job's trials counted by phase, as the controller last read them; display only, at most one "
            "cycle old. Every planned trial counts as pending until the Job reports; None for runs created before "
            "trial counts were added."
        ),
    )
    create_sent_at: datetime | None = Field(
        default=None,
        description=(
            "When the last create of task_job with an unknown outcome was sent. Until create_grace after it, "
            "a 404 or stepless read of the Job doesn't prove that no create of ours is still saving."
        ),
    )


def is_queued(member: TasksetRunMemberEntity) -> bool:
    """Waiting for a slot: images in the plan, no create intent yet."""
    return member.phase is MemberPhase.IMAGE_READY and member.task_job is None


def holds_slot(member: TasksetRunMemberEntity) -> bool:
    """Counted against the caps: registered, or a create intent (``task_job`` written before the create)."""
    return member.phase is MemberPhase.REGISTERED or (
        member.phase is MemberPhase.IMAGE_READY and member.task_job is not None
    )


_ALLOWED_RUN_TRANSITIONS = {
    TasksetRunPhase.ACCEPTED: frozenset(
        {
            TasksetRunPhase.RUNNING,
            TasksetRunPhase.FAILED,
            TasksetRunPhase.CANCELLED,
            TasksetRunPhase.EXPIRED,
        }
    ),
    TasksetRunPhase.RUNNING: TERMINAL_RUN_PHASES,
}


def assert_run_transition(old: TasksetRunPhase, new: TasksetRunPhase) -> None:
    """Guard controller writes against reversing or reopening the run lifecycle.

    Args:
        old: Current persisted phase.
        new: Phase to persist; callers skip this guard when unchanged.

    Returns:
        None for a legal transition; the guard does not mutate a run record.

    Raises:
        ValueError: The transition is illegal, unchanged, or starts at a terminal phase.
    """
    if new not in _ALLOWED_RUN_TRANSITIONS.get(old, frozenset()):
        raise ValueError(f"illegal taskset run transition: {old} -> {new}")


# A run with agent layers creates its members in image_preparing; they leave it for the queue (image_ready) once
# their layer is ready, failed or overdue, or settle when the run stops first. Other runs create them in image_ready.
# Settled phases have no way out. Same-phase writes are allowed: image_ready → image_ready (the create intent,
# create_sent_at) and registered → registered (job_status).
_ALLOWED_MEMBER_TRANSITIONS = {
    MemberPhase.IMAGE_PREPARING: frozenset(
        {MemberPhase.IMAGE_READY, MemberPhase.FAILED, MemberPhase.CANCELLED, MemberPhase.EXPIRED}
    ),
    MemberPhase.IMAGE_READY: frozenset(
        {
            MemberPhase.IMAGE_READY,
            MemberPhase.REGISTERED,
            MemberPhase.FAILED,
            MemberPhase.CANCELLED,
            MemberPhase.EXPIRED,
        }
    ),
    MemberPhase.REGISTERED: frozenset(
        {MemberPhase.REGISTERED, MemberPhase.SUCCEEDED, MemberPhase.FAILED, MemberPhase.CANCELLED, MemberPhase.EXPIRED}
    ),
}


def assert_member_transition(old: MemberPhase, new: MemberPhase) -> None:
    """Guard member writes: a settled member never changes, and a member never goes back to the queue.

    Raises:
        ValueError: The transition is illegal or starts at a settled phase.
    """
    if new not in _ALLOWED_MEMBER_TRANSITIONS.get(old, frozenset()):
        raise ValueError(f"illegal taskset run member transition: {old} -> {new}")
