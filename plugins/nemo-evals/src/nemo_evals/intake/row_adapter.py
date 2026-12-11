# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Adapt a dataset-driven (row) evaluation result into the shape ``publish_to_intake`` consumes.

Row evaluation and agent evaluation converge at the Intake boundary: a row's ``sample`` is already
``{"output_text": ..., "response": ...}`` — the field names of ``AgentOutput`` — plus any
``trajectory`` or ``evidence`` the target returned. So rather than a second mapping and a second
publish loop, a row result is adapted to an ``AgentEvalResult`` and goes through the same publisher,
inheriting its idempotency guarantees. The published trace is, in order of preference: a trace the
target returned, the row's generation request (its messages, or the rendered body of a generic
target) ahead of the output, or the row's input followed by its final output text (see
``mapping.trial_to_atif_ingest``). That last input travels on its own trial, under the key an
agent-eval task carries it as: rows sharing a test case can still have been asked different inputs.

The row vocabulary maps as: one row -> one trial, one (row, metric key) -> one score. A row's
test case identity is its content hash by default, so repeated rows become repeated trials of a
single test case — which is what the trial/task split already expresses.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from nemo_evals.intake.mapping import ATIF_SCHEMA_VERSION, INSTRUCTION_KEY
from nhx_evals_sdk.agent_eval.results import AgentEvalResult, AgentEvalSummary, RunMetadata
from nhx_evals_sdk.agent_eval.scores import (
    AgentEvalDiagnostic,
    AgentEvalDiagnosticSeverity,
    AgentEvalScoreStatus,
    AgentEvalTaskScore,
)
from nhx_evals_sdk.agent_eval.trials import (
    AgentEvalTrial,
    AgentEvalTrialStatus,
    AgentOutput,
    TrialError,
    TrialMeasurements,
)
from nhx_evals_sdk.agent_eval.usage_keys import (
    CACHE_CREATION_INPUT_TOKENS_KEY,
    CACHE_READ_INPUT_TOKENS_KEY,
    CACHED_TOKENS_KEY,
    COMPLETION_TOKEN_KEYS,
    PROMPT_TOKEN_KEYS,
    SEPARATE_CACHE_KEYS,
    USAGE_COUNT_KEYS,
    USAGE_DETAILS_KEYS,
    _first_nonnegative_int,
    _first_usage_details,
)
from nhx_evals_sdk.values.dataset_schemas import _KNOWN_BINDING_FIELDS
from nhx_evals_sdk.values.evidence import EVIDENCE_FORMAT_ATIF, EVIDENCE_TRACE, CandidateEvidence, EvidenceDescriptor
from nhx_evals_sdk.values.multi_metric_results import BenchmarkEvaluationResult
from nhx_evals_sdk.values.results import EvaluationResult, RowScore
from pydantic import ValidationError

logger = logging.getLogger(__name__)

#: Key ``sample`` carries when generation itself failed, rather than the metric.
_INFERENCE_ERROR = "inference_error"

#: Canonical evaluator fields that ``field_mapping`` copies into a row alongside its own columns.
_CANONICAL_FIELDS = frozenset(_KNOWN_BINDING_FIELDS)

#: Chat roles and the ATIF step source each becomes; any other role is the user's side of the turn.
_MESSAGE_SOURCES = {"system": "system", "developer": "system", "assistant": "agent"}


class RowIdentityError(ValueError):
    """A row's published identity is unusable — missing, or shared with another row."""


def _canonical_row_hash(item: Mapping[str, Any]) -> str:
    """Stable ``sha256`` of a row's dataset content, excluding field-mapping's canonical aliases.

    Mirrors ``gym_runtime._canonical_row_hash``: identity is the row content alone, so a row keeps
    its id across dataset revisions and reorderings and a changed row becomes a new test case. The
    aliases are excluded because they duplicate values already in the row, so hashing them would
    change the id whenever only the ``field_mapping`` changed.
    """
    payload = {key: value for key, value in item.items() if key not in _CANONICAL_FIELDS}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _task_id(item: Mapping[str, Any], index: int, test_case_id_field: str | None) -> str:
    """The row's test case identity — stable run over run, so rollups line up."""
    if test_case_id_field is None:
        return _canonical_row_hash(item)
    if test_case_id_field not in item:
        raise RowIdentityError(
            f"Row {index} has no {test_case_id_field!r} column; "
            f"available columns: {sorted(item)}. "
            "Fix `publication.intake.test_case_id_field` or remove it to identify rows by content."
        )
    task_id = str(item[test_case_id_field])
    if not task_id.strip():
        raise RowIdentityError(f"Row {index} has a blank {test_case_id_field!r}; every row needs a non-blank id.")
    return task_id


def _output(row: RowScore) -> AgentOutput | None:
    """The row's generated output, or ``None`` when generation failed or produced nothing."""
    if row.sample.get(_INFERENCE_ERROR):
        return None
    output_text = row.sample.get("output_text")
    response = row.sample.get("response")
    if output_text is None and response is None:
        return None
    return AgentOutput(output_text=output_text, response=response)


def _input_text(row: RowScore) -> str | None:
    """The input the target was asked: the first user step published for its generation request.

    That is the step Intake reads a trace's input from, so a multi-turn conversation's input is its
    first user turn wherever it is shown. The request is the one ``_generation_request`` picks,
    whether its call succeeded or failed. An offline row, or one whose inference function logged
    nothing, has none and so no input.
    """
    request = _generation_request(row)
    if request is None:
        return None
    return next((step["message"] for step in _request_steps(request) if step["source"] == "user"), None)


def _evidence(row: RowScore, output: AgentOutput | None) -> CandidateEvidence | None:
    """The row's evidence, with an ATIF trace filled in when it has none.

    An ATIF trace the evidence already holds wins, then a returned ATIF ``trajectory``, then the
    row's generation request ahead of its output. A trace already held in another format, such as
    OTLP, stays primary; the ATIF one is then filed under ``"trace:atif"``, where the publisher's ATIF
    read finds it.

    The trajectory is filed as ATIF rather than generic JSON because the publisher reads the trace
    in that format alone. One that does not declare an ATIF schema cannot be published as steps.
    Evidence that does not validate is dropped with a warning rather than failing the whole run's
    publish.
    """
    evidence = row.sample.get("evidence")
    if evidence is not None and not isinstance(evidence, CandidateEvidence):
        try:
            evidence = CandidateEvidence.model_validate(evidence)
        except ValidationError as error:
            logger.warning(
                "Ignoring malformed evidence on row %s: %s",
                row.row_index,
                error.errors(include_url=False, include_input=False),
            )
            evidence = None
    traces: list[EvidenceDescriptor] = []
    trajectory = row.sample.get("trajectory")
    if isinstance(trajectory, dict) and str(trajectory.get("schema_version", "")).startswith("ATIF"):
        traces.append(EvidenceDescriptor(kind=EVIDENCE_TRACE, format=EVIDENCE_FORMAT_ATIF, data=trajectory))
    request = _request_evidence(row, output)
    if request is not None:
        traces.append(request.descriptors[EVIDENCE_TRACE])
    if not traces:
        return evidence
    descriptors = dict(evidence.descriptors) if evidence is not None else {}
    for trace in traces:
        descriptors.setdefault(EVIDENCE_TRACE, trace)
        descriptors.setdefault(f"{EVIDENCE_TRACE}:{EVIDENCE_FORMAT_ATIF}", trace)
    return CandidateEvidence(descriptors=descriptors, metadata=dict(evidence.metadata) if evidence is not None else {})


def _generation_error(row: RowScore) -> TrialError:
    """Why the row has no output; Intake marks a trajectory failed only when it carries an error."""
    inference_error = row.sample.get(_INFERENCE_ERROR)
    if inference_error:
        return TrialError(type="InferenceError", message=str(inference_error))
    return TrialError(type="EmptyOutput", message="Generation produced no output.")


def _generation_request(row: RowScore) -> Mapping[str, Any] | None:
    """The request that produced the row's sample, or ``None`` when the row records none.

    Agent samples normalize the raw reply, so prefer the generation prefix recorded before scoring.
    If several calls could have produced the sample, or the row predates that boundary, require a
    matching response rather than guessing.
    """
    calls = row.requests[: row.generation_request_count]
    if row.generation_request_count == 1 and calls:
        request = calls[0].get("request")
        return request if isinstance(request, Mapping) else None
    response = row.sample.get("response")
    if response is None:
        return None
    for entry in calls:
        if isinstance(entry, Mapping) and entry.get("response") == response:
            request = entry.get("request")
            return request if isinstance(request, Mapping) else None
    return None


def _text(content: object) -> str:
    return content if isinstance(content, str) else json.dumps(content, sort_keys=True, default=str)


def _request_steps(request: Mapping[str, Any]) -> list[dict[str, Any]]:
    """ATIF steps for what the target was sent: its chat messages, its prompt or NAT ``input_message``,
    else the whole request body."""
    messages = request.get("messages")
    if isinstance(messages, list) and messages:
        if all(isinstance(msg, Mapping) and isinstance(msg.get("role"), str) and "content" in msg for msg in messages):
            return [
                {"source": _MESSAGE_SOURCES.get(msg["role"], "user"), "message": _text(msg["content"])}
                for msg in messages
            ]
    elif isinstance(prompt := request.get("prompt", request.get("input_message")), str):
        return [{"source": "user", "message": prompt}]
    # A generic target's rendered body is its request; the sampling settings ride along with it.
    return [{"source": "user", "message": _text(dict(request))}]


def _request_evidence(row: RowScore, output: AgentOutput | None) -> CandidateEvidence | None:
    """The row's request and output as an inline ATIF trace, or ``None`` when no request was recorded."""
    request = _generation_request(row)
    if request is None:
        return None
    steps = _request_steps(request)
    if output is not None and output.output_text is not None:
        agent_step: dict[str, Any] = {"source": "agent", "message": output.output_text}
        model = request.get("model")
        if isinstance(model, str):
            agent_step["model_name"] = model
        steps.append(agent_step)
    if not steps:
        return None
    trajectory = {"schema_version": ATIF_SCHEMA_VERSION, "steps": steps}
    return CandidateEvidence(
        descriptors={
            EVIDENCE_TRACE: EvidenceDescriptor(kind=EVIDENCE_TRACE, format=EVIDENCE_FORMAT_ATIF, data=trajectory)
        }
    )


def _token_measurements(row: RowScore) -> TrialMeasurements:
    """Normalize the generation response's ``usage`` block into typed measurements.

    A row's generation response is the only place its token usage survives: ``row.requests`` mixes
    the generation call with each metric's judge calls, so summing that would credit judge tokens to
    the agent. ``TrialMeasurements`` derives the canonical total from the parts.

    OpenAI's cache detail is already included in prompt tokens. Anthropic's cache
    creation/read fields are separate and are added to input tokens exactly once.

    No key list covers every provider, and a renamed key would fail the same silent way this
    function exists to fix, so a usage block that yields nothing is logged with the keys it actually
    carried. An unrecognized schema is then a log line naming what to add, not an unexplained blank.
    """
    response = row.sample.get("response")
    usage = response.get("usage") if isinstance(response, Mapping) else None
    if not isinstance(usage, Mapping):
        return TrialMeasurements()
    _warn_invalid_usage_counts(usage, row_index=row.row_index)

    separate_cache = any(key in usage for key in SEPARATE_CACHE_KEYS)
    details = _first_usage_details(usage)
    inclusive_cache = details is not None and CACHED_TOKENS_KEY in details
    completion = _first_nonnegative_int(usage, *COMPLETION_TOKEN_KEYS)

    if separate_cache and inclusive_cache:
        logger.warning(
            "Row %r generation usage contains both inclusive cache details and separate cache fields; "
            "omitting ambiguous prompt/cache measurements",
            row.row_index,
        )
        return TrialMeasurements(completion_tokens=completion)

    cache_read = _first_nonnegative_int(usage, CACHE_READ_INPUT_TOKENS_KEY) if separate_cache else None
    cache_creation = _first_nonnegative_int(usage, CACHE_CREATION_INPUT_TOKENS_KEY) if separate_cache else None
    invalid_separate_cache = any(
        key in usage and usage[key] is not None and _first_nonnegative_int(usage, key) is None
        for key in SEPARATE_CACHE_KEYS
    )
    prompt = _first_nonnegative_int(usage, *PROMPT_TOKEN_KEYS)
    if separate_cache and prompt is not None:
        prompt = None if invalid_separate_cache else prompt + (cache_creation or 0) + (cache_read or 0)
    elif details is not None and CACHED_TOKENS_KEY in details:
        cache_read = _first_nonnegative_int(details, CACHED_TOKENS_KEY)

    captured = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_creation,
    }
    recorded = {key: value for key, value in captured.items() if value is not None}
    if not recorded:
        logger.warning(
            "Row %r has no recognized token counts in the generation response's usage block; keys present: %s",
            row.row_index,
            sorted(str(key) for key in usage),
        )
    return TrialMeasurements(**recorded)


def _warn_invalid_usage_counts(usage: Mapping[str, Any], *, row_index: int | None) -> None:
    for key in USAGE_COUNT_KEYS:
        if key in usage and usage[key] is not None and _first_nonnegative_int(usage, key) is None:
            logger.warning(
                "Row %r has invalid generation usage %s=%r; expected a non-negative integer and omitted it",
                row_index,
                key,
                usage[key],
            )
    for details_key in USAGE_DETAILS_KEYS:
        details = usage.get(details_key)
        if (
            isinstance(details, Mapping)
            and CACHED_TOKENS_KEY in details
            and details[CACHED_TOKENS_KEY] is not None
            and _first_nonnegative_int(details, CACHED_TOKENS_KEY) is None
        ):
            logger.warning(
                "Row %r has invalid generation usage %s.cached_tokens=%r; expected a non-negative integer and omitted it",
                row_index,
                details_key,
                details[CACHED_TOKENS_KEY],
            )


def _scores(row: RowScore, *, run_id: str, task_id: str, trial_id: str) -> list[AgentEvalTaskScore]:
    """One score per metric key on the row; ``metrics`` values are already ``MetricOutput``."""
    errors = row.metric_errors or {}
    diagnostics = row.metric_diagnostics or {}
    scores: list[AgentEvalTaskScore] = []
    for metric_key, outputs in row.metrics.items():
        error = errors.get(metric_key)
        # Error first: this is the leading general diagnostic, and the failure is what a reader
        # needs to see when a score can eventually be published as a failed measurement.
        row_diagnostics = [
            AgentEvalDiagnostic(
                severity=AgentEvalDiagnosticSeverity.WARNING,
                message=item.message,
                details=dict(item.details or {}),
            )
            for item in diagnostics.get(metric_key, [])
        ]
        if error:
            row_diagnostics.insert(0, AgentEvalDiagnostic(severity=AgentEvalDiagnosticSeverity.ERROR, message=error))
        scores.append(
            AgentEvalTaskScore(
                id=f"{run_id}:{trial_id}:{metric_key}",
                run_id=run_id,
                task_id=task_id,
                trial_id=trial_id,
                metric_type=metric_key,
                status=AgentEvalScoreStatus.FAILED if error else AgentEvalScoreStatus.COMPLETED,
                outputs=list(outputs),
                diagnostics=row_diagnostics,
            )
        )
    return scores


def trial_identities(items: Sequence[Mapping[str, Any]], test_case_id_field: str | None) -> list[tuple[str, str]]:
    """Return each row's ``(task_id, trial_id)``, in row order.

    ``items`` are the rows as evaluated, after field mapping. The eval job computes these before
    generation, to tell the agent which session each row is, and again at publish time from the
    row scores; both must agree, so both come from here.
    """
    identities: list[tuple[str, str]] = []
    first_seen: dict[str, int] = {}
    occurrences: dict[str, int] = {}
    for index, item in enumerate(items):
        task_id = _task_id(item, index, test_case_id_field)
        repeat = occurrences.get(task_id, 0)
        # A named column that repeats is a misconfiguration — the submitter said it identifies rows.
        # Identical content under the content hash is just the same test case evaluated twice.
        if repeat and test_case_id_field is not None:
            raise RowIdentityError(
                f"Rows {first_seen[task_id]} and {index} share test case id {task_id!r} from column "
                f"{test_case_id_field!r}. Name a column whose values are unique per row."
            )
        occurrences[task_id] = repeat + 1
        first_seen.setdefault(task_id, index)
        # Session ids are `{run_id}:{trial id}`, so repeats need distinct trial ids or the second
        # trajectory would replace the first. They keep one `task_id`, which is what rollups group on.
        identities.append((task_id, task_id if repeat == 0 else f"{task_id}#{repeat + 1}"))
    return identities


def row_result_to_agent_eval_result(
    result: EvaluationResult | BenchmarkEvaluationResult,
    *,
    run_id: str,
    started_at: datetime,
    test_case_id_field: str | None = None,
) -> AgentEvalResult:
    """Adapt a row evaluation result for ``publish_to_intake``.

    ``run_id`` and ``started_at`` come from the job: a row result carries neither, and both must be
    stable across a re-publish or the trajectory lands as a duplicate span rather than replacing the
    previous one.

    Reads the top-level ``row_scores`` only. ``BenchmarkEvaluationResult`` repeats every row under
    ``per_metric[key].row_scores`` as well; walking those would publish each row once per metric.
    """
    trials: list[AgentEvalTrial] = []
    scores: list[AgentEvalTaskScore] = []
    identities = trial_identities([row.item for row in result.row_scores], test_case_id_field)
    for row, (task_id, trial_id) in zip(result.row_scores, identities, strict=True):
        output = _output(row)
        input_text = _input_text(row)
        trials.append(
            AgentEvalTrial(
                id=trial_id,
                task_id=task_id,
                status=AgentEvalTrialStatus.COMPLETED if output is not None else AgentEvalTrialStatus.FAILED,
                output=output,
                error=_generation_error(row) if output is None else None,
                evidence=_evidence(row, output),
                measurements=_token_measurements(row).with_runtime(row.runtime_sec),
                metadata={INSTRUCTION_KEY: input_text} if input_text is not None else {},
            )
        )
        scores.extend(_scores(row, run_id=run_id, task_id=task_id, trial_id=trial_id))

    return AgentEvalResult(
        run_id=run_id,
        tasks=[],
        trials=trials,
        scores=scores,
        summary=AgentEvalSummary(scores=result.aggregate_scores),
        metadata=RunMetadata(started_at=started_at),
    )
