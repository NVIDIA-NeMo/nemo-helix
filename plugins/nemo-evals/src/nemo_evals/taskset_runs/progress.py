# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A run's progress, counted from its members.

The run controller counts it from the members it already loaded and stores the result on the run
(``TasksetRunEntity.progress``); the API returns that stored snapshot and never counts members itself.
"""

from collections import Counter
from collections.abc import Iterable
from datetime import datetime

from nemo_evals.taskset_runs.entities import MemberPhase, TasksetRunMemberEntity, is_queued
from nemo_evals.taskset_runs.entities import TasksetRunProgress as TasksetRunProgress
from nemo_evals.taskset_runs.trials import sum_trial_counts


def build_progress(members: Iterable[TasksetRunMemberEntity]) -> TasksetRunProgress:
    """Count ``members`` by phase, queued tasks, and registered members' task Jobs by status.

    A queued member is ``image_ready`` with no ``task_job``; one with ``task_job`` set is a create intent
    and already holds a slot. A registered member with no ``job_status`` yet isn't in ``task_jobs``.
    Trials sum the counts the controller copied onto each member from its task Job, but only when every member
    has them. A new run's members start with their planned trials counted, so a member without counts belongs to
    a run created before counts existed; its Job reported none and never will, so a total over the other members
    would pass for the run's and is withheld instead. ``changed_at`` is left unset: only a stored snapshot has one.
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
        trial_counts=sum_trial_counts(counted) if len(counted) == len(counts) else None,
    )


def progress_snapshot(
    members: Iterable[TasksetRunMemberEntity], *, stored: TasksetRunProgress | None, now: datetime
) -> TasksetRunProgress | None:
    """The snapshot to store on a run with ``members``; None for a run without any.

    A run has no members until the controller's first cycle creates them, and one stored as zero tasks would
    read as a run that has nothing to do.

    Returns ``stored`` itself while the counts are what it holds, so its ``changed_at`` stays and an unchanged
    run is never written; counts that differ are stamped ``now``.
    """
    members = list(members)
    if not members:
        return None
    counted = build_progress(members)
    if stored is not None and stored.model_copy(update={"changed_at": None}) == counted:
        return stored
    return counted.model_copy(update={"changed_at": now})
