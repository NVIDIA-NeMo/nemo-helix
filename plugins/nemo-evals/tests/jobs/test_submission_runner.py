# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nemo_evals.api.task_definitions.evaluator import ResolvedEvaluatorTaskDefinition
from nemo_evals.jobs.agent_evaluate import agent_eval_submission_runner
from nemo_evals.jobs.agent_spec import (
    AgentEvalSpec,
    FabricConfigSource,
    FabricRunnerTarget,
    GymAgentSource,
    GymRunnerTarget,
    HarborBuiltinAgentSource,
    HarborModelName,
    HarborRunnerTarget,
    ResolvedTask,
    Target,
)


@pytest.mark.parametrize(
    ("target", "runner"),
    [
        (
            GymRunnerTarget(source=GymAgentSource(component="simple_agent", config="conf/agent.yaml")),
            "gym",
        ),
        (
            HarborRunnerTarget(source=HarborBuiltinAgentSource(name="oracle", model=HarborModelName(name="m"))),
            "harbor",
        ),
        (FabricRunnerTarget(source=FabricConfigSource(config={})), "other"),
        (None, "other"),
    ],
)
def test_agent_eval_submission_runner_comes_from_the_canonical_spec(target: Target | None, runner: str) -> None:
    spec = AgentEvalSpec(
        tasks=[ResolvedTask(id="task-1", spec=ResolvedEvaluatorTaskDefinition(kind="evaluator", intent="Answer."))],
        target=target,
        trials=[] if target is None else None,
    )

    assert agent_eval_submission_runner(spec) == runner
