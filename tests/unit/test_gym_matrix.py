# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regression checks for the manual Gym suite without starting Gym or a cluster."""

import csv
import json
from dataclasses import asdict

import pytest
from nhx_evals_sdk.agent_eval.results import AgentEvalSummary

from e2e.gym_matrix import compare, routes, select, validate_bundle, validate_result, write_report
from e2e.gym_matrix_image import read_case


def test_inventory():
    all_cases = select("all")
    pilot = select("pilot")
    assert len(all_cases) == 47
    assert len(pilot) == 7
    assert all(c.reward is not None and not c.skip for c in pilot)
    assert sum(not c.skip for c in select("remaining")) == 35
    assert set(c.id for c in pilot).isdisjoint(c.id for c in select("remaining"))
    assert select("arc_agi+simple_agent") == select("arc_agi")
    assert len(select("simple_agent")) == 40


@pytest.mark.parametrize("choice", ["", "unknown", "arc_agi,invalid", "xstest", "gymnasium"])
def test_invalid_selection(choice):
    with pytest.raises(ValueError):
        select(choice)


def test_duplicate(tmp_path):
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps([asdict(select("arc_agi")[0])] * 2))
    with pytest.raises(ValueError, match="Duplicate"):
        select("all", manifest)


def test_existing_and_missing_judges():
    policy = ("http://policy", "model")
    judge = ("http://judge", "grader")
    params = routes(select("frontierscience_judge")[0], policy, judge)
    assert "judge_model" not in params
    assert params["judge_base_url"] == judge[0]
    inverse = routes(select("inverse_if")[0], policy, judge)
    assert inverse["inverse_if"]["resources_servers"]["inverse_if"]["judge_model_server"]["name"] == "judge_model"
    params = routes(select("abstention")[0], policy, judge)
    assert params["genrm_model"]["responses_api_models"]["inference_provider"]["model"] == "grader"


def test_image_selects_declared_example_and_checks_verifier(tmp_path):
    case = select("format_verification")[0]
    spec = dict(**asdict(case), config=case.config)
    path = tmp_path / case.config
    path.parent.mkdir(parents=True)
    dataset = "resources_servers/format_verification/data/citation.jsonl"
    (tmp_path / dataset).parent.mkdir()
    (tmp_path / dataset).write_text('\n{"id":1}\n{"id":2}\n')
    config = {
        case.resource: {"resources_servers": {case.server: {}}},
        case.instance: {
            "responses_api_agents": {
                "simple_agent": {
                    "resources_server": {"name": case.resource},
                    "datasets": [{"type": "example", "jsonl_fpath": dataset}],
                }
            }
        },
        "env": {
            "environment_servers": {
                "single_agent_turn_legacy": {
                    "agent_server": {"name": case.instance},
                    "resources_server": {"name": case.resource},
                }
            }
        },
    }
    path.write_text(json.dumps(config))
    assert read_case(tmp_path, spec)["row"] == '{"id":1}'
    path.write_text(json.dumps(config).replace('"name": "citation_format"', '"name": "wrong"'))
    with pytest.raises(AssertionError):
        read_case(tmp_path, spec)


def summary(mean=0):
    return AgentEvalSummary.model_validate(
        dict(
            task_count=1,
            trial_count=1,
            error_count=0,
            scores={
                "scores": [
                    dict(
                        name="gym_reward.reward",
                        score_type="range",
                        count=1,
                        nan_count=0,
                        mean=mean,
                        min=mean,
                        max=mean,
                        std_dev=0,
                    )
                ]
            },
        )
    )


def trial():
    return dict(
        task_id="task",
        status="completed",
        metadata={"reward": 0},
        output={
            "metadata": {"agent_ref": {"name": "arc_agi_simple_agent"}},
            "response": {"output": [{"type": "message", "content": "No grid"}]},
        },
    )


def test_reject_empty_response_even_when_reward_is_zero():
    row = trial()
    row["output"]["response"]["output"] = [{"type": "message", "content": "   "}]
    with pytest.raises(AssertionError, match="No model response"):
        validate_result(select("arc_agi")[0], "task", row, summary())


def test_tool_requires_a_function_call():
    case = select("single_step_tool_use_with_argument_comparison")[0]
    row = trial()
    row["output"]["metadata"]["agent_ref"]["name"] = case.instance
    row["metadata"]["reward"] = 1
    with pytest.raises(AssertionError, match="Missing tool call"):
        validate_result(case, "task", row, summary(1))
    row["output"]["response"]["output"] = [{"type": "function_call", "name": "lookup"}]
    assert validate_result(case, "task", row, summary(1)) == 1


def test_legitimate_zero():
    assert validate_result(select("arc_agi")[0], "task", trial(), summary()) == 0


@pytest.mark.parametrize(
    "override",
    [
        {"status": "partial"},
        {"status": "failed"},
        {"error": {"type": "failure"}},
        {"task_id": "wrong"},
        *({"metadata": {"reward": value}} for value in (False, None, float("nan"), float("inf"), 1)),
    ],
)
def test_invalid_trial(override):
    with pytest.raises(AssertionError):
        validate_result(select("arc_agi")[0], "task", trial() | override, summary())


def test_agent_summary_and_components():
    case = select("arc_agi")[0]
    with pytest.raises(AssertionError):
        validate_result(case, "task", trial(), summary(1))
    multi = select("example_tool_call_multireward")[0]
    row = trial()
    with pytest.raises(AssertionError):
        validate_result(multi, "task", row, summary())
    row["output"]["metadata"]["agent_ref"]["name"] = multi.instance
    row["metadata"]["reward_components"] = {"format": 0}
    with pytest.raises(AssertionError):
        validate_result(multi, "task", row, summary())


def test_comparison():
    case = select("arc_agi")[0]
    base = dict(case=case.id, status="passed", input_hash="row", task_id="task", mock_hash="mock", reward=1)
    assert compare(case, base, base) == "matched"
    for key in ("case", "input_hash", "task_id", "mock_hash", "reward"):
        assert compare(case, base, base | {key: "changed"}) == f"changed {key}"
    assert compare(case, base, {"status": "failed"}) == "candidate failed"


@pytest.mark.parametrize("count", [0, 2])
def test_bundle_requires_exactly_one_trial(tmp_path, count):
    (tmp_path / "trials.jsonl").write_text((json.dumps(trial()) + "\n") * count)
    with pytest.raises(AssertionError, match="Expected one trial"):
        validate_bundle(select("arc_agi")[0], "task", tmp_path)


def test_report_distinguishes_exclusions_missing_and_changed_results(tmp_path):
    case = select("arc_agi")[0]
    for side, reward in (("baseline", 0), ("candidate", 1)):
        (tmp_path / side).mkdir()
        record = dict(case=case.id, status="passed", input_hash="row", task_id="task", mock_hash="mock", reward=reward)
        (tmp_path / side / f"{case.id}.json").write_text(json.dumps(record))
    write_report(tmp_path)
    with (tmp_path / "comparison.csv").open() as report:
        rows = {row["case"]: row for row in csv.DictReader(report)}
    assert len(rows) == 47
    assert rows[case.id]["comparison"] == "changed reward"
    assert rows["gpqa_diamond+simple_agent"]["comparison"] == "uncompared"
    assert "GPU" in rows["xstest+simple_agent"]["comparison"]
