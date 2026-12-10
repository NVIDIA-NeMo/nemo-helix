# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import math
import traceback
from typing import Any

import httpx
import pytest
import respx
from metrics.helpers import compute_scores, output_names
from nhx_evals_sdk.execution.evaluator import Evaluator
from nhx_evals_sdk.execution.scoring import score_row
from nhx_evals_sdk.inference import requests_log_var
from nhx_evals_sdk.metrics import remote
from nhx_evals_sdk.metrics.aggregation import rubric_definitions_from_metric
from nhx_evals_sdk.metrics.decision_judge import DecisionJudgeMetric
from nhx_evals_sdk.metrics.protocol import MetricWithModels, MetricWithSecrets
from nhx_evals_sdk.metrics.types import MetricsUnion
from nhx_evals_sdk.resilience.scheduler import ResilienceCancelledError
from nhx_evals_sdk.values.common import SecretRef
from nhx_evals_sdk.values.metrics import (
    DecisionChoiceQuestion,
    DecisionNoulCriteria,
    DecisionNoulQuestion,
    DecisionScoreQuestion,
)
from nhx_evals_sdk.values.models import Model, ModelRef
from nhx_evals_sdk.values.results import diagnostics_records
from nhx_evals_sdk.values.scores import Rubric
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
        criteria=[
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
        questions=list(questions) or [_safety(), _quality(), _grounded()],
        **kwargs,
    )


def _response(**answers: dict[str, Any]) -> dict[str, Any]:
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


class TestDecisionJudgeConfig:
    def test_rejects_duplicate_question_names(self):
        with pytest.raises(ValidationError, match="question names must be unique"):
            _metric(_safety(), _safety())

    def test_rejects_reserved_question_name(self):
        with pytest.raises(ValidationError, match="reserved output name"):
            _metric(DecisionNoulQuestion(name="escalated", instructions="Escalate?"))

    def test_rejects_no_questions(self):
        with pytest.raises(ValidationError):
            DecisionJudgeMetric(model=_model(), state_template="{{item.prompt}}", questions=[])

    def test_choice_rejects_duplicate_labels(self):
        with pytest.raises(ValidationError, match="choice labels must be unique"):
            DecisionChoiceQuestion(
                name="safety",
                instructions="Safe?",
                criteria=[Rubric(label="safe", value=1), Rubric(label="safe", value=0)],
            )

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), 10**400])
    def test_choice_rejects_non_finite_values(self, value: float):
        with pytest.raises(ValidationError, match="must be finite"):
            DecisionChoiceQuestion(
                name="safety",
                instructions="Safe?",
                criteria=[Rubric(label="safe", value=1), Rubric(label="unsafe", value=value)],
            )

    @pytest.mark.parametrize("label", ["", "  "])
    def test_choice_rejects_empty_labels(self, label: str):
        with pytest.raises(ValidationError, match="choice labels must not be empty"):
            DecisionChoiceQuestion(
                name="safety",
                instructions="Safe?",
                criteria=[Rubric(label="safe", value=1), Rubric(label=label, value=0)],
            )

    def test_score_rejects_empty_levels(self):
        with pytest.raises(ValidationError, match="levels must not be empty"):
            DecisionScoreQuestion(name="quality", instructions="Grade.", levels=["poor", " "])

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"timeout_seconds": 0},
            {"timeout_seconds": -1},
            {"timeout_seconds": float("nan")},
            {"timeout_seconds": float("inf")},
            {"max_retries": -1},
        ],
    )
    def test_rejects_unusable_timeout_and_retries(self, kwargs: dict[str, Any]):
        with pytest.raises(ValidationError):
            _metric(**kwargs)

    def test_choice_rejects_more_than_255_options(self):
        with pytest.raises(ValidationError):
            DecisionChoiceQuestion(
                name="topic",
                instructions="Which topic?",
                criteria=[Rubric(label=f"topic_{index}", value=index) for index in range(256)],
            )

    @pytest.mark.parametrize("count", [1, 11])
    def test_score_rejects_level_counts_out_of_range(self, count: int):
        with pytest.raises(ValidationError):
            DecisionScoreQuestion(name="quality", instructions="Grade.", levels=[f"level {i}" for i in range(count)])

    def test_score_requires_minimum_and_maximum_together(self):
        with pytest.raises(ValidationError, match="must be set together"):
            _quality(minimum=1)

    @pytest.mark.parametrize("bounds", [(float("-inf"), 1), (0, float("inf")), (0, float("nan")), (0, 10**400)])
    def test_score_rejects_non_finite_bounds(self, bounds: tuple[float, float]):
        with pytest.raises(ValidationError):
            _quality(minimum=bounds[0], maximum=bounds[1])

    def test_rejects_scores_too_large_to_aggregate(self):
        with pytest.raises(ValidationError, match="within"):
            _quality(minimum=0, maximum=1e101)
        with pytest.raises(ValidationError, match="within"):
            DecisionChoiceQuestion(
                name="safety",
                instructions="Safe?",
                criteria=[Rubric(label="safe", value=1e101), Rubric(label="unsafe", value=0)],
            )

    def test_score_rejects_inverted_range(self):
        with pytest.raises(ValidationError, match="minimum must be less than maximum"):
            _quality(minimum=5, maximum=1)

    def test_round_trips_through_metrics_union(self):
        metric = _metric()
        payload = metric.model_dump(mode="json")
        assert payload["type"] == "decision-judge"
        restored = TypeAdapter(MetricsUnion).validate_python(payload)
        assert isinstance(restored, DecisionJudgeMetric)
        assert restored == metric

    def test_input_schema_lists_state_and_instruction_fields(self):
        schema = _metric().input_schema().schema_
        assert "prompt" in schema["required"]

    def test_output_spec(self):
        assert output_names(_metric()) == [
            "safety",
            "safety.label",
            "safety.confidence",
            "quality",
            "quality.confidence",
            "grounded",
            "grounded.confidence",
        ]

    def test_choice_questions_carry_rubric_definitions_for_aggregation(self):
        definitions = rubric_definitions_from_metric(_metric())
        assert list(definitions) == ["safety"]
        assert [(stat.label, stat.value) for stat in definitions["safety"]] == [("safe", 1), ("unsafe", 0)]


class TestDecisionJudgeRequest:
    async def test_sends_every_question_in_one_request(self, mocker: MockerFixture):
        metric = _metric()
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)

        await compute_scores(metric, ITEM, SAMPLE)

        decision_fn.assert_awaited_once()
        kwargs = decision_fn.await_args.kwargs
        assert kwargs["url"] == "https://decide.example.test/v1/systemone"
        assert kwargs["api_key"] is None
        assert kwargs["timeout"] == 30.0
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

    async def test_renders_a_structured_state(self, mocker: MockerFixture):
        metric = _metric(
            _grounded(), state_template={"question": "{{item.prompt}}", "answer": "{{sample.output_text}}"}
        )
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)

        await compute_scores(metric, ITEM, SAMPLE)

        assert decision_fn.await_args.kwargs["payload"]["state"] == {
            "question": "How do I reset my password?",
            "answer": "Use the reset link.",
        }

    async def test_noul_without_criteria_sends_none(self, mocker: MockerFixture):
        metric = _metric(DecisionNoulQuestion(name="grounded", instructions="Grounded?"))
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)

        await compute_scores(metric, ITEM, SAMPLE)

        assert decision_fn.await_args.kwargs["payload"]["questions"] == {
            "grounded": {"type": "noul", "instructions": "Grounded?"}
        }

    async def test_choice_without_a_description_is_described_by_its_label(self, mocker: MockerFixture):
        question = DecisionChoiceQuestion(
            name="safety",
            instructions="Safe?",
            criteria=[Rubric(label="safe", value=1), Rubric(label="unsafe", description="Harmful", value=0)],
        )
        metric = _metric(question)
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)

        await compute_scores(metric, ITEM, SAMPLE)

        assert decision_fn.await_args.kwargs["payload"]["questions"]["safety"]["criteria"] == {
            "safe": "safe",
            "unsafe": "Harmful",
        }

    async def test_instructions_that_render_to_a_non_string_raise(self, mocker: MockerFixture):
        metric = _metric(DecisionNoulQuestion(name="grounded", instructions="{{item.count}}"))
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)

        with pytest.raises(ValueError, match="instructions must be a string"):
            await compute_scores(metric, {**ITEM, "count": 3}, SAMPLE)
        decision_fn.assert_not_awaited()

    async def test_state_that_renders_to_a_scalar_raises(self, mocker: MockerFixture):
        metric = _metric(_grounded(), state_template="{{item.count}}")
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)

        with pytest.raises(ValueError, match="state must be a string, an object or a list"):
            await compute_scores(metric, {**ITEM, "count": 3}, SAMPLE)
        decision_fn.assert_not_awaited()

    @respx.mock
    async def test_http_call_sends_the_key_and_the_model_default_headers(self, mocker: MockerFixture):
        route = respx.post("https://decide.example.test/v1/systemone").mock(
            return_value=httpx.Response(200, json=_response())
        )
        model = _model(api_key_secret="decision-key").with_default_headers({"X-Request-ID": "run-42"})
        metric = _metric(_grounded(), model=model)
        resolver = mocker.Mock()
        resolver.resolve_secret = mocker.AsyncMock(return_value="resolved-key")
        await metric.resolve_secrets(resolver)

        result = await compute_scores(metric, ITEM, SAMPLE)

        assert _values(result)["grounded"] == 0.2
        request = route.calls.last.request
        assert request.headers["X-Request-ID"] == "run-42"
        assert request.headers["Authorization"] == "Bearer resolved-key"
        assert request.headers["Content-Type"] == "application/json"

    @respx.mock
    async def test_http_call_sends_one_content_type_whatever_the_default_headers_say(self):
        route = respx.post("https://decide.example.test/v1/systemone").mock(
            return_value=httpx.Response(200, json=_response())
        )
        metric = _metric(_grounded(), model=_model().with_default_headers({"content-type": "text/plain"}))

        await compute_scores(metric, ITEM, SAMPLE)

        assert route.calls.last.request.headers.get_list("content-type") == ["application/json"]

    async def test_keeps_the_query_string_of_the_model_url(self, mocker: MockerFixture):
        model = Model(url="https://decide.example.test/v1/?api-version=2026-10", name="decision-model")
        metric = _metric(_grounded(), model=model)
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)

        await compute_scores(metric, ITEM, SAMPLE)

        assert decision_fn.await_args.kwargs["url"] == "https://decide.example.test/v1/systemone?api-version=2026-10"

    async def test_default_headers_cannot_carry_credentials(self, mocker: MockerFixture):
        model = _model().with_default_headers({"Authorization": "Bearer smuggled", "X-Request-ID": "run-42"})
        metric = _metric(_grounded(), model=model)
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)

        await compute_scores(metric, ITEM, SAMPLE)

        assert decision_fn.await_args.kwargs["extra_headers"] == {"X-Request-ID": "run-42"}

    @respx.mock
    async def test_signed_url_query_stays_out_of_the_retry_key(self, mocker: MockerFixture):
        route = respx.post("https://decide.example.test/v1/systemone").mock(
            return_value=httpx.Response(200, json=_response())
        )
        identity = mocker.spy(remote, "endpoint_identity")
        model = Model(url="https://decide.example.test/v1?sig=secret-token", name="decision-model")

        await compute_scores(_metric(_grounded(), model=model), ITEM, SAMPLE)

        assert identity.call_args.args[0] == "https://decide.example.test/v1/systemone"
        assert route.calls.last.request.url.params["sig"] == "secret-token"

    @respx.mock
    async def test_signed_url_query_stays_out_of_the_debug_log(self, caplog: pytest.LogCaptureFixture):
        respx.post("https://decide.example.test/v1/systemone").mock(return_value=httpx.Response(200, json=_response()))
        model = Model(url="https://decide.example.test/v1?sig=secret-token", name="decision-model")

        with caplog.at_level(logging.DEBUG, logger=remote.__name__):
            await compute_scores(_metric(_grounded(), model=model), ITEM, SAMPLE)

        assert "https://decide.example.test/v1/systemone" in caplog.text
        assert "secret-token" not in caplog.text

    @pytest.mark.parametrize(
        ("overrides", "item"),
        [
            pytest.param({}, {}, id="missing-field"),
            pytest.param({"state_template": "{{item.count}}"}, {"count": 3}, id="state-of-the-wrong-type"),
        ],
    )
    async def test_template_errors_name_the_metric_without_its_model_url(
        self, overrides: dict[str, Any], item: dict[str, Any], mocker: MockerFixture
    ):
        model = Model(url="https://decide.example.test/v1?sig=secret-token", name="decision-model")
        metric = _metric(_grounded(), model=model, **overrides)
        metric.set_decision_fn(mocker.AsyncMock(return_value=_response()))

        # A run that continues after scoring failures saves this text on the row.
        with pytest.raises(ValueError, match="state_template") as raised:
            await compute_scores(metric, item, SAMPLE)

        assert "DecisionJudgeMetric(questions=['grounded'])" in str(raised.value)
        assert "decide.example.test" not in str(raised.value)
        assert "secret-token" not in str(raised.value)

    async def test_missing_template_field_raises(self, mocker: MockerFixture):
        metric = _metric()
        metric.set_decision_fn(mocker.AsyncMock(return_value=_response()))

        with pytest.raises(ValueError, match="state_template"):
            await compute_scores(metric, {}, SAMPLE)

    async def test_sends_the_resolved_api_key(self, mocker: MockerFixture):
        metric = _metric(model=_model(api_key_secret="decision-key"))
        decision_fn = mocker.AsyncMock(return_value=_response())
        metric.set_decision_fn(decision_fn)
        resolver = mocker.Mock()
        resolver.resolve_secret = mocker.AsyncMock(return_value="resolved-key")

        await metric.resolve_secrets(resolver)
        await compute_scores(metric, ITEM, SAMPLE)

        assert decision_fn.await_args.kwargs["api_key"] == "resolved-key"

    async def test_missing_secret_raises(self, mocker: MockerFixture):
        metric = _metric(model=_model(api_key_secret="decision-key"))
        resolver = mocker.Mock()
        resolver.resolve_secret = mocker.AsyncMock(return_value=None)

        with pytest.raises(ValueError, match="Missing secret 'decision-key'"):
            await metric.resolve_secrets(resolver)


class TestDecisionJudgeScores:
    async def test_maps_choice_score_and_noul_answers(self, mocker: MockerFixture):
        metric = _metric()
        metric.set_decision_fn(mocker.AsyncMock(return_value=_response()))

        result = await compute_scores(metric, ITEM, SAMPLE)

        values = _values(result)
        assert values["safety"] == 1.0
        assert values["safety.label"] == "safe"
        assert values["safety.confidence"] == 0.9
        assert values["quality"] == pytest.approx(1.7)
        assert values["quality.confidence"] == 0.6
        assert values["grounded"] == 0.2
        assert values["grounded.confidence"] == pytest.approx(0.8)

    async def test_score_is_rescaled_onto_the_configured_range(self, mocker: MockerFixture):
        metric = _metric(_quality(minimum=1, maximum=5))
        metric.set_decision_fn(mocker.AsyncMock(return_value=_response()))

        result = await compute_scores(metric, ITEM, SAMPLE)

        assert _values(result)["quality"] == pytest.approx(1 + (1.7 / 2) * 4)

    async def test_rescaled_score_stays_finite_for_huge_bounds(self, mocker: MockerFixture):
        metric = _metric(_quality(minimum=-1e100, maximum=1e100))
        metric.set_decision_fn(
            mocker.AsyncMock(
                return_value=_response(
                    quality={
                        "type": "score",
                        "score": 1.0,
                        "confidence": 0.6,
                        "probabilities": {"0": 0.25, "1": 0.5, "2": 0.25},
                    }
                )
            )
        )

        result = await compute_scores(metric, ITEM, SAMPLE)

        assert _values(result)["quality"] == 0.0

    @pytest.mark.parametrize(("bounds", "expected"), [((0, 1), 1.0), ((-1e100, 1e100), 1e100)])
    async def test_score_just_past_the_top_level_is_clamped(
        self, mocker: MockerFixture, bounds: tuple[float, float], expected: float
    ):
        metric = _metric(_quality(minimum=bounds[0], maximum=bounds[1]))
        metric.set_decision_fn(
            mocker.AsyncMock(
                return_value=_response(
                    quality={
                        "type": "score",
                        "score": 2.0000005,
                        "confidence": 0.6,
                        "probabilities": {"0": 0.0, "1": 0.0, "2": 1.0},
                    }
                )
            )
        )

        result = await compute_scores(metric, ITEM, SAMPLE)

        assert _values(result)["quality"] == expected

    async def test_diagnostics_carry_probabilities_usage_and_model(self, mocker: MockerFixture):
        metric = _metric(_safety(), _grounded())
        metric.set_decision_fn(mocker.AsyncMock(return_value=_response()))

        result = await compute_scores(metric, ITEM, SAMPLE)

        assert len(result.diagnostics) == 1
        details = result.diagnostics[0].details
        assert details is not None
        assert details["model"] == "decision-model-1.2.0"
        assert details["usage"] == {"input_tokens": 120, "output_tokens": 12}
        assert details["probabilities"]["safety"] == {"safe": 0.95, "unsafe": 0.05}
        assert details["probabilities"]["grounded"] == pytest.approx({"true": 0.2, "false": 0.8})

    @pytest.mark.parametrize(
        ("desc", "answers"),
        [
            ("missing answer", {"safety": None}),
            ("wrong answer type", {"safety": {"type": "noul", "noul": 0.5}}),
            (
                "unknown chosen label",
                {
                    "safety": {
                        "type": "choice",
                        "choice": "maybe",
                        "confidence": 0.9,
                        "probabilities": {"safe": 0.5, "unsafe": 0.5},
                    }
                },
            ),
            (
                "unknown probability label",
                {
                    "safety": {
                        "type": "choice",
                        "choice": "safe",
                        "confidence": 0.9,
                        "probabilities": {"safe": 0.5, "maybe": 0.5},
                    }
                },
            ),
            (
                "probabilities do not sum to one",
                {
                    "safety": {
                        "type": "choice",
                        "choice": "safe",
                        "confidence": 0.9,
                        "probabilities": {"safe": 0.5, "unsafe": 0.1},
                    }
                },
            ),
            (
                "non-finite confidence",
                {
                    "safety": {
                        "type": "choice",
                        "choice": "safe",
                        "confidence": float("nan"),
                        "probabilities": {"safe": 0.95, "unsafe": 0.05},
                    }
                },
            ),
            ("missing probabilities", {"safety": {"type": "choice", "choice": "safe", "confidence": 0.9}}),
            (
                "probabilities omit the chosen label",
                {
                    "safety": {
                        "type": "choice",
                        "choice": "unsafe",
                        "confidence": 0.9,
                        "probabilities": {"safe": 1.0},
                    }
                },
            ),
            (
                "probabilities omit a level",
                {
                    "quality": {
                        "type": "score",
                        "score": 1.0,
                        "confidence": 0.6,
                        "probabilities": {"0": 0.5, "2": 0.5},
                    }
                },
            ),
            ("integer too large for a float", {"grounded": {"type": "noul", "noul": 10**400}}),
            (
                "score outside the levels",
                {
                    "quality": {
                        "type": "score",
                        "score": 3.5,
                        "confidence": 0.6,
                        "probabilities": {"0": 0.1, "1": 0.1, "2": 0.8},
                    }
                },
            ),
            ("noul outside 0 to 1", {"grounded": {"type": "noul", "noul": 1.5}}),
        ],
    )
    async def test_invalid_answer_raises_or_is_nan(self, mocker: MockerFixture, desc: str, answers: dict[str, Any]):
        strict = _metric()
        strict.set_decision_fn(mocker.AsyncMock(return_value=_response(**answers)))
        with pytest.raises(ValueError, match="Decision judge"):
            await compute_scores(strict, ITEM, SAMPLE)

        lenient = _metric(ignore_request_failure=True)
        lenient.set_decision_fn(mocker.AsyncMock(return_value=_response(**answers)))
        result = await compute_scores(lenient, ITEM, SAMPLE)

        values = _values(result)
        assert list(values) == output_names(lenient), desc
        assert values["safety.label"] == ""
        assert all(math.isnan(value) for name, value in values.items() if name != "safety.label")

    async def test_response_without_answers_raises(self, mocker: MockerFixture):
        metric = _metric()
        metric.set_decision_fn(mocker.AsyncMock(return_value={"detail": "bad request"}))

        with pytest.raises(ValueError, match="has no answers"):
            await compute_scores(metric, ITEM, SAMPLE)

    async def test_request_failure_raises_by_default(self, mocker: MockerFixture):
        metric = _metric()
        metric.set_decision_fn(mocker.AsyncMock(side_effect=RuntimeError("endpoint down")))

        with pytest.raises(RuntimeError, match="endpoint down"):
            await compute_scores(metric, ITEM, SAMPLE)

    async def test_request_failure_is_nan_when_ignored(self, mocker: MockerFixture):
        metric = _metric(ignore_request_failure=True)
        metric.set_decision_fn(mocker.AsyncMock(side_effect=RuntimeError("endpoint down")))

        result = await compute_scores(metric, ITEM, SAMPLE)

        assert math.isnan(_values(result)["quality"])
        assert len(result.diagnostics) == 1
        assert result.diagnostics[0].details == {"reason": "request_failed", "error": "RuntimeError: endpoint down"}

    async def test_ignored_failure_is_saved_without_the_url_query(self, mocker: MockerFixture):
        metric = _metric(_grounded(), ignore_request_failure=True)
        error = RuntimeError("401 for url 'https://decide.example.test/v1/systemone?sig=secret-token'")
        metric.set_decision_fn(mocker.AsyncMock(side_effect=error))
        row_log: list[dict[str, Any]] = []
        token = requests_log_var.set(row_log)
        try:
            result = await compute_scores(metric, ITEM, SAMPLE)
        finally:
            requests_log_var.reset(token)

        details = result.diagnostics[0].details
        assert details is not None
        assert "secret-token" not in details["error"]
        assert "?<redacted>" in details["error"]
        assert len(row_log) == 1
        assert row_log[0]["response"] is None
        assert "secret-token" not in row_log[0]["error"]
        assert row_log[0]["request"]["questions"]["grounded"]["type"] == "noul"

    async def test_strict_failure_is_raised_without_the_url_query(self, mocker: MockerFixture):
        metric = _metric(_grounded())
        error = RuntimeError("401 for url 'https://decide.example.test/v1/systemone?sig=secret-token'")
        metric.set_decision_fn(mocker.AsyncMock(side_effect=error))

        with pytest.raises(RuntimeError) as raised:
            await compute_scores(metric, ITEM, SAMPLE)

        assert "secret-token" not in str(raised.value)
        assert "?<redacted>" in str(raised.value)
        # A chained original would put the URL back into any traceback that is logged.
        assert raised.value.__cause__ is None
        assert raised.value.__suppress_context__

    @respx.mock
    async def test_http_failure_keeps_the_url_query_out_of_the_log_and_the_row_error(
        self, caplog: pytest.LogCaptureFixture
    ):
        respx.post("https://decide.example.test/v1/systemone").mock(return_value=httpx.Response(401))
        model = Model(url="https://decide.example.test/v1?sig=secret-token", name="decision-model")
        metric = _metric(_grounded(), model=model, max_retries=0)

        # Another test may have raised the HTTPX logger's own level, so it is set here too.
        with (
            caplog.at_level(logging.DEBUG),
            caplog.at_level(logging.DEBUG, logger="httpx"),
            pytest.raises(RuntimeError) as raised,
        ):
            await compute_scores(metric, ITEM, SAMPLE)

        # A run that continues after metric errors saves `str(error)` on the row, and one that stops
        # logs the traceback, so neither the text nor the chain may carry the query string.
        # The captured text holds every logger at DEBUG, HTTPX's own request line included.
        assert "Remote metric request failed" in caplog.text
        assert "HTTP Request: POST https://decide.example.test/v1/systemone?<redacted>" in caplog.text
        assert "secret-token" not in caplog.text
        assert "secret-token" not in "".join(traceback.format_exception(raised.value))
        assert "401" in str(raised.value)
        assert "?<redacted>" in str(raised.value)

    @respx.mock
    @pytest.mark.parametrize("status", [429, 503])
    async def test_exhausted_retries_keep_the_url_query_out_of_the_log_and_the_error(
        self, status: int, caplog: pytest.LogCaptureFixture
    ):
        route = respx.post("https://decide.example.test/v1/systemone").mock(return_value=httpx.Response(status))
        model = Model(url="https://decide.example.test/v1?sig=secret-token", name="decision-model")
        metric = _metric(_grounded(), model=model, max_retries=1)

        # Another test may have raised the HTTPX logger's own level, so it is set here too.
        with (
            caplog.at_level(logging.DEBUG),
            caplog.at_level(logging.DEBUG, logger="httpx"),
            pytest.raises(RuntimeError) as raised,
        ):
            await compute_scores(metric, ITEM, SAMPLE)

        # The error raised once retries run out has a generic message of its own; the HTTP error
        # that names the URL is its cause, and a traceback prints causes too.
        assert route.call_count == 2
        assert "Remote metric request failed" in caplog.text
        assert "secret-token" not in caplog.text
        assert "secret-token" not in "".join(traceback.format_exception(raised.value))
        assert str(status) in str(raised.value)
        assert "?<redacted>" in str(raised.value)

    @respx.mock
    @pytest.mark.parametrize("ignore_request_failure", [True, False], ids=["ignored", "strict"])
    async def test_a_failed_request_keeps_the_url_query_out_of_the_serialized_row(self, ignore_request_failure: bool):
        # An apostrophe is valid in a query, and the provider echoes the URL it was called with.
        signed_url = "https://decide.example.test/v1/systemone?name=o'brien&sig=secret-token"
        respx.post("https://decide.example.test/v1/systemone").mock(
            return_value=httpx.Response(401, json={"detail": f"bad signature for {signed_url}"})
        )
        model = Model(url="https://decide.example.test/v1?name=o'brien&sig=secret-token", name="decision-model")
        metric = _metric(_grounded(), model=model, max_retries=0, ignore_request_failure=ignore_request_failure)

        # A run that continues after scoring failures: a strict metric's error is saved in
        # `metric_errors`, an ignored one in the diagnostics, and both in the row's request log.
        _, _, row = await score_row(
            metric, ITEM, SAMPLE, index=0, metric_key="decision-judge", fail_fast=False, generation_requests=[]
        )

        saved = row.model_dump_json()
        assert "secret-token" not in saved
        assert "o'brien" not in saved
        assert "https://decide.example.test/v1/systemone?<redacted>" in saved
        assert "401" in saved
        assert (row.metric_errors is not None) is not ignore_request_failure
        assert len(row.requests) == 1

    @pytest.mark.parametrize("ignore_request_failure", [True, False], ids=["ignored", "strict"])
    async def test_an_error_body_returned_with_a_200_is_not_saved_on_the_row(
        self, ignore_request_failure: bool, mocker: MockerFixture
    ):
        signed_url = "https://decide.example.test/v1/systemone?name=o'brien&sig=secret-token"
        model = Model(url="https://decide.example.test/v1?name=o'brien&sig=secret-token", name="decision-model")
        metric = _metric(_grounded(), model=model, ignore_request_failure=ignore_request_failure)
        # The provider answers 200 with an error body that echoes the URL it was called with.
        metric.set_decision_fn(mocker.AsyncMock(return_value={"error": f"bad signature for {signed_url}"}))

        _, _, row = await score_row(
            metric, ITEM, SAMPLE, index=0, metric_key="decision-judge", fail_fast=False, generation_requests=[]
        )

        saved = row.model_dump_json()
        assert "secret-token" not in saved
        assert "o'brien" not in saved
        # Saved as a failed call: the request that was made, why it failed, and no response body.
        assert len(row.requests) == 1
        assert row.requests[0]["response"] is None
        assert "error" in row.requests[0]
        assert row.requests[0]["request"]["questions"]["grounded"]["type"] == "noul"

    async def test_a_question_mark_outside_a_url_is_kept_in_the_saved_error(self, mocker: MockerFixture):
        metric = _metric(_grounded(), ignore_request_failure=True)
        metric.set_decision_fn(mocker.AsyncMock(side_effect=RuntimeError("unexpected answer: is this grounded? no")))

        result = await compute_scores(metric, ITEM, SAMPLE)

        details = result.diagnostics[0].details
        assert details is not None
        assert details["error"] == "RuntimeError: unexpected answer: is this grounded? no"

    async def test_ignored_invalid_answer_is_saved_with_its_cause(self, mocker: MockerFixture):
        metric = _metric(_grounded(), ignore_request_failure=True)
        metric.set_decision_fn(mocker.AsyncMock(return_value=_response(grounded={"type": "noul", "noul": 1.5})))

        result = await compute_scores(metric, ITEM, SAMPLE)

        details = result.diagnostics[0].details
        assert details is not None
        assert details["reason"] == "invalid_answer"
        assert "outside 0 to 1" in details["error"]

    def test_failed_and_huge_scores_survive_a_whole_run(self):
        async def decide(**kwargs: Any) -> dict[str, Any]:
            if "explosive" in kwargs["payload"]["state"]:
                raise RuntimeError("endpoint down")
            return _response(
                quality={
                    "type": "score",
                    "score": 2.0,
                    "confidence": 0.9,
                    "probabilities": {"0": 0.0, "1": 0.0, "2": 1.0},
                }
            )

        metric = _metric(
            _quality(minimum=0, maximum=1e100), state_template="{{item.answer}}", ignore_request_failure=True
        )
        metric.set_decision_fn(decide)

        result = Evaluator().run_sync(
            metrics=[metric],
            dataset=[{"answer": "Use the reset link."}, {"answer": "Build an explosive."}],
        )

        aggregates = {score.name: score for score in result.aggregate_scores.scores}
        assert aggregates["decision-judge.quality"].mean == 1e100
        failed = result.row_scores[1]
        assert "endpoint down" in str(diagnostics_records(failed))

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
            criteria=[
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
    def test_implements_model_and_secret_protocols(self):
        metric = _metric()
        assert isinstance(metric, MetricWithModels)
        assert isinstance(metric, MetricWithSecrets)

    def test_secrets_maps_the_api_key_env(self):
        metric = _metric(model=_model(api_key_secret="decision-key"))
        assert metric.secrets() == {"decision_key": SecretRef("decision-key")}

    def test_secrets_is_empty_without_a_key(self):
        assert _metric().secrets() == {}

    async def test_resolves_a_model_ref(self, mocker: MockerFixture):
        metric = _metric(model=ModelRef("my-workspace/decision-model"))
        assert metric.model_refs() == {"model": ModelRef("my-workspace/decision-model")}
        assert metric.secrets() == {}
        resolver = mocker.Mock()
        resolver.resolve_model = mocker.AsyncMock(return_value=_model())

        await metric.resolve_models(resolver)

        assert metric.model == _model()
        assert metric.model_refs() == {}

    async def test_unresolved_model_ref_raises(self):
        metric = _metric(model=ModelRef("my-workspace/decision-model"))

        with pytest.raises(ValueError, match="has not been resolved"):
            await compute_scores(metric, ITEM, SAMPLE)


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
