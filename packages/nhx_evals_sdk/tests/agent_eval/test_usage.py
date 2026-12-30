# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for ``usage.json``, the token counts a finished run saves beside its results.

The tokens that Harbor and Fabric report are tested with those runners.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
from nhx_evals_sdk.agent_eval.metrics import AgentPhaseSuccessMetric
from nhx_evals_sdk.agent_eval.results import AgentEvalResult, AgentEvalSummary, RunMetadata
from nhx_evals_sdk.agent_eval.runtimes.gym import discover_gym_tasks
from nhx_evals_sdk.agent_eval.runtimes.gym.config import model_call_capture_dir
from nhx_evals_sdk.agent_eval.runtimes.gym.dataset import materialize_dataset
from nhx_evals_sdk.agent_eval.runtimes.gym.records import (
    NG_ATTEMPT_INDEX,
    NG_FAILURE_CLASS,
    NG_ROLLOUT_INDEX,
    NG_TASK_INDEX,
)
from nhx_evals_sdk.agent_eval.runtimes.gym.results import capture_filename, failures_path_for, trials_from_rollouts
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig, AgentEvalTask
from nhx_evals_sdk.agent_eval.trials import RunnerInfo
from nhx_evals_sdk.agent_eval.usage import EVIDENCE_USAGE_BY_MODEL, RunUsage, run_usage
from nhx_evals_sdk.values import Agent, GenericAgent, Model, RunConfigOnline, RunConfigOnlineModel
from nhx_evals_sdk.values.evidence import EvidenceDescriptor

from packages.nhx_evals_sdk.tests.agent_eval._otlp_testkit import write_answer_trace

EXAMPLE = Path(__file__).parent / "fixtures" / "gym_mcqa_example.jsonl"
ANSWER = "text that belongs in the results only"


def _call(model: str, usage: Mapping[str, Any], *, start: float = 0.0) -> dict[str, Any]:
    """One model call as Gym records it, half a second long."""
    return {
        "started_at": 1788534870.0 + start,
        "completed_at": 1788534870.5 + start,
        "status_code": 200,
        "request": {"model": model, "input": ANSWER},
        "response": {"model": model, "output_text": ANSWER, "usage": usage},
    }


def _usage(tokens_in: int | None, tokens_out: int | None) -> dict[str, Any]:
    return {"input_tokens": tokens_in, "output_tokens": tokens_out}


def _write_rows(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _gym_result(work_dir: Path, rows: Sequence[Mapping[str, Any]], *, repeats: int = 1) -> AgentEvalResult:
    """A finished one-task Gym run, read back from the files Gym leaves behind.

    Each row is a rollout record, with the ``calls`` that Gym recorded for it. A row that names a failure class
    goes to Gym's failures file.
    """
    gym_run = work_dir / "gym_run"
    captures = model_call_capture_dir(gym_run)
    captures.mkdir(parents=True)
    tasks = discover_gym_tasks(EXAMPLE)[:1]
    index_map = materialize_dataset(tasks, gym_run / "gym_input.jsonl")
    rollouts: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for row in rows:
        record: dict[str, Any] = {NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, **row}
        calls = record.pop("calls", None)
        if calls:
            _write_rows(captures / str(capture_filename(record)), calls)
        (failures if NG_FAILURE_CLASS in record else rollouts).append(record)
    rollouts_path = gym_run / "rollouts.jsonl"
    _write_rows(rollouts_path, rollouts)
    _write_rows(failures_path_for(rollouts_path), failures)
    trials = trials_from_rollouts(rollouts_path, tasks, index_map, run_id="run", capture_dir=captures)
    return AgentEvalResult(
        run_id="run",
        tasks=list(tasks),
        trials=trials,
        scores=[],
        summary=AgentEvalSummary.from_scores([], tasks=tasks, trials=trials),
        metadata=RunMetadata(target=RunnerInfo(name="gym", config={"num_repeats": repeats})),
    )


def _saved_usage(work_dir: Path, rows: Sequence[Mapping[str, Any]], *, repeats: int = 1) -> dict[str, Any]:
    """Save the run and read its ``usage.json`` back."""
    _gym_result(work_dir, rows, repeats=repeats).persist(work_dir, write_dashboard=False)
    return json.loads((work_dir / "usage.json").read_text(encoding="utf-8"))


def test_a_gym_run_saves_the_tokens_of_every_attempt_by_model(tmp_path: Path) -> None:
    first_attempt = {
        NG_FAILURE_CLASS: "agent_run_error",
        "calls": [_call("model-a", _usage(10, 1))],
    }
    retry = {
        NG_ATTEMPT_INDEX: 1,
        "reward": 1.0,
        "response": {"output_text": ANSWER, "usage": _usage(107, 22)},
        "calls": [
            _call("model-a", {**_usage(100, 20), "input_tokens_details": {"cached_tokens": 60}}),
            _call("model-b", _usage(7, 2), start=4.0),
        ],
    }

    saved = _saved_usage(tmp_path, [first_attempt, retry])

    model_a = {
        "calls": 2,
        "calls_missing_usage": 0,
        "input_tokens": 110,
        "cached_input_tokens": 60,
        "cache_write_input_tokens": None,
        "output_tokens": 21,
        "total_tokens": 131,
    }
    model_b = {
        "calls": 1,
        "calls_missing_usage": 0,
        "input_tokens": 7,
        "cached_input_tokens": None,
        "cache_write_input_tokens": None,
        "output_tokens": 2,
        "total_tokens": 9,
    }
    assert saved["models"] == {"model-a": model_a, "model-b": model_b}
    assert saved["tokens"] == {
        "input_tokens": 117,
        "cached_input_tokens": 60,
        "cache_write_input_tokens": None,
        "output_tokens": 23,
        "total_tokens": 140,
    }
    assert (saved["run_id"], saved["version"], saved["complete"]) == ("run", 1, True)
    assert (saved["missing_trials"], saved["incomplete_trials"], saved["unattributed"]) == (0, 0, None)

    retried, failed = saved["trials"]
    assert (failed["status"], failed["tokens"]["total_tokens"], failed["runtime_sec"]) == ("failed", 11, 0.5)
    assert (retried["status"], retried["tokens"]["total_tokens"], retried["runtime_sec"]) == ("completed", 129, 4.5)
    assert retried["trial_id"] == f"{failed['trial_id']}-a1"
    # Both traces are built from the recorded calls and stored in the trial's own row.
    assert retried["trace"] == failed["trace"] == {"format": "otlp", "path": "trials.jsonl"}

    text = (tmp_path / "usage.json").read_text(encoding="utf-8")
    assert ANSWER not in text
    assert RunUsage.model_validate_json(text).tokens.total_tokens == 140
    assert json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))["artifacts"]["usage"] == "usage.json"


@pytest.mark.parametrize(
    ("called", "reported", "source", "total", "unattributed", "complete"),
    [
        pytest.param(_usage(100, 20), _usage(30, 3), "model_calls", 120, None, True, id="calls-higher"),
        pytest.param(_usage(100, 20), _usage(100, 20), "model_calls", 120, None, True, id="equal"),
        pytest.param(_usage(100, 20), None, "model_calls", 120, None, True, id="agent-reports-nothing"),
        pytest.param(_usage(100, 20), _usage(150, 20), "agent", 170, 50, True, id="agent-higher"),
        pytest.param(_usage(100, 20), _usage(150, 3), "agent", 170, 50, True, id="agent-higher-in-input-only"),
        pytest.param(None, _usage(30, 3), "agent", 33, 33, True, id="nothing-recorded"),
        pytest.param(None, _usage(None, 3), "agent", 3, 3, False, id="agent-reports-output-only"),
        pytest.param(None, None, None, None, None, False, id="no-counts"),
    ],
)
def test_a_trial_counts_its_calls_or_its_agent_s_total_whichever_is_higher(
    tmp_path: Path,
    called: dict[str, Any] | None,
    reported: dict[str, Any] | None,
    source: str | None,
    total: int | None,
    unattributed: int | None,
    complete: bool,
) -> None:
    row = {
        "reward": 1.0,
        "response": {"output_text": ANSWER, "usage": reported},
        "calls": [_call("model-a", called)] if called else [],
    }

    saved = _saved_usage(tmp_path, [row])

    (trial,) = saved["trials"]
    assert (trial["source"], trial["tokens"]["total_tokens"], trial["complete"]) == (source, total, complete)
    # The recorded calls keep their model. Only what the agent reported beyond them has none.
    assert {name: model["total_tokens"] for name, model in trial["models"].items()} == (
        {"model-a": 120} if called else {}
    )
    assert (trial["unattributed"] or {}).get("total_tokens") == unattributed
    # The run has no other trial, so its totals are the same.
    assert [saved[name] for name in ("tokens", "models", "unattributed")] == [
        trial[name] for name in ("tokens", "models", "unattributed")
    ]
    assert (saved["complete"], saved["incomplete_trials"]) == (complete, 0 if complete else 1)


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        pytest.param(
            {"tokens_in": 12, "tokens_out": 5, "cached_tokens": 4, "cache_creation_tokens": 3},
            {"input_tokens": 12, "cached_input_tokens": 4, "cache_write_input_tokens": 3, "output_tokens": 5},
            id="normalized-by-gym",
        ),
        pytest.param(
            {
                "response": {
                    "usage": {
                        "input_tokens": 5,
                        "cache_read_input_tokens": 4,
                        "cache_creation_input_tokens": 3,
                        "output_tokens": 5,
                    }
                }
            },
            {"input_tokens": 12, "cached_input_tokens": 4, "cache_write_input_tokens": 3, "output_tokens": 5},
            id="anthropic-leaves-cached-tokens-out-of-input",
        ),
        pytest.param(
            {
                "response": {
                    "usage": {
                        "prompt_tokens": 12,
                        "prompt_tokens_details": {"cached_tokens": 4, "cache_write_tokens": 3},
                        "completion_tokens": 5,
                        "completion_tokens_details": {"reasoning_tokens": 2},
                    }
                }
            },
            {"input_tokens": 12, "cached_input_tokens": 4, "cache_write_input_tokens": 3, "output_tokens": 5},
            id="chat-completions",
        ),
        pytest.param(
            {"status_code": 429, "response": {"error": "slow down"}},
            {"input_tokens": 0, "output_tokens": 0},
            id="refused-call-used-nothing",
        ),
        pytest.param(
            {"status_code": 200, "upstream_status_code": 429, "response": None},
            {"input_tokens": 0, "output_tokens": 0},
            id="refused-after-the-stream-opened",
        ),
        pytest.param({"status_code": 408, "response": None}, {"calls_missing_usage": 1}, id="timed-out"),
        pytest.param({"status_code": 500, "response": None}, {"calls_missing_usage": 1}, id="server-error"),
        pytest.param(
            {"status_code": 200, "error_category": "stream_truncated"}, {"calls_missing_usage": 1}, id="cut-off-stream"
        ),
        pytest.param(
            {"status_code": 200, "error_category": "stream_truncated", "response": {"usage": _usage(12, 1)}},
            {"input_tokens": 12, "output_tokens": 1, "calls_missing_usage": 1},
            id="cut-off-stream-with-the-counts-so-far",
        ),
        pytest.param(
            {"response": {"usage": {"output_tokens": 5}}},
            {"output_tokens": 5, "calls_missing_usage": 1},
            id="output-only",
        ),
    ],
)
def test_a_recorded_call_is_counted_in_whichever_form_gym_kept_it(
    tmp_path: Path, call: dict[str, Any], expected: dict[str, int]
) -> None:
    saved = _saved_usage(tmp_path, [{"reward": 1.0, "response": {"output_text": ANSWER}, "calls": [call]}])

    (counts,) = saved["models"].values()
    assert counts.pop("total_tokens") == (
        expected.get("input_tokens", 0) + expected.get("output_tokens", 0) if "output_tokens" in expected else None
    )
    assert counts.pop("calls") == 1
    assert {name: count for name, count in counts.items() if count is not None} == {
        "calls_missing_usage": 0,
        **expected,
    }
    assert saved["complete"] is (counts["calls_missing_usage"] == 0)


@pytest.mark.parametrize(
    ("call", "model"),
    [
        pytest.param({"model": "normalized", "response": {"model": "served"}}, "normalized", id="normalized-by-gym"),
        pytest.param({"response": {"model": "served"}, "request": {"model": "asked"}}, "served", id="answered-by"),
        pytest.param({"request": {"model": "asked"}, "model_ref": {"name": "policy_model"}}, "asked", id="asked-for"),
        pytest.param({"response": "text", "model_ref": {"name": "policy_model"}}, "policy_model", id="server-name"),
        pytest.param({}, "unknown", id="unnamed"),
    ],
)
def test_a_recorded_call_is_listed_under_the_model_that_answered(
    tmp_path: Path, call: dict[str, Any], model: str
) -> None:
    row = {"reward": 1.0, "response": {"output_text": ANSWER}, "calls": [{"status_code": 200, **call}]}

    assert list(_saved_usage(tmp_path, [row])["models"]) == [model]


def test_a_failed_call_leaves_a_trial_incomplete_even_when_its_agent_reported_more(tmp_path: Path) -> None:
    # The failed call may have used tokens, and the agent never got its counts.
    row = {
        "reward": 1.0,
        "response": {"output_text": ANSWER, "usage": _usage(150, 20)},
        "calls": [_call("model-a", _usage(100, 20)), {"status_code": 500, "request": {"model": "model-a"}}],
    }

    (trial,) = _saved_usage(tmp_path, [row])["trials"]

    assert (trial["source"], trial["tokens"]["total_tokens"], trial["complete"]) == ("agent", 170, False)


def test_calls_that_gym_also_embeds_in_the_rollout_record_are_counted_once(tmp_path: Path) -> None:
    call = _call("model-a", _usage(12, 5))
    embedded = {
        "tokens_in": 12,
        "tokens_out": 5,
        **{name: call[name] for name in ("started_at", "completed_at", "status_code")},
        "model": "model-a",
    }
    row = {
        "reward": 1.0,
        "response": {"output_text": ANSWER},
        "ng_model_call_capture": {"calls": [embedded]},
        "calls": [call],
    }

    saved = _saved_usage(tmp_path, [row])

    assert (saved["models"]["model-a"]["calls"], saved["tokens"]["total_tokens"]) == (1, 17)
    assert saved["trials"][0]["runtime_sec"] == 0.5


@pytest.mark.parametrize(
    ("gap", "complete"),
    [
        pytest.param("model_call_capture_pending", False, id="a-call-is-missing"),
        pytest.param("trajectory_projection_failed", True, id="nothing-about-the-calls"),
    ],
)
def test_a_call_that_gym_knows_it_missed_leaves_the_trial_incomplete(tmp_path: Path, gap: str, complete: bool) -> None:
    calls = [{"tokens_in": 12, "tokens_out": 5, "model": "model-a"}]
    row = {
        "reward": 1.0,
        "response": {"output_text": ANSWER},
        "ng_model_call_capture": {"calls": calls, "gaps": [{"code": gap}]},
    }

    saved = _saved_usage(tmp_path, [row])

    assert (saved["tokens"]["total_tokens"], saved["complete"]) == (17, complete)


def test_an_attempt_that_gym_recorded_twice_is_counted_once(tmp_path: Path) -> None:
    # Gym can write an attempt to its rollouts and to its failures. Both records then share one list of calls.
    calls = [_call("model-a", _usage(12, 5))]
    rows = [
        {"reward": 1.0, "response": {"output_text": ANSWER}, "calls": calls},
        {NG_FAILURE_CLASS: "agent_run_error"},
    ]

    saved = _saved_usage(tmp_path, rows)

    assert [trial["status"] for trial in saved["trials"]] == ["completed"]
    assert saved["tokens"]["total_tokens"] == 17


def test_a_planned_rollout_without_a_trial_leaves_the_run_incomplete(tmp_path: Path) -> None:
    # Two repeats were planned. The first failed and was retried, and the second left nothing behind.
    calls = [_call("model-a", _usage(10, 1))]
    rows = [
        {NG_FAILURE_CLASS: "agent_run_error", "calls": calls},
        {NG_ATTEMPT_INDEX: 1, "reward": 1.0, "response": {"output_text": ANSWER}, "calls": calls},
    ]

    saved = _saved_usage(tmp_path, rows, repeats=2)

    assert (saved["complete"], saved["missing_trials"], saved["incomplete_trials"]) == (False, 1, 0)
    assert saved["tokens"]["total_tokens"] == 22


def test_a_trace_kept_in_a_file_is_linked_by_its_path_in_the_bundle(tmp_path: Path) -> None:
    trace = write_answer_trace(tmp_path / "gym_run", ANSWER)
    row = {
        "reward": 1.0,
        "response": {"output_text": ANSWER},
        "fabric_result": {"artifacts": {"artifacts": [{"name": "trace", "kind": "otlp", "path": str(trace)}]}},
        "calls": [_call("model-a", _usage(12, 5))],
    }

    (trial,) = _saved_usage(tmp_path, [row])["trials"]

    assert trial["trace"] == {"format": "otlp", "path": trace.relative_to(tmp_path).as_posix()}
    assert trial["tokens"]["total_tokens"] == 17


def test_a_run_whose_tokens_cannot_be_counted_is_still_saved(tmp_path: Path) -> None:
    result = _gym_result(tmp_path, [{"reward": 1.0, "response": {"output_text": ANSWER}}])
    evidence = result.trials[0].evidence
    assert evidence is not None
    evidence.descriptors[EVIDENCE_USAGE_BY_MODEL] = EvidenceDescriptor(kind="usage", format="json", data="odd")

    result.persist(tmp_path, write_dashboard=False)

    artifacts = json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))["artifacts"]
    assert "trials" in artifacts and "usage" not in artifacts
    assert not (tmp_path / "usage.json").exists()


async def _live_usage(
    work_dir: Path, target: Model | Agent, replies: Sequence[Mapping[str, Any] | None]
) -> dict[str, Any]:
    """Run one task for each reply, save the run and read its ``usage.json`` back. No reply is a failed request."""

    async def reply(target: Model | Agent, request: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
        index = next(index for index in range(len(replies)) if f"Task {index}." in json.dumps(request))
        if (given := replies[index]) is None:
            raise RuntimeError("no reply")
        return {"choices": [{"message": {"role": "assistant", "content": ANSWER}}], **given}

    return await _live_usage_from(AgentEvaluator(inference_fn=reply), work_dir, target, tasks=len(replies))


async def _live_usage_from(
    evaluator: AgentEvaluator, work_dir: Path, target: Model | Agent, *, tasks: int
) -> dict[str, Any]:
    params = RunConfigOnlineModel if isinstance(target, Model) else RunConfigOnline
    result = await evaluator.run(
        tasks=[
            AgentEvalTask(
                id=f"task-{index}",
                intent="Answer.",
                inputs={"instruction": f"Task {index}."},
                metrics=[AgentPhaseSuccessMetric()],
            )
            for index in range(tasks)
        ],
        target=target,
        config=AgentEvalRunConfig(params=params(ignore_request_failure=True, allow_reasoning_fallback=False)),
    )
    result.persist(work_dir, write_dashboard=False)
    text = (work_dir / "usage.json").read_text(encoding="utf-8")
    assert ANSWER not in text
    return json.loads(text)


@pytest.mark.asyncio
async def test_a_plain_model_is_counted_as_one_call_for_each_task(tmp_path: Path) -> None:
    answered = {"usage": {"prompt_tokens": 10, "prompt_tokens_details": {"cached_tokens": 4}, "completion_tokens": 2}}
    named = {**answered, "model": "served"}
    # This reply has no answer, so its trial fails. The call still used tokens.
    rejected = {**named, "choices": [{"message": {"content": None, "reasoning_content": ANSWER}}]}
    model = Model(name="asked", url="https://model.test/v1/chat/completions")

    saved = await _live_usage(tmp_path, model, [named, answered, rejected, None])

    # A call is listed under the model that answered, or the one that was asked when the reply names none.
    counts = {"input_tokens": 10, "cached_input_tokens": 4, "cache_write_input_tokens": None, "output_tokens": 2}
    twice = {"input_tokens": 20, "cached_input_tokens": 8, "cache_write_input_tokens": None, "output_tokens": 4}
    assert saved["models"] == {
        "served": {**twice, "total_tokens": 24, "calls": 2, "calls_missing_usage": 0},
        "asked": {**counts, "total_tokens": 12, "calls": 2, "calls_missing_usage": 1},
    }
    assert (saved["tokens"]["total_tokens"], saved["unattributed"]) == (36, None)
    assert [(trial["status"], trial["source"], trial["complete"]) for trial in saved["trials"]] == [
        ("completed", "model_calls", True),
        ("completed", "model_calls", True),
        ("failed", "model_calls", True),
        ("failed", "model_calls", False),
    ]
    assert (saved["complete"], saved["incomplete_trials"], saved["missing_trials"]) == (False, 1, 0)
    assert all(trial["runtime_sec"] is not None and trial["trace"] is None for trial in saved["trials"])


@pytest.mark.asyncio
async def test_a_deployed_agent_is_counted_by_what_its_reply_reports(tmp_path: Path) -> None:
    agent = GenericAgent(
        name="agent", url="https://agent.test", body={"input": "{{ instruction }}"}, response_path="$.answer"
    )
    # The agent can call any number of models, so the one in its reply isn't taken for all of its tokens.
    full = {"model": "model-a", "usage": _usage(30, 3), "trajectory": [{"tool": "search", "output": ANSWER}]}

    saved = await _live_usage(tmp_path, agent, [full, {}])

    assert saved["models"] == {}
    assert (
        saved["tokens"]
        == saved["unattributed"]
        == {
            "input_tokens": 30,
            "cached_input_tokens": None,
            "cache_write_input_tokens": None,
            "output_tokens": 3,
            "total_tokens": 33,
        }
    )
    assert [(trial["source"], trial["complete"], trial["trace"]) for trial in saved["trials"]] == [
        ("agent", True, {"format": "json", "path": "trials.jsonl"}),
        (None, False, None),
    ]
    assert (saved["complete"], saved["incomplete_trials"]) == (False, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ending", "total", "complete"),
    [
        pytest.param({"usage": {"prompt_tokens": 30, "completion_tokens": 3}}, 33, True, id="whole"),
        pytest.param({"error": "overloaded"}, 31, False, id="error"),
        pytest.param(httpx.ReadError("dropped"), 31, False, id="lost-connection"),
    ],
)
async def test_a_streamed_reply_that_breaks_off_leaves_the_trial_incomplete(
    tmp_path: Path, ending: dict[str, Any] | Exception, total: int, complete: bool
) -> None:
    async def stream() -> AsyncIterator[bytes]:
        so_far = {"answer": ANSWER, "usage": {"prompt_tokens": 30, "completion_tokens": 1}}
        yield f"data: {json.dumps(so_far)}\n".encode()
        if isinstance(ending, Exception):
            raise ending
        yield f"data: {json.dumps(ending)}\n".encode()

    agent = GenericAgent(
        name="agent",
        url="https://agent.test",
        body={"input": "{{ instruction }}"},
        response_path="$.answer",
        stream=True,
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=stream()))
    async with httpx.AsyncClient(transport=transport) as client:
        saved = await _live_usage_from(AgentEvaluator(client=client), tmp_path, agent, tasks=1)

    (trial,) = saved["trials"]
    assert (trial["tokens"]["total_tokens"], trial["source"], trial["complete"]) == (total, "agent", complete)
    assert saved["complete"] is complete


@pytest.mark.parametrize(
    "target",
    [
        pytest.param(None, id="unknown"),
        pytest.param(RunnerInfo(name="imported", kind="imported"), id="saved-trials-scored-again"),
    ],
)
def test_a_run_that_did_not_produce_its_trials_has_no_usage_file(tmp_path: Path, target: RunnerInfo | None) -> None:
    result = _gym_result(tmp_path, [{"reward": 1.0, "response": {"output_text": ANSWER, "usage": _usage(30, 3)}}])
    result.metadata.target = target

    assert run_usage(result) is None
    result.persist(tmp_path, write_dashboard=False)
    assert not (tmp_path / "usage.json").exists()
    assert "usage" not in json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))["artifacts"]
