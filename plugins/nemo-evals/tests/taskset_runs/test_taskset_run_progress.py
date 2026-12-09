# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``build_progress``: a run's progress counted from its members."""

from datetime import datetime, timedelta, timezone

import pytest
from nemo_evals.taskset_runs.entities import MemberPhase, TasksetRunMemberEntity
from nemo_evals.taskset_runs.progress import build_progress, progress_snapshot
from nemo_evals.taskset_runs.trials import TrialCounts, TrialPhase
from nemo_helix_plugin.jobs.schemas import HelixJobStatus


def member(
    index: int,
    phase: MemberPhase,
    *,
    job: bool = False,
    job_status: HelixJobStatus | None = None,
    trial_counts: TrialCounts | None = None,
) -> TasksetRunMemberEntity:
    return TasksetRunMemberEntity(
        name=f"task-{index}",
        workspace="default",
        task_index=index,
        phase=phase,
        task_job=f"run-x-task-{index}" if job else None,
        job_status=job_status,
        trial_counts=trial_counts,
    )


@pytest.mark.parametrize("phase", list(MemberPhase))
def test_every_phase_is_counted(phase):
    progress = build_progress([member(0, phase)])
    assert progress.tasks == 1
    assert progress.members == {phase: 1}
    assert progress.queued == (phase is MemberPhase.IMAGE_READY)


def test_a_create_intent_is_not_queued():
    """An image_ready member with task_job set holds a slot: it is counted in image_ready but not queued."""
    progress = build_progress([member(0, MemberPhase.IMAGE_READY), member(1, MemberPhase.IMAGE_READY, job=True)])
    assert progress.members == {MemberPhase.IMAGE_READY: 2}
    assert progress.queued == 1
    assert progress.task_jobs == {}


def test_task_jobs_count_registered_members_by_job_status():
    """Settled members keep their Job's end status, but only registered members' Jobs are counted."""
    members = [
        member(0, MemberPhase.REGISTERED, job=True, job_status=HelixJobStatus.ACTIVE),
        member(1, MemberPhase.REGISTERED, job=True, job_status=HelixJobStatus.ACTIVE),
        member(2, MemberPhase.REGISTERED, job=True, job_status=HelixJobStatus.PENDING),
        member(3, MemberPhase.REGISTERED, job=True),  # no status read yet
        member(4, MemberPhase.SUCCEEDED, job=True, job_status=HelixJobStatus.COMPLETED),
        member(5, MemberPhase.FAILED, job=True, job_status=HelixJobStatus.ERROR),
        member(6, MemberPhase.IMAGE_READY),
    ]
    progress = build_progress(members)
    assert progress.model_dump(mode="json") == {
        "tasks": 7,
        "members": {"registered": 4, "succeeded": 1, "failed": 1, "image_ready": 1},
        "queued": 1,
        "task_jobs": {"active": 2, "pending": 1},
        "trial_counts": None,
        "changed_at": None,
    }


def _counted(succeeded: int, reward: float) -> TrialCounts:
    return TrialCounts(total=succeeded, phases={TrialPhase.SUCCEEDED: succeeded}, rewarded=succeeded, reward=reward)


def test_trial_counts_sum_across_tasks_when_every_task_has_them():
    progress = build_progress(
        [
            member(0, MemberPhase.SUCCEEDED, trial_counts=_counted(3, 1.0)),
            member(1, MemberPhase.REGISTERED, trial_counts=_counted(3, 0.0)),
        ]
    )
    assert progress.trial_counts == TrialCounts(total=6, phases={TrialPhase.SUCCEEDED: 6}, rewarded=6, reward=0.5)


def test_trial_counts_are_withheld_when_a_task_has_none():
    """A run already going when counts were added: its settled task never gets them, so a total would be partial."""
    progress = build_progress(
        [
            member(0, MemberPhase.SUCCEEDED),  # settled before counts existed
            member(1, MemberPhase.REGISTERED, trial_counts=_counted(3, 1.0)),
        ]
    )
    assert progress.tasks == 2
    assert progress.trial_counts is None


def test_no_members_counts_nothing():
    assert build_progress(iter([])).model_dump() == {
        "tasks": 0,
        "members": {},
        "queued": 0,
        "task_jobs": {},
        "trial_counts": None,
        "changed_at": None,
    }


NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)


def test_a_snapshot_of_no_members_is_none():
    assert progress_snapshot([], stored=None, now=NOW) is None


def test_a_snapshot_is_stamped_when_its_counts_change_and_kept_while_they_dont():
    members = [
        member(0, MemberPhase.IMAGE_READY, trial_counts=_counted(3, 0.1)),
        member(1, MemberPhase.REGISTERED, job=True, job_status=HelixJobStatus.ACTIVE, trial_counts=_counted(7, 0.7)),
    ]
    first = progress_snapshot(members, stored=None, now=NOW)
    assert first == build_progress(members).model_copy(update={"changed_at": NOW})

    later = NOW + timedelta(minutes=5)
    assert progress_snapshot(members, stored=first, now=later) is first  # same counts: the stored one, unstamped
    # As the Entity Store hands it back: through JSON, its timestamp read back naive or aware.
    for stamp in (NOW, NOW.replace(tzinfo=None)):
        assert first is not None
        read_back = type(first).model_validate_json(first.model_copy(update={"changed_at": stamp}).model_dump_json())
        assert progress_snapshot(members, stored=read_back, now=later) is read_back

    members[0] = member(0, MemberPhase.REGISTERED, job=True, trial_counts=_counted(3, 0.1))
    changed = progress_snapshot(members, stored=first, now=later)
    assert changed is not None and changed.changed_at == later and changed.members == {MemberPhase.REGISTERED: 2}
