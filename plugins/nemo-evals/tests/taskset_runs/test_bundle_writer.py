# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Merging task bundles gives the summary one run over the same tasks would."""

import json
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from nemo_evals.jobs.attempt_tasks import frozen_tasks_bytes
from nemo_evals.jobs.harbor_scoring import harbor_scoring_task
from nemo_evals.taskset_runs import bundle_writer
from nemo_evals.taskset_runs.bundle_writer import load_task_bundle, merge_task_bundles, write_taskset_bundle
from nemo_evals.taskset_runs.plan_storage import PlanDigestMismatchError, store_plan
from nemo_evals.taskset_runs.specs import AcceptedTaskOutput, TasksetBundleSpec
from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
from nhx_evals_sdk.agent_eval.persistence import read_trials
from nhx_evals_sdk.agent_eval.results import RunMetadata
from nhx_evals_sdk.agent_eval.runtimes.harbor.scoring import harbor_scoring_metrics
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial, AgentOutput, RunnerInfo, TrialMeasurements
from nhx_evals_sdk.agent_eval.usage import run_usage

REWARDS = {0: (1.0, 1.0), 1: (0.0, 1.0)}  # task index → (reward, format_ok)


@pytest.fixture(autouse=True)
def _no_usage_reads(monkeypatch):
    """Layout tests don't exercise Intake; model usage has its own tests."""
    monkeypatch.setattr(bundle_writer, "read_model_usage", AsyncMock(return_value={}))


def trial(task_id: str, index: int, n: int = 0) -> AgentEvalTrial:
    reward, format_ok = REWARDS[index]
    return AgentEvalTrial.model_validate(
        {
            "id": f"trial-{n}",
            "task_id": task_id,
            "status": "completed",
            "output": AgentOutput(output_text="done"),
            "metadata": {
                "harbor_primary_reward_key": "reward",
                "reward": reward,
                "reward_details": {"reward": reward, "format_ok": format_ok},
            },
        }
    )


def scoring_task(plan, index, trials):
    task = harbor_scoring_task(plan.spec.tasks[index].spec, reward_key="reward")
    return task.model_copy(update={"metrics": harbor_scoring_metrics(task, trials, reward_key="reward")})


@pytest.fixture
def task_bundles(harbor_plan, tmp_path):
    """What each task Job writes: its own run over one task, persisted in the Docker layout."""
    bundles = []
    for index, resolved in enumerate(harbor_plan.spec.tasks):
        trials = [trial(resolved.id, index, n) for n in range(2)]
        result = AgentEvaluator().run_sync(
            tasks=[scoring_task(harbor_plan, index, trials)],
            trials=trials,
            config=AgentEvalRunConfig(run_id=f"job-run-{index}"),
        )
        directory = tmp_path / f"task-{index}"
        result.persist(directory, write_dashboard=False)
        ref = f"default/job-fileset-{index}#results/att/agent-eval-results"
        bundles.append((directory, AcceptedTaskOutput(task_index=index, job=f"run-x-task-{index}", bundle_ref=ref)))
    return bundles


def spec_for(harbor_plan, harbor_run, accepted):
    return TasksetBundleSpec(
        run_id=harbor_run.name,
        workspace="default",
        plan_ref=harbor_run.plan_ref,
        plan_digest=harbor_run.plan_digest,
        accepted=accepted,
        started_at=harbor_run.accepted_at,
        finished_at=harbor_run.accepted_at + timedelta(minutes=5),
    )


def test_merged_summary_equals_one_run_over_all_tasks(harbor_plan, harbor_run, task_bundles):
    parts = [load_task_bundle(directory, accepted) for directory, accepted in task_bundles]
    merged = merge_task_bundles(spec_for(harbor_plan, harbor_run, [a for _, a in task_bundles]), harbor_plan, parts)

    all_trials = [t for part in parts for t in part.trials]
    single = AgentEvaluator().run_sync(
        tasks=[
            scoring_task(harbor_plan, i, [t for t in all_trials if t.task_id == r.id])
            for i, r in enumerate(harbor_plan.spec.tasks)
        ],
        trials=all_trials,
        config=AgentEvalRunConfig(run_id=harbor_run.name),
    )
    assert merged.summary.model_dump(mode="json") == single.summary.model_dump(mode="json")
    names = {score.name for score in merged.summary.scores.scores}
    assert {"harbor_reward.reward", "harbor_reward.format_ok", "harbor_reward.reward.pass@1"} <= names
    assert merged.summary.scores.score("harbor_reward.reward").mean == 0.5
    assert {score.run_id for score in merged.scores} == {harbor_run.name}
    assert all(score.id.startswith(f"{harbor_run.name}:") for score in merged.scores)


def test_task_without_a_bundle_is_listed_but_adds_no_rows(harbor_plan, harbor_run, task_bundles):
    directory, accepted = task_bundles[0]
    merged = merge_task_bundles(
        spec_for(harbor_plan, harbor_run, [accepted]), harbor_plan, [load_task_bundle(directory, accepted)]
    )
    assert [task.id for task in merged.tasks] == [t.id for t in harbor_plan.spec.tasks]
    assert merged.summary.task_count == 2 and merged.summary.trial_count == 2
    assert {score.task_id for score in merged.scores} == {harbor_plan.spec.tasks[0].id}


def test_merged_run_counts_the_tokens_of_every_task(harbor_plan, harbor_run, task_bundles):
    # Both task Jobs name their trials trial-0 and trial-1. Each of the four counts.
    target = RunnerInfo(name="harbor", config={"n_attempts": 2})
    parts = [
        replace(load_task_bundle(directory, accepted), metadata=RunMetadata(target=target))
        for directory, accepted in task_bundles
    ]
    for part in parts:
        for item in part.trials:
            item.measurements = TrialMeasurements(prompt_tokens=10, completion_tokens=1)

    def usage(count):
        accepted = [part.accepted for part in parts[:count]]
        counted = run_usage(merge_task_bundles(spec_for(harbor_plan, harbor_run, accepted), harbor_plan, parts[:count]))
        assert counted is not None
        return counted.tokens.total_tokens, counted.missing_trials, counted.complete

    assert usage(2) == (44, 0, True)
    assert usage(1) == (22, 2, False)  # the task without a bundle left none of its planned trials


@pytest.mark.parametrize(
    "patterns, count, legacy, retained",
    [
        ([], 2, False, True),
        ([], 1, False, True),
        (["*.tmp"], 2, False, True),
        (["frozen_tasks.json"], 2, False, False),
        (["frozen*.json"], 2, False, False),
        ([], 2, True, False),
    ],
)
async def test_merged_bundle_has_the_docker_layout(
    harbor_plan,
    harbor_run,
    task_bundles,
    tmp_path,
    files_client,
    files_service,
    monkeypatch,
    patterns,
    count,
    legacy,
    retained,
):
    harbor_plan.spec.result_ignore_patterns = patterns
    stored = await store_plan(files_client, harbor_plan)
    expected = frozen_tasks_bytes(harbor_plan.spec.model_dump(mode="json"))
    accepted = [a for _, a in task_bundles[:count]]
    spec = spec_for(harbor_plan, harbor_run, accepted).model_copy(
        update={
            "plan_ref": stored.ref,
            "plan_digest": stored.digest,
            "frozen_tasks_digest": None if legacy else sha256(expected).hexdigest(),
        }
    )
    parts = [load_task_bundle(directory, item) for directory, item in task_bundles[:count]]
    read = AsyncMock(side_effect=parts)
    monkeypatch.setattr(bundle_writer, "read_task_bundle", read)
    out = tmp_path / "merged"
    merged = await write_taskset_bundle(spec, out, files=files_client, intake=AsyncMock())

    assert [call.args[1] for call in read.await_args_list] == accepted
    assert [op for op, _, _ in files_service.calls if op == "download"] == ["download"]  # plan only
    artifacts = json.loads((out / "run.json").read_text())["artifacts"]
    snapshot = out / "frozen_tasks.json"
    if retained:
        assert artifacts["frozen_tasks"] == snapshot.name
        assert snapshot.read_bytes() == expected
        assert json.loads(expected)["trials"] is None
    else:
        assert not snapshot.exists() and "frozen_tasks" not in artifacts
    assert {p.name for p in out.iterdir()} >= {
        "run.json",
        "metadata.json",
        "tasks.jsonl",
        "trials.jsonl",
        "scores.jsonl",
        "summary.json",
        "report.html",
    }
    assert len(read_trials(out)) == 2 * count
    assert {s.task_id for s in merged.scores} == {t.id for t in harbor_plan.spec.tasks[:count]}
    assert merged.metadata.duration_sec == 300


async def test_snapshot_preserves_tasks_before_a_field_was_added(
    harbor_plan, harbor_run, task_bundles, tmp_path, files_client, files_service, monkeypatch
):
    # Simulate a submission before the worker's task model added metadata with a default of [].
    plan = harbor_plan.model_dump(mode="json")
    for task in plan["spec"]["tasks"]:
        del task["metadata"]
    body = json.dumps(plan).encode()
    files_service.filesets[("default", "run-plan")] = {"plan.json": body}
    expected = frozen_tasks_bytes(plan["spec"])
    directory, accepted = task_bundles[0]
    spec = spec_for(harbor_plan, harbor_run, [accepted]).model_copy(
        update={"plan_digest": sha256(body).hexdigest(), "frozen_tasks_digest": sha256(expected).hexdigest()}
    )
    monkeypatch.setattr(
        bundle_writer, "read_task_bundle", AsyncMock(return_value=load_task_bundle(directory, accepted))
    )

    out = tmp_path / "merged"
    await write_taskset_bundle(spec, out, files=files_client, intake=AsyncMock())

    assert (out / "frozen_tasks.json").read_bytes() == expected


@pytest.mark.parametrize("bad_plan", [True, False], ids=["plan", "snapshot"])
async def test_digest_mismatch_stops_before_reading_children(
    harbor_plan, harbor_run, task_bundles, tmp_path, files_client, monkeypatch, bad_plan
):
    stored = await store_plan(files_client, harbor_plan)
    spec = spec_for(harbor_plan, harbor_run, [a for _, a in task_bundles]).model_copy(
        update={
            "plan_ref": stored.ref,
            "plan_digest": "a" * 64 if bad_plan else stored.digest,
            "frozen_tasks_digest": "b" * 64,
        }
    )
    read = AsyncMock()
    monkeypatch.setattr(bundle_writer, "read_task_bundle", read)
    out = tmp_path / "merged"
    with pytest.raises(PlanDigestMismatchError if bad_plan else ValueError, match="digest mismatch"):
        await write_taskset_bundle(spec, out, files=files_client, intake=AsyncMock())
    read.assert_not_awaited()
    assert not out.exists()


def test_relative_evidence_is_linked_to_the_task_bundle(harbor_plan, task_bundles):
    directory, accepted = task_bundles[0]
    rows = (directory / "trials.jsonl").read_text().splitlines()
    row = json.loads(rows[0])
    row["evidence"] = {"descriptors": {"log": {"kind": "file", "ref": "evidence/trial-0/agent.log"}}}
    (directory / "trials.jsonl").write_text("\n".join([json.dumps(row), *rows[1:]]) + "\n")
    part = load_task_bundle(directory, accepted)
    evidence = part.trials[0].evidence
    assert evidence is not None
    ref = evidence.descriptors["log"].ref
    assert ref == f"{accepted.bundle_ref}/evidence/trial-0/agent.log"
