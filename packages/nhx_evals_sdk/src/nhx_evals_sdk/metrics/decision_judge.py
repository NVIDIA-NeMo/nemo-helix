# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Decision judge metric runtime implementation."""

import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from httpx import HTTPStatusError
from nhx_evals_sdk.inference import REQUEST_ERROR_KEY, requests_log_var
from nhx_evals_sdk.metrics.protocol import (
    MetricDiagnostic,
    MetricInput,
    MetricOutput,
    MetricOutputSpec,
    MetricResult,
)
from nhx_evals_sdk.metrics.remote import post_json
from nhx_evals_sdk.metrics.resolution import JudgeModelMixin, resolve_model_refs
from nhx_evals_sdk.metrics.template_rendering import (
    build_template_context,
    render_template_or_raise,
    template_metric_repr,
)
from nhx_evals_sdk.resilience.scheduler import ResilienceCancelledError
from nhx_evals_sdk.resolver_protocols import ModelResolver, SecretResolver
from nhx_evals_sdk.values.metrics import (
    DecisionChoiceQuestion,
    DecisionJudge,
    DecisionNoulQuestion,
    DecisionScoreQuestion,
)
from nhx_evals_sdk.values.models import Model
from nhx_evals_sdk.values.protocol import REASON_DETAIL
from nhx_evals_sdk.values.scores import RubricScore
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SecretStr, ValidationError

__all__ = ["DecisionFn", "DecisionJudgeMetric"]

_logger = logging.getLogger(__name__)

# Relative to the model's `/v1` URL. Inference Gateway routes the same API as `v1/systemone`
# (`nemo_helix_plugin.inference_middleware.SYSTEMONE_PATH`); this package does not depend on that one.
_SYSTEMONE_PATH = "systemone"

_LEVEL_TOLERANCE = 1e-6

DecisionFn = Callable[..., Awaitable[dict[str, Any]]]
"""Sends one System One request.

Called with `url`, `payload`, `api_key`, `timeout`, `max_retries`, `extra_headers` and `model_id`.
"""

_Question = DecisionChoiceQuestion | DecisionScoreQuestion | DecisionNoulQuestion

_Probability = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class _Answer(BaseModel):
    """One System One answer. Strict, so text or a boolean is not read as a number."""

    model_config = ConfigDict(strict=True)


class _ChoiceAnswer(_Answer):
    type: Literal["choice"] = "choice"
    choice: str
    confidence: _Probability
    probabilities: dict[str, _Probability]


class _ScoreAnswer(_Answer):
    type: Literal["score"] = "score"
    score: float = Field(allow_inf_nan=False)
    confidence: _Probability
    probabilities: dict[str, _Probability]


class _NoulAnswer(_Answer):
    type: Literal["noul"] = "noul"
    noul: _Probability


@dataclass(frozen=True)
class _Verdict:
    """One question's answer, mapped to the metric's outputs."""

    value: float
    confidence: float
    probabilities: dict[str, float]
    label: str | None = None


class DecisionJudgeMetric(JudgeModelMixin, DecisionJudge):
    """Runtime metric that scores rows with a decision model over the System One API."""

    _api_key: SecretStr | None = PrivateAttr(default=None)
    _decision_fn: DecisionFn | None = PrivateAttr(default=None)

    def set_decision_fn(self, decision_fn: DecisionFn) -> None:
        """Set the function that sends System One requests, replacing the HTTP call."""
        self._decision_fn = decision_fn

    @property
    def decision_fn(self) -> DecisionFn:
        """Get the request function, defaulting to the HTTP call if not injected."""
        return self._decision_fn or post_json

    @property
    def scores(self) -> list[RubricScore]:
        """Rubric definitions of the choice questions, which aggregation uses to count chosen labels."""
        return [
            RubricScore(name=question.name, description=question.description, rubric=question.criteria)
            for question in self.questions
            if isinstance(question, DecisionChoiceQuestion)
        ]

    async def resolve_models(self, model_resolver: ModelResolver) -> None:
        """Resolve the decision model reference before the metric is used for evaluation."""
        await resolve_model_refs(self, model_resolver)
        self._api_key = None

    async def resolve_secrets(self, secret_resolver: SecretResolver) -> None:
        """Resolve the API key secret if configured. Must be called before using the metric."""
        model = self._require_model()
        if model.api_key_secret:
            api_key = await secret_resolver.resolve_secret(model.api_key_secret)
            if not api_key:
                raise ValueError(
                    f"Missing secret '{model.api_key_secret.root}' for API key authentication with decision judge."
                )
            self._api_key = SecretStr(api_key)

    def _resolved_api_key(self, model: Model) -> str | None:
        if self._api_key is not None:
            return self._api_key.get_secret_value()
        return model.api_key

    def output_spec(self) -> list[MetricOutputSpec]:
        """Return outputs emitted by this metric."""
        specs: list[MetricOutputSpec] = []
        for question in self.questions:
            specs.append(MetricOutputSpec.continuous_score(question.name, description=question.description))
            if isinstance(question, DecisionChoiceQuestion):
                specs.append(
                    MetricOutputSpec.label(f"{question.name}.label", description=f"Chosen label for {question.name}")
                )
            confidence = f"Confidence of the decision model in its answer for {question.name}"
            if isinstance(question, DecisionNoulQuestion):
                confidence = f"Confidence in the answer for {question.name}, derived as max(p, 1 - p)"
            specs.append(MetricOutputSpec.continuous_score(f"{question.name}.confidence", description=confidence))
        return specs

    def _nan_result(self, diagnostics: list[MetricDiagnostic] | None = None) -> MetricResult:
        outputs: list[MetricOutput] = []
        for question in self.questions:
            label = "" if isinstance(question, DecisionChoiceQuestion) else None
            outputs.extend(_question_outputs(question, float("nan"), float("nan"), label))
        return MetricResult(outputs=outputs, diagnostics=diagnostics or [])

    def _handle_failure(self, error: Exception, message: str, reason: str) -> MetricResult:
        if not self.ignore_request_failure:
            raise error
        _logger.warning("%s: %s", message, error)
        # The row is saved with NaN scores, so it carries why: the log line is gone by then.
        details = {REASON_DETAIL: reason, "error": f"{type(error).__name__}: {error}"}
        return self._nan_result([MetricDiagnostic(message=message, details=details)])

    def _render_payload(self, input: MetricInput, model: Model) -> dict[str, Any]:
        item = input.row.data
        sample = input.candidate
        context = build_template_context(item, sample)
        metric_repr = template_metric_repr(self)

        def render(template_name: str, template: str | dict[str, Any] | list[Any]) -> object:
            return render_template_or_raise(
                template_name=template_name,
                template=template,
                context=context,
                item=item,
                sample=sample,
                metric_repr=metric_repr,
            )

        # A template that is one expression keeps the value's own type, so `{{item.count}}` renders a
        # number. The System One request takes text instructions and a text, object or list state.
        state = render("state_template", self.state_template)
        if not isinstance(state, (str, dict, list)):
            raise ValueError(
                f"The 'state_template' of the decision judge rendered to {type(state).__name__}; "
                "the state must be a string, an object or a list."
            )

        questions: dict[str, dict[str, Any]] = {}
        for question in self.questions:
            instructions = render(f"questions.{question.name}.instructions", question.instructions)
            if not isinstance(instructions, str):
                raise ValueError(
                    f"The instructions of decision judge question '{question.name}' rendered to "
                    f"{type(instructions).__name__}; instructions must be a string."
                )
            payload = _question_payload(question)
            payload["instructions"] = instructions
            questions[question.name] = payload

        return {"model": model.name, "state": state, "questions": questions}

    async def compute_scores(self, input: MetricInput) -> MetricResult:
        """Ask every question about one item/sample pair in a single request."""
        model = self._require_model()
        payload = self._render_payload(input, model)

        try:
            response = await self.decision_fn(
                url=_systemone_url(model.url),
                payload=payload,
                api_key=self._resolved_api_key(model),
                timeout=self.timeout_seconds,
                max_retries=self.max_retries,
                extra_headers=model.default_headers,
                model_id=model.name,
            )
        except ResilienceCancelledError:
            # The run is shutting down. That is not a failed request, so it is never a NaN row.
            raise
        except Exception as error:
            requests_log_var.get([]).append({"request": payload, "response": None, REQUEST_ERROR_KEY: str(error)})
            return self._handle_failure(
                _explain_request_error(error, model), "Decision judge request failed, marking as NaN", "request_failed"
            )
        requests_log_var.get([]).append({"request": payload, "response": response})

        try:
            verdicts = _parse_response(self.questions, response)
        except ValueError as error:
            return self._handle_failure(
                error, "Decision judge returned an invalid answer, marking as NaN", "invalid_answer"
            )

        outputs: list[MetricOutput] = []
        for question in self.questions:
            verdict = verdicts[question.name]
            outputs.extend(_question_outputs(question, verdict.value, verdict.confidence, verdict.label))
        details = {
            "model": response.get("model"),
            "usage": response.get("usage"),
            "probabilities": {name: verdict.probabilities for name, verdict in verdicts.items()},
        }
        return MetricResult(
            outputs=outputs,
            diagnostics=[MetricDiagnostic(message="Decision model answers", details=details)],
        )


def _explain_request_error(error: Exception, model: Model) -> Exception:
    """Say what a 404 or 405 most likely means: the endpoint does not serve the System One API."""
    if isinstance(error, HTTPStatusError) and error.response.status_code in (404, 405):
        explained = ValueError(
            f"Model '{model.name}' did not accept a System One request (HTTP {error.response.status_code}). "
            "The decision judge needs a model that serves POST /v1/systemone, and the URL of an inline "
            "model must be its /v1 base."
        )
        explained.__cause__ = error
        return explained
    return error


def _systemone_url(model_url: str) -> str:
    """Return the System One URL for a model's `/v1` URL, keeping any query string it carries."""
    parts = urlsplit(model_url)
    return parts._replace(path=f"{parts.path.rstrip('/')}/{_SYSTEMONE_PATH}").geturl()


def _question_payload(question: _Question) -> dict[str, Any]:
    """Return the System One question for one configured question, without its instructions."""
    if isinstance(question, DecisionChoiceQuestion):
        # The request takes a text description for every option, so a bare label describes itself.
        return {
            "type": "choice",
            "criteria": {rubric.label: rubric.description or rubric.label for rubric in question.criteria},
        }
    if isinstance(question, DecisionScoreQuestion):
        return {"type": "score", "criteria": list(question.levels)}
    payload: dict[str, Any] = {"type": "noul"}
    if question.criteria is not None:
        criteria = question.criteria.model_dump(exclude_none=True)
        if criteria:
            payload["criteria"] = criteria
    return payload


def _question_outputs(question: _Question, value: float, confidence: float, label: str | None) -> list[MetricOutput]:
    outputs = [MetricOutput(name=question.name, value=value)]
    if isinstance(question, DecisionChoiceQuestion):
        outputs.append(MetricOutput(name=f"{question.name}.label", value=label or ""))
    outputs.append(MetricOutput(name=f"{question.name}.confidence", value=confidence))
    return outputs


def _parse_response(questions: list[_Question], response: object) -> dict[str, _Verdict]:
    """Map a System One response to one verdict per question, or raise ValueError if any answer is unusable."""
    answers = response.get("answers") if isinstance(response, Mapping) else None
    if not isinstance(answers, Mapping):
        raise ValueError("Decision judge response has no answers.")
    verdicts: dict[str, _Verdict] = {}
    for question in questions:
        try:
            if isinstance(question, DecisionChoiceQuestion):
                verdict = _choice_verdict(question, _ChoiceAnswer.model_validate(answers.get(question.name)))
            elif isinstance(question, DecisionScoreQuestion):
                verdict = _score_verdict(question, _ScoreAnswer.model_validate(answers.get(question.name)))
            else:
                verdict = _noul_verdict(_NoulAnswer.model_validate(answers.get(question.name)))
        except ValidationError as error:
            raise ValueError(
                f"Decision judge returned an invalid answer for question '{question.name}': {error}"
            ) from error
        verdicts[question.name] = verdict
    return verdicts


def _choice_verdict(question: DecisionChoiceQuestion, answer: _ChoiceAnswer) -> _Verdict:
    # The model's `choice` and `confidence` are taken as returned. The probabilities are reported
    # with them and are not checked against them.
    values = {rubric.label: float(rubric.value) for rubric in question.criteria}
    if answer.choice not in values:
        raise ValueError(f"Decision judge chose unknown label {answer.choice!r} for question '{question.name}'.")
    return _Verdict(
        value=values[answer.choice],
        confidence=answer.confidence,
        probabilities=_label_probabilities(answer.probabilities, values, question.name),
        label=answer.choice,
    )


def _score_verdict(question: DecisionScoreQuestion, answer: _ScoreAnswer) -> _Verdict:
    top_level = len(question.levels) - 1
    if not -_LEVEL_TOLERANCE <= answer.score <= top_level + _LEVEL_TOLERANCE:
        raise ValueError(
            f"Decision judge score {answer.score} for question '{question.name}' is outside the levels "
            f"0 to {top_level}."
        )
    level = min(max(answer.score, 0.0), float(top_level))
    minimum, maximum = question.value_range()
    return _Verdict(
        value=minimum + (maximum - minimum) * level / top_level,
        confidence=answer.confidence,
        probabilities=_label_probabilities(
            answer.probabilities, [str(index) for index in range(len(question.levels))], question.name
        ),
    )


def _noul_verdict(answer: _NoulAnswer) -> _Verdict:
    # A noul answer carries no confidence of its own, so one is derived: how far it is from 0.5.
    return _Verdict(
        value=answer.noul,
        confidence=max(answer.noul, 1.0 - answer.noul),
        probabilities={"true": answer.noul, "false": 1.0 - answer.noul},
    )


def _label_probabilities(
    probabilities: dict[str, float], labels: Iterable[str], question_name: str
) -> dict[str, float]:
    """Return a probability for every label. A label the model leaves out has probability 0."""
    known = list(labels)
    unknown = sorted(set(probabilities) - set(known))
    if unknown:
        raise ValueError(f"Decision judge returned probabilities for unknown labels {unknown} of '{question_name}'.")
    return {label: probabilities.get(label, 0.0) for label in known}
