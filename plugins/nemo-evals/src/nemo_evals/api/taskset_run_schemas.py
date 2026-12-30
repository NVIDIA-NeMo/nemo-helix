# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Caller-facing settings for running a Harbor taskset as one Kubernetes Job per task."""

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Self

from nemo_evals.api.fields import TasksetRef
from nemo_evals.harbor.remote.profile import SandboxSelection
from nemo_evals.jobs.agent_spec import AgentEvalInputSpec, HarborRunnerTarget
from nemo_evals.jobs.publication import PublicationOutcome
from nemo_evals.taskset_runs.entities import (
    MemberPhase,
    ResultState,
    TasksetRunControllerEntity,
    TasksetRunEntity,
    TasksetRunMemberEntity,
    TasksetRunPhase,
)
from nemo_evals.taskset_runs.model_usage import TaskModelUsage
from nemo_evals.taskset_runs.progress import TasksetRunProgress
from nemo_evals.taskset_runs.specs import TASK_BUNDLE_FILES
from nemo_evals.taskset_runs.trials import TrialCounts, TrialProgress
from nemo_helix_plugin.jobs.ignore_patterns import matches_ignore_patterns
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from pydantic import BaseModel, ConfigDict, Field, model_validator


class HarborTaskJobsExecutionInput(BaseModel):
    """Settings that run a Harbor taskset as many independent task Jobs instead of one Job.

    Passing it as ``execution`` selects the Kubernetes taskset-run path: submit pins
    the taskset revision and returns a durable run handle. Later execution stages
    register one Jobs Service Job per task and combine the per-task results.

    It exists because these settings mean nothing on the Docker path: where task Jobs are
    placed, which sandbox they may use, and how many run at once. Keeping them in their
    own model, selected by ``kind``, lets future execution strategies add new models rather
    than new ``submit`` methods. It never changes benchmark content or which agent runs.

    Submit validates this input and freezes the ``sandbox`` profile, with its resource
    overrides checked against the profile's ceilings, the ``dispatcher_profile``, the pinned
    dispatcher image and the concurrency cap into the run's plan, so operator config edits
    never reach a running run. Earlier development runs are deleted rather than migrated.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["harbor-task-jobs"] = Field(
        default="harbor-task-jobs",
        description="Execution strategy: one Kubernetes Job per Harbor task. Future strategies add new kinds.",
    )
    dispatcher_profile: str | None = Field(
        default=None,
        description=(
            "Name of a Jobs Service profile that decides where task Jobs run and what resources they get. "
            "Operators define the available profiles; omitted uses the first one they list."
        ),
        examples=["local-k8s"],
    )
    max_concurrent_task_jobs: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Maximum number of this run's task Jobs running at once. "
            "Omit to rely only on the job controller's admission limits."
        ),
        examples=[5],
    )
    sandbox: SandboxSelection | None = Field(
        default=None,
        description=(
            "Sandbox for every task. profile names an operator sandbox profile: isolation, egress and "
            "resource ceilings; omitted uses the operator's default. cpus, memory_mb and storage_mb size each "
            "task's agent sandbox, over its task.toml [environment]; a separate verifier keeps task.toml's "
            "resources. Unset cpus and memory_mb default to 1 CPU and 2048 MB, capped by the ceilings. Every "
            "sandbox's values must stay within the profile's ceilings, or submit fails with 422. Omit the "
            "whole object for the default profile and each task's own resources."
        ),
        examples=[{"cpus": 4, "memory_mb": 8192, "storage_mb": 20480}, {"profile": "harbor-open", "memory_mb": 4096}],
    )


class TasksetRunIntakeInput(BaseModel):
    """Publish the run's trials to an existing Intake Experiment, as one Evaluation named after the run."""

    model_config = ConfigDict(extra="forbid")

    experiment: str = Field(
        min_length=1,
        description="Name of an existing Intake Experiment. Submit creates one Evaluation in it per run, "
        "named after the run; each task Job publishes its trials there when it finishes.",
        examples=["swe-agent-tuning"],
    )
    agent_name: str | None = Field(
        default=None,
        min_length=1,
        description="Agent name recorded on each published trajectory. Defaults to the Harbor agent.",
    )
    dataset_name: str | None = Field(
        default=None,
        min_length=1,
        description="The Evaluation's dataset, such as the Harbor Hub dataset the tasks came from. "
        "Defaults to the taskset (workspace/name).",
        examples=["datacurve/deep-swe"],
    )
    dataset_version: str | None = Field(
        default=None,
        min_length=1,
        description="The dataset's version, such as a Harbor Hub dataset digest. "
        "Defaults to the pinned taskset's content digest.",
        examples=["sha256:aaa82ceb8404dccc17689c9383f93dbcbc8f029a7601d2e3856a416f2cb89269"],
    )


class TasksetRunPublicationInput(BaseModel):
    """Where the run publishes its results, beyond its result bundle and record."""

    model_config = ConfigDict(extra="forbid")

    intake: TasksetRunIntakeInput = Field(description="Publish trials and scores to an Intake Experiment.")


class TasksetRunInput(BaseModel):
    """Validate a stored Harbor taskset request for independent Kubernetes task Jobs.

    Construction produces a validated request without resolving references or doing
    service I/O. Submit uses it to derive request identity and acceptance budgets.

    Raises:
        ValidationError: Fields are invalid or the spec violates Kubernetes run rules.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    spec: AgentEvalInputSpec = Field(
        description="Evaluation inputs: a stored taskset reference and Harbor runner target. "
        "Inline tasks and precomputed trials are not supported for Kubernetes runs."
    )
    execution: HarborTaskJobsExecutionInput = Field(
        description="Kubernetes task Job settings: sandbox profile and resources, dispatcher profile and "
        "run-wide task Job concurrency."
    )
    idempotency_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        description="Optional key, scoped to workspace and caller, so retries of the same request return the "
        "accepted run. When omitted, submit generates one and returns it as the run's idempotency_key.",
    )
    publication: TasksetRunPublicationInput | None = Field(
        default=None,
        description="Publish the run's trials to an Intake Experiment. Omit to publish nowhere.",
    )
    timeout_seconds: int | None = Field(
        default=None,
        gt=0,
        description="Execution budget in seconds, counted from when the run's first task gets a slot. Omit to use "
        "evals.runs.default_timeout_seconds. Must not exceed evals.runs.max_timeout_seconds. Until its first slot, "
        "the run waits at most evals.runs.queue_timeout_seconds.",
    )

    @model_validator(mode="after")
    def _require_stored_taskset(self) -> Self:
        """Check this request's validated task input for a stored taskset reference.

        Returns:
            This request unchanged when its tasks identify a stored taskset.

        Raises:
            ValueError: The spec supplies inline tasks or individual task references.
        """
        if not isinstance(self.spec.tasks, TasksetRef):
            raise ValueError(
                "Kubernetes runs take a stored taskset reference in spec.tasks; publish the tasks as a taskset first"
            )
        return self

    @model_validator(mode="after")
    def _reject_spec_publication(self) -> Self:
        """Refuse ``spec.publication``: every task Job would publish to it with the wrong settings.

        It would publish under a random run id, fail the task Job (and drop its result) on any Intake
        error, and race sibling Jobs on the Evaluation's metadata. ``publication.intake`` avoids all three.

        Raises:
            ValueError: The spec carries its own publication.
        """
        if self.spec.publication is not None:
            raise ValueError(
                "spec.publication isn't supported for Kubernetes runs; "
                "set publication.intake.experiment to publish the run to an Intake Experiment"
            )
        return self

    @model_validator(mode="after")
    def _require_harbor_target(self) -> Self:
        """Check this request's validated trial source for a Harbor runner.

        Returns:
            This request unchanged when its target is Harbor.

        Raises:
            ValueError: The spec supplies another runner or precomputed trials.
        """
        if not isinstance(self.spec.target, HarborRunnerTarget):
            raise ValueError('execution requires a Harbor runner target (spec.target.kind = "harbor")')
        return self

    @model_validator(mode="after")
    def _require_aggregation_inputs(self) -> Self:
        """Reject exclusions that prevent aggregation before scheduling task Jobs."""
        excluded = [
            name
            for name in TASK_BUNDLE_FILES
            if matches_ignore_patterns(Path(name), self.spec.result_ignore_patterns or [])
        ]
        if excluded:
            raise ValueError(
                "spec.result_ignore_patterns excludes required Kubernetes aggregation inputs: " + ", ".join(excluded)
            )
        return self

    @model_validator(mode="after")
    def _require_serial_trials(self) -> Self:
        """Check that this request leaves Harbor trial concurrency to the task Job.

        Returns:
            This request unchanged when n_concurrent_trials is None.

        Raises:
            ValueError: The Harbor target sets an explicit trial concurrency value.
        """
        if isinstance(self.spec.target, HarborRunnerTarget) and self.spec.target.n_concurrent_trials is not None:
            raise ValueError(
                "Kubernetes runs trials one at a time in v1; cap the run with execution.max_concurrent_task_jobs"
            )
        return self


def request_digest(req: TasksetRunInput) -> str:
    """Hash the validated request before resolving any references.

    Dictionary key order and omitted defaults do not affect identity. List order
    and numeric representation are retained; reference strings are hashed as supplied.

    Args:
        req: Validated caller request, with model defaults filled.

    Returns:
        SHA-256 of compact JSON with sorted keys, excluding idempotency_key. An omitted
        ``publication``, a Harbor target's unset ``closed_book``, and empty result-retention
        settings are left out too, so requests from before those fields existed keep their digest. A
        built-in or imported Harbor agent's empty ``mcp_servers``, and a built-in
        one's empty ``skills`` and unset ``files`` and ``fileset_id``, leave
        themselves out.
    """
    exclude = {"idempotency_key"} if req.publication is not None else {"idempotency_key", "publication"}
    body = req.model_dump(mode="json", exclude=exclude)
    spec = body["spec"]
    if not req.spec.result_ignore_patterns:
        spec.pop("result_ignore_patterns", None)
    target = spec.get("target")
    if isinstance(req.spec.target, HarborRunnerTarget) and not req.spec.target.closed_book and isinstance(target, dict):
        target.pop("closed_book", None)
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class TasksetRunStatus(BaseModel):
    """Represent public run state for submit, read and cancellation responses.

    Instances expose stored domain state and caller identity while excluding plan
    bindings, request digests and Entity Store persistence metadata.
    """

    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(description="Run name used to address the accepted run in API routes.")
    workspace: str = Field(description="Workspace containing the run.")
    taskset_ref: str = Field(
        description="Pinned taskset revision this run evaluates, for example default/sort-suite#<64-hex digest>."
    )
    frozen_tasks_digest: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "SHA-256 hex digest of frozen_tasks.json at submission, even when excluded from the bundle. "
            "Absent on older runs."
        ),
    )
    phase: TasksetRunPhase = Field(description="Execution progress. Starts accepted; terminal phases never change.")
    result_state: ResultState = Field(
        description=(
            "Availability of the combined results, tracked independently of phase. An expired or cancelled run "
            "can be ready: its result covers the tasks that finished."
        )
    )
    accepted_at: datetime = Field(description="When submit accepted the run.")
    timeout_seconds: int = Field(description="Execution budget in seconds, counted from started_at.")
    started_at: datetime | None = Field(
        default=None,
        description="When the run's first task got a slot and its execution clock started; None while it waits.",
    )
    execution_deadline_at: datetime = Field(
        description=(
            "Unfinished tasks expire then. Until the run starts, accepted_at plus the queue timeout; from its "
            "first slot, started_at plus timeout_seconds. Retries do not reset it."
        )
    )
    finalization_deadline_at: datetime = Field(
        description="execution_deadline_at plus the operator grace at submit; the final result must be saved by then."
    )
    cancel_requested_at: datetime | None = Field(
        default=None, description="When a caller requested cancellation; None if never requested."
    )
    error: str | None = Field(default=None, description="Why the run failed or expired; None otherwise.")
    created_by: str | None = Field(
        default=None,
        description="Principal ID of the caller who created the run; None when creator metadata is unavailable.",
    )
    idempotency_key: str | None = Field(
        default=None, description="Submit key: the caller's, or the one submit generated when the request omitted it."
    )
    progress: TasksetRunProgress | None = Field(
        default=None,
        description=(
            "The run controller's stored count of the run's tasks, returned by a GET of this run and by run lists "
            "that ask for it; reading it counts nothing. The controller rewrites it in each cycle that changed "
            "one of the run's tasks (a create intent, a registration, a Job status, trial counts, a settle), at "
            "the latest when that cycle's task Job creates are over. It also writes it with the run's first slot "
            "and, as the final counts, with the run's terminal phase. A change in a task Job shows once the next "
            "cycle has read that Job and finished: up to one controller interval later, or the length of the "
            "previous cycle when that ran longer, plus that cycle's own length. A Job read, task write or "
            "snapshot write that fails is made again in the next cycle. Its changed_at says when the counts last "
            "changed, not whether they are current: GET .../agent-evaluate/run-controller says that. "
            "None means no snapshot, not zero progress: an open run whose first snapshot the controller has not "
            "stored yet (it stores one in the first cycle that reads the run's plan with all of its tasks "
            "created), one that ended before snapshots were stored, one that ended before any of its tasks was "
            "created, or one whose final counts could not be taken when it ended (it ends without progress, "
            "never with counts from before it ended). Also None in other run lists and in submit and cancel "
            "responses."
        ),
    )


_INTERNAL_FIELDS = {"plan_ref", "plan_fileset_id", "plan_digest", "request_digest"}

STALE_AFTER_INTERVALS = 3
"""Controller intervals without a finished cycle after which open runs' progress may be stale: the same three
intervals after which the platform reports the controller unhealthy."""


class TasksetRunControllerStatus(BaseModel):
    """Whether the run controller is keeping run progress current, to tell possibly stale progress from current.

    A run's ``progress`` changes only when one of its counts does, so unchanged counts, or an old
    ``progress.changed_at``, say nothing about the controller. This does. While ``stale`` is false, the
    controller finished a cycle at ``cycle_finished_at`` that listed every open run's tasks. That confirms a
    recent cycle, not a stored snapshot for every run: one a cycle could not count or store is retried by each
    later cycle;
    a run in this workspace whose stored progress has gone without an update that way for longer than
    ``stale_after_seconds`` is named in ``stale_runs``. So an open run's stored progress may be behind its
    tasks when ``stale`` is true or the run is in ``stale_runs``. One limit remains: a task Job the controller
    could not read keeps the status it last read. A run that has ended needs none of this: its progress no
    longer changes.
    """

    model_config = ConfigDict(extra="forbid")

    cycle_started_at: datetime | None = Field(
        default=None, description="When the controller's last finished cycle began; None when none was recorded."
    )
    cycle_finished_at: datetime | None = Field(
        default=None,
        description=(
            "When the controller last finished a cycle, after writing its progress snapshots; None when none was "
            "recorded."
        ),
    )
    interval_seconds: float | None = Field(
        default=None, description="The controller's time between cycle starts, as it reported it."
    )
    stale_after_seconds: float | None = Field(
        default=None,
        description=(
            "How long without a finished cycle, or without an update a run's progress needed, before progress "
            "counts as possibly stale: 3 intervals."
        ),
    )
    as_of: datetime = Field(description="The server's time for this answer; compare it with cycle_finished_at.")
    stale: bool = Field(
        description=(
            "True when any open run's progress may be behind its tasks: no cycle finished within "
            "stale_after_seconds of as_of, or none was ever recorded (the controller is stopped, starting, unable "
            "to list its runs, or in a cycle longer than that); or more runs than it can name have gone without "
            "a progress update they needed for that long. False: the controller's cycle record is recent and "
            "it can name every run it has not kept current. It does not mean that cycle stored every changed "
            "snapshot: a failed write is retried, and a run is listed in stale_runs only once its failure is "
            "older than stale_after_seconds and spans more than one cycle."
        )
    )
    stale_runs: list[str] = Field(
        default_factory=list,
        description=(
            "Runs in this workspace, by run_id, that were open in the cycle that finished at cycle_finished_at "
            "and whose stored progress the controller has failed to bring up to date for longer than "
            "stale_after_seconds: a snapshot it could not count or store, or had no time left to store, in that "
            "cycle and the ones before it, counted from the start of the first of them. Their counts may be "
            "behind their tasks. A run leaves "
            "the list with the next finished cycle that stored its snapshot or found it ended. Empty when there "
            "are none. A run with no stored progress is never listed: its progress is unavailable, not stale."
        ),
    )


def _as_utc(value: datetime) -> datetime:
    """The Entity Store may hand a timestamp back without a timezone; it is UTC."""
    return value if value.utcoffset() is not None else value.replace(tzinfo=timezone.utc)


def _older_than(since: datetime | None, seconds: float, now: datetime) -> bool:
    """Whether ``since`` is set and more than ``seconds`` before ``now``."""
    return since is not None and (now - _as_utc(since)).total_seconds() > seconds


def to_controller_status(
    record: TasksetRunControllerEntity | None, *, workspace: str, now: datetime
) -> TasksetRunControllerStatus:
    """Project the controller's cycle record for one workspace, judged at ``now``; a platform with no record is stale.

    The record names runs of every workspace; only those of ``workspace`` are returned.
    """
    if record is None:
        return TasksetRunControllerStatus(as_of=now, stale=True)
    started, finished = _as_utc(record.cycle_started_at), _as_utc(record.cycle_finished_at)
    stale_after = STALE_AFTER_INTERVALS * record.interval_seconds

    return TasksetRunControllerStatus(
        cycle_started_at=started,
        cycle_finished_at=finished,
        interval_seconds=record.interval_seconds,
        stale_after_seconds=stale_after,
        as_of=now,
        stale=_older_than(finished, stale_after, now) or _older_than(record.more_behind_since, stale_after, now),
        # Behind since before this cycle began: a recorded cycle before this one left it behind too. A run this
        # cycle alone left behind is retried by the next, however long this one took.
        stale_runs=sorted(
            name
            for name, since in record.behind.get(workspace, {}).items()
            if _older_than(since, stale_after, now) and _as_utc(since) < started
        ),
    )


class TasksetRunTask(BaseModel):
    """Expose one stored member's task identity, progress and optional Job/error.

    Construction takes the public fields only. Instances contain no parent,
    persistence metadata or live Job state; read routes omit unset details.
    """

    model_config = ConfigDict(extra="forbid")

    task: str = Field(description="Member name within the run, for example task-7.")
    task_index: int = Field(ge=0, description="Zero-based index of the task in the run's resolved task list.")
    task_name: str | None = Field(
        default=None,
        description="The task's id in the run's taskset (a Harbor task's native id); omitted for runs from before it.",
    )
    phase: MemberPhase = Field(description="Stored image preparation and execution progress of this task.")
    job: str | None = Field(
        default=None,
        description="Name of this task's Jobs Service Job; set when the create is first attempted.",
    )
    job_status: HelixJobStatus | None = Field(
        default=None,
        description="The Job's status as the controller last read it; omitted until the task's Job is registered.",
    )
    error: str | None = Field(default=None, description="Stored reason the task failed, was cancelled or expired.")
    publication: PublicationOutcome | None = Field(
        default=None,
        description=(
            "What the task published to Intake, as its Job reported it when the task settled; omitted when it "
            "reported nothing."
        ),
    )
    trial_counts: TrialCounts | None = Field(
        default=None,
        description=(
            "The task Job's trials counted by phase, as the controller last read them; every planned trial counts "
            "as pending until the Job reports."
        ),
    )
    bundle_ref: str | None = Field(
        default=None, description="The task's result bundle, accepted from its Job when the task succeeded."
    )
    model_usage: TaskModelUsage | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Saved gateway usage when include_model_usage is requested and the merged bundle is ready.",
    )


class TasksetRunTaskDetail(TasksetRunTask):
    """One task with each of its trials, as its task Job last reported them."""

    trials: list[TrialProgress] | None = Field(
        default=None,
        description=(
            "Each of the task's trials, read from its Job on this request; trial_counts is counted from this list. "
            "Omitted before the task has a Job, when the Job reported no trials, or when the Job can't be read."
        ),
    )


def to_task(member: TasksetRunMemberEntity) -> TasksetRunTask:
    """Copy a stored member's public state without accessing its plan or Job.

    Args:
        member: Persisted child record with an optional task Job name, Job status and error.

    Returns:
        The task DTO, with task_job renamed to job and absent values retained
        as None until HTTP serialization.
    """
    return TasksetRunTask(
        task=member.name,
        task_index=member.task_index,
        task_name=member.task_name,
        phase=member.phase,
        job=member.task_job,
        job_status=member.job_status,
        error=member.error,
        publication=member.publication,
        trial_counts=member.trial_counts,
        bundle_ref=member.bundle_ref,
    )


class TasksetRunSubmitResponse(TasksetRunStatus):
    """Return the accepted run with advisory warnings for this submission only."""

    warnings: list[str] = Field(
        default_factory=list,
        description=(
            "Advisory notices for this submission: this caller's overlapping active runs on the same taskset "
            "revision, sandbox defaults applied, and what tasks ask for that the run does differently."
        ),
    )


class TasksetRunDryRunResponse(BaseModel):
    """A submission's dry run that passed: what submitting it would run. Nothing was accepted or written."""

    taskset: str = Field(description="The taskset revision the run would pin, as `workspace/name#digest`.")
    task_count: int = Field(ge=1, description="The tasks the run would run, one task Job each.")
    warnings: list[str] = Field(
        default_factory=list,
        description=(
            "What submitting would warn about: this caller's active runs on the same taskset revision, a run "
            "this idempotency_key already accepted, sandbox defaults applied, and what tasks ask for that the run "
            "does differently."
        ),
    )


def to_status(run: TasksetRunEntity, *, progress: bool = False) -> TasksetRunStatus:
    """Project stored domain fields into the public run status.

    Args:
        run: Stored run, including Entity Store creator metadata when available.
        progress: Include the run's stored progress snapshot. Only a GET of the run and a run list that asks
            for progress do; every other response leaves it out.

    Returns:
        Public status with name mapped to run_id and persistence details excluded.

    Raises:
        ValidationError: A domain field has no corresponding public status field or its value is invalid.
    """
    hidden = _INTERNAL_FIELDS if progress else _INTERNAL_FIELDS | {"progress"}
    data = run.model_dump(exclude=run.__base_fields__ | hidden, exclude_computed_fields=True)
    return TasksetRunStatus.model_validate(
        {**data, "run_id": run.name, "workspace": run.workspace, "created_by": run.created_by}
    )
