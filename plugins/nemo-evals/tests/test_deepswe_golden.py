# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Scoring fields captured from a model-free DeepSWE rollout."""

import json
from pathlib import Path

import pytest
from nemo_evals.jobs.run_outcome import RunOutcome, agent_eval_outcome
from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric, discover_gym_tasks
from nhx_evals_sdk.agent_eval.runtimes.gym.results import trials_from_rollouts
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig


@pytest.mark.asyncio
async def test_real_golden_verifier_reward_and_empty_agent_control(tmp_path):
    record = json.loads((Path(__file__).parent / "fixtures/deepswe_golden.json").read_bytes())
    dataset = tmp_path / "public.jsonl"
    dataset.write_text(json.dumps({"responses_create_params": {"input": "instruction"}}) + "\n")
    tasks = discover_gym_tasks(dataset, metrics=[GymRewardMetric()])
    path = tmp_path / "rollouts.jsonl"

    def parse():
        path.write_text(json.dumps(record) + "\n")
        return trials_from_rollouts(path, tasks, {0: tasks[0].id}, run_id="golden")

    trials = parse()
    assert trials[0].status == "completed" and trials[0].metadata["reward"] == 1
    result = await AgentEvaluator().run(
        tasks=tasks, trials=trials, config=AgentEvalRunConfig(run_id="golden", work_dir=tmp_path)
    )
    assert result.scores[0].outputs[0].value == 1
    assert agent_eval_outcome(result) == RunOutcome(unit="trials", total=1, errored=0, scored=1)
    record["response"]["usage"] = {"input_tokens": 0, "output_tokens": 0}
    with pytest.raises(RuntimeError, match="No agent ran"):
        parse()
