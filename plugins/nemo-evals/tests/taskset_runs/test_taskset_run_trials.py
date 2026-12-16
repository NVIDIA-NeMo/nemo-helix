# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Trial progress read from a task Job's status details, counted per task and per run."""

import sys

import pytest
from nemo_evals.taskset_runs.trials import (
    TRIALS_STATUS_KEY,
    TrialCounts,
    TrialPhase,
    TrialProgress,
    count_trials,
    mean_reward,
    reported_trials,
    sum_trial_counts,
)


def trial(name: str, phase: TrialPhase, *, reward: float | None = None, error_type: str | None = None) -> TrialProgress:
    return TrialProgress(trial=name, phase=phase, reward=reward, error_type=error_type)


def test_count_trials_counts_phases_errors_and_mean_reward() -> None:
    counts = count_trials(
        [
            trial("a", TrialPhase.SUCCEEDED, reward=1.0),
            trial("b", TrialPhase.ERRORED, reward=0.0, error_type="AgentTimeoutError"),
            trial("c", TrialPhase.ERRORED),
            trial("d", TrialPhase.AGENT_RUNNING),
            trial("e", TrialPhase.RETRYING),
            trial("f", TrialPhase.PENDING),
            trial("g", TrialPhase.CANCELLED),
        ]
    )

    assert counts == TrialCounts(
        total=7,
        phases={
            TrialPhase.SUCCEEDED: 1,
            TrialPhase.ERRORED: 2,
            TrialPhase.AGENT_RUNNING: 1,
            TrialPhase.RETRYING: 1,
            TrialPhase.PENDING: 1,
            TrialPhase.CANCELLED: 1,
        },
        rewarded=2,
        reward=0.5,
        errors={"AgentTimeoutError": 1, "error": 1},
    )
    assert count_trials([trial("a", TrialPhase.PENDING)]).reward is None


def test_reported_trials_reads_the_status_details_list() -> None:
    details = {TRIALS_STATUS_KEY: [{"trial": "a", "phase": "succeeded", "reward": 1, "future_field": True}]}

    assert reported_trials(details) == [trial("a", TrialPhase.SUCCEEDED, reward=1.0)]


@pytest.mark.parametrize(
    "details",
    [None, [], {}, {TRIALS_STATUS_KEY: "nope"}, {TRIALS_STATUS_KEY: [{"trial": "a", "phase": "unknown"}]}],
    ids=["none", "not a dict", "no trials", "not a list", "unreadable trial"],
)
def test_reported_trials_ignores_what_it_cant_read(details: object) -> None:
    assert reported_trials(details) is None


def test_run_totals_sum_counts_and_average_task_rewards() -> None:
    """Each task weighs the same in the run's reward, whatever its trial count."""
    one = TrialCounts(total=4, phases={TrialPhase.SUCCEEDED: 4}, rewarded=4, reward=1.0)
    other = TrialCounts(
        total=1, phases={TrialPhase.ERRORED: 1}, rewarded=1, reward=0.0, errors={"AgentTimeoutError": 1}
    )
    unscored = TrialCounts(total=3, phases={TrialPhase.PENDING: 1, TrialPhase.AGENT_RUNNING: 2})

    assert sum_trial_counts([one, other, unscored]) == TrialCounts(
        total=8,
        phases={
            TrialPhase.SUCCEEDED: 4,
            TrialPhase.ERRORED: 1,
            TrialPhase.PENDING: 1,
            TrialPhase.AGENT_RUNNING: 2,
        },
        rewarded=5,
        reward=0.5,
        errors={"AgentTimeoutError": 1},
    )
    assert sum_trial_counts([]) is None


REWARD_MEANS = [
    ([1e308, 1e308], 1e308),  # their sum is not a float; their mean is
    ([1.7e308, 1.7e308, -1.7e308], 5.666666666666667e307),
    # Dividing each by 3 first rounds up, and the three thirds then add up past the largest float.
    ([sys.float_info.max] * 3, sys.float_info.max),
    ([sys.float_info.max] * 6, sys.float_info.max),
    ([-sys.float_info.max] * 3, -sys.float_info.max),
    # Ordinary rewards, to the last bit. The values are written out, not computed the way the code does:
    # dividing each reward first would give 2.333333333333333, and an exact mean of the first row 0.2.
    ([0.1, 0.2, 0.3], 0.19999999999999998),
    ([1.0, 2.0, 4.0], 2.3333333333333335),
    ([1.0], 1.0),
]


@pytest.mark.parametrize("rewards,mean", REWARD_MEANS)
def test_mean_reward_is_exact_for_ordinary_rewards_and_never_overflows(rewards, mean):
    """Directly: the mean of finite rewards is a finite float even when their sum is not."""
    assert mean_reward(rewards) == mean


@pytest.mark.parametrize("rewards,mean", REWARD_MEANS)
def test_rewards_average_without_overflowing(rewards, mean):
    """A reward is any finite float. Both means the controller takes must stay finite for finite rewards: a
    task's over its trials, and a run's over its tasks' means."""
    trials = [TrialProgress(trial=f"t{i}", phase=TrialPhase.SUCCEEDED, reward=r) for i, r in enumerate(rewards)]
    assert count_trials(trials).reward == mean
    tasks = [TrialCounts(total=1, phases={TrialPhase.SUCCEEDED: 1}, rewarded=1, reward=r) for r in rewards]
    summed = sum_trial_counts(tasks)
    assert summed is not None and summed.reward == mean
