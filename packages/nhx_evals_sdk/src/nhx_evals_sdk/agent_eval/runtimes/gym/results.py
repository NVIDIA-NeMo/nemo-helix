# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What Gym produced, read back as trials and scores.

Covers the rollout and failure records, the aggregate metrics Gym computes for itself, and the
judgement calls in between: which records represent an agent that actually ran, and which reward
is a measurement rather than an artefact of one that did not.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from google.protobuf.json_format import MessageToDict
from nhx_evals_sdk.agent_eval.reward_keys import (
    GYM_COUNT_AS_ZERO_KEY,
    GYM_OMITTED_KEY,
    GYM_REWARD_COMPONENTS_KEY,
    reward_key_rejection,
)
from nhx_evals_sdk.agent_eval.runtimes.gym.config import DEFAULT_REWARD_KEY, GymScoring, model_call_capture_dir
from nhx_evals_sdk.agent_eval.runtimes.gym.records import (
    ENV_LOG_NAME,
    FABRIC_RESULT_KEY,
    NG_ATTEMPT_INDEX,
    NG_FAILURE_CLASS,
    NG_ROLLOUT_INDEX,
    NG_TASK_INDEX,
    is_undispatched,
    read_jsonl,
)
from nhx_evals_sdk.agent_eval.runtimes.trace_evidence import (
    ATIF_ARTIFACT_KIND,
    OTLP_ARTIFACT_KIND,
    declared_artifacts,
    register_trace_evidence,
)
from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask
from nhx_evals_sdk.agent_eval.trials import (
    UNKNOWN_ERROR_TYPE,
    AgentEvalTrial,
    AgentEvalTrialStatus,
    AgentOutput,
    TrialError,
    TrialMeasurements,
)
from nhx_evals_sdk.agent_eval.usage import EVIDENCE_USAGE_BY_MODEL, ModelUsage, UsageByModel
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
from nhx_evals_sdk.metrics.protocol import Metric
from nhx_evals_sdk.metrics.utils import as_finite_float
from nhx_evals_sdk.ng_trajectory_otlp import recorded_model_calls, rollout_to_resource_spans
from nhx_evals_sdk.ng_trajectory_otlp.convert import response_output_text
from nhx_evals_sdk.values.evidence import (
    EVIDENCE_FORMAT_JSON,
    EVIDENCE_FORMAT_OTLP,
    EVIDENCE_TRACE,
    CandidateEvidence,
    EvidenceDescriptor,
)
from nhx_evals_sdk.values.results import AggregateRangeScore, AggregateScalarScore, AggregateScore
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans

logger = logging.getLogger(__name__)

#: Evidence key for Gym's own model-call capture, kept beside the OTLP view projected from it.
#: Named for NeMo Gym's documented `ng_trajectory` schema; 0.5.0 writes it as one
#: `<rollout_id>.capture.jsonl` per rollout rather than as a field on the rollout record.
NG_TRAJECTORY_EVIDENCE = "ng_trajectory"
#: ``TrialError.type`` for a rollout whose agent produced no output and never called the model.
AGENT_NEVER_RAN_ERROR_TYPE = "agent_never_ran"
#: Trial metadata key holding every diagnostic a failures-sidecar record carries, verbatim.
GYM_FAILURE_RECORD = "gym_failure_record"
#: Trial metadata key set on every rollout of a run with ``scoring="external"``.
SCORED_OUTSIDE_HELIX = "scored_outside_helix"
#: Error type of an externally scored rollout whose response holds no answer to grade.
EMPTY_CAPTURE_ERROR_TYPE = "empty_capture"


_TOKEN_USAGE_KEYS = ("total_tokens", "input_tokens", "output_tokens", "prompt_tokens", "completion_tokens")
#: The subset that proves a call happened. A model call always consumes input tokens, so zero on any
#: of these is evidence the model was never reached; zero output tokens only means an empty answer.
_INPUT_TOKEN_KEYS = ("total_tokens", "input_tokens", "prompt_tokens")
#: Where a failures-sidecar record may say why the attempt failed. Gym's failure-record schema isn't
#: contractual, so this probes the keys agents write, then Gym's own (0.6+, and its judge failsafe).
_FAILURE_MESSAGE_KEYS = (
    "error",
    "exception",
    "failure_reason",
    "error_message",
    "_ng_failure_message",
    "_ng_failure_judge_error",
)
#: The exception Gym caught (0.6+), else the failure class Gym routed the record to the sidecar by.
_FAILURE_TYPE_KEYS = ("_ng_failure_type", "_ng_failure_class")
#: Prefix of every key Gym writes about a failure: its class, the exception, the HTTP status and reply,
#: and later additions such as the stage. Gym strips by it before scoring a failure row as zero.
_NG_FAILURE_PREFIX = "_ng_failure_"
#: What the server answered a failed ``/run`` with. A NeMo Gym server answers 500 with its handler's
#: exception, so this holds the cause that the transport message only gives the status of.
_NG_FAILURE_RESPONSE_BODY = "_ng_failure_response_body"
#: ``error_category`` of a streamed call that closed before its last event, so its token counts may be partial.
_CUT_OFF_STREAM = "stream_truncated"
#: Cap on each reason in ``TrialError.message``. The message goes onto the trace's root span, and Intake takes
#: no span over its request limit. The Gym file the trial links to keeps the full text.
_MAX_FAILURE_REASON_CHARS = 8192


def _first_text(record: Mapping[str, Any], keys: Sequence[str]) -> str | None:
    """The first of ``keys`` holding a non-blank string, or ``None``.

    Strings only, because ``TrialError`` takes nothing else and an odd record must not sink the run.
    A non-string under an earlier key is skipped, so it cannot hide a usable value under a later one.
    """
    return next((value for value in map(record.get, keys) if isinstance(value, str) and value.strip()), None)


def _diagnostic_text(value: Any, *, reply: bool = False) -> str | None:
    """One diagnostic as text: a string trimmed, an object or list as JSON, anything else ``None``.

    Gym's servers JSON-encode their reply, so a reply that decodes to a string is shown decoded.
    """
    if reply and isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (ValueError, RecursionError):  # json also refuses huge numbers and deep nesting
            decoded = None
        if isinstance(decoded, str):
            value = decoded
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, (Mapping, list)) and value:
        return json.dumps(value)
    return None


def _failure_message(record: Mapping[str, Any]) -> str | None:
    """Every reason the record gives for the failure, once each, one per line.

    Each producer writes its own key, so a record can hold several. The server's reply comes last:
    for a ``/run`` that failed, Gym's message is the transport exception's text, which names the
    status and URL, while the reply holds the cause.
    """
    parts: list[str] = []
    for key in (*_FAILURE_MESSAGE_KEYS, _NG_FAILURE_RESPONSE_BODY):
        text = _diagnostic_text(record.get(key), reply=key == _NG_FAILURE_RESPONSE_BODY)
        if text is not None and (reason := text[:_MAX_FAILURE_REASON_CHARS]) not in parts:
            parts.append(reason)
    return "\n".join(parts) or None


def _possible_masked_failure(record: Mapping[str, Any], *, scoring: GymScoring = "gym") -> str | None:
    masked = record.get("mask_sample") is True
    failure = _first_text(record, ("failure_kind", *_FAILURE_TYPE_KEYS)) if masked else None
    if scoring == "external":
        # Held back for grading outside Helix, a rollout is captured unless the environment names a failure
        # or there is no answer to grade: an agent that swallows its own error still returns a response.
        return failure or (EMPTY_CAPTURE_ERROR_TYPE if _no_answer(record) else None)
    return (failure or UNKNOWN_ERROR_TYPE) if masked else None


def _no_answer(record: Mapping[str, Any]) -> bool:
    """True when the record's response carries no non-blank answer text, in any shape Gym accepts."""
    return not _answer_text(record.get("response")).strip()


def _answer_text(response: Any) -> str:
    """The answer in a Gym response: a string, or ``output`` as a string, one message, or a Responses API list."""
    if isinstance(response, str):
        return response
    if not isinstance(response, Mapping):
        return ""
    output = response.get("output")
    if isinstance(output, str):
        return output
    if isinstance(output, Mapping):
        if isinstance(text := output.get("text"), str):
            return text
        response = {**response, "output": [output]}
    return response_output_text(response) or ""


def rollout_failure(record: Mapping[str, Any], *, scoring: GymScoring = "gym") -> str | None:
    """The failure a rollout record reports, as its trial will: Gym's failure class, or that the agent never ran."""
    failure = record.get(NG_FAILURE_CLASS)
    if failure is not None:
        return str(failure)
    return AGENT_NEVER_RAN_ERROR_TYPE if _agent_never_ran(record) else _possible_masked_failure(record, scoring=scoring)


def _agent_never_ran(record: Mapping[str, Any]) -> bool:
    """True when a result record shows the agent produced nothing *and* never called the model.

    A verifier-scored runner reports whatever score the environment computed, so an agent that
    silently failed to start is indistinguishable from one that tried and scored 0.0 — the record
    looks normal, no failure is reported alongside it, and the run succeeds. Observed on
    ``legal_agent_bench``, whose agent died locating its task tree and returned an empty response:
    two "completed" trials scoring 0.0, no model call, no failure recorded.

    Deliberately conservative — **both** conditions must hold:

    * no output, and
    * a stated zero on the input side of token usage.

    An empty answer alone is a legitimate result (a model can return nothing and earn 0.0), so it is
    not sufficient. Zero *input* tokens is what says the model was never called: a call always sends
    a prompt, whereas zero output tokens only describes an empty answer. A record carrying no
    ``response`` key at all is left alone — some runners populate it differently, and this must not
    reclassify trials it does not understand.
    """
    response = record.get("response")
    if not isinstance(response, Mapping):
        return False
    if "output" not in response:
        # Nothing to judge: some runners shape `response` differently, and absence is not emptiness.
        return False
    # Any non-empty value counts as output, whatever its shape. Checking `len(...) > 0` on a list
    # alone would treat a plain string answer — or a single mapping — as "produced nothing" and fail
    # a trial that ran perfectly well.
    if response["output"]:
        return False
    usage = response.get("usage")
    if not isinstance(usage, Mapping):
        # No usage block to corroborate with; an empty output on its own is not enough to judge.
        return False
    # Zero usage has to be *stated*, not inferred from a key being absent. Two vocabularies are in
    # play — the Responses API's `input_tokens`/`output_tokens` and Chat Completions'
    # `prompt_tokens`/`completion_tokens` — and Gym's model servers speak both depending on the
    # adapter. Reading only one set would make a real call reported in the other read as zero.
    reported = [usage[key] for key in _TOKEN_USAGE_KEYS if isinstance(usage.get(key), (int, float))]
    if any(value > 0 for value in reported):
        return False
    # The discriminating evidence is *input*-side, and only input-side. Calling a model always sends
    # a prompt, so zero input tokens cannot describe a call that happened; zero **output** tokens
    # merely describes an empty answer, which is a legitimate result. Requiring an input-side count
    # rules out a whole class of false positives — a provider reporting only `output_tokens: 0`, or
    # only `completion_tokens: 0` — rather than excluding those shapes one at a time.
    input_side = [usage[key] for key in _INPUT_TOKEN_KEYS if isinstance(usage.get(key), (int, float))]
    return bool(input_side) and all(value == 0 for value in input_side)


def _usage_measurements(record: Mapping[str, Any]) -> TrialMeasurements:
    """Normalize Gym response usage for both rollout and failure records."""
    response = record.get("response")
    usage = response.get("usage") if isinstance(response, Mapping) else None
    if not isinstance(usage, Mapping):
        return TrialMeasurements()
    _warn_invalid_usage_counts(record, usage)

    separate_cache = any(usage.get(key) is not None for key in SEPARATE_CACHE_KEYS)
    details = _first_usage_details(usage)
    inclusive_cache = details is not None and details.get(CACHED_TOKENS_KEY) is not None
    completion = _first_nonnegative_int(usage, *COMPLETION_TOKEN_KEYS)
    if separate_cache and inclusive_cache:
        logger.warning(
            "Gym task=%r rollout=%r usage contains both inclusive cache details and separate cache fields; "
            "omitting ambiguous prompt/cache measurements",
            record.get(NG_TASK_INDEX),
            record.get(NG_ROLLOUT_INDEX),
        )
        return TrialMeasurements(completion_tokens=completion)

    prompt = _first_nonnegative_int(usage, *PROMPT_TOKEN_KEYS)
    cache_read = _first_nonnegative_int(usage, CACHE_READ_INPUT_TOKENS_KEY) if separate_cache else None
    cache_creation = _first_nonnegative_int(usage, CACHE_CREATION_INPUT_TOKENS_KEY) if separate_cache else None
    invalid_separate_cache = any(
        key in usage and usage[key] is not None and _first_nonnegative_int(usage, key) is None
        for key in SEPARATE_CACHE_KEYS
    )
    if separate_cache and prompt is not None:
        prompt = None if invalid_separate_cache else prompt + (cache_creation or 0) + (cache_read or 0)
    elif details is not None and CACHED_TOKENS_KEY in details:
        cache_read = _first_nonnegative_int(details, CACHED_TOKENS_KEY)

    return TrialMeasurements(
        prompt_tokens=prompt,
        completion_tokens=completion,
        cache_creation_tokens=cache_creation,
        cache_read_tokens=cache_read,
    )


def _call_usage(calls: Sequence[Mapping[str, Any]], record: Mapping[str, Any]) -> UsageByModel:
    """Add up one rollout's recorded model calls by model, and time them from the first to the last."""
    models: dict[str, ModelUsage] = {}
    for call in calls:
        usage = ModelUsage.from_measurements(_call_measurements(call, record))
        usage.calls = 1
        if usage.total_tokens is None and _was_refused(call):
            usage.input_tokens = usage.output_tokens = 0
        elif usage.input_tokens is None or usage.output_tokens is None or call.get("error_category") == _CUT_OFF_STREAM:
            usage.calls_missing_usage = 1
        models.setdefault(_call_model(call), ModelUsage()).add(usage)
    starts = [start for call in calls if (start := as_finite_float(call.get("started_at"))) is not None]
    ends = [end for call in calls if (end := as_finite_float(call.get("completed_at"))) is not None]
    timed = starts and ends and max(ends) >= min(starts)
    return UsageByModel(
        models=models,
        complete=not _missed_a_call(record),
        runtime_sec=round(max(ends) - min(starts), 3) if timed else None,
    )


def _missed_a_call(record: Mapping[str, Any]) -> bool:
    """Whether Gym noted on the rollout record that it couldn't record or read back one of its model calls."""
    capture = record.get("ng_model_call_capture")
    gaps = capture.get("gaps") if isinstance(capture, Mapping) else None
    codes = [gap.get("code") for gap in gaps if isinstance(gap, Mapping)] if isinstance(gaps, list) else []
    # Gaps with another prefix are about the trajectory, not about the calls.
    return any(isinstance(code, str) and code.startswith("model_call_capture_") for code in codes)


def _was_refused(call: Mapping[str, Any]) -> bool:
    """Whether a recorded call was turned away before the model ran, so it used no tokens.

    A stream that was already open keeps status 200, and Gym records the refusal in one of the other two keys.
    After a timeout (408) or a dropped connection (499) the model may have run, so those don't count as refused.
    """
    statuses = (call.get(key) for key in ("status_code", "upstream_status_code", "local_status_code"))
    return any(isinstance(status, int) and 400 <= status < 500 and status not in (408, 499) for status in statuses)


def _call_measurements(call: Mapping[str, Any], record: Mapping[str, Any]) -> TrialMeasurements:
    """One recorded call's token counts, whether Gym already normalized them or kept the provider's own."""
    if "tokens_in" in call or "tokens_out" in call:
        # ``tokens_in`` is the whole prompt: the tokens read from and written to the cache are part of it.
        return TrialMeasurements(
            prompt_tokens=_first_nonnegative_int(call, "tokens_in"),
            completion_tokens=_first_nonnegative_int(call, "tokens_out"),
            cache_creation_tokens=_first_nonnegative_int(call, "cache_creation_tokens"),
            cache_read_tokens=_first_nonnegative_int(call, CACHED_TOKENS_KEY),
        )
    response = call.get("response")
    measured = _usage_measurements({**record, "response": response})
    usage = response.get("usage") if isinstance(response, Mapping) else None
    details = _first_usage_details(usage) if isinstance(usage, Mapping) else None
    if details is not None and measured.cache_creation_tokens is None:
        # OpenAI's name for cache writes, then LiteLLM's.
        written = _first_nonnegative_int(details, "cache_write_tokens", "cache_creation_tokens")
        measured = measured.model_copy(update={"cache_creation_tokens": written})
    return measured


def _call_model(call: Mapping[str, Any]) -> str:
    """The model that answered a recorded call, else the one asked for."""
    response, request, server = call.get("response"), call.get("request"), call.get("model_ref")
    names = (
        call.get("model"),
        response.get("model") if isinstance(response, Mapping) else None,
        request.get("model") if isinstance(request, Mapping) else None,
        # Only Gym's name for the server it called, such as "policy_model".
        server.get("name") if isinstance(server, Mapping) else None,
    )
    return next((name for name in names if isinstance(name, str) and name), "unknown")


def _warn_invalid_usage_counts(record: Mapping[str, Any], usage: Mapping[str, Any]) -> None:
    trial_label = f"task={record.get(NG_TASK_INDEX)!r} rollout={record.get(NG_ROLLOUT_INDEX)!r}"
    for key in USAGE_COUNT_KEYS:
        if key in usage and usage[key] is not None and _first_nonnegative_int(usage, key) is None:
            logger.warning(
                "Gym %s has invalid usage %s=%r; expected a non-negative integer and omitted it",
                trial_label,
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
                "Gym %s has invalid usage %s.cached_tokens=%r; expected a non-negative integer and omitted it",
                trial_label,
                details_key,
                details[CACHED_TOKENS_KEY],
            )


def require_full_coverage(tasks: Sequence[AgentEvalTask], *, covered_task_ids: set[str], rollouts_path: Path) -> None:
    """Fail the run when Gym produced no trial at all for some requested task.

    :class:`AgentEvaluator` already refuses to score a task with no trial
    (``evaluator._score_trials``), and deliberately so: an incomplete run must not read as a
    successful one with quieter counts. We keep that contract rather than papering over it with
    synthesized FAILED trials — an unscored trial is excluded from the mean, so fabricating them
    would report a plausible-looking average over an unannounced subset of the dataset. A rollout
    that failed in a *diagnosable* way already becomes a FAILED trial via the failures sidecar;
    reaching here means the attempt is unaccounted for entirely.

    What this adds over letting the evaluator raise is diagnosis: by the time the run fails the full
    collection cost is already paid, so the error names the evidence instead of just the task ids.
    """
    missing = sorted({task.id for task in tasks} - covered_task_ids)
    if not missing:
        return
    raise RuntimeError(
        f"Gym produced no rollout for {len(missing)} of {len(tasks)} requested task(s), so the run is "
        f"incomplete and will not be scored (a partial run must not be reported as a whole one).\n"
        f"  rollouts:  {rollouts_path}\n"
        f"  failures:  {failures_path_for(rollouts_path)}\n"
        f"  gym logs:  {rollouts_path.parent} (gym_env.log, gym_eval.stdout.log, gym_eval.stderr.log)\n"
        f"  unrepresented task id(s): {missing}"
    )


def _within_run_dir(candidate: str, run_dir: Path) -> bool:
    """Whether ``candidate`` resolves inside ``run_dir``.

    Relative paths are rejected: Fabric declares absolute host paths, and a relative one would
    name a different file depending on where the evaluator was launched.
    """
    if not Path(candidate).is_absolute():
        return False
    try:
        resolved = Path(candidate).resolve()
    except (OSError, ValueError):  # ValueError: e.g. an embedded null byte in an odd record.
        return False
    root = run_dir.resolve()
    return resolved == root or root in resolved.parents


def _declared_fabric_trace(
    fabric_result: object, *, run_dir: Path, trial: Mapping[str, object]
) -> tuple[Path | None, Path | None]:
    """``(otlp, atif)`` when the rollout declared exactly one non-empty trace inside ``run_dir``.

    A declared OTLP that is not that one file is rejected with a warning, so the caller keeps
    the model-call projection instead of dropping the trace silently. No declaration is not a
    rejection. ``trial`` identifies the rollout in those warnings.
    """
    if not isinstance(fabric_result, Mapping):
        return None, None
    artifacts = declared_artifacts(fabric_result)
    declared = [artifact for artifact in artifacts if artifact.kind == OTLP_ARTIFACT_KIND]
    if not declared:
        return None, None
    contained = [artifact for artifact in declared if _within_run_dir(artifact.path, run_dir)]
    if len(contained) != 1:
        logger.warning(
            "Declared otlp trace is not a single file inside the run directory; keeping the model-call projection.",
            extra={**trial, "declared_count": len(declared), "contained_count": len(contained)},
        )
        return None, None
    trace = Path(contained[0].path)
    try:
        readable = trace.is_file() and trace.stat().st_size > 0
    except OSError:
        readable = False
    if not readable:
        logger.warning(
            "Declared otlp trace is missing or empty; keeping the model-call projection.",
            extra={**trial, "path": str(trace)},
        )
        return None, None
    atif = [
        artifact
        for artifact in artifacts
        if artifact.kind == ATIF_ARTIFACT_KIND and _within_run_dir(artifact.path, run_dir)
    ]
    return trace, Path(atif[0].path) if len(atif) == 1 else None


def _rollout_evidence(
    record: Mapping[str, Any],
    *,
    records_path: Path,
    task_id: str,
    trial_id: str,
    run_id: str,
    capture_dir: Path | None = None,
    failed: bool = False,
) -> CandidateEvidence:
    """The Gym output file the record came from, plus this rollout's own trace and token usage.

    A declared trace file wins over the projection built from the rollout record. The trace is
    registered under the format-qualified key as well as the plain one, so a metric asking for
    ``format="otlp"`` and one asking for whatever is primary reach the same handle.

    ``failed`` marks a record from the failures sidecar. It says why the attempt failed, so its trace comes
    from what Gym kept of the attempt: the model calls captured before it stopped, or its response when only
    grading failed. With neither, no trace is claimed: the projection would show a model call nobody made.
    """
    descriptors: dict[str, EvidenceDescriptor] = {
        "rollout_failures" if failed else "rollouts": EvidenceDescriptor(
            kind="filesystem", format="file", ref=str(records_path)
        )
    }
    capture_path = _capture_path(record, capture_dir)
    if capture_path is not None:
        # The capture stays even when a declared trace wins: a metric can still want the per-call source.
        descriptors[NG_TRAJECTORY_EVIDENCE] = EvidenceDescriptor(
            kind="filesystem", format="file", ref=str(capture_path)
        )
    if capture_dir is not None and capture_path is None and not failed:
        # Capture is requested by the runner, so a missing file is a misconfigured run whichever trace wins.
        # A failed attempt is the exception: it may have stopped before its first call.
        logger.warning(
            "No model-call capture for trial %s under %s; its trace will carry no per-call timing.",
            trial_id,
            capture_dir,
        )
    model_calls = recorded_model_calls(record, _read_model_calls(capture_path, trial_id=trial_id))
    if model_calls:
        descriptors[EVIDENCE_USAGE_BY_MODEL] = EvidenceDescriptor(
            kind="usage", format=EVIDENCE_FORMAT_JSON, data=_call_usage(model_calls, record).model_dump(mode="json")
        )
    otlp, atif = _declared_fabric_trace(
        record.get(FABRIC_RESULT_KEY),
        run_dir=records_path.parent,
        trial={"task_index": record.get(NG_TASK_INDEX), "rollout_index": record.get(NG_ROLLOUT_INDEX)},
    )
    if otlp is not None:
        register_trace_evidence(descriptors, atif=atif, otlp=otlp)
        return CandidateEvidence(descriptors=descriptors)
    if failed and not model_calls and not _reached_the_model(record.get("response")):
        return CandidateEvidence(descriptors=descriptors)
    resource_spans = _rollout_resource_spans(
        record, task_id=task_id, trial_id=trial_id, run_id=run_id, model_calls=model_calls
    )
    if resource_spans is not None:
        # Rendered to JSON here and only here, because an ``EvidenceDescriptor`` holds JSON.
        trace = EvidenceDescriptor(
            kind=EVIDENCE_TRACE,
            format=EVIDENCE_FORMAT_OTLP,
            data=[MessageToDict(entry) for entry in resource_spans],
        )
        descriptors[EVIDENCE_TRACE] = trace
        descriptors[f"{EVIDENCE_TRACE}:{EVIDENCE_FORMAT_OTLP}"] = trace
    return CandidateEvidence(descriptors=descriptors)


def _reached_the_model(response: object) -> bool:
    """Whether a failed attempt's ``response`` proves a model call: it reports tokens or holds a tool call.

    Text alone proves nothing. Some Gym agents, such as Stirrup, answer for an attempt that never ran with a
    message giving the reason.
    """
    if not isinstance(response, Mapping):
        return False
    usage = response.get("usage")
    counts = [usage.get(key) for key in _TOKEN_USAGE_KEYS] if isinstance(usage, Mapping) else []
    if any(isinstance(count, (int, float)) and count > 0 for count in counts):
        return True
    output = response.get("output")
    return isinstance(output, list) and any(
        isinstance(item, Mapping) and item.get("type") == "function_call" for item in output
    )


def _without_reward(record: Mapping[str, Any]) -> dict[str, Any]:
    """``record`` for a trial that reports no reward, so its trace shows none either."""
    return {key: value for key, value in record.items() if key != "reward"}


def _rollout_resource_spans(
    record: Mapping[str, Any],
    *,
    task_id: str,
    trial_id: str,
    run_id: str,
    model_calls: Sequence[Mapping[str, Any]] = (),
) -> list[ResourceSpans] | None:
    """Project one rollout onto OTLP resource spans, or ``None`` when it will not convert.

    Seeded on the run and trial IDs so retries and republication retain identity without
    colliding with independent runs.
    """
    try:
        return rollout_to_resource_spans(
            record, run_id=run_id, rollout_id=trial_id, task_id=task_id, model_calls=model_calls
        )
    except (TypeError, ValueError, OverflowError, RecursionError) as error:
        # A trace is a second view of a result Gym already reported; losing it must not lose the
        # trial, whose reward and output stand on their own.
        logger.warning("Could not build an OTLP trace for trial %s: %s", trial_id, error)
        return None


def _capture_path(record: Mapping[str, Any], capture_dir: Path | None) -> Path | None:
    """The model-call capture Gym wrote for this rollout, or ``None`` when there is not one.

    Gym keys a capture by ``"{task}-{rollout}"``, suffixed ``-a{attempt}`` past the first attempt
    (``nemo_gym.rollout_correlation``). Both indices are on the record, so the join is exact rather
    than a search.
    """
    if capture_dir is None:
        return None
    name = capture_filename(record)
    if name is None:
        return None
    path = capture_dir / name
    return path if path.exists() else None


def capture_filename(record: Mapping[str, Any]) -> str | None:
    """Gym's capture filename for this rollout, or ``None`` when its indices do not name one.

    The single definition of that name: the sandboxed runner writes captures under it and
    :func:`_capture_path` reads them back, so the two cannot drift apart.
    """
    task, rollout = record.get(NG_TASK_INDEX), record.get(NG_ROLLOUT_INDEX)
    if not isinstance(task, int) or not isinstance(rollout, int):
        return None
    rollout_id = f"{task}-{rollout}"
    attempt = record.get(NG_ATTEMPT_INDEX)
    if isinstance(attempt, int) and attempt > 0:
        rollout_id = f"{rollout_id}-a{attempt}"
    return f"{rollout_id}.capture.jsonl"


def _read_model_calls(capture_path: Path | None, *, trial_id: str) -> list[dict[str, Any]]:
    """This rollout's captured model exchanges, or none when unreadable.

    Tolerant on purpose: the capture is a bonus view over a result Gym already reported, so a
    truncated file costs the trial its per-call timing, not the trial.
    """
    if capture_path is None:
        return []
    try:
        return read_jsonl(capture_path, tolerant=True)
    except OSError as error:
        logger.warning("Could not read the model-call capture for trial %s: %s", trial_id, error)
        return []


def failures_path_for(rollouts_path: Path) -> Path:
    """Sidecar Gym writes failed rollouts to (mirrors Gym's own ``_failures_path_for``)."""
    return rollouts_path.with_name(rollouts_path.stem + "_failures.jsonl")


def _aggregate_metrics_path_for(rollouts_path: Path) -> Path:
    """Sidecar Gym writes run-level aggregate metrics to (``<stem>_aggregate_metrics.json``)."""
    return rollouts_path.with_name(rollouts_path.stem + "_aggregate_metrics.json")


def read_run_aggregations(rollouts_path: Path) -> dict[str, Any] | None:
    """Parse Gym's ``rollouts_aggregate_metrics.json``, or ``None`` when absent/unparseable.

    Gym's file is a list with one entry per agent (``agent_ref`` / ``agent_metrics`` / ``key_metrics`` /
    ``group_level_metrics``), so it is returned keyed by agent name. Carried through as-is — Gym's schema
    isn't contractual, so the SDK does not type it.
    """
    path = _aggregate_metrics_path_for(rollouts_path)
    if not path.exists():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        # UnicodeDecodeError is a ValueError, not an OSError: a sidecar truncated mid-codepoint would
        # otherwise raise straight out of run_tasks and discard a collection that already succeeded.
        logger.warning("Could not parse Gym aggregate metrics at %s; skipping run aggregations.", path)
        return None
    if not isinstance(parsed, list):
        logger.warning("Unexpected Gym aggregate-metrics shape at %s (%s); skipping.", path, type(parsed).__name__)
        return None
    # Gym's schema is not contractual, and this runs after a collection that already succeeded — an
    # entry in an unexpected shape must not raise out of run_tasks and discard every trial with it.
    aggregations: dict[str, Any] = {}
    for entry in parsed:
        agent_ref = entry.get("agent_ref") if isinstance(entry, Mapping) else None
        name = agent_ref.get("name") if isinstance(agent_ref, Mapping) else None
        if not isinstance(name, str):
            logger.warning(
                "Skipping a Gym aggregate-metrics entry in %s with no usable agent_ref.name (got %r).", path, agent_ref
            )
            continue
        aggregations[name] = {key: value for key, value in entry.items() if key != "agent_ref"}
    return aggregations or None


#: Gym flattens a distribution into ``<stat>/<metric>`` keys. Its RewardProfiler emits this exact set
#: together for every numeric column (``describe_dataframe``), minus ``histogram``, which
#: ``prepare_for_serialization`` strips before the file is written. All five must be present before we
#: treat a group of keys as one distribution: a resources-server is free to define a metric literally
#: named ``mean`` (36 of Gym's ~97 servers override ``compute_metrics``), and re-assembling on a partial
#: match would rename someone's standalone metric into a statistic of a distribution that never existed.
_GYM_STAT_FAMILY = ("mean", "max", "min", "median", "std")

#: Metric Gym reports that the SDK already computes natively from the same rollouts (``gym_reward.reward``).
_GYM_REDUNDANT_METRICS = frozenset({"reward"})


def aggregate_scores_from_gym(
    aggregations: Mapping[str, Any] | None, *, scored_natively: frozenset[str] = frozenset()
) -> list[AggregateScore]:
    """Map Gym's run-level ``agent_metrics`` onto typed aggregate scores named ``runner.gym.<metric>``.

    In addition to ``reward``, skip the fields in ``scored_natively`` (see :func:`natively_scored_reward_keys`).

    Reads ``agent_metrics``, not ``key_metrics``: ``key_metrics`` is a *subset* of it chosen by the
    resources-server, and the default selection (``get_key_metrics``) keeps only the ``mean/*`` entries —
    so the max/min/median/std that make a distribution never appear there, and every metric would arrive
    as a lone ``mean/<name>`` scalar.

    Keys forming a full stat family are re-assembled into one :class:`AggregateRangeScore`; every other
    numeric key becomes an :class:`AggregateScalarScore`. Non-numeric values are skipped — they are
    labels or notes, not measurements.

    Names are namespaced by runner (not by agent): each run is instrumented with a single agent, so the
    agent adds no disambiguation, and a reader needs to know which *backend* produced a number.
    """
    if not aggregations:
        return []
    multi_agent = len(aggregations) > 1
    redundant = _GYM_REDUNDANT_METRICS | scored_natively
    scores: list[AggregateScore] = []
    for agent_name, payload in sorted(aggregations.items()):
        agent_metrics = payload.get("agent_metrics") if isinstance(payload, Mapping) else None
        if not isinstance(agent_metrics, Mapping):
            continue
        # One agent per run is the norm, so `runner.gym.<metric>` reads cleanly; qualify by agent only
        # when a run really did produce several, where the unqualified names would collide.
        prefix = f"runner.gym.{agent_name}." if multi_agent else "runner.gym."
        scores.extend(_scores_from_agent_metrics(agent_metrics, prefix=prefix, redundant=redundant))
    return scores


def _scores_from_agent_metrics(
    agent_metrics: Mapping[str, Any], *, prefix: str, redundant: frozenset[str]
) -> list[AggregateScore]:
    families: dict[str, dict[str, float]] = {}
    scalars: dict[str, float] = {}
    for key, value in agent_metrics.items():
        number = as_finite_float(value)
        if number is None:
            continue
        stat, _, metric = key.partition("/")
        if metric and stat in _GYM_STAT_FAMILY:
            families.setdefault(metric, {})[stat] = number
        else:
            scalars[key] = number

    scores: list[AggregateScore] = []
    for metric, stats in sorted(families.items()):
        # Redundancy is a property of the metric, not of how complete its family is. Checking after the
        # fallback below would let a partial `reward` family survive as `mean/reward` scalars, since the
        # scalar filter matches the bare name -- reintroducing the duplicate of `gym_reward.reward` that
        # skipping reward exists to prevent.
        if metric in redundant:
            continue
        if set(stats) < set(_GYM_STAT_FAMILY):
            # Not a distribution we can vouch for; keep each key as the standalone number it may well be.
            scalars.update({f"{stat}/{metric}": value for stat, value in stats.items()})
            continue
        scores.append(
            AggregateRangeScore(
                name=f"{prefix}{metric}",
                # Gym reports the statistics but not the sample size behind them, and inventing one
                # would misreport coverage. `None` says "unknown"; 0 would assert nothing was evaluated.
                count=None,
                nan_count=0,
                mean=stats["mean"],
                min=stats["min"],
                max=stats["max"],
                median=stats["median"],
                # Gym computes this with pandas (ddof=1), so it is the sample standard deviation.
                sample_std_dev=stats["std"],
                sample_variance=stats["std"] ** 2,
            )
        )
    scores.extend(
        AggregateScalarScore(name=f"{prefix}{key}", count=None, nan_count=0, value=value)
        for key, value in sorted(scalars.items())
        if key not in redundant
    )
    return scores


def ensure_fresh_output(rollouts_path: Path) -> None:
    """Enforce one Gym run per output dir (the AgentEvaluator convention).

    Gym appends to the failures sidecar (``open("ab")``) and doesn't clear it between runs, so reusing
    a populated directory would silently mix this run's failures with a prior run's. Rather than clear
    (which would clobber an earlier run's results — infra failures are useful signal), refuse to run
    into a directory that already holds Gym rollout output: rollouts, failures, or model-call
    captures.
    """
    preexisting = [path for path in (rollouts_path, failures_path_for(rollouts_path)) if path.is_file()]
    # Model-call captures count as output too, and the sandboxed runner writes them *before*
    # `rollouts.jsonl`, so a run that died in between leaves captures with no file above to catch
    # it. Their names -- `{task}-{rollout}` -- repeat across runs of one dataset, so the next run
    # would attach a previous run's timing to its own trials.
    captures = model_call_capture_dir(rollouts_path.parent)
    if captures.is_dir() and any(captures.iterdir()):
        preexisting.append(captures)
    if preexisting:
        names = ", ".join(path.name for path in preexisting)
        raise FileExistsError(
            f"{rollouts_path.parent} already holds Gym rollout output ({names}); give each run a fresh "
            "work_dir (AgentEvalRunConfig.work_dir). Gym appends to the failures sidecar, so reusing a "
            "directory would mix runs and could obscure a prior run's results."
        )


def _unscored_execution(record: Mapping[str, Any]) -> bool:
    """Gym permits a flat completion without a verifier reward only for explicit execution."""
    return record.get("execute_only") is True and "reward" not in record


def selected_reward(record: Mapping[str, Any], reward_key: str) -> float | None:
    """Read a measurement from a successful Gym rollout, without coercing strings or booleans."""
    return None if _unscored_execution(record) else as_finite_float(record.get(reward_key))


def _reward_components(record: Mapping[str, Any]) -> dict[str, float]:
    """A multi-reward rollout's ``reward_components``, kept where the name is usable and the value a finite number.

    A component that can't be kept is logged and left out, so its score is missing on that trial rather than
    the whole trial failing; booleans are not read as 1/0, matching Gym's own metrics.
    """
    components = record.get(GYM_REWARD_COMPONENTS_KEY)
    if components is None:
        return {}
    if not isinstance(components, Mapping):
        logger.warning("Gym rollout carried reward_components that are not a mapping; ignoring them.")
        return {}
    kept: dict[str, float] = {}
    for name, value in components.items():
        number = as_finite_float(value)
        if not isinstance(name, str) or reward_key_rejection(name) is not None or number is None:
            logger.warning("Gym rollout carried an unusable reward component %r=%r; leaving it out.", name, value)
            continue
        kept[name] = number
    return kept


def reward_component_names(trials: Sequence[AgentEvalTrial]) -> frozenset[str]:
    """The reward components any of ``trials`` reported."""
    names: set[str] = set()
    for trial in trials:
        components = trial.metadata.get(GYM_REWARD_COMPONENTS_KEY)
        if isinstance(components, Mapping):
            names.update(name for name in components if isinstance(name, str))
    return frozenset(names)


def gym_scoring_metrics(
    task: AgentEvalTask, trials: Sequence[AgentEvalTrial], *, scoring: GymScoring = "gym"
) -> list[Metric]:
    """``task``'s metrics, with its Gym reward metric extended to the reward components ``trials`` reported.

    The Gym runners' :class:`~nhx_evals_sdk.agent_eval.trials.TrialAwareMetricsProvider` hook: a
    multi-reward resources-server's components are known only once rollouts exist, so they are added here,
    as optional outputs, and each is scored per trial as ``gym_reward.<component>``. A task with no
    component in its trials, or with no Gym reward metric, keeps its metrics unchanged. External scoring
    drops the Gym reward metric: there is no reward to score, and its pass@k would count failures as misses.
    """
    from nhx_evals_sdk.metrics.runner_rewards import GymRewardMetric

    if scoring == "external":
        return [metric for metric in task.metrics if not isinstance(metric, GymRewardMetric)]
    found = reward_component_names(trials)
    if not found:
        return list(task.metrics)
    metrics: list[Metric] = []
    for metric in task.metrics:
        if isinstance(metric, GymRewardMetric):
            names = tuple(sorted((set(metric.reward_components) | found) - {metric.output_name}))
            metric = GymRewardMetric.model_validate({**metric.model_dump(), "reward_components": names})
        metrics.append(metric)
    return metrics


def reject_reward_views(tasks: Sequence[AgentEvalTask], scoring: GymScoring) -> None:
    """Raise ``ValueError`` before any rollout when external scoring would leave a task's view without its reward."""
    from nhx_evals_sdk.metrics.runner_rewards import GymRewardMetric
    from nhx_evals_sdk.metrics.utils import metric_type_name

    if scoring != "external":
        return
    for task in tasks:
        reward = {metric_type_name(metric) for metric in task.metrics if isinstance(metric, GymRewardMetric)}
        for name, view in task.views.items():
            if any(signal.metric in reward for signal in view.signals):
                raise ValueError(
                    f"task {task.id!r}: view {name!r} reads the Gym reward, which external scoring does not "
                    "report; remove the view or use scoring 'gym'"
                )


def natively_scored_reward_keys(
    tasks: Sequence[AgentEvalTask],
    trials: Sequence[AgentEvalTrial],
    *,
    reward_key: str,
    scoring: GymScoring,
) -> frozenset[str]:
    """The reward fields the SDK scores per trial as ``gym_reward.*``, so Gym's own aggregates of them are redundant.

    - Components: those :func:`gym_scoring_metrics` gives each task's Gym reward metric, from that task's trials.
      A task with no Gym reward metric scores none, so its components keep their Gym aggregates.
    - ``reward_key``: only when every task that contributed an eligible reward scores it natively. Otherwise
      Gym's aggregate covers trials the SDK does not score, and it is kept as Gym reported it, even when a
      component shares the name.
    """
    from nhx_evals_sdk.metrics.runner_rewards import GymRewardMetric

    trials_by_task: dict[str, list[AgentEvalTrial]] = {}
    for trial in trials:
        trials_by_task.setdefault(trial.task_id, []).append(trial)
    names: set[str] = set()
    reward_covered = True
    for task in tasks:
        task_trials = trials_by_task.get(task.id, [])
        native = False
        for metric in gym_scoring_metrics(task, task_trials, scoring=scoring):
            if isinstance(metric, GymRewardMetric):
                native = True
                names.update(metric.reward_components)
        # Execution-only, masked and never-ran trials record no reward, so they contribute nothing here.
        if not native and any(trial.metadata.get("reward") is not None for trial in task_trials):
            reward_covered = False
    if reward_covered:
        names.add(reward_key)
    else:
        names.discard(reward_key)
    return frozenset(names)


def _resolve_task_id(
    record: Mapping[str, Any], index_to_task_id: Mapping[int, str], *, strict: bool = True
) -> str | None:
    """Map a rollout record to a task id via the ``_ng_task_index`` we stamped in the input dataset.

    Returns None when the record carries no usable index (kill-shaped failures can lack one).

    An index we never stamped is handled by ``strict``. In the **successes** file (``strict=True``)
    it is fatal: every row Gym read came from :func:`materialize_dataset`, so an unknown index means
    Gym reindexed the dataset rather than honoring our stamp, and every reward attribution is
    therefore suspect. In the **failures sidecar** (``strict=False``) it is merely unattributable and
    is counted instead — that file is written during abnormal termination and read tolerantly by
    design, so one odd record must not discard the successes already parsed. That relaxation cannot
    inflate a result: failure records carry no reward, and a task left with no trial still trips
    :func:`require_full_coverage`.
    """
    index = record.get(NG_TASK_INDEX)
    if not isinstance(index, int) or isinstance(index, bool):
        return None
    task_id = index_to_task_id.get(index)
    if task_id is None:
        if not strict:
            logger.warning(
                "Gym failure record carried %s=%s, which was not stamped on the materialized dataset; "
                "counting it as unattributable rather than failing the run.",
                NG_TASK_INDEX,
                index,
            )
            return None
        raise ValueError(
            f"Gym emitted {NG_TASK_INDEX}={index}, which is not one of the {len(index_to_task_id)} index value(s) "
            f"stamped on the materialized dataset. Gym appears to have reassigned {NG_TASK_INDEX} instead "
            "of honoring the supplied one, so rollout-to-task attribution is unsafe."
        )
    return task_id


def _rollout_trial_id(
    task_id: str, raw_rollout_index: Any, synth_seq: dict[str, int], *, missing_label: str, attempt: Any = None
) -> str:
    """Per-attempt trial id: use the record's ``_ng_rollout_index`` when it's a real int, else a
    per-task-unique ``{missing_label}{n}`` suffix so records lacking an index don't collide on one id.

    A retry reuses its task and rollout indices, so the attempt index is part of the identity too:
    without it a failed attempt and the retry that replaced it land on one id, and since span ids are
    derived from this one, a consumer keyed on span identity would keep only the last. Suffixed
    ``-a{attempt}`` past the first attempt, matching how Gym keys the capture in ``_capture_path`` so
    the two agree on what "this attempt" means.
    """
    suffix = f"-a{attempt}" if isinstance(attempt, int) and attempt > 0 else ""
    if isinstance(raw_rollout_index, int) and not isinstance(raw_rollout_index, bool):
        return f"{task_id}:{raw_rollout_index}{suffix}"
    seq = synth_seq[task_id] = synth_seq.get(task_id, 0) + 1
    return f"{task_id}:{missing_label}{seq}{suffix}"


def _counted_zero_rows(failures: Sequence[dict[str, Any]], successes: Sequence[AgentEvalTrial]) -> set[int]:
    """Select sidecar row numbers for Gym's metric-only zeros, preserving every attempt for diagnostics."""
    latest: dict[tuple[int, int], tuple[int, int]] = {}
    for i, row in enumerate(failures):
        task, rollout, attempt = row.get(NG_TASK_INDEX), row.get(NG_ROLLOUT_INDEX), row.get(NG_ATTEMPT_INDEX, 0)
        if type(task) is not int or type(rollout) is not int or type(attempt) is not int:
            continue
        # Unrouted errors are evidence only. Other interruptions
        # supersede an earlier failure even though they contribute no score themselves.
        if row.get("_ng_omitted_rollout") and row.get("_ng_unrouted_run_error") is True:
            continue
        key = (task, rollout)
        if key not in latest or attempt >= latest[key][0]:
            latest[key] = (attempt, i)

    for trial in successes:
        rollout = trial.metadata[NG_ROLLOUT_INDEX]
        if type(rollout) is int:
            latest.pop((trial.metadata[NG_TASK_INDEX], rollout), None)
    return {
        i
        for _, i in latest.values()
        if not failures[i].get("_ng_omitted_rollout")
        and not failures[i].get(GYM_OMITTED_KEY)
        and failures[i].get("_ng_failure_counts_as_zero") is True
    }


def trials_from_rollouts(
    rollouts_path: Path,
    tasks: Sequence[AgentEvalTask],
    index_to_task_id: Mapping[int, str],
    *,
    run_id: str,
    reward_key: str = DEFAULT_REWARD_KEY,
    capture_dir: Path | None = None,
    scoring: GymScoring = "gym",
) -> list[AgentEvalTrial]:
    """Fan Gym's rollout records out into one :class:`AgentEvalTrial` per attempt.

    Reads *both* Gym output files: successes from ``rollouts.jsonl`` (COMPLETED, carrying the reward)
    and failures from the ``*_failures.jsonl`` sidecar (FAILED — so a failed attempt is counted and
    diagnosed rather than silently dropped). Every record is attributed to its task by
    ``_ng_task_index`` → ``index_to_task_id``, the map we stamped in :func:`materialize_dataset`.
    """
    if not run_id:
        raise ValueError("run_id must be nonempty when reading Gym evidence")
    if not rollouts_path.exists():
        # `ensure_fresh_output` removed any stale file before the run, and `_collect_rollouts`
        # already raised on a non-zero exit — so reaching here means Gym reported success and wrote
        # nothing. Opening the path regardless would surface that as a bare FileNotFoundError
        # naming a file the reader has no reason to know about, which is the same illegibility the
        # rest of this change set exists to remove.
        raise RuntimeError(
            f"`gym eval run` reported success but wrote no results to {rollouts_path}, so there is "
            "nothing to score. This usually means collection stopped before any attempt completed.\n"
            f"See {rollouts_path.parent / 'gym_eval.stdout.log'} for what collection did, and "
            f"{rollouts_path.parent / ENV_LOG_NAME} for a traceback from the environment's own "
            "servers."
        )
    known_task_ids = {task.id for task in tasks}
    # Defence in depth: the index map and the task list must describe the same run. Gym is an external
    # project on its own release cadence, and people make agent-optimization decisions from these
    # numbers — so any disagreement about *which task a result belongs to* is a hard error, never a
    # best-effort join. Cheap to check once; impossible to notice downstream if it silently drifts.
    mapped_task_ids = set(index_to_task_id.values())
    if mapped_task_ids != known_task_ids:
        raise ValueError(
            f"the {NG_TASK_INDEX} map does not match the task list it will be joined against "
            f"({len(mapped_task_ids - known_task_ids)} mapped task(s) absent from the list, "
            f"{len(known_task_ids - mapped_task_ids)} listed task(s) absent from the map); "
            "attributing rollouts across a mismatch would report results against the wrong tasks"
        )
    trials: list[AgentEvalTrial] = []
    # Shared per-task counter for records lacking a usable _ng_rollout_index (success + failure); a
    # missing/null index must not collapse multiple attempts for one task onto the same trial id.
    synth_seq: dict[str, int] = {}

    unattributed_successes = 0
    empty_output_count = 0
    #: Tasks with at least one trial where the agent never ran. Tracked separately from trial
    #: status, since the failures sidecar also produces FAILED trials for unrelated reasons.
    empty_output_task_ids: set[str] = set()
    for record in read_jsonl(rollouts_path):
        task_id = _resolve_task_id(record, index_to_task_id)
        if task_id is None:
            # No usable index (an unknown one raises). Skipping is right, but silence is not: with
            # num_repeats > 1 the task keeps its other trials, so require_full_coverage won't fire and
            # the task would simply be scored on fewer attempts than were actually run.
            unattributed_successes += 1
            continue
        raw_rollout_index = record.get(NG_ROLLOUT_INDEX)
        # A masked reward is not a measurement; retain existing failure classifications.
        masked_failure = _possible_masked_failure(record, scoring=scoring)
        execution_only = _unscored_execution(record)
        reward = selected_reward(record, reward_key)
        external = scoring == "external"
        # An agent that never ran did not earn its reward — reporting 0.0 as a completed trial would
        # let a broken environment read as a poorly-performing one.
        never_ran = _agent_never_ran(record)
        if never_ran:
            empty_output_count += 1
            empty_output_task_ids.add(task_id)
            status = AgentEvalTrialStatus.FAILED
        elif masked_failure is None and (external or execution_only or reward is not None):
            status = AgentEvalTrialStatus.COMPLETED
        else:
            status = AgentEvalTrialStatus.PARTIAL
        metadata: dict[str, Any] = {
            "reward": None if external or never_ran or masked_failure is not None else reward,
            "gym_run_id": run_id,
            NG_TASK_INDEX: record.get(NG_TASK_INDEX),
            NG_ROLLOUT_INDEX: raw_rollout_index,
        }
        # Per-objective scores from a multi-reward resources-server. Like the reward, they don't count for
        # a masked sample or an agent that never ran.
        components = (
            {} if external or never_ran or masked_failure is not None or execution_only else _reward_components(record)
        )
        if components:
            metadata[GYM_REWARD_COMPONENTS_KEY] = components
        if external:
            metadata[SCORED_OUTSIDE_HELIX] = True
        error: TrialError | None = None
        if never_ran:
            # Kept alongside the reward Gym reported, so the discarded value is still auditable.
            metadata["gym_failure"] = (
                "the agent produced no output and consumed no tokens, so the model was never called; "
                f"the reported score of {reward!r} is not a measurement of this agent"
            )
            error = TrialError(type=AGENT_NEVER_RAN_ERROR_TYPE, message=metadata["gym_failure"])
        elif masked_failure == EMPTY_CAPTURE_ERROR_TYPE:
            error = TrialError(
                type=masked_failure,
                message="the agent's response holds no answer, so there is nothing to grade outside Helix",
            )
        elif masked_failure is not None:
            error = TrialError(type=masked_failure, message=_failure_message(record))
        trial_id = _rollout_trial_id(
            task_id, raw_rollout_index, synth_seq, missing_label="noidx", attempt=record.get(NG_ATTEMPT_INDEX)
        )
        trials.append(
            AgentEvalTrial(
                id=trial_id,
                task_id=task_id,
                status=status,
                output=AgentOutput(response=record.get("response"), metadata={"agent_ref": record.get("agent_ref")}),
                evidence=_rollout_evidence(
                    # The trace must not carry a reward the trial withholds, such as a masked placeholder.
                    record if metadata["reward"] is not None else _without_reward(record),
                    records_path=rollouts_path,
                    task_id=task_id,
                    trial_id=trial_id,
                    run_id=run_id,
                    capture_dir=capture_dir,
                ),
                error=error,
                measurements=_usage_measurements(record),
                metadata=metadata,
            )
        )

    failures_path = failures_path_for(rollouts_path)
    unattributed_failures = 0
    if failures_path.exists():
        # tolerant: a truncated line in the abnormal-termination sidecar must not sink the good trials.
        # Work that never started cannot supersede a retry, satisfy coverage or count against pass@k.
        failures = [row for row in read_jsonl(failures_path, tolerant=True) if not is_undispatched(row)]
        counted = _counted_zero_rows(failures, trials) if scoring == "gym" else set()
        for row_number, record in enumerate(failures):
            # strict=False to match this loop's tolerant read: an odd record is counted, not fatal.
            task_id = _resolve_task_id(record, index_to_task_id, strict=False)
            if task_id is None:
                # kill-shaped failures (SIGTERM/OOM/actor-death) can lack a usable index — count, don't drop.
                unattributed_failures += 1
                continue
            raw_rollout_index = record.get(NG_ROLLOUT_INDEX)
            trial_id = _rollout_trial_id(
                task_id, raw_rollout_index, synth_seq, missing_label="fail", attempt=record.get(NG_ATTEMPT_INDEX)
            )
            error = TrialError(
                type=_first_text(record, _FAILURE_TYPE_KEYS) or UNKNOWN_ERROR_TYPE,
                message=_failure_message(record),
            )
            omitted = record.get(GYM_OMITTED_KEY) is True and record.get(NG_FAILURE_CLASS) == "skipped"
            trials.append(
                AgentEvalTrial(
                    id=trial_id,
                    task_id=task_id,
                    status=AgentEvalTrialStatus.FAILED,
                    output=AgentOutput(
                        response=record.get("response"), metadata={"agent_ref": record.get("agent_ref")}
                    ),
                    evidence=_rollout_evidence(
                        _without_reward(record),
                        records_path=failures_path,
                        task_id=task_id,
                        trial_id=trial_id,
                        run_id=run_id,
                        capture_dir=capture_dir,
                        failed=True,
                    ),
                    error=error,
                    measurements=_usage_measurements(record),
                    metadata={
                        "reward": None,
                        **({GYM_COUNT_AS_ZERO_KEY: True} if row_number in counted else {}),
                        **({GYM_OMITTED_KEY: True} if omitted else {}),
                        "gym_run_id": run_id,
                        "gym_failure": next((value for value in map(record.get, _FAILURE_MESSAGE_KEYS) if value), None),
                        GYM_FAILURE_RECORD: {
                            key: value
                            for key, value in record.items()
                            if key in _FAILURE_MESSAGE_KEYS or key.startswith(_NG_FAILURE_PREFIX)
                        },
                        NG_TASK_INDEX: record.get(NG_TASK_INDEX),
                        NG_ROLLOUT_INDEX: raw_rollout_index,
                    },
                )
            )
    if empty_output_count:
        # Every trial empty is a configuration failure, not a result: nothing was measured, so there
        # is no score to report and letting the run "succeed" would publish zeros as findings. A
        # partial count is left as failed trials — a flaky environment is still worth the attempts
        # that did run.
        #
        # Measured against *every* trial, including those the failures sidecar contributed. A run
        # that also recorded real failures is not the uniform "nothing ran" picture this raise is
        # for: those trials carry their own diagnosis (a verifier timeout, say, from an attempt that
        # did reach the model), and raising would discard it for a less specific message.
        #
        # The unattributed counts need the same treatment and are easy to miss, because those
        # records never became trials and so are invisible to `len(trials)`. Each is still a result
        # the environment produced — an unattributed *success* may have run perfectly well, and an
        # unattributed *failure* is a diagnosis of its own (an OOM-killed agent, say). Claiming
        # nothing was measured while either exists would be false.
        if empty_output_count == len(trials) and not unattributed_successes and not unattributed_failures:
            affected_tasks = {trial.task_id for trial in trials}
            raise RuntimeError(
                f"No agent ran: all {empty_output_count} trial(s) across all {len(affected_tasks)} "
                "task(s) produced no output and consumed no tokens, so the model was never called "
                "and nothing was measured. The scores reported for them describe an agent that did "
                "not run.\n"
                "This is normally the environment failing to start its agent rather than a bad "
                f"model: check the per-server startup output in {rollouts_path.parent / ENV_LOG_NAME} "
                "for a traceback from the environment's own agent server.\n"
                f"Results as collected: {rollouts_path}"
            )
        logger.warning(
            "%d of %d trial(s), across %d of %d task(s), produced no agent output and consumed no "
            "tokens; those are marked FAILED rather than scored, since the model was never called "
            "for them.",
            empty_output_count,
            len(trials),
            len(empty_output_task_ids),
            len({trial.task_id for trial in trials}),
        )
    if unattributed_successes:
        logger.warning(
            "%d Gym rollout record(s) in %s carried no usable %s and could not be attributed to a task; "
            "affected tasks are scored on fewer attempts than were collected.",
            unattributed_successes,
            rollouts_path,
            NG_TASK_INDEX,
        )
    if unattributed_failures:
        logger.warning(
            "%d Gym failure record(s) lacked a usable %s and could not be attributed to a task.",
            unattributed_failures,
            NG_TASK_INDEX,
        )

    # Reported here, enforced by require_full_coverage in run_tasks (which knows the run's log paths).
    missing = known_task_ids - {trial.task_id for trial in trials}
    if missing:
        logger.warning("No Gym rollout produced a trial for %d requested task(s): %s", len(missing), sorted(missing))
    return trials
