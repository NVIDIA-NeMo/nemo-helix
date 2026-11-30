# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A run's progress, counted from its members on each read: nothing is stored on the run, and no Jobs call."""

from collections import Counter
from collections.abc import Iterable

from nemo_evals.image_builds.models import BuildStatus
from nemo_evals.taskset_runs.entities import MemberPhase, TasksetRunMemberEntity, is_queued
from nemo_evals.taskset_runs.trials import TrialCounts, sum_trial_counts
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from pydantic import BaseModel, Field


class TasksetRunProgress(BaseModel):
    """How far a run's tasks got, as of the controller's last writes to its members."""

    tasks: int = Field(description="Members created; the plan's task count from the controller's first cycle on.")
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
    image_builds: dict[BuildStatus, int] = Field(
        default_factory=dict,
        description=(
            "The image builds the run started or followed for tasks whose images weren't built at submit, by status "
            'as the controller last read them, for example {"running": 3, "ready": 7}.'
        ),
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


def build_progress(members: Iterable[TasksetRunMemberEntity]) -> TasksetRunProgress:
    """Count ``members`` by phase, queued tasks, and registered members' task Jobs by status.

    A queued member is ``image_ready`` with no ``task_job``; one with ``task_job`` set is a create intent
    and already holds a slot. A registered member with no ``job_status`` yet isn't in ``task_jobs``.
    Trials sum the counts the controller copied onto each member from its task Job, but only when every member
    has them. A new run's members start with their planned trials counted, so a member without counts belongs to
    a run created before counts existed; its Job reported none and never will, so a total over the other members
    would pass for the run's and is withheld instead.
    """
    members = list(members)
    counts = [member.trial_counts for member in members]
    counted = [count for count in counts if count is not None]
    return TasksetRunProgress(
        tasks=len(members),
        members=dict(Counter(member.phase for member in members)),
        queued=sum(is_queued(member) for member in members),
        task_jobs=dict(
            Counter(
                member.job_status
                for member in members
                if member.phase is MemberPhase.REGISTERED and member.job_status is not None
            )
        ),
        image_builds=dict(
            Counter(
                member.preparation.build_status
                for member in members
                if member.preparation is not None and member.preparation.build_status is not None
            )
        ),
        trial_counts=sum_trial_counts(counted) if len(counted) == len(counts) else None,
    )
