# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Decision judge metric runtime implementation."""

import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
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
from nhx_evals_sdk.metrics.remote import _post_to_remote_endpoint
from nhx_evals_sdk.metrics.resolution import collect_model_refs, resolve_model_refs
from nhx_evals_sdk.metrics.template_rendering import (
    build_template_context,
    render_template_or_raise,
)
from nhx_evals_sdk.resilience.scheduler import ResilienceCancelledError
from nhx_evals_sdk.resolver_protocols import ModelResolver, SecretResolver
from nhx_evals_sdk.values.common import SecretRef
from nhx_evals_sdk.values.metrics import (
    DecisionChoiceQuestion,
    DecisionJudge,
    DecisionNoulQuestion,
    DecisionScoreQuestion,
)
from nhx_evals_sdk.values.models import Model, ModelRef, filter_auth_headers
from nhx_evals_sdk.values.protocol import REASON_DETAIL
from nhx_evals_sdk.values.scores import RubricScore
from pydantic import PrivateAttr, SecretStr

__all__ = ["DecisionFn", "DecisionJudgeMetric"]

_logger = logging.getLogger(__name__)

SYSTEMONE_PATH = "systemone"
"""Path of the System One decision API, relative to the model's `/v1` URL."""

_PROBABILITY_SUM_TOLERANCE = 0.02
_LEVEL_TOLERANCE = 1e-6

DecisionFn = Callable[..., Awaitable[dict[str, Any]]]
"""Sends one System One request.

Called with `url`, `payload`, `api_key`, `timeout`, `max_retries`, `extra_headers` and `model_id`.
"""

_Question = DecisionChoiceQuestion | DecisionScoreQuestion | DecisionNoulQuestion


@dataclass(frozen=True)
class _Verdict:
    """One question's answer, mapped to the metric's outputs."""

    value: float
    confidence: float
    probabilities: dict[str, float]
    label: str | None = None


class DecisionJudgeMetric(DecisionJudge):
    """Runtime metric that scores rows with a decision model over the System One API."""

    _api_key: SecretStr | None = PrivateAttr(default=None)
    _decision_fn: DecisionFn | None = PrivateAttr(default=None)

    def set_decision_fn(self, decision_fn: DecisionFn) -> None:
        """Set the function that sends System One requests, replacing the HTTP call."""
        self._decision_fn = decision_fn

    @property
    def decision_fn(self) -> DecisionFn:
        """Get the request function, defaulting to the HTTP call if not injected."""
        return self._decision_fn or _post_to_remote_endpoint

    @property
    def scores(self) -> list[RubricScore]:
        """Rubric definitions of the choice questions, which aggregation uses to count chosen labels."""
        return [
            RubricScore(name=question.name, description=question.description, rubric=question.criteria)
            for question in self.questions
            if isinstance(question, DecisionChoiceQuestion)
        ]

    def _require_model(self) -> Model:
        """Return the resolved model or fail clearly when a ModelRef remains unresolved."""
        if isinstance(self.model, Model):
            return self.model
        raise ValueError(
            f"Model reference '{self.model.root}' has not been resolved. "
            "Register it with LocalBackend.model_resolver.register_model() before local execution."
        )

    def model_refs(self) -> dict[str, ModelRef]:
        """Return decision model references present on this metric."""
        return collect_model_refs(self)

    async def resolve_models(self, model_resolver: ModelResolver) -> None:
        """Resolve the decision model reference before the metric is used for evaluation."""
        await resolve_model_refs(self, model_resolver)
        self._api_key = None

    def secrets(self) -> dict[str, SecretRef]:
        """Return secret env mappings required by this metric."""
        if isinstance(self.model, ModelRef):
            return {}
        if self.model.api_key_secret and self.model.api_key_env:
            return {self.model.api_key_env: self.model.api_key_secret}
        return {}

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
            specs.append(
                MetricOutputSpec.continuous_score(
                    f"{question.name}.confidence",
                    description=f"Confidence of the decision model in its answer for {question.name}",
                )
            )
        return specs

    def _nan_result(self, diagnostics: list[MetricDiagnostic] | None = None) -> MetricResult:
        outputs: list[MetricOutput] = []
        for question in self.questions:
            label = "" if isinstance(question, DecisionChoiceQuestion) else None
            outputs.extend(_question_outputs(question, float("nan"), float("nan"), label))
        return MetricResult(outputs=outputs, diagnostics=diagnostics or [])

    def _handle_failure(self, error: Exception, message: str, reason: str) -> MetricResult:
        if not self.ignore_request_failure:
            if _http_status_error(error) is not None:
                # A run that continues after a scoring failure saves the raised error's text on the
                # row, so it gets the same status-only description as an ignored failure. Not
                # chained: the HTTP error's message names the request URL.
                raise RuntimeError(f"{message.partition(',')[0]}: {_describe_error(error)}") from None
            raise error
        cause = _describe_error(error)
        _logger.warning("%s: %s", message, cause)
        # The row is saved with NaN scores, so it carries why: the log line is gone by then.
        return self._nan_result([MetricDiagnostic(message=message, details={REASON_DETAIL: reason, "error": cause})])

    def _render_payload(self, input: MetricInput, model: Model) -> dict[str, Any]:
        item = input.row.data
        sample = input.candidate
        context = build_template_context(item, sample)
        # Names the metric by its questions. The full config includes the model URL, and this text
        # ends up in an error that is saved on the row.
        metric_repr = f"{type(self).__name__}(questions={[question.name for question in self.questions]})"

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
                f"{metric_repr} rendered its 'state_template' to {type(state).__name__}; "
                "the state must be a string, an object or a list."
            )
        questions: dict[str, dict[str, Any]] = {}
        for question in self.questions:
            instructions = render(f"questions.{question.name}.instructions", question.instructions)
            if not isinstance(instructions, str):
                raise ValueError(
                    f"{metric_repr} rendered the instructions of question '{question.name}' to "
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
                # Credentials travel as `api_key` only; a default header must not stand in for one.
                extra_headers=filter_auth_headers(model.default_headers),
                model_id=model.name,
            )
        except ResilienceCancelledError:
            # The run is shutting down. That is not a failed request, so it is never a NaN row.
            raise
        except Exception as error:
            requests_log_var.get([]).append(
                {"request": payload, "response": None, REQUEST_ERROR_KEY: _describe_error(error)}
            )
            return self._handle_failure(error, "Decision judge request failed, marking as NaN", "request_failed")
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


_MAX_ERROR_LENGTH = 500


def _describe_error(error: Exception) -> str:
    """Return an error as bounded text to save on a row."""
    http_error = _http_status_error(error)
    if http_error is None:
        text = f"{type(error).__name__}: {error}"
    else:
        # The status says what happened. The HTTP error's own message also names the request URL,
        # which is not kept on the row.
        status = f"{http_error.response.status_code} {http_error.response.reason_phrase}"
        text = f"{type(error).__name__}: {status if http_error is error else f'{error} ({status})'}"
    return text if len(text) <= _MAX_ERROR_LENGTH else f"{text[:_MAX_ERROR_LENGTH]}..."


def _http_status_error(error: Exception) -> HTTPStatusError | None:
    """Return the HTTP failure behind an error. The retry layer wraps it once the attempts run out."""
    if isinstance(error, HTTPStatusError):
        return error
    cause = error.__cause__
    return cause if isinstance(cause, HTTPStatusError) else None


def _systemone_url(model_url: str) -> str:
    """Return the System One URL for a model's `/v1` URL, keeping any query string it carries."""
    parts = urlsplit(model_url)
    return parts._replace(path=f"{parts.path.rstrip('/')}/{SYSTEMONE_PATH}").geturl()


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
        raise ValueError(f"Decision judge response has no answers. Response: {response}.")

    verdicts: dict[str, _Verdict] = {}
    for question in questions:
        answer = answers.get(question.name)
        if not isinstance(answer, Mapping):
            raise ValueError(f"Decision judge response has no answer for question '{question.name}'.")
        answer_type = answer.get("type", question.type)
        if answer_type != question.type:
            raise ValueError(
                f"Decision judge answered question '{question.name}' as '{answer_type}', expected '{question.type}'."
            )
        if isinstance(question, DecisionChoiceQuestion):
            verdicts[question.name] = _choice_verdict(question, answer)
        elif isinstance(question, DecisionScoreQuestion):
            verdicts[question.name] = _score_verdict(question, answer)
        else:
            verdicts[question.name] = _noul_verdict(question, answer)
    return verdicts


def _choice_verdict(question: DecisionChoiceQuestion, answer: Mapping[str, Any]) -> _Verdict:
    values = {rubric.label: float(rubric.value) for rubric in question.criteria}
    label = answer.get("choice")
    if not isinstance(label, str) or label not in values:
        raise ValueError(f"Decision judge chose unknown label {label!r} for question '{question.name}'.")
    return _Verdict(
        value=values[label],
        confidence=_unit_interval(answer.get("confidence"), question.name, "confidence"),
        probabilities=_probabilities(answer.get("probabilities"), set(values), question.name),
        label=label,
    )


def _score_verdict(question: DecisionScoreQuestion, answer: Mapping[str, Any]) -> _Verdict:
    top_level = len(question.levels) - 1
    level = _finite(answer.get("score"), question.name, "score")
    if not -_LEVEL_TOLERANCE <= level <= top_level + _LEVEL_TOLERANCE:
        raise ValueError(
            f"Decision judge score {level} for question '{question.name}' is outside the levels 0 to {top_level}."
        )
    # A score accepted just outside the levels must not rescale to a value outside the range.
    level = min(max(level, 0.0), float(top_level))
    minimum, maximum = question.value_range()
    return _Verdict(
        # Weighted this way, the result stays finite when `maximum - minimum` would overflow.
        value=minimum * (1.0 - level / top_level) + maximum * (level / top_level),
        confidence=_unit_interval(answer.get("confidence"), question.name, "confidence"),
        probabilities=_probabilities(
            answer.get("probabilities"), {str(index) for index in range(len(question.levels))}, question.name
        ),
    )


def _noul_verdict(question: DecisionNoulQuestion, answer: Mapping[str, Any]) -> _Verdict:
    probability = _unit_interval(answer.get("noul"), question.name, "noul")
    # A noul answer carries no confidence of its own: it is as confident as it is far from 0.5.
    return _Verdict(
        value=probability,
        confidence=max(probability, 1.0 - probability),
        probabilities={"true": probability, "false": 1.0 - probability},
    )


def _finite(value: object, question_name: str, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Decision judge returned invalid {field} {value!r} for question '{question_name}'.")
    try:
        number = float(value)
    except OverflowError:
        # JSON allows integers too large for a float.
        number = math.inf
    if not math.isfinite(number):
        raise ValueError(f"Decision judge returned non-finite {field} for question '{question_name}'.")
    return number


def _unit_interval(value: object, question_name: str, field: str) -> float:
    number = _finite(value, question_name, field)
    if not 0.0 <= number <= 1.0:
        raise ValueError(f"Decision judge returned {field} {number} outside 0 to 1 for question '{question_name}'.")
    return number


def _probabilities(value: object, known_labels: set[str], question_name: str) -> dict[str, float]:
    if not isinstance(value, Mapping) or not value:
        raise ValueError(f"Decision judge returned no probabilities for question '{question_name}'.")
    # Every configured label needs a probability: a map that leaves one out can sum to 1 and still
    # say nothing about the label the model chose.
    if set(value) != known_labels:
        unknown = sorted(str(label) for label in set(value) - known_labels)
        missing = sorted(known_labels - set(value))
        raise ValueError(
            f"Decision judge probabilities for question '{question_name}' do not match its labels: "
            f"unknown {unknown}, missing {missing}."
        )
    probabilities = {
        label: _unit_interval(probability, question_name, f"probability of {label!r}")
        for label, probability in value.items()
    }
    if abs(sum(probabilities.values()) - 1.0) > _PROBABILITY_SUM_TOLERANCE:
        raise ValueError(f"Decision judge probabilities for question '{question_name}' do not sum to 1.")
    return probabilities
