# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Cases and result checks for the opt-in, colocated Gym comparison."""

import csv
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nhx_evals_sdk.agent_eval.results import AgentEvalSummary
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric
from nhx_evals_sdk.ng_trajectory_otlp.convert import response_output_text

MANIFEST = Path(__file__).with_name("data") / "gym_matrix.json"


@dataclass(frozen=True)
class Case:
    server: str
    agent: str  # Historical pair ID, even if the implementation changes.
    instance: str
    resource: str
    selector: str = ""
    models: tuple[str, ...] = ()
    skip: str = ""
    pilot: bool = False
    reply: str = "Gym matrix test answer."
    judge: str = "Gym matrix judge answer."
    reward: int | None = None

    @property
    def id(self) -> str:
        return f"{self.server}+{self.agent}"

    @property
    def config(self) -> str:
        variant = self.selector.partition("/")[2] or self.server
        return f"resources_servers/{self.server}/configs/{variant}.yaml"


def select(selection: str, manifest: Path = MANIFEST) -> list[Case]:
    rows: list[dict[str, Any]] = json.loads(manifest.read_text())
    for row in rows:
        row["models"] = tuple(row.get("models", ()))
    cases = [Case(**row) for row in rows]
    if len({case.id for case in cases}) != len(cases):
        raise ValueError("Duplicate Gym pair IDs")
    wanted = {part.strip() for part in selection.split(",")}
    result = []
    matched = set()
    for case in cases:
        keys = {"all", "pilot" if case.pilot else "remaining", case.server, case.agent, case.id}
        if hits := keys & wanted:
            matched.update(hits)
            result.append(case)
    if wanted - matched:
        raise ValueError(f"Unknown Gym filters: {sorted(wanted - matched)}")
    if not any(not case.skip for case in result):
        raise ValueError(f"No runnable cases: {[case.skip for case in result]}")
    return result


def routes(case: Case, policy: tuple[str, str], judge: tuple[str, str]) -> dict[str, Any]:
    params: dict[str, Any] = dict(policy_base_url=policy[0], policy_model_name=policy[1], policy_api_key="stub")
    if case.server == "frontierscience_judge":
        # This alias already has an openai_model. Adding a second implementation is invalid.
        params.update(judge_base_url=judge[0], judge_model_name=judge[1], judge_api_key="stub")
    if case.server == "inverse_if":
        # Newer Gym defaults to judging through the policy. Keep both revisions on the judge mock.
        params["inverse_if"] = {"resources_servers": {"inverse_if": {"judge_model_server": {"name": "judge_model"}}}}
    for name in case.models:
        params[name] = {
            "responses_api_models": {
                "inference_provider": {
                    "entrypoint": "app.py",
                    "base_url": judge[0],
                    "api_key": "stub",
                    "model": judge[1],
                }
            }
        }
    return params


def validate_bundle(case: Case, task_id: str, bundle: Path) -> float:
    lines = (bundle / "trials.jsonl").read_text().splitlines()
    trials = [json.loads(line) for line in lines if line.strip()]
    assert len(trials) == 1, f"Expected one trial, got {len(trials)}"
    summary = AgentEvalSummary.model_validate_json((bundle / "summary.json").read_bytes())
    return validate_result(case, task_id, trials[0], summary)


def validate_result(case: Case, task_id: str, trial: dict[str, Any], summary: AgentEvalSummary) -> float:
    assert trial["task_id"] == task_id
    assert trial["status"] == "completed" and not trial.get("error")
    output = trial["output"]
    assert output["metadata"]["agent_ref"]["name"] == case.instance
    response = output["response"]
    if case.reply == "tool":
        assert any(item.get("type") == "function_call" and item.get("name") for item in response["output"]), (
            "Missing tool call"
        )
    else:
        answer = (response_output_text(response) or "").strip()
        assert answer, "No model response"
        if case.server == "blackjack":
            assert answer == case.reply, "Expected the stand action"
    metadata = trial["metadata"]
    reward = metadata["reward"]
    assert isinstance(reward, int | float) and not isinstance(reward, bool) and math.isfinite(reward)
    if case.reward is not None:
        assert reward == case.reward, (reward, case.reward)
    if case.server == "blackjack":
        assert reward in (-1, 0, 1)
    if case.server == "example_multi_turn_gymnasium":
        assert trial["measurements"]["completion_tokens"] >= 3, "Expected three mock responses"
    if case.server == "example_tool_call_multireward":
        assert metadata["reward_components"] == dict.fromkeys(("format", "schema_valid", "correctness"), 0)
    assert (summary.task_count, summary.trial_count, summary.error_count) == (1, 1, 0)
    metric = GymRewardMetric()
    score = summary.scores_by_name[f"{metric.type.value}.{metric.output_name}"]
    assert score.nan_count == 0 and getattr(score, "mean", None) == reward
    return reward


def compare(case: Case, baseline: dict[str, Any], candidate: dict[str, Any]) -> str:
    if baseline["status"] != "passed":
        return "baseline failed" if candidate["status"] == "passed" else "both failed"
    if candidate["status"] != "passed":
        return "candidate failed"
    for key in ("case", "input_hash", "mock_hash", "task_id"):
        if baseline[key] != candidate[key]:
            return f"changed {key}"
    if case.server != "blackjack" and baseline["reward"] != candidate["reward"]:
        return "changed reward"
    return "matched"


def write_report(base: Path) -> None:
    with (base / "comparison.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["case", "baseline", "candidate", "baseline_reward", "candidate_reward", "comparison"])
        for case in select("all"):
            records = []
            for side in ("baseline", "candidate"):
                path = base / side / f"{case.id}.json"
                records.append(json.loads(path.read_text()) if path.exists() else {"status": "missing"})
            before, after = records
            writer.writerow(
                [
                    case.id,
                    before["status"],
                    after["status"],
                    before.get("reward"),
                    after.get("reward"),
                    case.skip
                    or (
                        compare(case, before, after)
                        if "missing" not in (before["status"], after["status"])
                        else "uncompared"
                    ),
                ]
            )
