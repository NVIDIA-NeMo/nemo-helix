# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Boundary mapping: Evaluator vocabulary -> Intake/Experiments wire shapes.

This is the single place where Evaluator domain objects (``AgentEvalTrial``,
``AgentEvalTaskScore``, ``MetricOutput``) become the request bodies Intake and
the Experiments API expect. The Intake write-adapter tickets (D3/D4/D5) obtain
their request shapes and field names *only* from here, so a later rename is a
one-file change.

Design constraints:

* **Pure.** Every function reads SDK types and returns request params. No HTTP,
  no platform client, no imports from the Intake *service* (``nhx.intake.*``).
* **Typed at the boundary.** The returned values are typed-client
  ``TypedDict`` params (``AtifCreateParams`` / ``EvaluatorResultCreateParams``).
  At runtime they are plain dicts the publisher wraps into the typed client's
  request models (``AsyncIntakeClient.create_atif`` / ``create_evaluator_result``);
  statically, ``ty`` checks our field names, literals, and nested shapes against
  the typed intake schema, so an API change there surfaces here as a type error
  instead of drifting silently. We depend on the client SDK (already a plugin dependency),
  never on the Intake service package.
* The well-known evidence-key constants (``initial_state``/``trace``/``logs``/
  ``final_state``/``verifier_logs``) belong with the SDK evidence work (D1).
  Until D1 lands, this module references them as string literals so
  it stays unblocked.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from nemo_helix_plugin.intake.span_attributes import USAGE_SUPERSEDED_ATTRIBUTE
from nemo_helix_plugin.intake.types import (
    AtifAgentParam,
    AtifCreateParams,
    AtifFinalMetricsParam,
    AtifStepParam,
    EvaluationContextParam,
    EvaluatorResultCreateParams,
    EvaluatorResultDataType,
)
from nhx_evals_sdk.agent_eval.scores import AgentEvalScoreStatus, AgentEvalTaskScore
from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial, TrialMeasurements
from nhx_evals_sdk.values.evidence import EVIDENCE_FORMAT_ATIF, EVIDENCE_FORMAT_OTLP, EVIDENCE_TRACE
from nhx_evals_sdk.values.otlp import (
    fill_missing_root_end_time,
    fill_missing_start_times,
    root_span,
    root_span_id,
    set_root_span_attributes,
    set_root_span_error,
    set_span_attributes,
)
from nhx_evals_sdk.values.protocol import OUTPUT_DETAIL
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span
from pydantic import RootModel

logger = logging.getLogger(__name__)

# --- Shared conventions -----------------------------------------------------

#: ATIF schema version the adapter emits.
ATIF_SCHEMA_VERSION: Literal["ATIF-v1.7"] = "ATIF-v1.7"

# Intake uses these trajectory keys for status, usage, evaluation identity and verifier results.
_RESERVED_ATIF_EXTRA_KEYS = {
    "error",
    USAGE_SUPERSEDED_ATTRIBUTE,
    "evaluation_context",
    "verifier_result",
    "verifier",
    "task_id",
    "task_name",
    "trial_name",
    "trial_uri",
}

#: Default ``agent.version`` when the run target carries none. Neither Model nor
#: Agent has a version field today, and ATIF requires one (design doc §3.9 #6).
DEFAULT_AGENT_VERSION = "unknown"

# Span attribute keys Intake reads identity back from; see its span attribute catalog. The
# session id has two accepted keys and this is the one that wins.
SESSION_ID_ATTRIBUTE = "gen_ai.conversation.id"
EVALUATION_NAME_ATTRIBUTE = "nemo.evaluation.name"
TEST_CASE_NAME_ATTRIBUTE = "nemo.test_case.name"

# Relay sets this on the span it exports for an event mark, such as ``mark:session.start``, and on no other span.
_EVENT_MARK_ATTRIBUTE = "nemo_relay.mark.uuid"

# The GenAI attribute keys Intake's catalog reads an agent's identity back from: a trace's
# agent comes from the root span's ``gen_ai.agent.name`` (``filter[agent_name]`` resolves through
# it), its version from ``gen_ai.agent.version``, and its model from the request-model key that
# the ATIF path already maps ``agent.model_name`` onto.
AGENT_NAME_ATTRIBUTE = "gen_ai.agent.name"
AGENT_VERSION_ATTRIBUTE = "gen_ai.agent.version"
MODEL_NAME_ATTRIBUTE = "gen_ai.request.model"

#: Key of the input a trial or its task was asked: a task's ``inputs`` or a trial's ``metadata``.
INSTRUCTION_KEY = "instruction"


def trial_instruction(trial: AgentEvalTrial, task: AgentEvalTask | None) -> str | None:
    """The input the trial was asked: its own when it records one, otherwise its task's.

    Trials that share a task can be asked different inputs, so a trial's own input wins and is
    never filled from a sibling's.
    """
    value = trial.metadata.get(INSTRUCTION_KEY, task.inputs.get(INSTRUCTION_KEY) if task is not None else None)
    return value if isinstance(value, str) and value else None


def session_id_for(run_id: str, trial_id: str) -> str:
    """Return the stable, adapter-minted session id for a trial.

    One session id per Trial keeps ATIF ingest idempotent and lets per-metric
    scores be attached to the same trajectory afterward. This is the single
    source of the convention; callers must not hand-roll it.
    """
    return f"{run_id}:{trial_id}"


def run_task_to_evaluation_context(trial: AgentEvalTrial, *, evaluation_name: str) -> EvaluationContextParam:
    """Build the lean ingest ``evaluation_context`` for a trial.

    Only ``evaluation_name`` and ``test_case_name`` live here. Dataset, group, and free-form
    metadata belong on the Evaluation entity (created separately via the platform SDK), not on
    the per-ingest context.
    """
    return {"evaluation_name": evaluation_name, "test_case_name": trial.task_id}


@dataclass(frozen=True)
class RecordedSteps:
    """A trial's recorded ATIF steps, and whether they carry a duration of their own.

    Intake rolls the root span's window up from step timestamps and ``extra.invocation`` windows,
    so a trajectory conveys a duration only through an invocation window or two producer-recorded
    timestamps. The run start stamped onto untimed steps is not a producer timestamp.
    """

    steps: list[AtifStepParam]
    timed: bool
    agent_version: str | None = None
    """The version the trajectory's producer recorded (``agent.version``), such as codex's ``0.162.1``."""


async def atif_steps_from_trial(trial: AgentEvalTrial, *, started_at: datetime) -> RecordedSteps | None:
    """Return the trial's real ATIF steps, or None when it has no usable ATIF trajectory.

    Reads the ATIF view by name rather than the trial's primary trace, which may be an OTLP
    one. Only runners whose agent emits ATIF attach one; Harbor's
    ``oracle`` and ``nop`` never do, and an unreadable, malformed, or empty trajectory is treated
    the same as an absent one so a publish is never lost to bad evidence.

    The SDK's read model is deliberately more permissive than Intake's ingest schema, so steps that
    parse here can still be rejected there; :func:`nemo_evals.intake.publish.publish_to_intake`
    retries without them rather than enumerating every divergence.
    """
    evidence = trial.evidence
    if evidence is None:
        return None
    try:
        handle = await evidence.trace(EVIDENCE_TRACE, format=EVIDENCE_FORMAT_ATIF)
    except KeyError:
        # Absent is the normal case for a runner whose agent emits no ATIF, and is
        # distinct from a trace that exists but will not read.
        return None
    try:
        trajectory = await handle.trace()
        steps = trajectory.steps
    except (OSError, ValueError) as error:
        logger.warning("Ignoring unreadable ATIF trace for trial %s: %s", trial.id, error)
        return None

    if not steps:
        return None

    payload: list[AtifStepParam] = []
    recorded_timestamps = 0
    has_invocation_window = False
    for index, step in enumerate(steps):
        dumped: AtifStepParam = step.model_dump(mode="json", exclude_none=True)
        # Ingest requires one-based sequential ids, while the SDK read model leaves step_id optional.
        dumped["step_id"] = index + 1
        if step.timestamp is not None:
            recorded_timestamps += 1
        if step.extra is not None and step.extra.get("invocation") is not None:
            has_invocation_window = True
        # Intake keys spans on start_time and falls back to its own ingest clock for a step with
        # no timestamp, which would make re-publish duplicate instead of replace.
        dumped.setdefault("timestamp", started_at.isoformat())
        payload.append(dumped)
    agent_version = trajectory.agent.version if trajectory.agent is not None else None
    return RecordedSteps(payload, timed=has_invocation_window or recorded_timestamps >= 2, agent_version=agent_version)


async def otlp_ingest_for_trial(
    trial: AgentEvalTrial,
    *,
    session_id: str,
    evaluation_name: str,
    measurements: TrialMeasurements,
    started_at: datetime,
    usage_superseded: bool = False,
    agent_name: str | None = None,
    agent_version: str = DEFAULT_AGENT_VERSION,
    model_name: str | None = None,
    task: AgentEvalTask | None = None,
) -> tuple[bytes, str] | None:
    """Return the trial's OTLP payload stamped with evaluation identity, and its root span id.

    ``None`` when the trial has no readable OTLP trace, or when its spans have no single root
    carrying a usable id: a trial-level score needs one span standing for the whole run.

    ``started_at`` fills in any span that recorded no start time of its own, because Intake
    otherwise stores it against the ingest clock and start time is part of the key its spans
    table replaces on — so a re-publish would insert rather than replace. A root span with no
    end of its own gets the trial's measured runtime, as the ATIF path does, so Intake's latency
    rollup does not read 0 for a run whose duration is known. ``usage_superseded`` marks the root as a trace whose
    model calls the Inference Gateway recorded in the session (``USAGE_SUPERSEDED_ATTRIBUTE``).

    Nested agents retain their own attribution. Explicit root payloads win over the recorded task instruction and retained
    final answer. Descendant outputs are never promoted to a trial answer.

    Evaluation identity is written onto spans rather than resource attributes because Intake merges the
    layers as ``{**resource, **span}``. An agent that records its own ``gen_ai.conversation.id``
    would otherwise win, and the session id is what Intake's ``ReplacingMergeTree`` is keyed on,
    so a re-publish would insert duplicates instead of replacing.

    The caller's agent and model identity (``agent_name``/``agent_version``/``model_name``) is
    stamped onto the published root span alone, the same identity the ATIF path writes onto its
    agent block. ``agent_name=None`` and an empty name both keep the producer's
    ``gen_ai.agent.name``: an empty string is not a name, and Intake treats one as no agent at
    all. A version left at ``DEFAULT_AGENT_VERSION`` keeps the producer's ``gen_ai.agent.version``,
    so a trace that already knows who ran it is not relabelled with defaults. Child spans keep
    whatever identity they recorded. The messages are stamped on the export envelope's copy: the
    evidence handle caches what it parsed, and a later reader of that cache must see the trace as
    the producer wrote it.
    """
    evidence = trial.evidence
    if evidence is None:
        return None
    try:
        handle = await evidence.trace(EVIDENCE_TRACE, format=EVIDENCE_FORMAT_OTLP)
    except KeyError:
        return None
    try:
        cached = await handle.resource_spans()
    except (OSError, ValueError) as error:
        logger.warning("Ignoring unreadable OTLP trace for trial %s: %s", trial.id, error)
        return None
    # The handle returns its cached messages. The export envelope copies that repeated field,
    # so stamping the request's spans leaves the cached read untouched.
    request = ExportTraceServiceRequest(resource_spans=cached)
    resource_spans = list(request.resource_spans)

    span_id = root_span_id(resource_spans)
    if span_id is None:
        logger.warning(
            "Ignoring OTLP trace for trial %s: it has no single root span with a usable id to score.", trial.id
        )
        return None

    _enrich_trial_boundary(resource_spans, trial=trial, task=task)
    _nest_event_marks(resource_spans)
    set_span_attributes(
        resource_spans,
        {
            SESSION_ID_ATTRIBUTE: session_id,
            EVALUATION_NAME_ATTRIBUTE: evaluation_name,
            TEST_CASE_NAME_ATTRIBUTE: trial.task_id,
        },
    )
    set_root_span_attributes(
        resource_spans,
        {**_trial_totals(trial, measurements), **({USAGE_SUPERSEDED_ATTRIBUTE: True} if usage_superseded else {})},
    )
    if trial.error is not None:
        set_root_span_error(resource_spans, message=trial.error.message)
    set_root_span_attributes(
        resource_spans,
        _caller_identity(agent_name=agent_name, agent_version=agent_version, model_name=model_name),
    )
    fill_missing_start_times(resource_spans, start_time_unix_nano=int(started_at.timestamp() * 1_000_000_000))
    if measurements.runtime_sec is not None:
        fill_missing_root_end_time(resource_spans, duration_unix_nano=int(measurements.runtime_sec * 1_000_000_000))
    # The envelope was built above, before the stamp, so this is the copy that crosses the wire.
    return request.SerializeToString(), span_id


class OtlpSpanTooLargeError(ValueError):
    """A single span, with the envelope it needs, is larger than the OTLP request budget."""


def split_otlp_request(payload: bytes, *, max_request_bytes: int) -> list[bytes]:
    """Split a serialized ``ExportTraceServiceRequest`` into requests of at most ``max_request_bytes``.

    A payload that already fits is returned unchanged as the only request. Otherwise spans are
    packed in their original order, and each request repeats the resource and scope envelope
    (resource, scope, schema URLs) of the spans it carries, so every span keeps its ids, parent,
    and metadata. Resource or scope entries that hold no spans are dropped, since there is nothing
    for Intake to store against them.

    Sizes are accumulated from each part's encoded length rather than by re-serializing the growing
    request. Raises :class:`OtlpSpanTooLargeError` before returning anything when one span cannot
    fit in a request on its own, so a caller can fail without sending part of the trace.
    """
    if max_request_bytes <= 0:
        raise ValueError(f"max_request_bytes must be positive, got {max_request_bytes}")
    if len(payload) <= max_request_bytes:
        return [payload]

    request = ExportTraceServiceRequest()
    request.ParseFromString(payload)

    batches: list[bytes] = []
    batch = _OtlpBatch()
    for resource_index, resource_spans in enumerate(request.resource_spans):
        resource = _Envelope.of(resource_spans)
        for scope_index, scope_spans in enumerate(resource_spans.scope_spans):
            scope = _Envelope.of(scope_spans)
            key = (resource_index, scope_index)
            for span in scope_spans.spans:
                span_field = _field_size(span.ByteSize())
                sizes = batch.sizes_with(span_field, resource=resource, scope=scope, key=key)
                if sizes[0] > max_request_bytes and batch.key is not None:
                    batches.append(batch.request.SerializeToString())
                    batch = _OtlpBatch()
                    sizes = batch.sizes_with(span_field, resource=resource, scope=scope, key=key)
                if sizes[0] > max_request_bytes:
                    raise OtlpSpanTooLargeError(
                        f"span {span.span_id.hex()} needs a {sizes[0]}-byte OTLP request, larger than the "
                        f"{max_request_bytes}-byte budget"
                    )
                batch.add(span, sizes, resource=resource, scope=scope, key=key)

    if batch.key is not None:
        batches.append(batch.request.SerializeToString())
    return batches


@dataclass(frozen=True)
class _Envelope[M: (ResourceSpans, ScopeSpans)]:
    """A ResourceSpans or ScopeSpans without its child spans, and that envelope's encoded size.

    Copies the resource or scope and the schema URL. The batch appends the source message's
    child spans, so packing does not copy those span bodies.
    """

    message: M
    size: int

    @classmethod
    def of(cls, message: M) -> _Envelope[M]:
        envelope = type(message)()
        if isinstance(envelope, ResourceSpans) and isinstance(message, ResourceSpans):
            if message.HasField("resource"):
                envelope.resource.CopyFrom(message.resource)
        elif isinstance(envelope, ScopeSpans) and isinstance(message, ScopeSpans):
            if message.HasField("scope"):
                envelope.scope.CopyFrom(message.scope)
        envelope.schema_url = message.schema_url
        return cls(envelope, envelope.ByteSize())


#: ``(request, resource, scope)`` encoded sizes of a batch's open entries.
_BatchSizes = tuple[int, int, int]


@dataclass
class _OtlpBatch:
    """One outgoing request being packed, with the encoded sizes of its open entries."""

    request: ExportTraceServiceRequest = field(default_factory=ExportTraceServiceRequest)
    size: int = 0
    resource_size: int = 0
    scope_size: int = 0
    #: ``(resource index, scope index)`` in the source request of the last ScopeSpans added.
    key: tuple[int, int] | None = None

    def sizes_with(
        self,
        span_field: int,
        *,
        resource: _Envelope[ResourceSpans],
        scope: _Envelope[ScopeSpans],
        key: tuple[int, int],
    ) -> _BatchSizes:
        """Return the sizes after adding a span whose encoded field is ``span_field`` bytes."""
        same_scope = self.key == key
        same_resource = self.key is not None and self.key[0] == key[0]
        scope_size = (self.scope_size if same_scope else scope.size) + span_field
        if not same_resource:
            resource_size = resource.size + _field_size(scope_size)
            return self.size + _field_size(resource_size), resource_size, scope_size
        replaced_scope = _field_size(self.scope_size) if same_scope else 0
        resource_size = self.resource_size - replaced_scope + _field_size(scope_size)
        return self.size - _field_size(self.resource_size) + _field_size(resource_size), resource_size, scope_size

    def add(
        self,
        span: Span,
        sizes: _BatchSizes,
        *,
        resource: _Envelope[ResourceSpans],
        scope: _Envelope[ScopeSpans],
        key: tuple[int, int],
    ) -> None:
        if self.key is None or self.key[0] != key[0]:
            self.request.resource_spans.append(resource.message)
        if self.key != key:
            self.request.resource_spans[-1].scope_spans.append(scope.message)
        self.request.resource_spans[-1].scope_spans[-1].spans.append(span)
        self.size, self.resource_size, self.scope_size = sizes
        self.key = key


def _field_size(length: int) -> int:
    """Encoded size of a length-delimited field numbered 1-15 whose body is ``length`` bytes."""
    return 1 + _varint_size(length) + length


def _varint_size(value: int) -> int:
    size = 1
    while value >= 0x80:
        value >>= 7
        size += 1
    return size


def _caller_identity(*, agent_name: str | None, agent_version: str, model_name: str | None) -> dict[str, str]:
    """The caller-supplied identity that overrides the producer's, stamped on the root span alone.

    ``agent_name=None`` and ``model_name=None`` keep the producer's recorded values: the caller
    passed nothing that should replace them. An empty string is not a name either. Stamping it
    would publish a blank, and Intake reads a blank agent name as no agent at all. An explicit
    name always overrides — including ``publish_to_intake``'s ``"agent"`` default, which is a
    name, not an omission. A version left at ``DEFAULT_AGENT_VERSION`` keeps the producer's
    version, matching the ATIF path's treatment of a trajectory's own ``agent.version``.
    """
    identity: dict[str, str] = {}
    if agent_name:
        identity[AGENT_NAME_ATTRIBUTE] = agent_name
    if agent_version != DEFAULT_AGENT_VERSION:
        identity[AGENT_VERSION_ATTRIBUTE] = agent_version
    if model_name:
        identity[MODEL_NAME_ATTRIBUTE] = model_name
    return identity


def _boundary_kind(attributes: dict[str, AnyValue]) -> str:
    """Recognize payload-bearing kinds with the same standard-before-native precedence as Intake."""
    recorded_kind = attributes.get("openinference.span.kind", AnyValue())
    kind = recorded_kind.string_value.upper()
    kind_missing = recorded_kind.WhichOneof("value") is None or (
        (recorded_kind.WhichOneof("value") == "string_value" and not kind)
        or (recorded_kind.WhichOneof("value") == "bytes_value" and not recorded_kind.bytes_value)
    )
    known = {"LLM", "AGENT", "TOOL", "CHAIN", "RETRIEVER", "EMBEDDING", "RERANKER", "GUARDRAIL", "EVALUATOR"}
    if kind in known:
        return kind
    operation = attributes.get("gen_ai.operation.name", AnyValue()).string_value
    operations = {
        "chat": "LLM",
        "generate_content": "LLM",
        "text_completion": "LLM",
        "embeddings": "EMBEDDING",
        "invoke_agent": "AGENT",
    }
    if operation in operations:
        return operations[operation]
    if kind_missing and "gen_ai.operation.name" not in attributes:
        scope = attributes.get("nemo_relay.scope_type", AnyValue()).string_value
        return {
            "agent": "AGENT",
            "function": "CHAIN",
            "tool": "TOOL",
            "llm": "LLM",
            "retriever": "RETRIEVER",
            "embedder": "EMBEDDING",
            "reranker": "RERANKER",
            "guardrail": "GUARDRAIL",
            "evaluator": "EVALUATOR",
        }.get(scope, "UNKNOWN")
    return "UNKNOWN"


def _has_agent_ancestor(span: Span, *, root: Span, by_id: dict[bytes, tuple[Span, dict[str, AnyValue]]]) -> bool:
    """Exclude internal agent layers below the invocation's topmost agent layer."""
    parent = bytes(span.parent_span_id)
    visited = {bytes(root.span_id)}
    while parent and parent not in visited and parent in by_id:
        visited.add(parent)
        ancestor, resource_attrs = by_id[parent]
        attrs = {**resource_attrs, **{attribute.key: attribute.value for attribute in ancestor.attributes}}
        if _boundary_kind(attrs) == "AGENT":
            return True
        parent = bytes(ancestor.parent_span_id)
    return False


def _native_agent_input(attributes: dict[str, AnyValue]) -> AnyValue | None:
    """Retain an exact native scalar or reconstruct its recorded top-level projection."""
    prefix = "nemo_relay.start.input"
    if prefix in attributes:
        return attributes[prefix] if attributes[prefix].WhichOneof("value") is not None else None
    payload: dict[str, object] = {}
    for key, attribute in attributes.items():
        if not key.startswith(prefix + "."):
            continue
        field = attribute.WhichOneof("value")
        if field not in {"string_value", "bool_value", "int_value", "double_value"}:
            return None
        value = getattr(attribute, field)
        if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                pass
        payload[key.removeprefix(prefix + ".")] = value
    if not payload:
        return None
    try:
        return AnyValue(string_value=json.dumps(payload, separators=(",", ":"), allow_nan=False, sort_keys=True))
    except (ValueError, RecursionError):
        return None


def _has_boundary_payload(
    attributes: dict[str, AnyValue], *, kind: str, direction: str, aliases: tuple[str, ...]
) -> bool:
    """Check one payload layer, as Intake does, without borrowing a native scope from another layer."""
    if any(key in attributes and attributes[key].WhichOneof("value") is not None for key in aliases):
        return True
    if kind == "LLM" and any(
        key.startswith(f"llm.{direction}_messages.")
        and key.removeprefix(f"llm.{direction}_messages.").partition(".message.")[0].isdigit()
        and ".message." in key
        for key in attributes
    ):
        return True
    if "nemo_relay.scope_type" not in attributes:
        return False
    prefix = "nemo_relay.start.input" if direction == "input" else "nemo_relay.end.output"
    if prefix in attributes:
        return attributes[prefix].WhichOneof("value") is not None
    return any(key.startswith(prefix + ".") for key in attributes)


def _enrich_trial_boundary(
    resource_spans: list[ResourceSpans],
    *,
    trial: AgentEvalTrial,
    task: AgentEvalTask | None,
) -> None:
    """Preserve recorded roots, recover task input/final answer, otherwise diagnose unknown.

    Descendant output is never a final-answer fallback. Input recovery from descendants
    requires an explicitly recorded invoke_agent wrapper and agreeing topmost agent inputs;
    internal nested agents are not task boundaries. Empty task/retained strings are missing,
    but explicitly recorded root payloads (including empty strings) are preserved.
    """
    spans = [
        (span, {attribute.key: attribute.value for attribute in resource.resource.attributes})
        for resource in resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
    ]
    root = root_span(resource_spans)
    if root is None:
        return
    resource_attributes = next(attrs for span, attrs in spans if span is root)
    root_span_attributes = {attribute.key: attribute.value for attribute in root.attributes}
    root_attributes = {**resource_attributes, **root_span_attributes}
    # Follow actual parent links, rather than treating unrelated spans as descendants.
    connected = {bytes(root.span_id)}
    while True:
        children = {
            bytes(span.span_id)
            for span, _ in spans
            if span.trace_id == root.trace_id and bytes(span.parent_span_id) in connected
        }
        if children <= connected:
            break
        connected.update(children)

    by_id = {bytes(span.span_id): (span, attrs) for span, attrs in spans if span.trace_id == root.trace_id}
    root_kind = _boundary_kind(root_attributes)
    instruction = trial_instruction(trial, task)
    output = trial.output.output_text if trial.output is not None else None
    for direction, authoritative, aliases in (
        (
            "input",
            instruction,
            ("input.value", "gen_ai.input.messages", "gen_ai.tool.call.arguments", "tool_arguments"),
        ),
        (
            "output",
            output,
            ("output.value", "gen_ai.output.messages", "final_result", "gen_ai.tool.call.result", "tool_response"),
        ),
    ):
        if any(
            _has_boundary_payload(layer, kind=root_kind, direction=direction, aliases=aliases)
            for layer in (root_span_attributes, resource_attributes)
        ):
            continue
        value = AnyValue(string_value=authoritative) if isinstance(authoritative, str) and authoritative else None
        source = "task.instruction" if direction == "input" else "trial.output"
        if (
            value is None
            and direction == "input"
            and root_attributes.get("gen_ai.operation.name", AnyValue()).string_value == "invoke_agent"
        ):
            candidates: dict[bytes, AnyValue] = {}
            missing_candidate = False
            for span, resource_attrs in spans:
                if span is root or span.trace_id != root.trace_id or bytes(span.span_id) not in connected:
                    continue
                attrs = {**resource_attrs, **{attribute.key: attribute.value for attribute in span.attributes}}
                if _boundary_kind(attrs) != "AGENT" or _has_agent_ancestor(span, root=root, by_id=by_id):
                    continue
                recorded = {attribute.key: attribute.value for attribute in span.attributes}
                candidate = next(
                    (
                        recorded[key]
                        for key in aliases
                        if key in recorded and recorded[key].WhichOneof("value") is not None
                    ),
                    None,
                )
                if candidate is None and recorded.get("nemo_relay.scope_type", AnyValue()).string_value == "agent":
                    candidate = _native_agent_input(recorded)
                if candidate is not None:
                    candidates[candidate.SerializeToString(deterministic=True)] = candidate
                else:
                    missing_candidate = True
            if len(candidates) == 1 and not missing_candidate:
                value = next(iter(candidates.values()))
                source = "unambiguous_descendant"
            else:
                source = "unknown:ambiguous_descendants" if candidates else "unknown:not_recorded"
        if value is None:
            if not source.startswith("unknown:"):
                source = "unknown:not_recorded"
            logger.warning("Trial %s %s boundary %s", trial.id, direction, source)
        if value is not None:
            attribute = root.attributes.add(key=f"{direction}.value")
            attribute.value.CopyFrom(value)
        set_root_span_attributes(resource_spans, {f"nemo.evaluation.boundary.{direction}": source})


def _nest_event_marks(resource_spans: list[ResourceSpans]) -> None:
    """Put event marks that have no parent beneath the run's root, so a trial is one trace with one root.

    Relay exports a mark from before the run in a trace of its own, and Intake shows the earliest root of a session
    as its evaluation row. That would be the mark. Marks keep their span id and start time, so that publishing a
    run again still replaces them.
    """
    root = root_span(resource_spans)
    if root is None:
        return
    for resource in resource_spans:
        for scope in resource.scope_spans:
            for span in scope.spans:
                if (
                    span is not root
                    and not span.parent_span_id
                    and any(attribute.key == _EVENT_MARK_ATTRIBUTE for attribute in span.attributes)
                ):
                    span.trace_id = root.trace_id
                    span.parent_span_id = root.span_id


def _trial_totals(trial: AgentEvalTrial, measurements: TrialMeasurements) -> dict[str, str | int | float]:
    """The trial-level totals and error that ATIF conveyed outside the step list."""
    # Read as numbers by Intake. ATIF carried these as ``final_metrics``; under OTLP they go on
    # the root span, which is the span that stands for the whole trial.
    totals: dict[str, str | int | float] = {}
    for value, attribute in (
        (measurements.prompt_tokens, "gen_ai.usage.input_tokens"),
        (measurements.completion_tokens, "gen_ai.usage.output_tokens"),
        (measurements.total_tokens, "gen_ai.usage.total_tokens"),
        (measurements.cache_read_tokens, "gen_ai.usage.cached_tokens"),
        (measurements.cost_usd, "gen_ai.usage.cost"),
    ):
        if value is not None:
            totals[attribute] = value
    if trial.error is not None:
        totals["exception.type"] = trial.error.type
        if trial.error.message is not None:
            totals["exception.message"] = trial.error.message
    return totals


def trial_to_atif_ingest(
    trial: AgentEvalTrial,
    *,
    run_id: str,
    evaluation_name: str,
    agent_name: str,
    started_at: datetime,
    agent_version: str = DEFAULT_AGENT_VERSION,
    model_name: str | None = None,
    final_metrics: AtifFinalMetricsParam | None = None,
    ended_at: datetime | None = None,
    steps: RecordedSteps | None = None,
    usage_superseded: bool = False,
    input_text: str | None = None,
    extra: Mapping[str, object] | None = None,
) -> AtifCreateParams:
    """Build the ATIF ingest params for a single Trial.

    ``steps`` carries the trial's real ATIF trajectory when it has one (see
    :func:`atif_steps_from_trial`). Without it this falls back to a minimal trajectory holding the
    trial's final output text, which is all a runner that emits no trajectory — Harbor's ``oracle``,
    for one — can offer. ``input_text`` puts a ``user`` step ahead of that output, which is where
    Intake reads the trace's input from; a recorded trajectory carries its own and is left as
    recorded. ``agent_version`` left at its default takes
    the version the trajectory itself records, when it records one. ``ended_at`` gives a trajectory with
    no duration of its own the trial's runtime as an invocation window on its final step.

    ``started_at`` (the run's start time) stamps any step that carries no timestamp of its own,
    because that is what makes re-ingest idempotent. Intake's ``spans`` table is a ``ReplacingMergeTree``
    keyed on ``(workspace, session_id, start_time, id)``, and a step with no timestamp
    falls back to the server's per-request ingest clock — so the same trajectory sent
    twice lands as two rows that never collapse. An explicit timestamp makes the root
    span's ``start_time`` a function of the run, not of when it was published.

    ``usage_superseded`` marks the trajectory as one whose model calls the Inference Gateway recorded in the session
    (``USAGE_SUPERSEDED_ATTRIBUTE``). Caller-supplied ``extra`` adds trajectory metadata.
    Keys that Intake interprets as status, usage, evaluation context or verifier data
    raise ``ValueError``.
    """
    trajectory_extra = dict(extra or {})
    reserved = _RESERVED_ATIF_EXTRA_KEYS.intersection(trajectory_extra)
    if reserved:
        raise ValueError(f"ATIF extra contains reserved keys: {', '.join(sorted(reserved))}")

    output_text = trial.output.output_text if trial.output is not None else None
    if agent_version == DEFAULT_AGENT_VERSION and steps is not None and steps.agent_version:
        agent_version = steps.agent_version
    agent: AtifAgentParam = {"name": agent_name, "version": agent_version}
    if model_name is not None:
        agent["model_name"] = model_name
    fallback: list[AtifStepParam] = []
    if input_text is not None:
        fallback.append({"source": "user", "step_id": 1, "message": input_text, "timestamp": started_at})
    fallback.append(
        {
            "source": "agent",
            "step_id": len(fallback) + 1,
            "message": output_text or "",
            "timestamp": started_at,
        }
    )
    step_payload: list[AtifStepParam] = list(steps.steps) if steps is not None else fallback
    timed = steps.timed if steps is not None else False
    if ended_at is not None and not timed:
        final_step = step_payload[-1]
        step_payload[-1] = {
            **final_step,
            "extra": {
                **(final_step.get("extra") or {}),
                "invocation": {
                    "start_timestamp": started_at.timestamp(),
                    "end_timestamp": ended_at.timestamp(),
                },
            },
        }

    body: AtifCreateParams = {
        "schema_version": ATIF_SCHEMA_VERSION,
        "session_id": session_id_for(run_id, trial.id),
        "agent": agent,
        "steps": step_payload,
        "evaluation_context": run_task_to_evaluation_context(trial, evaluation_name=evaluation_name),
    }
    if trial.error is not None:
        error: dict[str, object] = {"type": trial.error.type}
        if trial.error.message is not None:
            error["message"] = trial.error.message
        trajectory_extra["error"] = error
    if usage_superseded:
        trajectory_extra[USAGE_SUPERSEDED_ATTRIBUTE] = True
    if trajectory_extra:
        body["extra"] = trajectory_extra
    if final_metrics is not None:
        body["final_metrics"] = final_metrics
    return body


@dataclass(frozen=True)
class SkippedOutput:
    """A metric output omitted from publish, with the reason it was dropped."""

    name: str
    reason: str


def score_to_evaluator_results(
    score: AgentEvalTaskScore,
    *,
    session_id: str,
    span_id: str,
    output_names: Sequence[str] = (),
) -> tuple[list[EvaluatorResultCreateParams], list[SkippedOutput]]:
    """Map one ``AgentEvalTaskScore`` to ``(rows, skipped)`` for Intake.

    ``rows`` is one evaluator-result param per output: ``name`` is ``"{metric_type}.{output}"``
    (matching the SDK summary's aggregate naming). A scored output's value is coerced into the
    matching ``data_type``, populating exactly one of ``value`` / ``string_value``. An output the
    metric could not score — the whole score is FAILED, or the output is non-finite (NaN/inf) —
    becomes a FAILED row with no value and the diagnostic as its ``comment``, so Intake counts it
    as a failed attempt rather than inferring that from a missing row.

    A FAILED score usually carries no outputs, so ``output_names`` (the metric's declared outputs)
    names the rows to write; any outputs it does carry are added to that set, and when neither
    names anything the metric itself gets one FAILED row.
    ``session_id``/``span_id`` are supplied by the caller — the trajectory span id is resolved
    at publish time, not derivable from the pure score.

    ``skipped`` is kept for callers that report omissions; nothing is omitted today.
    """
    if score.status == AgentEvalScoreStatus.FAILED:
        # Observed outputs first, then declared ones not among them: a partial FAILED score must
        # still produce a row for every output the metric promised.
        names = list(dict.fromkeys([*(output.name for output in score.outputs), *output_names]))
        rows = [
            _failed_row(
                session_id=session_id,
                span_id=span_id,
                name=f"{score.metric_type}.{name}",
                comment=_comment_for_output(score, name),
            )
            for name in names
        ] or [
            _failed_row(
                session_id=session_id,
                span_id=span_id,
                name=score.metric_type,
                comment=_comment_for_output(score, None),
            )
        ]
        return rows, []

    rows: list[EvaluatorResultCreateParams] = []
    skipped: list[SkippedOutput] = []
    for output in score.outputs:
        name = f"{score.metric_type}.{output.name}"
        data_type, value, string_value = _coerce_metric_value(output.value)
        if value is not None and not math.isfinite(value):
            rows.append(
                _failed_row(
                    session_id=session_id,
                    span_id=span_id,
                    name=name,
                    comment=_comment_for_output(score, output.name) or "non-finite value",
                )
            )
            continue
        row: EvaluatorResultCreateParams = {
            "session_id": session_id,
            "span_id": span_id,
            "name": name,
            "data_type": data_type,
        }
        if value is not None:
            row["value"] = value
        if string_value is not None:
            row["string_value"] = string_value
        comment = _comment_for_output(score, output.name)
        if comment is not None:
            row["comment"] = comment
        rows.append(row)
    return rows, skipped


def _failed_row(*, session_id: str, span_id: str, name: str, comment: str | None) -> EvaluatorResultCreateParams:
    # A failed attempt has no value type of its own; NUMERIC keeps it on the score axis Intake rolls up.
    row: EvaluatorResultCreateParams = {
        "session_id": session_id,
        "span_id": span_id,
        "name": name,
        "data_type": "NUMERIC",
        "status": "FAILED",
    }
    if comment is not None:
        row["comment"] = comment
    return row


def _comment_for_output(score: AgentEvalTaskScore, output_name: str | None) -> str | None:
    """Select the diagnostic comment that describes one emitted output.

    A diagnostic naming this output wins; otherwise the first that names no output (the key absent
    or ``None``), which is the one describing the score as a whole.
    """
    for diagnostic in score.diagnostics:
        if output_name is not None and diagnostic.details.get(OUTPUT_DETAIL) == output_name:
            return diagnostic.message
    for diagnostic in score.diagnostics:
        if diagnostic.details.get(OUTPUT_DETAIL) is None:
            return diagnostic.message
    return None


def _coerce_metric_value(value: object) -> tuple[EvaluatorResultDataType, float | None, str | None]:
    """Classify a metric output value into ``(data_type, value, string_value)``.

    Unwraps a Pydantic ``RootModel`` (``.root``) first, then:

    * ``bool`` -> ``BOOLEAN`` with value 1.0/0.0 (checked before ``int``, since
      ``bool`` is a subclass of ``int``);
    * ``int``/``float`` -> ``NUMERIC``;
    * anything else (strings, labels) -> ``TEXT`` via ``str()``.

    CATEGORICAL is intentionally not emitted: a category and free text are
    indistinguishable at the value level today (both arrive as ``str``/``Label``),
    so everything string-valued maps to TEXT until a real signal exists.
    """
    unwrapped = value.root if isinstance(value, RootModel) else value
    if isinstance(unwrapped, bool):
        return "BOOLEAN", (1.0 if unwrapped else 0.0), None
    if isinstance(unwrapped, (int, float)):
        return "NUMERIC", float(unwrapped), None
    return "TEXT", None, str(unwrapped)
