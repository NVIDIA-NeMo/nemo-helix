# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for adapting a dataset-driven eval result into the publisher's shape."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

import pytest
from nemo_evals.intake.mapping import (
    atif_steps_from_trial,
    score_to_evaluator_results,
    trial_instruction,
    trial_to_atif_ingest,
)
from nemo_evals.intake.row_adapter import RowIdentityError, row_result_to_agent_eval_result
from nhx_evals_sdk.agent_eval.scores import AgentEvalScoreStatus
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrialStatus, TrialError
from nhx_evals_sdk.metrics.protocol import MetricOutput
from nhx_evals_sdk.values.evidence import CandidateEvidence, EvidenceDescriptor
from nhx_evals_sdk.values.multi_metric_results import BenchmarkEvaluationResult
from nhx_evals_sdk.values.protocol import MetricDiagnostic
from nhx_evals_sdk.values.results import AggregatedMetricResult, EvaluationResult, RowScore

RUN_ID = "job-1"
STARTED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _row(
    *,
    row_index: int | None = 0,
    item: dict[str, Any] | None = None,
    sample: dict[str, Any] | None = None,
    metrics: dict[str, list[MetricOutput]] | None = None,
    metric_errors: dict[str, str] | None = None,
    metric_diagnostics: dict[str, list[Any]] | None = None,
    requests: list[dict[str, Any]] | None = None,
    generation_request_count: int | None = None,
) -> RowScore:
    return RowScore(
        row_index=row_index,
        item=item if item is not None else {"question": "2+2?"},
        sample=sample if sample is not None else {"output_text": "4", "response": {"choices": []}},
        metrics=metrics if metrics is not None else {"exact_match": [MetricOutput(name="score", value=1.0)]},
        requests=requests if requests is not None else [],
        generation_request_count=generation_request_count,
        metric_errors=metric_errors,
        metric_diagnostics=metric_diagnostics,
    )


def _result(rows: list[RowScore]) -> EvaluationResult:
    return EvaluationResult(row_scores=rows, aggregate_scores=AggregatedMetricResult(scores=[]))


def _adapt(rows: list[RowScore], **kwargs: Any) -> Any:
    return row_result_to_agent_eval_result(_result(rows), run_id=RUN_ID, started_at=STARTED_AT, **kwargs)


# --- shape ------------------------------------------------------------------


def test_row_becomes_a_trial_carrying_its_sample() -> None:
    result = _adapt([_row()])

    assert result.run_id == RUN_ID
    assert result.metadata.started_at == STARTED_AT
    assert len(result.trials) == 1
    trial = result.trials[0]
    assert trial.status == AgentEvalTrialStatus.COMPLETED
    assert trial.output is not None
    assert trial.output.output_text == "4"
    assert trial.output.response == {"choices": []}


def test_each_metric_key_becomes_its_own_score() -> None:
    result = _adapt(
        [
            _row(
                metrics={
                    "exact_match": [MetricOutput(name="score", value=1.0)],
                    "judge": [MetricOutput(name="verdict", value="correct")],
                }
            )
        ]
    )

    assert {score.metric_type for score in result.scores} == {"exact_match", "judge"}
    assert all(score.trial_id == result.trials[0].id for score in result.scores)
    assert all(score.run_id == RUN_ID for score in result.scores)
    # Score ids must be distinct or Intake would collapse them onto one row.
    assert len({score.id for score in result.scores}) == 2


def test_aggregate_scores_carry_into_the_summary() -> None:
    aggregates = AggregatedMetricResult(scores=[])
    result = row_result_to_agent_eval_result(
        EvaluationResult(row_scores=[_row()], aggregate_scores=aggregates),
        run_id=RUN_ID,
        started_at=STARTED_AT,
    )
    assert result.summary.scores == aggregates


def test_benchmark_result_rows_are_not_published_once_per_metric() -> None:
    # BenchmarkEvaluationResult repeats every row under per_metric; only the top-level list counts.
    row = _row()
    single = _result([row])
    result = row_result_to_agent_eval_result(
        BenchmarkEvaluationResult(
            row_scores=[row],
            aggregate_scores=AggregatedMetricResult(scores=[]),
            per_metric={"exact_match": single, "judge": single},
        ),
        run_id=RUN_ID,
        started_at=STARTED_AT,
    )
    assert len(result.trials) == 1


# --- identity ---------------------------------------------------------------


def test_identity_defaults_to_a_content_hash() -> None:
    result = _adapt([_row(item={"qid": "a"}), _row(item={"qid": "b"})])
    ids = [trial.task_id for trial in result.trials]
    assert ids[0] != ids[1]
    assert all(len(i) == 64 for i in ids)


def test_identity_ignores_row_position() -> None:
    # The whole point of hashing: a reordered or renumbered dataset keeps its ids.
    first = _adapt([_row(row_index=0, item={"qid": "a"}), _row(row_index=1, item={"qid": "b"})])
    reordered = _adapt([_row(row_index=7, item={"qid": "b"}), _row(row_index=9, item={"qid": "a"})])
    assert {t.task_id for t in first.trials} == {t.task_id for t in reordered.trials}


def test_identity_ignores_field_mapping_aliases() -> None:
    # `field_mapping` copies columns into canonical keys on `item`; hashing them would churn ids
    # whenever only the mapping changed.
    bare = _adapt([_row(item={"question": "2+2?"})])
    mapped = _adapt([_row(item={"question": "2+2?", "input": "2+2?", "reference": "4"})])
    assert bare.trials[0].task_id == mapped.trials[0].task_id


def test_changed_content_becomes_a_new_test_case() -> None:
    before = _adapt([_row(item={"question": "2+2?"})])
    after = _adapt([_row(item={"question": "3+3?"})])
    assert before.trials[0].task_id != after.trials[0].task_id


def test_test_case_id_field_overrides_the_hash() -> None:
    result = _adapt(
        [_row(item={"qid": "q-42"}), _row(row_index=1, item={"qid": "q-7"})],
        test_case_id_field="qid",
    )
    assert [trial.id for trial in result.trials] == ["q-42", "q-7"]


def test_non_string_id_column_is_coerced() -> None:
    result = _adapt([_row(item={"qid": 42})], test_case_id_field="qid")
    assert result.trials[0].id == "42"


def test_duplicate_id_column_values_are_rejected() -> None:
    # A named column that repeats is a misconfiguration: the submitter said it identifies rows.
    with pytest.raises(RowIdentityError, match="share test case id 'q-1'"):
        _adapt([_row(item={"qid": "q-1"}), _row(row_index=1, item={"qid": "q-1"})], test_case_id_field="qid")


@pytest.mark.parametrize("blank", ["", "  "])
def test_blank_id_column_values_are_rejected(blank: str) -> None:
    with pytest.raises(RowIdentityError, match="blank 'qid'"):
        _adapt([_row(item={"qid": blank})], test_case_id_field="qid")


def test_identical_rows_are_trials_of_one_test_case() -> None:
    # Repeated rows are the same test case evaluated twice, which the model already expresses as
    # N trials per task. Distinct trial ids keep their sessions apart; the shared task_id groups them.
    result = _adapt([_row(item={"qid": "a"}), _row(row_index=1, item={"qid": "a"})])
    task_ids = [trial.task_id for trial in result.trials]
    trial_ids = [trial.id for trial in result.trials]
    assert task_ids[0] == task_ids[1]
    assert trial_ids[0] != trial_ids[1]
    assert trial_ids[1] == f"{task_ids[0]}#2"
    assert [score.trial_id for score in result.scores] == trial_ids
    assert len({score.id for score in result.scores}) == 2


def test_missing_id_column_raises_instead_of_falling_back() -> None:
    # Falling back to the hash would silently ignore an explicit request and give no indication why
    # the expected ids never appeared.
    with pytest.raises(RowIdentityError, match="no 'qid' column"):
        _adapt([_row(item={"question": "2+2?"})], test_case_id_field="qid")


# --- failures ---------------------------------------------------------------


def test_inference_failure_becomes_a_failed_trial() -> None:
    result = _adapt([_row(sample={"output_text": None, "response": {}, "inference_error": "boom"})])
    assert result.trials[0].status == AgentEvalTrialStatus.FAILED
    assert result.trials[0].output is None
    assert result.trials[0].error == TrialError(type="InferenceError", message="boom")


def test_empty_sample_becomes_a_failed_trial() -> None:
    # The generation path omits `output_text`/`response` entirely when falsy, so a row that produced
    # nothing carries neither key.
    result = _adapt([_row(sample={})])
    assert result.trials[0].status == AgentEvalTrialStatus.FAILED
    assert result.trials[0].output is None
    assert result.trials[0].error is not None
    assert result.trials[0].error.type == "EmptyOutput"


@pytest.mark.parametrize("response", [False, 0, [], {}])
def test_falsy_response_is_still_an_output(response: object) -> None:
    # `AgentOutput.response` is any JSON value, so a falsy one is data, not absence — publishing it
    # as a failed trial would drop a completed row's output.
    result = _adapt([_row(sample={"output_text": None, "response": response})])
    assert result.trials[0].status == AgentEvalTrialStatus.COMPLETED
    assert result.trials[0].output is not None
    assert result.trials[0].output.response == response
    assert result.trials[0].error is None


def test_metric_error_becomes_a_failed_score_reporting_why() -> None:
    result = _adapt([_row(metric_errors={"exact_match": "judge timed out"})])
    score = result.scores[0]
    assert score.status == AgentEvalScoreStatus.FAILED
    # Publish surfaces diagnostics[0].message as the row comment, so the error must lead.
    assert score.diagnostics[0].message == "judge timed out"


def test_sparse_metric_keeps_rejected_secondary_diagnostic_off_primary_intake_row() -> None:
    result = _adapt(
        [
            _row(
                metrics={"harbor_reward": [MetricOutput(name="reward", value=1.0)]},
                metric_diagnostics={
                    "harbor_reward": [
                        MetricDiagnostic(
                            message="optional reward 'format_ok' was omitted: boolean",
                            details={"output": "format_ok", "reason": "boolean"},
                        )
                    ]
                },
            )
        ]
    )
    score = result.scores[0]

    assert score.diagnostics[0].details == {"output": "format_ok", "reason": "boolean"}
    rows, skipped = score_to_evaluator_results(score, session_id="session-1", span_id="span-1")

    assert skipped == []
    assert rows == [
        {
            "session_id": "session-1",
            "span_id": "span-1",
            "name": "harbor_reward.reward",
            "data_type": "NUMERIC",
            "value": 1.0,
        }
    ]


def test_a_metric_error_does_not_fail_the_trial_itself() -> None:
    # The agent answered; only scoring failed. The trajectory is still worth publishing.
    result = _adapt([_row(metric_errors={"exact_match": "judge timed out"})])
    assert result.trials[0].status == AgentEvalTrialStatus.COMPLETED


# --- token usage ------------------------------------------------------------


def _usage_measurements(usage: object) -> dict[str, Any]:
    trial = _adapt([_row(sample={"output_text": "4", "response": {"usage": usage}})]).trials[0]
    assert trial.metadata == {}
    return trial.measurements.model_dump(exclude_none=True)


def test_openai_usage_becomes_trial_token_measurements() -> None:
    # OpenAI prompt usage already includes cached tokens; the typed model derives total_tokens.
    measurements = _usage_measurements(
        {
            "prompt_tokens": 22635,
            "completion_tokens": 2949,
            "total_tokens": 25584,
            "prompt_tokens_details": {"cached_tokens": 1200},
        }
    )
    assert measurements == {
        "prompt_tokens": 22635,
        "completion_tokens": 2949,
        "total_tokens": 25584,
        "cache_read_tokens": 1200,
    }


def test_anthropic_usage_is_read_under_its_own_key_names() -> None:
    # A GenericAgent can target any endpoint, so an Anthropic-shaped block must not be dropped whole.
    measurements = _usage_measurements(
        {
            "input_tokens": 358,
            "output_tokens": 19324,
            "cache_read_input_tokens": 3984621,
            "cache_creation_input_tokens": 512,
        }
    )
    assert measurements == {
        "prompt_tokens": 3985491,
        "completion_tokens": 19324,
        "total_tokens": 4004815,
        "cache_read_tokens": 3984621,
        "cache_creation_tokens": 512,
    }


def test_openai_keys_win_when_a_response_carries_both_schemas() -> None:
    measurements = _usage_measurements({"prompt_tokens": 10, "input_tokens": 999, "completion_tokens": 20})
    assert measurements["prompt_tokens"] == 10


@pytest.mark.parametrize("usage", [None, {}, "1000", {"prompt_tokens": None}, {"prompt_tokens": "22635"}])
def test_unusable_usage_records_no_tokens(usage: object) -> None:
    # A missing count must stay missing rather than land as a wrong number.
    assert _usage_measurements(usage) == {}


def test_zero_counts_are_recorded_rather_than_dropped() -> None:
    # NAT reports prompt_tokens=0; 0 is a reported measurement and must survive a truthiness filter.
    assert _usage_measurements({"prompt_tokens": 0, "completion_tokens": 38}) == {
        "prompt_tokens": 0,
        "completion_tokens": 38,
        "total_tokens": 38,
    }


def test_booleans_are_not_counted_as_token_counts() -> None:
    assert _usage_measurements({"prompt_tokens": True, "completion_tokens": 38}) == {"completion_tokens": 38}


def test_negative_counts_are_rejected_rather_than_summed_into_a_total() -> None:
    # -1 is an unknown-value sentinel, not a measurement, and Intake's token fields carry no ge=0
    # constraint — so publishing one would deflate the evaluation rollup with no error anywhere.
    assert _usage_measurements({"prompt_tokens": -1, "completion_tokens": 38}) == {"completion_tokens": 38}


def test_a_negative_falls_through_to_the_next_known_key() -> None:
    assert _usage_measurements({"prompt_tokens": -1, "input_tokens": 500})["prompt_tokens"] == 500


def test_a_row_without_a_response_records_no_tokens() -> None:
    assert _adapt([_row(sample={"output_text": "4"})]).trials[0].metadata == {}


def test_an_unrecognized_usage_schema_is_logged_with_its_keys(caplog: pytest.LogCaptureFixture) -> None:
    # No key list covers every provider, so the one thing that must not happen is a silent blank:
    # the log has to name the real keys, which is what tells us what to add.
    with caplog.at_level(logging.WARNING, logger="nemo_evals.intake.row_adapter"):
        assert _usage_measurements({"promptTokenCount": 12, "candidatesTokenCount": 34}) == {}
    assert "promptTokenCount" in caplog.text
    assert "candidatesTokenCount" in caplog.text


def test_a_recognized_usage_block_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="nemo_evals.intake.row_adapter"):
        _usage_measurements({"prompt_tokens": 1, "completion_tokens": 2})
    assert caplog.text == ""


def test_mixed_cache_conventions_omit_ambiguous_prompt_and_cache(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="nemo_evals.intake.row_adapter"):
        measurements = _usage_measurements(
            {
                "input_tokens": 10,
                "output_tokens": 2,
                "input_tokens_details": {"cached_tokens": 3},
                "cache_read_input_tokens": 4,
            }
        )

    assert measurements == {"completion_tokens": 2}
    assert "both inclusive cache details and separate cache fields" in caplog.text


def test_recorded_generation_runtime_becomes_the_trial_runtime() -> None:
    row = _row().model_copy(update={"runtime_sec": 18.5})
    trial = _adapt([row]).trials[0]
    assert trial.measurements.runtime_sec == 18.5


def test_a_runtime_key_in_the_sample_is_not_treated_as_measured_runtime() -> None:
    trial = _adapt([_row(sample={"output_text": "4", "response": {}, "runtime_sec": 18.5})]).trials[0]
    assert trial.measurements.runtime_sec is None


# --- what the target was asked ------------------------------------------------

GENERATION_RESPONSE = {"choices": [{"message": {"role": "assistant", "content": "4"}}]}
JUDGE_CALL = {
    "request": {"model": "judge", "messages": [{"role": "user", "content": "Is 4 right?"}]},
    "response": {"choices": [{"message": {"role": "assistant", "content": "yes"}}]},
}


def _chat_row() -> RowScore:
    generation_call = {
        "request": {
            "model": "provider/model",
            "messages": [
                {"role": "system", "content": "Answer with a number."},
                {"role": "user", "content": "2+2?"},
            ],
        },
        "response": GENERATION_RESPONSE,
    }
    return _row(
        sample={"output_text": "4", "response": GENERATION_RESPONSE},
        requests=[generation_call, JUDGE_CALL],
    )


async def test_published_trajectory_carries_the_request_before_the_output() -> None:
    trial = _adapt([_chat_row()]).trials[0]

    recorded = await atif_steps_from_trial(trial, started_at=STARTED_AT)

    assert recorded is not None
    assert [(step["source"], step["message"]) for step in recorded.steps] == [
        ("system", "Answer with a number."),
        ("user", "2+2?"),
        ("agent", "4"),
    ]
    assert recorded.steps[-1]["model_name"] == "provider/model"
    body = trial_to_atif_ingest(
        trial, run_id=RUN_ID, evaluation_name="eval", agent_name="agent", started_at=STARTED_AT, steps=recorded
    )
    assert body["steps"][0]["message"] == "Answer with a number."


@pytest.mark.parametrize(
    "body",
    [
        {"statement": "s", "contract": "c"},
        {"messages": ["s"], "prompt": "c"},
        {"messages": [{"statement": "s"}], "contract": "c"},
    ],
)
async def test_a_generic_targets_rendered_body_is_the_user_step(body: dict[str, Any]) -> None:
    row = _row(
        sample={"output_text": "ok", "response": {"answer": "ok"}},
        requests=[{"request": body, "response": {"answer": "ok"}}],
    )

    recorded = await atif_steps_from_trial(_adapt([row]).trials[0], started_at=STARTED_AT)

    assert recorded is not None
    assert [step["source"] for step in recorded.steps] == ["user", "agent"]
    assert json.loads(recorded.steps[0]["message"]) == body


async def test_agent_target_publishes_raw_request_despite_normalized_response() -> None:
    raw_reply = {"answer": "4", "trace": ["done"]}
    sample = {"output_text": "4", "response": {**GENERATION_RESPONSE, "trajectory": raw_reply["trace"]}}
    row = _row(
        sample=sample,
        requests=[
            {"request": {"question": "2+2?"}, "response": raw_reply},
            {**JUDGE_CALL, "response": sample["response"]},
        ],
        generation_request_count=1,
    )

    recorded = await atif_steps_from_trial(_adapt([row]).trials[0], started_at=STARTED_AT)

    assert recorded is not None
    assert json.loads(recorded.steps[0]["message"]) == {"question": "2+2?"}
    assert recorded.steps[-1]["message"] == "4"


def test_known_judge_only_row_does_not_publish_even_a_matching_judge_response() -> None:
    row = _row(
        sample={"output_text": "yes", "response": JUDGE_CALL["response"]},
        requests=[JUDGE_CALL],
        generation_request_count=0,
    )
    assert _adapt([row]).trials[0].evidence is None


def test_judge_calls_are_not_mistaken_for_the_request() -> None:
    # An offline row was never generated, so its only requests are the metric's judge calls.
    row = _row(sample={"output_text": "4", "response": {"cached": True}}, requests=[JUDGE_CALL])

    assert _adapt([row]).trials[0].evidence is None


async def test_a_failed_generation_still_publishes_what_was_asked() -> None:
    request = {"model": "provider/model", "messages": [{"role": "user", "content": "2+2?"}]}
    response = {"error": "upstream 500"}
    row = _row(
        sample={"inference_error": "upstream 500", "response": response},
        requests=[{"request": request, "response": response}],
    )

    trial = _adapt([row]).trials[0]
    recorded = await atif_steps_from_trial(trial, started_at=STARTED_AT)

    assert trial.status == AgentEvalTrialStatus.FAILED
    assert recorded is not None
    assert [(step["source"], step["message"]) for step in recorded.steps] == [("user", "2+2?")]


# --- input ------------------------------------------------------------------


def _online(row: RowScore, generation: dict[str, Any], *judges: dict[str, Any]) -> RowScore:
    """``row`` as an online row that logged its ``generation`` request, then the ``judges``' requests."""
    logged = [{"request": generation, "response": {}}]
    logged += [{"request": judge, "response": {}} for judge in judges]
    return row.model_copy(update={"runtime_sec": 1.0, "requests": logged, "generation_request_count": 1})


def _inputs(rows: list[RowScore]) -> list[str | None]:
    return [trial_instruction(trial, None) for trial in _adapt(rows).trials]


def test_the_first_user_turn_of_the_generation_request_is_the_input() -> None:
    row = _online(
        _row(),
        {
            "messages": [
                {"role": "system", "content": "be terse"},
                {"role": "user", "content": "earlier turn"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "2+2?"},
            ]
        },
        {"messages": [{"role": "user", "content": "judge prompt"}]},
    )
    assert _inputs([row]) == ["earlier turn"]


@pytest.mark.parametrize(
    ("request_body", "expected"),
    [
        ({"prompt": "complete me"}, "complete me"),
        ({"input_message": "nat input"}, "nat input"),
        (
            {"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]},
            '[{"text": "hi", "type": "text"}]',
        ),
    ],
)
def test_prompt_nat_and_multimodal_requests_yield_a_string_input(request_body: dict[str, Any], expected: str) -> None:
    assert _inputs([_online(_row(), request_body)]) == [expected]


def test_an_offline_rows_judge_request_is_not_its_input() -> None:
    row = _row().model_copy(update={"requests": [{"request": {"messages": [{"role": "user", "content": "judge"}]}}]})
    assert _inputs([row]) == [None]


def test_a_failed_generations_logged_request_is_its_input() -> None:
    failed = {
        "request": {"prompt": "2+2?"},
        "response": None,
        "error": "RuntimeError: boom",
    }
    row = _row(sample={"output_text": None, "response": {}, "inference_error": "boom"}).model_copy(
        update={"runtime_sec": 1.0, "requests": [failed], "generation_request_count": 1}
    )
    result = _adapt([row])

    assert result.trials[0].status == AgentEvalTrialStatus.FAILED
    assert trial_instruction(result.trials[0], None) == "2+2?"


def test_a_known_judge_only_rows_request_is_not_its_input() -> None:
    # An inference function that logs nothing leaves only the judge's call, even one whose response
    # happens to equal the sample's.
    judge = {"request": {"prompt": "You are a grader."}, "response": {"choices": []}}
    row = _row().model_copy(update={"runtime_sec": 1.0, "requests": [judge], "generation_request_count": 0})
    assert _inputs([row]) == [None]


def test_a_generic_body_is_its_input_and_a_conversation_without_a_user_turn_has_none() -> None:
    assert _inputs([_online(_row(), {"args": "x"})]) == ['{"args": "x"}']
    assert _inputs([_online(_row(), {"messages": [{"role": "system", "content": "x"}]})]) == [None]


def test_rows_sharing_a_test_case_keep_their_own_inputs() -> None:
    # The content hash skips canonical columns such as `input`, so these rows share a test case.
    rows = [
        _online(_row(item={"input": "a"}), {"prompt": "a"}),
        _online(_row(item={"input": "b"}), {"prompt": "b"}),
        _row(item={"input": "c"}),
    ]
    result = _adapt(rows)

    assert len({trial.task_id for trial in result.trials}) == 1
    assert _inputs(rows) == ["a", "b", None]


# --- trajectory -------------------------------------------------------------


def _atif(message: str) -> dict[str, Any]:
    return {
        "schema_version": "ATIF-v1.7",
        "session_id": "agent-session",
        "agent": {"name": "agent", "version": "1"},
        "steps": [
            {"step_id": 1, "source": "user", "message": "2+2?"},
            {"step_id": 2, "source": "agent", "message": message},
        ],
    }


async def test_a_returned_atif_trajectory_is_published_as_steps() -> None:
    trial = _adapt([_row(sample={"output_text": "4", "trajectory": _atif("4")})]).trials[0]

    recorded = await atif_steps_from_trial(trial, started_at=STARTED_AT)

    assert recorded is not None
    assert [step["source"] for step in recorded.steps] == ["user", "agent"]


def test_a_trajectory_without_an_atif_schema_is_not_evidence() -> None:
    trial = _adapt([_row(sample={"output_text": "4", "trajectory": {"steps": ["x"]}})]).trials[0]
    assert trial.evidence is None


async def test_a_typed_evidence_trace_wins_over_the_raw_trajectory() -> None:
    evidence = CandidateEvidence(
        descriptors={"trace": EvidenceDescriptor(kind="trace", format="atif", data=_atif("typed"))}
    )
    trial = _adapt([_row(sample={"output_text": "4", "evidence": evidence, "trajectory": _atif("raw")})]).trials[0]

    recorded = await atif_steps_from_trial(trial, started_at=STARTED_AT)

    assert recorded is not None
    assert recorded.steps[-1]["message"] == "typed"


async def test_a_returned_trajectory_wins_over_the_generation_request() -> None:
    row = _chat_row().model_copy(update={"sample": {**_chat_row().sample, "trajectory": _atif("returned")}})

    recorded = await atif_steps_from_trial(_adapt([row]).trials[0], started_at=STARTED_AT)

    assert recorded is not None
    assert recorded.steps[-1]["message"] == "returned"


async def test_evidence_without_a_trace_still_publishes_the_generation_request() -> None:
    payload = EvidenceDescriptor(kind="request_payload", format="json", data={"q": "2+2?"})
    row = _chat_row().model_copy(
        update={
            "sample": {**_chat_row().sample, "evidence": CandidateEvidence(descriptors={"request_payload": payload})}
        }
    )
    trial = _adapt([row]).trials[0]

    recorded = await atif_steps_from_trial(trial, started_at=STARTED_AT)

    assert recorded is not None
    assert [step["source"] for step in recorded.steps] == ["system", "user", "agent"]
    assert trial.evidence is not None
    assert trial.evidence.descriptors["request_payload"] is payload


async def test_a_trajectory_is_still_published_as_steps_beside_an_otlp_trace() -> None:
    otlp = EvidenceDescriptor(kind="trace", format="otlp", data={"resourceSpans": []})
    evidence = CandidateEvidence(descriptors={"trace": otlp})
    trial = _adapt([_row(sample={"output_text": "4", "evidence": evidence, "trajectory": _atif("4")})]).trials[0]

    recorded = await atif_steps_from_trial(trial, started_at=STARTED_AT)

    assert recorded is not None
    assert recorded.steps[-1]["message"] == "4"
    assert trial.evidence is not None
    assert trial.evidence.descriptors["trace"] is otlp


async def test_malformed_evidence_is_dropped_with_a_warning_and_the_trajectory_kept(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = [
        _row(row_index=0, sample={"output_text": "4", "evidence": {"descriptors": "nope"}, "trajectory": _atif("4")}),
        _row(row_index=1, item={"question": "3+3?"}),
    ]

    with caplog.at_level(logging.WARNING):
        result = _adapt(rows)

    assert len(result.trials) == 2
    recorded = await atif_steps_from_trial(result.trials[0], started_at=STARTED_AT)
    assert recorded is not None
    assert recorded.steps[-1]["message"] == "4"
    assert "malformed evidence on row 0" in caplog.text
    assert "nope" not in caplog.text


def test_a_row_without_trajectory_or_evidence_has_no_evidence() -> None:
    assert _adapt([_row()]).trials[0].evidence is None
