# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reward components from a multi-reward Gym resources-server, scored per trial.

A resources-server built on Gym's ``BaseMultiRewardVerifyResponse`` returns ``reward_components`` beside its
scalar ``reward``. The runner keeps them on each trial, adds the ones it found to the task's
``GymRewardMetric`` as optional outputs, and leaves them out of the ``runner.gym.*`` aggregates it imports,
since the SDK now scores them itself.
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

import pytest
from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
from nhx_evals_sdk.agent_eval.runtimes.gym import (
    GymAgentTaskRunner,
    GymRewardMetric,
    GymRuntimeConfig,
    discover_gym_tasks,
)
from nhx_evals_sdk.agent_eval.runtimes.gym.dataset import materialize_dataset
from nhx_evals_sdk.agent_eval.runtimes.gym.records import NG_ROLLOUT_INDEX, NG_TASK_INDEX
from nhx_evals_sdk.agent_eval.runtimes.gym.results import (
    aggregate_scores_from_gym,
    gym_scoring_metrics,
    natively_scored_reward_keys,
    trials_from_rollouts,
)
from nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed import SandboxedGymAgentTaskRunner, SandboxedGymRuntimeConfig
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig
from nhx_evals_sdk.metrics.protocol import CandidateOutput, DatasetRow, MetricInput
from nhx_evals_sdk.metrics.string_check import StringCheckMetric
from pydantic import ValidationError

EXAMPLE = Path(__file__).parent / "fixtures" / "gym_mcqa_example.jsonl"
ROLLOUT_URL = "http://gym-host.invalid/rollouts"


_CHECK = StringCheckMetric(operation="equals", left_template="a", right_template="a")
_SCORED = {"response": {"output": "a"}, "reward": 0, "score": 1}
_EXECUTION_ONLY = {"response": {"output": "b"}, "execute_only": True, "score": 0}


def _tasks(count: int = 2, metrics=None):
    return discover_gym_tasks(EXAMPLE, metrics=metrics or [GymRewardMetric()])[:count]


def _trials(records: list[dict[str, Any]], tasks, tmp_path: Path, reward_key: str = "reward"):
    index_map = materialize_dataset(tasks, tmp_path / "gym_input.jsonl")
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    return trials_from_rollouts(bundle, tasks, index_map, run_id="run", reward_key=reward_key)


def _input(metadata: dict[str, Any]) -> MetricInput:
    return MetricInput(row=DatasetRow(data={}), candidate=CandidateOutput(metadata=metadata))


def test_a_rollouts_reward_components_reach_its_trial(tmp_path: Path) -> None:
    tasks = _tasks(1)
    record = {
        NG_TASK_INDEX: 0,
        NG_ROLLOUT_INDEX: 0,
        "reward": 1.0,
        "reward_components": {"exact": 1, "relaxed": 0.5},
    }
    (trial,) = _trials([record], tasks, tmp_path)
    assert trial.metadata["reward_components"] == {"exact": 1.0, "relaxed": 0.5}


def test_unusable_components_are_left_out_and_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    tasks = _tasks(1)
    huge = 10**400  # JSON reads it as an int too large for a float
    components = {"kept": 0.25, "text": "high", "flag": True, "nan": math.nan, "huge": huge, "x.pass@1": 1.0}
    record = {NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "reward": 1.0, "reward_components": components}
    with caplog.at_level(logging.WARNING):
        (trial,) = _trials([record], tasks, tmp_path)
    # A boolean isn't read as 1/0, a non-finite or unconvertible value isn't a measurement, and a reserved
    # name would collide with the SDK's pass@k aggregates.
    assert trial.metadata["reward_components"] == {"kept": 0.25}
    assert caplog.text.count("unusable reward component") == 5


def test_components_that_are_not_a_mapping_are_ignored(tmp_path: Path) -> None:
    tasks = _tasks(1)
    record = {NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "reward": 1.0, "reward_components": [1.0, 0.0]}
    (trial,) = _trials([record], tasks, tmp_path)
    assert "reward_components" not in trial.metadata


def test_a_trial_without_components_has_none(tmp_path: Path) -> None:
    (trial,) = _trials([{NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "reward": 1.0}], _tasks(1), tmp_path)
    assert "reward_components" not in trial.metadata


def test_an_agent_that_never_ran_reports_no_components(tmp_path: Path) -> None:
    # Like its reward, an agent that never called the model earned none of its components. (A second
    # rollout that did run keeps this from being a run where no agent ran at all, which raises.)
    never_ran = {
        NG_TASK_INDEX: 0,
        NG_ROLLOUT_INDEX: 0,
        "reward": 0.0,
        "reward_components": {"exact": 0.0},
        "response": {"output": [], "usage": {"input_tokens": 0, "output_tokens": 0}},
    }
    ran = {NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 0, "reward": 1.0, "reward_components": {"exact": 1.0}}
    trials = {trial.metadata[NG_TASK_INDEX]: trial for trial in _trials([never_ran, ran], _tasks(2), tmp_path)}
    assert trials[0].metadata["reward"] is None
    assert "reward_components" not in trials[0].metadata
    assert trials[1].metadata["reward_components"] == {"exact": 1.0}


async def test_the_metric_scores_each_named_component_as_an_optional_output() -> None:
    metric = GymRewardMetric(reward_components=("exact", "relaxed"))
    spec = {output.name: output.required for output in metric.output_spec()}
    assert spec == {"reward": True, "exact": False, "relaxed": False}

    result = await metric.compute_scores(_input({"reward": 1.0, "reward_components": {"exact": 1.0, "relaxed": 0.0}}))
    assert [(output.name, output.value) for output in result.outputs] == [
        ("reward", 1.0),
        ("exact", 1.0),
        ("relaxed", 0.0),
    ]


async def test_a_component_the_trial_did_not_report_is_omitted() -> None:
    metric = GymRewardMetric(reward_components=("exact", "relaxed"))
    result = await metric.compute_scores(_input({"reward": 0.0, "reward_components": {"exact": 0.0}}))
    assert [output.name for output in result.outputs] == ["reward", "exact"]
    bare = await metric.compute_scores(_input({"reward": 0.0}))
    assert [output.name for output in bare.outputs] == ["reward"]


def test_a_component_named_like_the_primary_output_is_declared_once() -> None:
    metric = GymRewardMetric(reward_components=("reward", "exact"))
    assert [output.name for output in metric.output_spec()] == ["reward", "exact"]


@pytest.mark.parametrize("names", [("x.pass@1",), ("",), ("exact", "exact")])
def test_unusable_component_names_are_refused(names: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        GymRewardMetric(reward_components=names)


def test_scoring_metrics_add_the_components_found_in_the_trials(tmp_path: Path) -> None:
    task = _tasks(1)[0].model_copy(update={"metrics": [GymRewardMetric(reward_components=("declared",)), _CHECK]})
    records = [
        {NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "reward": 1.0, "reward_components": {"relaxed": 1.0}},
        {NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 1, "reward": 0.0, "reward_components": {"exact": 0.0}},
    ]
    trials = _trials(records, [task], tmp_path)

    reward, kept = gym_scoring_metrics(task, trials)
    assert isinstance(reward, GymRewardMetric)
    assert reward.reward_components == ("declared", "exact", "relaxed")
    assert kept is _CHECK


def test_scoring_metrics_leave_a_task_without_components_unchanged(tmp_path: Path) -> None:
    task = _tasks(1)[0]
    trials = _trials([{NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "reward": 1.0}], [task], tmp_path)
    assert gym_scoring_metrics(task, trials) == list(task.metrics)


def test_components_scored_natively_are_not_imported_again() -> None:
    family = {"mean": 0.5, "max": 1.0, "min": 0.0, "median": 0.5, "std": 0.5}
    agent_metrics = {f"{stat}/{metric}": value for metric in ("exact", "steps") for stat, value in family.items()}
    aggregations = {"simple_agent": {"agent_metrics": agent_metrics}}

    assert {score.name for score in aggregate_scores_from_gym(aggregations)} == {
        "runner.gym.exact",
        "runner.gym.steps",
    }
    imported = aggregate_scores_from_gym(aggregations, scored_natively=frozenset({"exact"}))
    assert {score.name for score in imported} == {"runner.gym.steps"}


def test_only_components_scored_per_trial_drop_gyms_aggregates(tmp_path: Path) -> None:
    scored, unscored = _tasks(2)
    scored = scored.model_copy(update={"metrics": [GymRewardMetric(reward_components=("declared",))]})
    unscored = unscored.model_copy(update={"metrics": [_CHECK]})
    records = [
        {NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "reward": 1.0, "reward_components": {"exact": 1.0}},
        {NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 0, "reward": 1.0, "reward_components": {"relaxed": 0.5}},
    ]
    trials = _trials(records, [scored, unscored], tmp_path)

    # The task without a Gym reward metric scores no component per trial, so Gym's aggregate is its only number.
    names = natively_scored_reward_keys([scored, unscored], trials, reward_key="reward", scoring="gym")
    assert names == {"declared", "exact"}
    family = {"mean": 0.5, "max": 1.0, "min": 0.0, "median": 0.5, "std": 0.5}
    agent_metrics = {f"{stat}/{metric}": value for metric in ("exact", "relaxed") for stat, value in family.items()}
    imported = aggregate_scores_from_gym({"simple_agent": {"agent_metrics": agent_metrics}}, scored_natively=names)
    assert {score.name for score in imported} == {"runner.gym.relaxed"}


async def test_an_evaluation_scores_components_per_trial(tmp_path: Path) -> None:
    # End to end through AgentEvaluator: tasks carry a plain GymRewardMetric, and the runner's scoring
    # hook adds the components its rollouts reported.
    tasks = _tasks(2)
    components = {0: {"exact": 1.0, "relaxed": 1.0}, 1: {"exact": 0.0, "relaxed": 1.0}}

    async def collect(examples: list[dict[str, Any]]) -> list[Any]:
        return [
            {
                NG_TASK_INDEX: example[NG_TASK_INDEX],
                NG_ROLLOUT_INDEX: example[NG_ROLLOUT_INDEX],
                "reward": components[example[NG_TASK_INDEX]]["exact"],
                "reward_components": components[example[NG_TASK_INDEX]],
                "response": f"answer-{example[NG_TASK_INDEX]}",
            }
            for example in examples
        ]

    runner = SandboxedGymAgentTaskRunner(config=SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL), collect=collect)
    result = await AgentEvaluator().run(tasks=tasks, target=runner, config=AgentEvalRunConfig(work_dir=tmp_path))

    means = {score.name: getattr(score, "mean", None) for score in result.summary.scores.scores}
    assert means["gym_reward.reward"] == 0.5
    assert means["gym_reward.exact"] == 0.5
    assert means["gym_reward.relaxed"] == 1.0
    per_trial = {(score.task_id, output.name): output.value for score in result.scores for output in score.outputs}
    assert per_trial[(tasks[0].id, "exact")] == 1.0
    assert per_trial[(tasks[1].id, "exact")] == 0.0


@pytest.mark.parametrize(
    ("failure", "reward_mean", "pass_rate"),
    [
        ({"_ng_failure_class": "skipped", "_ng_omitted": True}, 1.0, 1.0),
        ({"_ng_failure_class": "model_timeout"}, 1.0, 0.5),
        ({"_ng_failure_class": "model_timeout", "_ng_failure_counts_as_zero": True}, 0.5, 0.5),
    ],
)
async def test_pass_at_k_excludes_intentional_omissions_but_counts_failed_attempts(
    tmp_path: Path, failure: dict[str, Any], reward_mean: float, pass_rate: float
) -> None:
    async def collect(examples: list[dict[str, Any]]) -> list[Any]:
        return [
            {**examples[0], "reward": 1.0, "reward_components": {"correctness": 1.0}, "response": {"output": "answer"}},
            {**examples[1], **failure},
        ]

    runner = SandboxedGymAgentTaskRunner(
        config=SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL, num_repeats=2), collect=collect
    )
    result = await AgentEvaluator().run(tasks=_tasks(1), target=runner, config=AgentEvalRunConfig(work_dir=tmp_path))

    means = {score.name: getattr(score, "mean", None) for score in result.summary.scores.scores}
    error = result.trials[1].error
    assert error and error.type == failure["_ng_failure_class"]
    assert means["gym_reward.reward"] == reward_mean
    assert means["gym_reward.correctness"] == 1.0
    for name in ("reward", "correctness"):
        assert means[f"gym_reward.{name}.pass@1"] == pass_rate
        assert result.summary.score(f"gym_reward.{name}.pass@2").nan_count == int("_ng_omitted" in failure)
    coverage = result.summary.metric_coverage["gym_reward"]["correctness"]
    expected = (1, 0, 1) if "_ng_omitted" in failure else (1, 1, 0)
    assert (coverage.scored, coverage.failed, coverage.missing) == expected


def test_selected_reward_skips_scalar_and_incomplete_stat_family() -> None:
    metrics = {"score": 0.5, "mean/score": 0.5, "max/score": 1.0, "arena/score": 0.7}
    aggregations = {"simple_agent": {"agent_metrics": metrics}}
    imported = aggregate_scores_from_gym(aggregations, scored_natively=frozenset({"score"}))
    assert [score.name for score in imported] == ["runner.gym.arena/score"]


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("sandboxed", [False, True])
@pytest.mark.parametrize("reward_key", ["score", "reward"])
async def test_selected_reward_excludes_execution_only_replies_from_aggregates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sandboxed: bool, reward_key: str, native: bool
) -> None:
    # Gym profiles both numeric scores, but only the first reply has a reward and qualifies for scoring.
    # Without a Gym reward metric the SDK scores neither, so Gym's aggregates are the only numbers.
    rows = [
        {NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, **_SCORED},
        {NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 0, **_EXECUTION_ONLY},
    ]
    family = {"mean": 0.5, "max": 1.0, "min": 0.0, "median": 0.5, "std": math.sqrt(0.5)}
    metrics = {f"{stat}/score": value for stat, value in family.items()}
    metrics.update({"mean/reward": 0.0, "steps": 2.0})
    sidecar = tmp_path / "gym_run" / "rollouts_aggregate_metrics.json"
    payload = json.dumps([{"agent_ref": {"name": "simple_agent"}, "agent_metrics": metrics}])

    if sandboxed:

        async def collect(examples):
            sidecar.write_text(payload)
            return rows

        runner = SandboxedGymAgentTaskRunner(
            config=SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL, reward_key=reward_key), collect=collect
        )
    else:
        config = GymRuntimeConfig(
            agent="simple_agent", agent_config="cfg.yaml", resources_server="mcqa", reward_key=reward_key
        )
        runner = GymAgentTaskRunner(config=config)

        async def collect_cli(input_path, rollouts_path, work_dir, resolved_env):
            sidecar.write_text(payload)
            rollouts_path.write_text("\n".join(map(json.dumps, rows)) + "\n")

        monkeypatch.setattr(runner, "_run_two_step", collect_cli)

    tasks = _tasks() if native else _tasks(metrics=[_CHECK])
    result = await AgentEvaluator().run(tasks=tasks, target=runner, config=AgentEvalRunConfig(work_dir=tmp_path))
    if native:
        reward = result.summary.score("gym_reward.reward")
        assert (reward.headline_value, reward.count) == (1.0 if reward_key == "score" else 0.0, 1)
    imported = {s.name: s.headline_value for s in result.summary.scores.scores if s.name.startswith("runner.gym.")}
    expected = {"runner.gym.steps": 2.0}
    if reward_key == "reward" or not native:
        expected["runner.gym.score"] = 0.5
    assert imported == expected
    assert sidecar.read_text() == payload


@pytest.mark.parametrize(
    ("gym_metric", "first_reply", "second_reply", "suppressed"),
    [
        pytest.param((True, True), _SCORED, _SCORED, True, id="every-task-scores-natively"),
        pytest.param((False, False), _SCORED, _SCORED, False, id="string-check-only"),
        pytest.param((True, False), _SCORED, _SCORED, False, id="mixed-eligible-contributors"),
        pytest.param((True, False), _SCORED, _EXECUTION_ONLY, True, id="mixed-execution-only-contributor"),
        pytest.param(
            (True, False),
            {**_SCORED, "reward_components": {"score": 0.7}},
            _SCORED,
            False,
            id="component-shares-the-reward-name",
        ),
    ],
)
def test_custom_reward_aggregate_is_skipped_only_when_every_contributor_scores_it(
    tmp_path: Path,
    gym_metric: tuple[bool, bool],
    first_reply: dict[str, Any],
    second_reply: dict[str, Any],
    suppressed: bool,
) -> None:
    tasks = [
        task.model_copy(update={"metrics": [GymRewardMetric() if native else _CHECK]})
        for task, native in zip(_tasks(2), gym_metric, strict=True)
    ]
    records = [
        {NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, **first_reply},
        {NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 0, **second_reply},
    ]
    trials = _trials(records, tasks, tmp_path, reward_key="score")

    names = natively_scored_reward_keys(tasks, trials, reward_key="score", scoring="gym")
    assert ("score" in names) is suppressed
    # A standalone mean, not a full stat family, so the kept aggregate is imported as a scalar.
    imported = aggregate_scores_from_gym(
        {"simple_agent": {"agent_metrics": {"mean/score": 0.5}}}, scored_natively=names
    )
    assert [score.name for score in imported] == ([] if suppressed else ["runner.gym.mean/score"])


@pytest.mark.parametrize("first_answer", ["Paris", " "])
async def test_external_scoring_reports_no_gym_reward_scores(tmp_path: Path, first_answer: str) -> None:
    # The SDK returns trial errors even when neither answer can be captured.
    tasks = _tasks(2)
    answers = {0: first_answer, 1: ""}

    async def collect(examples: list[dict[str, Any]]) -> list[Any]:
        return [
            {
                NG_TASK_INDEX: example[NG_TASK_INDEX],
                NG_ROLLOUT_INDEX: example[NG_ROLLOUT_INDEX],
                "reward": 0.0,
                "mask_sample": True,
                "response": answers[example[NG_TASK_INDEX]],
            }
            for example in examples
        ]

    config = SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL, scoring="external")
    runner = SandboxedGymAgentTaskRunner(config=config, collect=collect)
    result = await AgentEvaluator().run(tasks=tasks, target=runner, config=AgentEvalRunConfig(work_dir=tmp_path))

    errors = {trial.task_id: trial.error.type if trial.error else None for trial in result.trials}
    assert errors == {tasks[0].id: None if first_answer.strip() else "empty_capture", tasks[1].id: "empty_capture"}
    assert not [score.name for score in result.summary.scores.scores if score.name.startswith("gym_reward")]
    assert not result.scores


async def test_external_scoring_rejects_a_view_on_the_gym_reward_before_any_rollout(tmp_path: Path) -> None:
    from nhx_evals_sdk.agent_eval.tasks import SemanticView, ViewSignal
    from nhx_evals_sdk.metrics.utils import metric_type_name

    reward = next(metric for metric in _tasks(1)[0].metrics if isinstance(metric, GymRewardMetric))
    signal = ViewSignal(metric=metric_type_name(reward), output=reward.output_spec()[0].name)
    task = _tasks(1)[0].model_copy(update={"views": {"quality": SemanticView(reducer="mean", signals=[signal])}})

    async def collect(examples: list[dict[str, Any]]) -> list[Any]:
        raise AssertionError("no rollout should start")

    runner = SandboxedGymAgentTaskRunner(
        config=SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL, scoring="external"), collect=collect
    )
    with pytest.raises(ValueError, match="view 'quality' reads the Gym reward"):
        await runner.run_tasks([task], AgentEvalRunConfig(work_dir=tmp_path))
