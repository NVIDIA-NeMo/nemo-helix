# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Cross-check both Evals placements using the separate Gym venv from the runner guide."""

import copy
import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from nemo_evals.jobs.agent_spec import GymAgentSource, GymRunnerTarget
from nemo_evals.jobs.gym_sandbox import gym_global_config
from nemo_evals.jobs.trial_counter import GymTrialCounter
from nemo_evals.taskset_runs.trials import TRIAL_COUNTS_STATUS_KEY
from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRuntimeConfig, discover_gym_tasks
from nhx_evals_sdk.agent_eval.runtimes.gym.config import selection_args
from nhx_evals_sdk.agent_eval.runtimes.gym.records import read_jsonl
from nhx_evals_sdk.agent_eval.runtimes.gym.results import trials_from_rollouts
from nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed import SandboxedGymAgentTaskRunner, SandboxedGymRuntimeConfig
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrialStatus

pytestmark = [pytest.mark.integration, pytest.mark.slow]
ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(scope="module")
def gym():
    executable = shutil.which("gym")
    if not executable:
        pytest.skip("Install the pinned Gym CLI in a dedicated venv")
    cli = Path(executable)
    lock = tomllib.loads((ROOT / "docker/locks/nhx-gym-host/pyproject.toml").read_text())
    pin = lock["tool"]["uv"]["sources"]["nemo-gym"]["rev"]
    provenance = subprocess.check_output(
        [
            cli.with_name("python"),
            "-c",
            "import importlib.metadata as m; print(m.distribution('nemo-gym').read_text('direct_url.json'))",
        ],
        text=True,
        timeout=15,
    )
    assert json.loads(provenance)["vcs_info"]["commit_id"] == pin
    return cli


_RESOLVE = """
import json
import sys

from nemo_gym.global_config import GlobalConfigDictParserConfig, get_global_config_dict
from omegaconf import DictConfig, OmegaConf

config = GlobalConfigDictParserConfig(
    initial_global_config_dict=DictConfig(json.load(sys.stdin)),
    skip_load_from_cli=True,
    skip_load_from_dotenv=True,
)
resolved = get_global_config_dict(config)
with open("resolved.json", "w") as out:
    json.dump(OmegaConf.to_container(resolved, resolve=True), out)
"""


def _resolve_placements(gym, tmp_path, config, target):
    sandbox = gym_global_config(target)
    args = [arg for arg in selection_args(config, tmp_path) if "=" in arg]
    env = {**os.environ, "DIRECT_API_KEY": "test-key", "POLICY_API_KEY": "policy-key"}
    cli = yaml.safe_load(
        subprocess.check_output(
            [gym, "env", "resolve", *(f"--config={path}" for path in sandbox["config_paths"]), *args],
            cwd=tmp_path,
            env=env,
            text=True,
            timeout=120,
        )
    )
    subprocess.run(
        [gym.with_name("python"), "-c", _RESOLVE],
        cwd=tmp_path,
        env=env,
        input=json.dumps(sandbox),
        text=True,
        check=True,
        timeout=120,
    )
    host = json.loads((tmp_path / "resolved.json").read_text())
    return cli, host


def test_bundled_mcqa_routes_the_selected_agent_to_the_custom_grader(gym, tmp_path):
    path = "resources_servers/mcqa/configs/mcqa.yaml"
    grader = {"type": "resources_servers", "name": "custom_grader"}
    params = {
        "policy_model_name": "policy",
        "policy_api_key": "stub",
        "policy_base_url": "http://localhost/v1",
        "custom_grader": {
            "resources_servers": {"mcqa": {"entrypoint": "app.py", "domain": "knowledge", "verified": False}}
        },
        "mcqa_environment_server": {"environment_servers": {"single_agent_turn_legacy": {"resources_server": grader}}},
    }
    config = GymRuntimeConfig(
        agent="mcqa_simple_agent",
        agent_config=path,
        resources_server="mcqa",
        bind_resources_server=False,
        hydra_params=params,
    )
    target = GymRunnerTarget(
        source=GymAgentSource(component="simple_agent", instance="mcqa_simple_agent", config=path),
        resources_server="mcqa",
        bind_resources_server=False,
        hydra_params=params,
    )
    cli, host = _resolve_placements(gym, tmp_path, config, target)
    for resolved, agent in ((cli, config.agent), (host, target.agent_ref_name or target.agent)):
        server = resolved["mcqa_environment_server"]["environment_servers"]["single_agent_turn_legacy"]
        assert server["agent_server"]["name"] == agent
        assert server["resources_server"] == grader
        assert resolved[agent]["responses_api_agents"]["simple_agent"]["resources_server"]["name"] == "mcqa"


@pytest.mark.parametrize("mode", ["policy", "direct", "dotted"])
def test_gym_routing(gym, tmp_path, mode):
    agent = "codex_agent"
    path = "responses_api_agents/codex_agent/configs/codex_agent.yaml"
    grader = {"type": "resources_servers", "name": "custom_grader"}
    params = {
        "custom_grader": {
            "resources_servers": {"mcqa": {"entrypoint": "app.py", "domain": "knowledge", "verified": False}}
        },
        "shared": grader,
        "mcqa_environment_server": {
            "environment_servers": {
                "single_agent_turn_legacy": {
                    "resources_server": {"type": "resources_servers", "name": "${shared.name}"}
                    if mode == "policy"
                    else "${copy:shared}"
                }
            }
        },
    }
    env_secrets = {}
    if mode == "direct":
        # Exercise the guide without supplying missing policy settings from the test fixture.
        guide = (ROOT / "docs/evals/agent-eval/gym-runner.mdx").read_text()
        blocks = (block.split("```", 1)[0] for block in guide.split("```yaml\n")[1:])
        example = yaml.safe_load(next(block for block in blocks if "DIRECT_API_KEY" in block))
        env_secrets = example["env_secrets"]
        assert set(env_secrets) == {"DIRECT_API_KEY", "POLICY_API_KEY"}
        params.update(example["hydra_params"])
    else:
        params.update(
            policy_model_name="policy",
            policy_api_key="stub",
            policy_base_url="http://localhost/v1",
            openai_api_key="stub",
        )
    if mode == "dotted":
        params["codex_agent.responses_api_agents.codex_agent.model"] = "dotted"
        params[agent] = {"responses_api_agents.codex_agent.timeout": 73}
    original = copy.deepcopy(params)
    config = GymRuntimeConfig(
        agent=agent, agent_config=path, resources_server="mcqa", hydra_params=params, env_secrets=env_secrets
    )
    target = GymRunnerTarget(
        source=GymAgentSource(component=agent, config=path),
        resources_server="mcqa",
        hydra_params=params,
        env_secrets=env_secrets,
    )
    cli, host = _resolve_placements(gym, tmp_path, config, target)
    assert original == params == config.hydra_params == target.hydra_params
    for resolved in (cli, host):
        codex = resolved[agent]["responses_api_agents"][agent]
        assert codex["resources_server"]["name"] == "mcqa"
        assert (
            resolved["mcqa_environment_server"]["environment_servers"]["single_agent_turn_legacy"]["resources_server"]
            == grader
        )
        if mode == "direct":
            assert codex["model_server"] is None and codex["model"] == "my-model"
            assert codex["openai_base_url"] == "https://provider.example/v1"
            assert codex["openai_api_key"] == ("****" if resolved is cli else "test-key")
            policy = resolved["policy_model"]["responses_api_models"]["inference_provider"]
            assert policy["base_url"] == "https://policy.example/v1"
            assert policy["model"] == "policy-model"
            assert policy["api_key"] == ("****" if resolved is cli else "policy-key")
        else:
            assert codex["model_server"]["name"] == "policy_model"
            assert codex["model"] == ("dotted" if mode == "dotted" and resolved is cli else "policy")
            assert codex["timeout"] == (73 if mode == "dotted" and resolved is cli else 600)
    if mode == "dotted":
        assert host["codex_agent.responses_api_agents.codex_agent.model"] == "dotted"
        assert host["codex_agent"]["responses_api_agents.codex_agent.timeout"] == 73


async def test_live_collection_records_agree(gym, tmp_path):
    sandbox = ROOT / "packages/sandboxed_gym"
    subprocess.run(
        [gym.with_name("python"), ROOT / "docker/gym-host/smoke_rollouts.py"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": str(sandbox / "src"),
            "GYM_FIXTURES": str(sandbox / "tests/fixtures"),
            "GYM_RESULTS": str(tmp_path),
        },
        check=True,
        timeout=120,
    )
    tasks = discover_gym_tasks(tmp_path / "input.jsonl")
    host = json.loads((tmp_path / "host.json").read_text())
    cli = read_jsonl(tmp_path / "rollouts.jsonl") + read_jsonl(tmp_path / "rollouts_failures.jsonl")

    async def collect(examples):
        assert len(examples) == len(host)
        return host

    for scoring in ("gym", "external"):
        config = SandboxedGymRuntimeConfig(rollout_url="http://host", reward_key="score", scoring=scoring)
        runner = SandboxedGymAgentTaskRunner(config=config, collect=collect)
        sandbox_trials = await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path / scoring))
        cli_trials = trials_from_rollouts(
            tmp_path / "rollouts.jsonl",
            tasks,
            dict(enumerate(t.id for t in tasks)),
            run_id="test",
            reward_key="score",
            scoring=scoring,
        )

        def summary(trials):
            return {
                t.id: (
                    t.status,
                    t.error.type if t.error else None,
                    t.metadata["reward"],
                    t.metadata.get("reward_components"),
                )
                for t in trials
            }

        assert summary(cli_trials) == summary(sandbox_trials)
        assert len(cli_trials) == len(tasks)
        for trials in (cli_trials, sandbox_trials):
            errors = [trial.error.type for trial in trials if trial.error]
            assert errors.count("InvalidRolloutResult") == 11
            assert errors.count("JSONDecodeError") == 1
            assert errors.count("model_request_error") == 1
            assert errors.count("skipped") == 1
            result = await AgentEvaluator().run(tasks=tasks, trials=trials)
            rewards = [score for score in result.summary.scores.scores if score.name == "gym_reward.reward"]
            if scoring == "gym":
                # Two selected measurements and two explicit failures counted as zero.
                assert len(rewards) == 1 and rewards[0].count == 4 and rewards[0].mean == pytest.approx(0.4)
            else:
                assert not any(score.count for score in rewards)
        for records in (host, cli):
            reports = []

            async def publish(details):
                reports.append(details[TRIAL_COUNTS_STATUS_KEY])

            counter = GymTrialCounter(publish, reward_key="score", scoring=scoring)
            await counter.finished(records)
            await counter.stopped()
            report = reports[-1]
            assert report["errors"]["environment_protocol_violation"] == 12
            assert report["errors"]["model_request_error"] == 1
            assert report["rewarded"] == (2 if scoring == "gym" else 0)
        variants = [t for t in cli_trials if t.output is not None and t.output.response == {"output": "Paris"}]
        assert len(variants) == 3
        if scoring == "gym":
            assert [t.metadata["reward"] for t in variants] == [None, None, 0.8]
            assert variants[1].status == AgentEvalTrialStatus.COMPLETED and not variants[1].error
            assert variants[2].metadata["reward_components"] == {"correctness": 0.6}
        else:
            assert all(t.status == AgentEvalTrialStatus.COMPLETED and t.metadata["reward"] is None for t in variants)
