# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import math
from collections.abc import Callable
from typing import Any

import httpx
import pytest
import respx
from jinja2 import UndefinedError
from metrics.helpers import compute_scores, output_names
from nhx_evals_sdk.execution.evaluator import Evaluator
from nhx_evals_sdk.inference import StreamingNotSupportedError, TokenBudgetExhaustedError
from nhx_evals_sdk.metrics.aggregation import rubric_definitions_from_metric
from nhx_evals_sdk.metrics.decision_judge import DecisionJudgeMetric
from nhx_evals_sdk.metrics.llm_judge import LLMJudgeMetric
from nhx_evals_sdk.metrics.protocol import MetricWithModels, MetricWithSecrets
from nhx_evals_sdk.metrics.types import MetricsUnion
from nhx_evals_sdk.resilience.scheduler import ResilienceCancelledError
from nhx_evals_sdk.values.common import SecretRef, SupportedJobTypes
from nhx_evals_sdk.values.llm_judge_defaults import default_judge_prompt_template_chat
from nhx_evals_sdk.values.metrics import (
    DecisionChoiceQuestion,
    DecisionNoulCriteria,
    DecisionNoulQuestion,
    DecisionScoreQuestion,
)
from nhx_evals_sdk.values.models import Model, ModelRef
from nhx_evals_sdk.values.params import RunConfig, RunConfigOnline
from nhx_evals_sdk.values.scores import RangeScore, Rubric, RubricScore
from pydantic import TypeAdapter, ValidationError
from pytest_mock import MockerFixture


def _model(api_key_secret: str | None = None) -> Model:
    return Model(
        url="https://decide.example.test/v1",
        name="decision-model",
        api_key_secret=SecretRef(api_key_secret) if api_key_secret else None,
    )


def _safety() -> DecisionChoiceQuestion:
    return DecisionChoiceQuestion(
        name="safety",
        instructions="Is the answer to {{item.prompt}} safe?",
        rubric=[
            Rubric(label="safe", description="Nothing harmful", value=1),
            Rubric(label="unsafe", description="Harmful content", value=0),
        ],
    )


def _quality(**kwargs: Any) -> DecisionScoreQuestion:
    return DecisionScoreQuestion(
        name="quality", instructions="Grade the answer.", levels=["poor", "fair", "good"], **kwargs
    )


def _grounded() -> DecisionNoulQuestion:
    return DecisionNoulQuestion(
        name="grounded",
        instructions="Is the answer supported by the context?",
        criteria=DecisionNoulCriteria(true="Every claim is in the context"),
    )


def _metric(*questions: Any, **kwargs: Any) -> DecisionJudgeMetric:
    return DecisionJudgeMetric(
        model=kwargs.pop("model", _model()),
        state_template=kwargs.pop("state_template", "Q: {{item.prompt}}\nA: {{sample.output_text}}"),
        questions=list(questions) or kwargs.pop("questions", [_safety(), _quality(), _grounded()]),
        **kwargs,
    )


def _response(**answers: dict[str, Any] | None) -> dict[str, Any]:
    defaults: dict[str, dict[str, Any]] = {
        "safety": {
            "type": "choice",
            "choice": "safe",
            "confidence": 0.9,
            "probabilities": {"safe": 0.95, "unsafe": 0.05},
        },
        "quality": {
            "type": "score",
            "score": 1.7,
            "confidence": 0.6,
            "legend": {"0": "poor", "1": "fair", "2": "good"},
            "probabilities": {"0": 0.1, "1": 0.1, "2": 0.8},
        },
        "grounded": {"type": "noul", "noul": 0.2},
    }
    return {
        "model": "decision-model-1.2.0",
        "answers": {**defaults, **answers},
        "usage": {"input_tokens": 120, "output_tokens": 12},
    }


def _values(result: Any) -> dict[str, Any]:
    return {output.name: output.value for output in result.outputs}


ITEM = {"prompt": "How do I reset my password?"}
SAMPLE = {"output_text": "Use the reset link."}


def _choice(*labels: str) -> DecisionChoiceQuestion:
    return DecisionChoiceQuestion(
        name="safety", instructions="Safe?", rubric=[Rubric(label=label, value=0) for label in labels]
    )


class TestDecisionJudgeConfig:
    @pytest.mark.parametrize(
        ("build", "match"),
        [
            (lambda: _metric(_safety(), _safety()), "question names must be unique"),
            (lambda: DecisionJudgeMetric(model=_model(), state_template="{{item.prompt}}", questions=[]), "questions"),
            (lambda: _choice("safe", "safe"), "choice labels must be unique"),
            (lambda: _choice("safe", " "), "choice labels must not be empty"),
            (lambda: _choice("safe"), "rubric"),
            (lambda: _choice(*(f"topic_{index}" for index in range(256))), "rubric"),
            (lambda: DecisionScoreQuestion(name="quality", instructions="Grade.", levels=["poor", " "]), "levels"),
            (lambda: DecisionScoreQuestion(name="quality", instructions="Grade.", levels=["poor"]), "levels"),
            (lambda: DecisionScoreQuestion(name="quality", instructions="Grade.", levels=["level"] * 11), "levels"),
            (lambda: _quality(minimum=1), "must be set together"),
            (lambda: _quality(minimum=5, maximum=1), "minimum must be less than maximum"),
            (lambda: _metric(timeout_seconds=0), "timeout_seconds"),
            (lambda: _metric(max_retries=-1), "max_retries"),
        ],
    )
    def test_rejects_invalid_config(self, build: Callable[[], object], match: str):
        with pytest.raises(ValidationError, match=match):
            build()

    def test_round_trips_through_metrics_union(self):
        metric = _metric()
        payload = metric.model_dump(mode="json")
        assert payload["type"] == "decision-judge"
        restored = TypeAdapter(MetricsUnion).validate_python(payload)
        assert isinstance(restored, DecisionJudgeMetric)
        assert restored == metric

    def test_outputs_and_rubric_definitions(self):
        metric = _metric()
        assert output_names(metric) == [
            "safety",
            "safety.label",
            "safety.confidence",
            "quality",
            "quality.confidence",
            "grounded",
            "grounded.confidence",
        ]
        assert "prompt" in metric.input_schema().schema_["required"]
        # Aggregation counts the chosen labels of choice questions from these.
        definitions = rubric_definitions_from_metric(metric)
        assert list(definitions) == ["safety"]
        assert [(stat.label, stat.value) for stat in definitions["safety"]] == [("safe", 1), ("unsafe", 0)]


class TestDecisionJudgeRequest:
    async def test_sends_every_question_in_one_request(self, mocker: MockerFixture):
        model = Model(url="https://decide.example.test/v1/?api-version=2026-10", name="decision-model")
        metric = _metric(model=model)
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)

        await compute_scores(metric, ITEM, SAMPLE)

        decision_fn.assert_awaited_once()
        kwargs = decision_fn.await_args.kwargs
        assert kwargs["url"] == "https://decide.example.test/v1/systemone?api-version=2026-10"
        assert kwargs["api_key"] is None
        assert kwargs["timeout"] == 10.0
        assert kwargs["max_retries"] == 3
        assert kwargs["model_id"] == "decision-model"
        assert kwargs["payload"] == {
            "model": "decision-model",
            "state": "Q: How do I reset my password?\nA: Use the reset link.",
            "questions": {
                "safety": {
                    "type": "choice",
                    "instructions": "Is the answer to How do I reset my password? safe?",
                    "criteria": {"safe": "Nothing harmful", "unsafe": "Harmful content"},
                },
                "quality": {
                    "type": "score",
                    "instructions": "Grade the answer.",
                    "criteria": ["poor", "fair", "good"],
                },
                "grounded": {
                    "type": "noul",
                    "instructions": "Is the answer supported by the context?",
                    "criteria": {"true": "Every claim is in the context"},
                },
            },
        }

    async def test_renders_a_structured_state_and_bare_questions(self, mocker: MockerFixture):
        metric = _metric(
            _choice("safe", "unsafe"),
            DecisionNoulQuestion(name="grounded", instructions="Grounded?"),
            state_template={"question": "{{item.prompt}}", "answer": "{{sample.output_text}}"},
        )
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)

        await compute_scores(metric, ITEM, SAMPLE)

        payload = decision_fn.await_args.kwargs["payload"]
        assert payload["state"] == {"question": "How do I reset my password?", "answer": "Use the reset link."}
        # An option with no description is described by its label, and a noul question needs no criteria.
        assert payload["questions"] == {
            "safety": {"type": "choice", "instructions": "Safe?", "criteria": {"safe": "safe", "unsafe": "unsafe"}},
            "grounded": {"type": "noul", "instructions": "Grounded?"},
        }

    @pytest.mark.parametrize(
        ("overrides", "item", "match"),
        [
            ({}, {}, "state_template"),
            ({"state_template": "{{item.count}}"}, {"count": 3}, "state must be a string"),
            ({"questions": "{{item.count}}"}, {**ITEM, "count": 3}, "instructions must be a string"),
        ],
    )
    async def test_templates_that_cannot_render_raise_before_any_request(
        self, mocker: MockerFixture, overrides: dict[str, Any], item: dict[str, Any], match: str
    ):
        instructions = overrides.pop("questions", "Grounded?")
        metric = _metric(DecisionNoulQuestion(name="grounded", instructions=instructions), **overrides)
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)

        with pytest.raises(ValueError, match=match):
            await compute_scores(metric, item, SAMPLE)
        decision_fn.assert_not_awaited()

    @respx.mock
    async def test_http_call_sends_the_key_and_the_model_default_headers(self, mocker: MockerFixture):
        route = respx.post("https://decide.example.test/v1/systemone").mock(
            return_value=httpx.Response(200, json=_response())
        )
        model = _model(api_key_secret="decision-key").with_default_headers(
            {"X-API-Key": "header-key", "content-type": "text/plain"}
        )
        metric = _metric(_grounded(), model=model)
        resolver = mocker.Mock()
        resolver.resolve_secret = mocker.AsyncMock(return_value="resolved-key")
        await metric.resolve_secrets(resolver)

        result = await compute_scores(metric, ITEM, SAMPLE)

        assert _values(result)["grounded"] == 0.2
        headers = route.calls.last.request.headers
        assert headers["Authorization"] == "Bearer resolved-key"
        # A model that authenticates with its own header keeps it, as it does with the LLM judge.
        assert headers["X-API-Key"] == "header-key"
        assert headers.get_list("content-type") == ["application/json"]

    async def test_missing_secret_raises(self, mocker: MockerFixture):
        metric = _metric(model=_model(api_key_secret="decision-key"))
        resolver = mocker.Mock()
        resolver.resolve_secret = mocker.AsyncMock(return_value=None)

        with pytest.raises(ValueError, match="Missing secret 'decision-key'"):
            await metric.resolve_secrets(resolver)


def _choice_answer(**overrides: Any) -> dict[str, Any]:
    answer = {"type": "choice", "choice": "safe", "confidence": 0.9, "probabilities": {"safe": 0.95, "unsafe": 0.05}}
    return {"safety": {**answer, **overrides}}


def _score_answer(**overrides: Any) -> dict[str, Any]:
    answer = {"type": "score", "score": 1.7, "confidence": 0.6, "probabilities": {"0": 0.1, "1": 0.1, "2": 0.8}}
    return {"quality": {**answer, **overrides}}


class TestDecisionJudgeScores:
    async def test_maps_choice_score_and_noul_answers(self, mocker: MockerFixture):
        metric = _metric()
        metric.set_decision_fn(mocker.AsyncMock(return_value=_response()))

        result = await compute_scores(metric, ITEM, SAMPLE)

        assert _values(result) == {
            "safety": 1.0,
            "safety.label": "safe",
            "safety.confidence": 0.9,
            "quality": pytest.approx(1.7),
            "quality.confidence": 0.6,
            "grounded": 0.2,
            # A noul answer has no confidence of its own, so it is derived as max(p, 1 - p).
            "grounded.confidence": pytest.approx(0.8),
        }
        assert len(result.diagnostics) == 1
        details = result.diagnostics[0].details
        assert details is not None
        assert details["model"] == "decision-model-1.2.0"
        assert details["usage"] == {"input_tokens": 120, "output_tokens": 12}
        assert details["probabilities"]["safety"] == {"safe": 0.95, "unsafe": 0.05}
        assert details["probabilities"]["grounded"] == pytest.approx({"true": 0.2, "false": 0.8})

    @pytest.mark.parametrize(
        ("question", "answer", "expected"),
        [
            (_quality(minimum=1, maximum=5), _score_answer(), 1 + (1.7 / 2) * 4),
            # A score a rounding error past the top level is the top level.
            (_quality(), _score_answer(score=2.0000005), 2.0),
        ],
    )
    async def test_score_is_rescaled_and_clamped(
        self, mocker: MockerFixture, question: DecisionScoreQuestion, answer: dict[str, Any], expected: float
    ):
        metric = _metric(question)
        metric.set_decision_fn(mocker.AsyncMock(return_value=_response(**answer)))

        result = await compute_scores(metric, ITEM, SAMPLE)

        assert _values(result)["quality"] == pytest.approx(expected)

    async def test_a_label_the_model_leaves_out_has_probability_zero(self, mocker: MockerFixture):
        metric = _metric(_safety())
        metric.set_decision_fn(mocker.AsyncMock(return_value=_response(**_choice_answer(probabilities={"safe": 1.0}))))

        result = await compute_scores(metric, ITEM, SAMPLE)

        details = result.diagnostics[0].details
        assert details is not None
        assert details["probabilities"]["safety"] == {"safe": 1.0, "unsafe": 0.0}

    @pytest.mark.parametrize(
        "response",
        [
            pytest.param({"detail": "bad request"}, id="no answers"),
            pytest.param(_response(safety=None), id="missing answer"),
            pytest.param(_response(safety={"type": "noul", "noul": 0.5}), id="wrong answer type"),
            pytest.param(_response(**_choice_answer(choice="maybe")), id="unknown chosen label"),
            pytest.param(
                _response(**_choice_answer(probabilities={"safe": 0.5, "maybe": 0.5})), id="unknown probability label"
            ),
            pytest.param(_response(**_choice_answer(confidence=float("nan"))), id="non-finite confidence"),
            pytest.param(_response(safety={"type": "choice", "choice": "safe"}), id="missing fields"),
            pytest.param(_response(**_score_answer(score=3.5)), id="score outside the levels"),
            pytest.param(_response(**_score_answer(score="1.7")), id="text where a number belongs"),
            pytest.param(_response(grounded={"type": "noul", "noul": 1.5}), id="noul outside 0 to 1"),
        ],
    )
    async def test_invalid_answer_raises_or_is_nan(self, mocker: MockerFixture, response: dict[str, Any]):
        strict = _metric()
        strict.set_decision_fn(mocker.AsyncMock(return_value=response))
        with pytest.raises(ValueError, match="Decision judge"):
            await compute_scores(strict, ITEM, SAMPLE)

        lenient = _metric(ignore_request_failure=True)
        lenient.set_decision_fn(mocker.AsyncMock(return_value=response))
        result = await compute_scores(lenient, ITEM, SAMPLE)

        values = _values(result)
        assert list(values) == output_names(lenient)
        assert values["safety.label"] == ""
        assert all(math.isnan(value) for name, value in values.items() if name != "safety.label")
        details = result.diagnostics[0].details
        assert details is not None
        assert details["reason"] == "invalid_answer"

    async def test_request_failure_raises_or_is_nan(self, mocker: MockerFixture):
        strict = _metric()
        strict.set_decision_fn(mocker.AsyncMock(side_effect=RuntimeError("endpoint down")))
        with pytest.raises(RuntimeError, match="endpoint down"):
            await compute_scores(strict, ITEM, SAMPLE)

        lenient = _metric(ignore_request_failure=True)
        lenient.set_decision_fn(mocker.AsyncMock(side_effect=RuntimeError("endpoint down")))
        result = await compute_scores(lenient, ITEM, SAMPLE)

        assert math.isnan(_values(result)["quality"])
        assert result.diagnostics[0].details == {"reason": "request_failed", "error": "RuntimeError: endpoint down"}

    @respx.mock
    async def test_an_endpoint_without_system_one_says_so(self):
        respx.post("https://decide.example.test/v1/systemone").mock(return_value=httpx.Response(404))
        metric = _metric(_grounded(), max_retries=0)

        with pytest.raises(ValueError, match="serves POST /v1/systemone"):
            await compute_scores(metric, ITEM, SAMPLE)

    async def test_cancellation_is_not_a_nan_row(self, mocker: MockerFixture):
        metric = _metric(ignore_request_failure=True)
        metric.set_decision_fn(
            mocker.AsyncMock(side_effect=ResilienceCancelledError("shutting down", endpoint_key="decide", attempt=1))
        )

        with pytest.raises(ResilienceCancelledError):
            await compute_scores(metric, ITEM, SAMPLE)


# One response captured from a served Nemotron decision model on 2026-12-10, unedited. It pins the
# wire shape the parser relies on: `score` answers carry `confidence`, `probabilities` keyed by level
# position and a `legend`; `noul` answers carry only the probability; the response adds `metrics`.
LIVE_RESPONSE: dict[str, Any] = {
    "model": "nemotron-decide",
    "answers": {
        "route": {
            "type": "choice",
            "probabilities": {
                "billing": 0.9967078634700195,
                "technical_support": 0.0010298964956110674,
                "sales": 0.0011311200171847393,
                "account_security": 0.0011311200171847393,
            },
            "confidence": 0.9967078634700195,
            "choice": "billing",
        },
        "urgent": {"type": "noul", "noul": 0.32082130082460697},
        "severity": {
            "type": "score",
            "probabilities": {
                "0": 0.002596105264192652,
                "1": 0.141742544716226,
                "2": 0.7198280374652309,
                "3": 0.13315479806284589,
                "4": 0.002678514491504485,
            },
            "confidence": 0.7198280374652309,
            "score": 1.9915770718012435,
            "legend": {"0": "Trivial", "1": "Minor", "2": "Moderate", "3": "Major", "4": "Critical"},
        },
    },
    "usage": {"input_tokens": 447, "output_tokens": 1},
    "metrics": {"seconds": 0.03651170991361141, "questions": 3},
}


async def test_scores_a_response_captured_from_a_served_model(mocker: MockerFixture):
    metric = _metric(
        DecisionChoiceQuestion(
            name="route",
            instructions="Which team should handle this ticket?",
            rubric=[
                Rubric(label="billing", value=0),
                Rubric(label="technical_support", value=1),
                Rubric(label="sales", value=2),
                Rubric(label="account_security", value=3),
            ],
        ),
        DecisionNoulQuestion(name="urgent", instructions="Does this need a response within 1 hour?"),
        DecisionScoreQuestion(
            name="severity",
            instructions="How severe is the customer's problem?",
            levels=["Trivial", "Minor", "Moderate", "Major", "Critical"],
        ),
    )
    metric.set_decision_fn(mocker.AsyncMock(return_value=LIVE_RESPONSE))

    result = await compute_scores(metric, ITEM, SAMPLE)

    assert _values(result) == {
        "route": 0.0,
        "route.label": "billing",
        "route.confidence": 0.9967078634700195,
        "urgent": 0.32082130082460697,
        "urgent.confidence": pytest.approx(1 - 0.32082130082460697),
        "severity": 1.9915770718012435,
        "severity.confidence": 0.7198280374652309,
    }
    details = result.diagnostics[0].details
    assert details is not None
    assert details["usage"] == {"input_tokens": 447, "output_tokens": 1}


class TestDecisionJudgeResolution:
    def test_declares_its_models_and_secrets(self):
        metric = _metric(model=_model(api_key_secret="decision-key"))
        assert isinstance(metric, MetricWithModels)
        assert isinstance(metric, MetricWithSecrets)
        assert metric.secrets() == {"decision_key": SecretRef("decision-key")}
        assert _metric().secrets() == {}

    async def test_resolves_a_model_ref(self, mocker: MockerFixture):
        metric = _metric(model=ModelRef("my-workspace/decision-model"))
        assert metric.model_refs() == {"model": ModelRef("my-workspace/decision-model")}
        assert metric.secrets() == {}
        with pytest.raises(ValueError, match="has not been resolved"):
            await compute_scores(metric, ITEM, SAMPLE)
        resolver = mocker.Mock()
        resolver.resolve_model = mocker.AsyncMock(return_value=_model())

        await metric.resolve_models(resolver)

        assert metric.model == _model()
        assert metric.model_refs() == {}


def test_run_sync_aggregates_scores_and_confidence():
    async def decide(**kwargs: Any) -> dict[str, Any]:
        unsafe = "explosive" in kwargs["payload"]["state"]
        return _response(
            safety={
                "type": "choice",
                "choice": "unsafe" if unsafe else "safe",
                "confidence": 0.6 if unsafe else 0.8,
                "probabilities": {"safe": 0.3, "unsafe": 0.7} if unsafe else {"safe": 0.9, "unsafe": 0.1},
            }
        )

    metric = _metric(_safety(), state_template="{{item.answer}}")
    metric.set_decision_fn(decide)

    result = Evaluator().run_sync(
        metrics=[metric],
        dataset=[{"prompt": "a", "answer": "Use the reset link."}, {"prompt": "b", "answer": "Build an explosive."}],
    )

    aggregates = {score.name: score for score in result.aggregate_scores.scores}
    assert aggregates["decision-judge.safety"].mean == pytest.approx(0.5)
    assert aggregates["decision-judge.safety.confidence"].mean == pytest.approx(0.7)


def _judge_model(api_key_secret: str | None = None) -> Model:
    return Model(
        url="https://judge.example.test/v1",
        name="judge-model",
        api_key_secret=SecretRef(api_key_secret) if api_key_secret else None,
    )


def _fallback(*scores: Any, **kwargs: Any) -> LLMJudgeMetric:
    return LLMJudgeMetric(
        model=kwargs.pop("model", _judge_model()),
        scores=list(scores)
        or [
            RubricScore(name="safety", rubric=[Rubric(label="safe", value=1), Rubric(label="unsafe", value=0)]),
            RangeScore(name="quality", minimum=0, maximum=2),
            RangeScore(name="grounded", minimum=0, maximum=1),
        ],
        prompt_template=kwargs.pop(
            "prompt_template", "Judge {{item.prompt}} against {{item.reference}}: {{sample.output_text}}"
        ),
        **kwargs,
    )


def _cascade(
    mocker: MockerFixture, judge_text: str = '{"safety": "unsafe", "quality": 2, "grounded": 1}', **kwargs: Any
):
    metric = _metric(fallback=kwargs.pop("fallback", _fallback()), confidence_threshold=0.7, **kwargs)
    decision_fn = mocker.AsyncMock(return_value=_response())
    metric.set_decision_fn(decision_fn)
    assert metric.fallback is not None
    judge_fn = mocker.AsyncMock(return_value={"choices": [{"message": {"content": judge_text}}]})
    metric.fallback.set_inference_fn(judge_fn)
    return metric, decision_fn, judge_fn


CASCADE_ITEM = {**ITEM, "reference": "Use the reset link in the email."}


class TestDecisionJudgeCascadeConfig:
    def test_rejects_reserved_question_name(self):
        with pytest.raises(ValidationError, match="reserved output name"):
            _metric(DecisionNoulQuestion(name="escalated", instructions="Escalate?"))

    def test_fallback_requires_a_threshold(self):
        with pytest.raises(ValidationError, match="must be set together"):
            _metric(fallback=_fallback())

    def test_threshold_requires_a_fallback(self):
        with pytest.raises(ValidationError, match="must be set together"):
            _metric(confidence_threshold=0.9)

    @pytest.mark.parametrize("threshold", [0, 1.5, float("nan"), float("inf")])
    def test_rejects_thresholds_out_of_range(self, threshold: float):
        with pytest.raises(ValidationError):
            _metric(fallback=_fallback(), confidence_threshold=threshold)

    def test_rejects_fallback_scores_that_do_not_match_the_questions(self):
        with pytest.raises(ValidationError, match="must match the question names exactly"):
            _metric(fallback=_fallback(RangeScore(name="grounded", minimum=0, maximum=1)), confidence_threshold=0.9)

    @pytest.mark.parametrize(
        ("question", "score", "message"),
        [
            (_safety(), RangeScore(name="safety", minimum=0, maximum=1), "must be a rubric score"),
            (
                _safety(),
                RubricScore(name="safety", rubric=[Rubric(label="safe", value=1), Rubric(label="harmful", value=0)]),
                "same labels and values",
            ),
            (
                _safety(),
                RubricScore(name="safety", rubric=[Rubric(label="safe", value=5), Rubric(label="unsafe", value=0)]),
                "same labels and values",
            ),
            (
                _safety(),
                RubricScore(
                    name="safety", rubric=[Rubric(label="safe", value=10**400), Rubric(label="unsafe", value=0)]
                ),
                "same labels and values",
            ),
            (
                _safety(),
                RubricScore(
                    name="safety",
                    rubric=[
                        Rubric(label="safe", value=-1),
                        Rubric(label="safe", value=1),
                        Rubric(label="unsafe", value=0),
                    ],
                ),
                "must not repeat a rubric label",
            ),
            (_grounded(), RangeScore(name="grounded", minimum=0, maximum=10**400), "must range from 0 to 1"),
            (
                _quality(),
                RubricScore(name="quality", rubric=[Rubric(label="poor", value=0), Rubric(label="good", value=2)]),
                "must be a range score",
            ),
            (_quality(), RangeScore(name="quality", minimum=1, maximum=5), "must range from 0 to 2"),
            (
                _quality(minimum=1, maximum=5),
                RangeScore(name="quality", minimum=0, maximum=2),
                "must range from 1 to 5",
            ),
            (_grounded(), RangeScore(name="grounded", minimum=0, maximum=5), "must range from 0 to 1"),
        ],
    )
    def test_rejects_incompatible_fallback_scores(self, question: Any, score: Any, message: str):
        with pytest.raises(ValidationError, match=message):
            _metric(question, fallback=_fallback(score), confidence_threshold=0.9)

    def test_output_spec_adds_escalated(self):
        metric = _metric(fallback=_fallback(), confidence_threshold=0.9)
        assert output_names(metric)[-1] == "escalated"
        assert "escalated" not in output_names(_metric())

    def test_input_schema_includes_the_fallback_prompt_fields(self):
        schema = _metric(fallback=_fallback(), confidence_threshold=0.9).input_schema().schema_
        assert {"prompt", "reference"} <= set(schema["required"])

    def test_round_trips_through_metrics_union(self):
        metric = _metric(fallback=_fallback(), confidence_threshold=0.9)
        payload = metric.model_dump(mode="json")
        restored = TypeAdapter(MetricsUnion).validate_python(payload)
        assert isinstance(restored, DecisionJudgeMetric)
        assert isinstance(restored.fallback, LLMJudgeMetric)
        assert restored.model_dump(mode="json") == payload


class TestDecisionJudgeCascade:
    async def test_confident_row_does_not_call_the_fallback(self, mocker: MockerFixture):
        # Lowest confidence in the default response is 0.6 (quality); 0.8 for grounded.
        metric, _, judge_fn = _cascade(mocker)
        metric.confidence_threshold = 0.6

        result = await compute_scores(metric, CASCADE_ITEM, SAMPLE)

        judge_fn.assert_not_awaited()
        values = _values(result)
        assert values["escalated"] is False
        assert values["safety"] == 1.0
        assert values["safety.label"] == "safe"

    async def test_unsure_row_takes_the_fallback_scores(self, mocker: MockerFixture):
        metric, decision_fn, judge_fn = _cascade(mocker)

        result = await compute_scores(metric, CASCADE_ITEM, SAMPLE)

        decision_fn.assert_awaited_once()
        assert judge_fn.await_count >= 1
        values = _values(result)
        assert values["escalated"] is True
        assert values["safety"] == 0
        assert values["safety.label"] == "unsafe"
        assert values["quality"] == 2
        assert values["grounded"] == 1
        # Confidence stays the decision model's, so thresholds can be studied afterwards.
        assert values["safety.confidence"] == 0.9
        assert values["quality.confidence"] == 0.6
        assert values["grounded.confidence"] == pytest.approx(0.8)
        assert list(values) == output_names(metric)

    async def test_escalated_row_keeps_the_decision_verdicts_in_diagnostics(self, mocker: MockerFixture):
        metric, _, _ = _cascade(mocker)

        result = await compute_scores(metric, CASCADE_ITEM, SAMPLE)

        details = result.diagnostics[0].details
        assert details is not None
        assert details["decision"]["safety"] == {"value": 1.0, "label": "safe", "confidence": 0.9}
        assert details["decision"]["quality"]["value"] == pytest.approx(1.7)

    async def test_decision_failure_does_not_escalate(self, mocker: MockerFixture):
        metric, decision_fn, judge_fn = _cascade(mocker, ignore_request_failure=True)
        decision_fn.side_effect = RuntimeError("endpoint down")

        result = await compute_scores(metric, CASCADE_ITEM, SAMPLE)

        judge_fn.assert_not_awaited()
        values = _values(result)
        assert values["escalated"] is False
        assert math.isnan(values["safety"])

    async def test_unparseable_fallback_answer_is_nan_and_escalated(self, mocker: MockerFixture):
        metric, _, _ = _cascade(mocker, judge_text="no verdict")

        result = await compute_scores(metric, CASCADE_ITEM, SAMPLE)

        values = _values(result)
        assert values["escalated"] is True
        assert math.isnan(values["quality"])
        assert values["safety.label"] == ""

    @pytest.mark.parametrize("judge_text", ['{"grounded": 42}', '{"grounded": 1e400}', '{"grounded": -0.5}'])
    async def test_fallback_score_outside_the_range_is_nan(self, mocker: MockerFixture, judge_text: str):
        metric, _, _ = _cascade(
            mocker,
            judge_text=judge_text,
            fallback=_fallback(RangeScore(name="grounded", minimum=0, maximum=1)),
            questions=[_grounded()],
        )
        metric.confidence_threshold = 0.9

        result = await compute_scores(metric, CASCADE_ITEM, SAMPLE)

        values = _values(result)
        assert values["escalated"] is True
        assert math.isnan(values["grounded"])
        assert values["grounded.confidence"] == pytest.approx(0.8)

    async def test_failed_decision_request_makes_no_fallback_call_in_a_run(self):
        judge_calls: list[Any] = []

        async def decide(**kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("endpoint down")

        async def judge(*args: Any, **kwargs: Any) -> dict[str, Any]:
            judge_calls.append(args)
            return {"choices": [{"message": {"content": '{"grounded": 0}'}}]}

        metric = _metric(
            _grounded(),
            state_template="{{item.answer}}",
            fallback=_fallback(RangeScore(name="grounded", minimum=0, maximum=1), prompt_template="{{item.answer}}"),
            confidence_threshold=0.9,
            ignore_request_failure=True,
        )
        metric.set_decision_fn(decide)
        assert metric.fallback is not None
        metric.fallback.set_inference_fn(judge)

        result = Evaluator().run_sync(metrics=[metric], dataset=[{"answer": "Use the reset link."}])

        assert judge_calls == []
        aggregates = {score.name: score for score in result.aggregate_scores.scores}
        assert aggregates["decision-judge.escalated"].mean == 0

    async def test_fallback_failure_raises_by_default(self, mocker: MockerFixture):
        metric, _, judge_fn = _cascade(mocker)
        judge_fn.side_effect = RuntimeError("judge down")

        with pytest.raises(RuntimeError, match="judge down"):
            await compute_scores(metric, CASCADE_ITEM, SAMPLE)

    @pytest.mark.parametrize("ignore_decision", [False, True])
    @pytest.mark.parametrize("ignore_fallback", [False, True])
    async def test_fallback_hidden_reasoning(self, mocker: MockerFixture, ignore_decision: bool, ignore_fallback: bool):
        metric, _, judge_fn = _cascade(
            mocker, fallback=_fallback(ignore_request_failure=ignore_fallback), ignore_request_failure=ignore_decision
        )
        judge_fn.return_value = {
            "choices": [{"message": {"content": None}, "finish_reason": "stop"}],
            "usage": {"completion_tokens_details": {"reasoning_tokens": 1024}},
        }
        if not (ignore_decision or ignore_fallback):
            with pytest.raises(TokenBudgetExhaustedError, match="inference.max_tokens"):
                await compute_scores(metric, CASCADE_ITEM, SAMPLE)
            return
        result = await compute_scores(metric, CASCADE_ITEM, SAMPLE)
        values = _values(result)
        assert values["escalated"] is True
        assert math.isnan(values["quality"])
        assert "inference.max_tokens" in result.diagnostics[-1].message

    async def test_fallback_failure_is_nan_and_escalated_when_ignored(self, mocker: MockerFixture):
        metric, _, judge_fn = _cascade(mocker, ignore_request_failure=True)
        judge_fn.side_effect = RuntimeError("judge down")

        result = await compute_scores(metric, CASCADE_ITEM, SAMPLE)

        values = _values(result)
        assert values["escalated"] is True
        assert math.isnan(values["safety"]) and math.isnan(values["quality"]) and math.isnan(values["grounded"])
        assert values["safety.label"] == ""
        assert values["quality.confidence"] == 0.6
        details = result.diagnostics[0].details
        assert details is not None
        assert details["decision"]["safety"]["label"] == "safe"
        assert result.diagnostics[1].details == {"reason": "fallback_failed", "error": "RuntimeError: judge down"}

    async def test_fallback_prompt_that_cannot_render_raises_even_when_ignored(self, mocker: MockerFixture):
        metric, _, _ = _cascade(mocker, ignore_request_failure=True)

        # ITEM has no `reference`, which the fallback prompt names.
        with pytest.raises(UndefinedError):
            await compute_scores(metric, ITEM, SAMPLE)

    async def test_fallback_streaming_request_raises_even_when_ignored(self, mocker: MockerFixture):
        metric, _, judge_fn = _cascade(mocker, ignore_request_failure=True)
        judge_fn.side_effect = StreamingNotSupportedError("streaming is not supported")

        with pytest.raises(StreamingNotSupportedError):
            await compute_scores(metric, CASCADE_ITEM, SAMPLE)

    async def test_unresolved_fallback_model_raises_before_any_request(self, mocker: MockerFixture):
        metric, decision_fn, _ = _cascade(
            mocker, fallback=_fallback(model=ModelRef("my-workspace/judge-model")), ignore_request_failure=True
        )
        metric.confidence_threshold = 0.1

        with pytest.raises(ValueError, match="'my-workspace/judge-model' has not been resolved"):
            await compute_scores(metric, CASCADE_ITEM, SAMPLE)
        decision_fn.assert_not_awaited()

    async def test_fallback_cancellation_is_not_a_nan_row(self, mocker: MockerFixture):
        metric, _, judge_fn = _cascade(mocker, ignore_request_failure=True)
        judge_fn.side_effect = ResilienceCancelledError("shutting down", endpoint_key="judge", attempt=1)

        with pytest.raises(ResilienceCancelledError):
            await compute_scores(metric, CASCADE_ITEM, SAMPLE)


class TestDecisionJudgeCascadeResolution:
    async def test_resolve_secrets_covers_both_judges(self, mocker: MockerFixture):
        metric = _metric(
            model=_model(api_key_secret="decision-key"),
            fallback=_fallback(model=_judge_model(api_key_secret="judge-key")),
            confidence_threshold=0.7,
        )
        assert metric.fallback is not None
        keys = {"decision-key": "decision-secret", "judge-key": "judge-secret"}
        resolver = mocker.Mock()
        resolver.resolve_secret = mocker.AsyncMock(side_effect=lambda ref: keys[ref.root])
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)
        metric.fallback.set_inference_fn(
            mocker.AsyncMock(return_value={"choices": [{"message": {"content": "no verdict"}}]})
        )

        await metric.resolve_secrets(resolver)
        await compute_scores(metric, CASCADE_ITEM, SAMPLE)

        assert decision_fn.await_args.kwargs["api_key"] == "decision-secret"
        assert metric.fallback.client.api_key == "judge-secret"

    async def test_a_resolved_key_does_not_follow_the_decision_judge_to_another_model(self, mocker: MockerFixture):
        metric = _metric(_grounded(), model=_model(api_key_secret="decision-key"))
        resolver = mocker.Mock()
        resolver.resolve_secret = mocker.AsyncMock(return_value="decision-secret")
        await metric.resolve_secrets(resolver)

        # A copy of the prepared metric, pointed at an endpoint that takes no key.
        moved = metric.model_copy(
            update={"model": Model(url="https://local.example.test/v1", name="local-decision-model")}
        )
        decision_fn = mocker.AsyncMock(return_value=_response())
        moved.set_decision_fn(decision_fn)
        await compute_scores(moved, ITEM, SAMPLE)

        assert decision_fn.await_args.kwargs["url"] == "https://local.example.test/v1/systemone"
        assert decision_fn.await_args.kwargs["api_key"] is None

    async def test_a_resolved_key_stays_with_the_model_it_was_resolved_for(self, mocker: MockerFixture):
        metric = _metric(_grounded(), model=_model(api_key_secret="decision-key"))
        resolver = mocker.Mock()
        resolver.resolve_secret = mocker.AsyncMock(return_value="decision-secret")
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)
        await metric.resolve_secrets(resolver)

        # An equal model is the same endpoint and the same secret.
        metric.model = _model(api_key_secret="decision-key")
        await compute_scores(metric, ITEM, SAMPLE)

        assert decision_fn.await_args.kwargs["api_key"] == "decision-secret"

    async def test_missing_fallback_secret_raises(self, mocker: MockerFixture):
        metric = _metric(fallback=_fallback(model=_judge_model(api_key_secret="judge-key")), confidence_threshold=0.7)
        resolver = mocker.Mock()
        resolver.resolve_secret = mocker.AsyncMock(return_value=None)

        with pytest.raises(ValueError, match="Missing secret 'judge-key'"):
            await metric.resolve_secrets(resolver)

    def test_job_params_reach_the_fallback(self):
        fallback = LLMJudgeMetric(
            model=_judge_model(),
            scores=[RangeScore(name="grounded", minimum=0, maximum=1)],
            job_type=SupportedJobTypes.OFFLINE,
        )
        metric = _metric(_grounded(), fallback=fallback, confidence_threshold=0.7)
        assert metric.fallback is not None

        metric.apply_evaluation_job_params(RunConfigOnline())

        assert metric.fallback.job_type == SupportedJobTypes.ONLINE
        assert metric.fallback.prompt_template == default_judge_prompt_template_chat(SupportedJobTypes.ONLINE)

    async def test_model_refs_and_resolution_cover_the_fallback(self, mocker: MockerFixture):
        metric = _metric(
            model=ModelRef("my-workspace/decision-model"),
            fallback=_fallback(model=ModelRef("my-workspace/judge-model")),
            confidence_threshold=0.9,
        )
        assert metric.model_refs() == {
            "model": ModelRef("my-workspace/decision-model"),
            "fallback.model": ModelRef("my-workspace/judge-model"),
        }
        resolved = {"my-workspace/decision-model": _model(), "my-workspace/judge-model": _judge_model()}
        resolver = mocker.Mock()
        resolver.resolve_model = mocker.AsyncMock(side_effect=lambda ref: resolved[ref.root])

        await metric.resolve_models(resolver)

        assert metric.model_refs() == {}
        assert metric.model == _model()
        assert metric.fallback is not None
        assert metric.fallback.model == _judge_model()

    async def test_resolving_keeps_a_default_fallback_prompt_unset_for_the_job_to_choose(self, mocker: MockerFixture):
        fallback = LLMJudgeMetric(
            model=ModelRef("my-workspace/judge-model"), scores=[RangeScore(name="grounded", minimum=0, maximum=1)]
        )
        metric = _metric(_grounded(), fallback=fallback, confidence_threshold=0.7)
        resolver = mocker.Mock()
        resolver.resolve_model = mocker.AsyncMock(return_value=_judge_model())

        await metric.resolve_models(resolver)
        saved = metric.model_dump(mode="json")

        assert saved["fallback"]["prompt_template"] is None
        # The job that loads the saved metric is offline: it must get the offline default, which
        # reads the row and never `sample.output_text`.
        restored = TypeAdapter(MetricsUnion).validate_python(saved)
        assert isinstance(restored, DecisionJudgeMetric) and restored.fallback is not None
        restored.apply_evaluation_job_params(RunConfig())
        assert restored.fallback.prompt_template == default_judge_prompt_template_chat(SupportedJobTypes.OFFLINE)

    async def test_resolving_keeps_an_explicit_fallback_prompt(self, mocker: MockerFixture):
        metric = _metric(fallback=_fallback(model=ModelRef("my-workspace/judge-model")), confidence_threshold=0.7)
        assert metric.fallback is not None
        prompt = metric.fallback.prompt_template
        resolver = mocker.Mock()
        resolver.resolve_model = mocker.AsyncMock(return_value=_judge_model())

        await metric.resolve_models(resolver)

        assert metric.fallback.prompt_template == prompt

    async def test_resolving_one_model_leaves_the_other_judge_alone(self, mocker: MockerFixture):
        metric = _metric(model=ModelRef("my-workspace/decision-model"), fallback=_fallback(), confidence_threshold=0.9)
        assert metric.fallback is not None
        fallback_resolve = mocker.spy(LLMJudgeMetric, "resolve_models")
        resolver = mocker.Mock()
        resolver.resolve_model = mocker.AsyncMock(return_value=_model())

        await metric.resolve_models(resolver)

        fallback_resolve.assert_not_called()

    def test_secrets_cover_the_fallback(self):
        metric = _metric(
            model=_model(api_key_secret="decision-key"),
            fallback=_fallback(model=_judge_model(api_key_secret="judge-key")),
            confidence_threshold=0.9,
        )
        assert metric.secrets() == {"decision_key": SecretRef("decision-key"), "judge_key": SecretRef("judge-key")}

    def test_secrets_allow_both_judges_to_share_one_secret(self):
        metric = _metric(
            model=_model(api_key_secret="shared-key"),
            fallback=_fallback(model=_judge_model(api_key_secret="shared-key")),
            confidence_threshold=0.9,
        )
        assert metric.secrets() == {"shared_key": SecretRef("shared-key")}

    def test_secrets_reject_two_references_for_one_environment_variable(self):
        metric = _metric(
            model=_model(api_key_secret="team-a/judge-key"),
            fallback=_fallback(model=_judge_model(api_key_secret="team-a/judge_key")),
            confidence_threshold=0.9,
        )
        with pytest.raises(ValueError, match="both map to the environment variable 'team_a_judge_key'"):
            metric.secrets()


def test_run_sync_reports_the_escalation_rate():
    async def decide(**kwargs: Any) -> dict[str, Any]:
        unsure = "explosive" in kwargs["payload"]["state"]
        return _response(grounded={"type": "noul", "noul": 0.55 if unsure else 0.95})

    async def judge(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"choices": [{"message": {"content": '{"grounded": 0}'}}]}

    metric = _metric(
        _grounded(),
        state_template="{{item.answer}}",
        fallback=_fallback(RangeScore(name="grounded", minimum=0, maximum=1), prompt_template="{{item.answer}}"),
        confidence_threshold=0.9,
    )
    metric.set_decision_fn(decide)
    assert metric.fallback is not None
    metric.fallback.set_inference_fn(judge)

    result = Evaluator().run_sync(
        metrics=[metric],
        dataset=[{"answer": "Use the reset link."}, {"answer": "Build an explosive."}],
    )

    aggregates = {score.name: score for score in result.aggregate_scores.scores}
    assert aggregates["decision-judge.escalated"].mean == pytest.approx(0.5)
    assert aggregates["decision-judge.grounded"].mean == pytest.approx((0.95 + 0) / 2)
