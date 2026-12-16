# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Collect gateway usage for accepted Job attempts and read their persisted snapshots."""

import asyncio
import json
import logging
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from filesets import parse_fileset_ref
from nemo_evals.gateway.routing import (
    JUDGE_SCORE,
    JUDGE_THRESHOLD,
    ROUTER_OUTCOME,
    ROUTER_SESSION,
    SELECTED_MODEL,
    route_label,
)
from nemo_evals.gateway.spans import JOB_ATTEMPT_ATTRIBUTE
from nemo_evals.intake.mapping import session_id_for
from nemo_evals.taskset_runs.identifiers import task_job_name
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.intake.client import AsyncIntakeClient
from nemo_helix_plugin.intake.span_attributes import GATEWAY_CALL_ATTRIBUTE
from nemo_helix_plugin.intake.types import Span
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

logger = logging.getLogger(__name__)

# Collection runs once in the bundle Job, never on task-list requests.
_READ_TIMEOUT_SECONDS = 60
_TASK_READ_TIMEOUT_SECONDS = 10
_MAX_PAGES = 50
_MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024


class ModelUsage(BaseModel):
    """Subtotals of reported provider counts. An unreported class stays absent, an explicit zero stays zero."""

    calls: int = 0
    uncached_input_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_write_input_tokens: int | None = None
    output_tokens: int | None = None
    calls_missing_usage: int = 0

    def add(self, span: Span, reported_uncached: object) -> None:
        self.calls += 1
        if span.output_tokens is not None:
            self.output_tokens = (self.output_tokens or 0) + span.output_tokens
        cached = span.cached_tokens
        written = span.usage_details.get("prompt_details.cache_write")
        # Gateway input includes both cache classes. Never turn inconsistent counts into negative usage.
        deductions = (cached or 0) + (written or 0)
        if (written is not None and written < 0) or (span.input_tokens is not None and span.input_tokens < deductions):
            self.calls_missing_usage += 1
            return
        # Intake stores numeric attributes as floats. A total alone cannot distinguish cache hits.
        uncached = None
        if isinstance(reported_uncached, int | float) and not isinstance(reported_uncached, bool):
            if reported_uncached >= 0 and reported_uncached.is_integer():
                uncached = int(reported_uncached)
        elif span.input_tokens is not None and cached is not None:
            uncached = span.input_tokens - deductions
        if uncached is not None and span.input_tokens is not None and uncached + deductions != span.input_tokens:
            self.calls_missing_usage += 1
            return
        if uncached is None or cached is None or span.output_tokens is None:
            self.calls_missing_usage += 1
        if uncached is not None:
            self.uncached_input_tokens = (self.uncached_input_tokens or 0) + uncached
        if cached is not None:
            self.cached_input_tokens = (self.cached_input_tokens or 0) + cached
        if written is not None:
            self.cache_write_input_tokens = (self.cache_write_input_tokens or 0) + written


class JudgeVerdict(BaseModel):
    """Switchyard's capability classifier evidence, when reported."""

    score: float = Field(ge=0, le=1)
    threshold: float = Field(ge=0, le=1)


class RoutingDecision(BaseModel):
    selected_model: str
    provider_model: str | None = Field(
        default=None, description="Served model when the decision has exactly one observed provider model."
    )
    models: dict[str, ModelUsage] = Field(
        default_factory=dict, description="Usage on this native call or linked callback descendants, by served model."
    )
    judge_verdict: JudgeVerdict | None = None


class RoutingSession(BaseModel):
    """Selections in request order within one trial and optional router affinity session."""

    session_id: str
    router_session_id: str | None = None
    virtual_model: str | None = None
    decisions: list[RoutingDecision]
    switches: int


class TaskModelUsage(BaseModel):
    """A best-effort snapshot. No readable gateway calls does not imply a free run."""

    status: Literal["observed", "partial", "unavailable"] = "unavailable"
    collection_error: Literal["timeout", "read_failed", "missing_attempt", "snapshot_unavailable"] | None = None
    models: dict[str, ModelUsage] = Field(default_factory=dict)
    unattributed: dict[str, int] = Field(default_factory=dict, description="Gateway calls by exclusion reason.")
    unattributed_routing: dict[str, int] = Field(
        default_factory=dict, description="Excluded callback routing decisions by reason; excludes token totals."
    )
    routing: list[RoutingSession] = Field(default_factory=list)
    missing_sessions: list[str] = Field(
        default_factory=list, description="Intake sessions with no readable gateway calls."
    )
    incomplete_sessions: list[str] = Field(default_factory=list, description="Intake sessions with incomplete reads.")


@dataclass(frozen=True)
class UsageSource:
    task_index: int
    bundle_ref: str
    trials: list[AgentEvalTrial]


def _intake_time(value: datetime) -> datetime:
    # ClickHouse's default DateTime64 decoder returns naive UTC.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _bundle_path(workspace: str, bundle_ref: str) -> tuple[str, str]:
    owner, fileset, path = parse_fileset_ref(bundle_ref, workspace_fallback=None)
    if (
        owner != workspace
        or not fileset
        or "#" not in bundle_ref
        or any(c in bundle_ref for c in "%?\\")
        or any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        raise ValueError("Invalid task bundle reference")
    return fileset, path


async def _download(files: AsyncFilesClient, workspace: str, bundle_ref: str, name: str, limit: int) -> bytes:
    fileset, root = _bundle_path(workspace, bundle_ref)
    path = f"{root}/{name}"
    response = await files.download_file(workspace=workspace, name=fileset, path=path)
    data = bytearray()
    async with response.stream(chunk_size=65536) as chunks:
        async for chunk in chunks:
            if len(data) + len(chunk) > limit:
                raise ValueError("Oversized task evidence")
            data.extend(chunk)
    return bytes(data)


async def load_model_usage(*, files: AsyncFilesClient, workspace: str, bundle_ref: str) -> dict[str, TaskModelUsage]:
    """Read the saved snapshot once, bounded in size. The caller supplies the merged result's ref."""
    data = await _download(files, workspace, bundle_ref, "model_usage.json", _MAX_SNAPSHOT_BYTES)
    return TypeAdapter(dict[str, TaskModelUsage]).validate_json(data)


async def _gateway_spans(
    intake: AsyncIntakeClient, workspace: str, session: str, attempt: str, marker: str
) -> AsyncIterator[Span]:
    # Intake projects the gateway marker out of raw_attributes. Its typed client encodes the boolean as JSON.
    response = await intake.list_spans(
        workspace=workspace,
        query_params={
            "mode": "detailed",
            "sort": "started_at",
            "page_size": 100,
            "filter": {
                "session_id": session,
                "source": "otel",
                "attributes": {marker: True, JOB_ATTEMPT_ATTRIBUTE: attempt},
            },
        },
    )
    seen: set[tuple[str | None, str]] = set()
    pages_read = 0
    async for page in response.pages():
        pages_read += 1
        for span in page.items:
            key = (span.trace_id, span.span_id)
            if span.workspace != workspace or span.session_id != session or span.source != "otel" or key in seen:
                continue
            seen.add(key)
            yield span
        if pages_read >= _MAX_PAGES and page.metadata["page"] < page.metadata["total_pages"]:
            raise ValueError("Gateway span page limit reached")


def _decision(attrs: dict[str, object]) -> RoutingDecision | None:
    selected = route_label(attrs.get(SELECTED_MODEL))
    if not selected:
        return None
    verdict = None
    if JUDGE_SCORE in attrs and JUDGE_THRESHOLD in attrs:
        try:
            verdict = JudgeVerdict.model_validate(
                {"score": attrs[JUDGE_SCORE], "threshold": attrs[JUDGE_THRESHOLD]}, strict=True
            )
        except ValidationError:
            pass  # An invalid classifier result doesn't invalidate the router's choice.
    return RoutingDecision(selected_model=selected, judge_verdict=verdict)


async def _read_session(
    usage: TaskModelUsage,
    intake: AsyncIntakeClient,
    workspace: str,
    session: str,
    attempt: str,
    evidence_error: str | None,
) -> None:
    outcomes: dict[tuple[str | None, str | None], list[tuple[datetime, str, RoutingDecision]]] = defaultdict(list)
    parents: dict[tuple[str | None, str], Span] = {}
    decisions: dict[tuple[str | None, str], RoutingDecision] = {}
    leaves: list[tuple[Span, dict[str, object], str]] = []
    has_calls = False
    # A callback parent's descendants own the usage. Parent totals are never counted.
    for marker in (GATEWAY_CALL_ATTRIBUTE, ROUTER_OUTCOME):
        try:
            async for span in _gateway_spans(intake, workspace, session, attempt, marker):
                parent = marker == ROUTER_OUTCOME
                if parent != (span.kind == "CHAIN"):
                    continue
                try:
                    attrs = json.loads(span.raw_attributes or "{}")
                except (ValueError, RecursionError):
                    attrs = None
                reason = evidence_error
                if not isinstance(attrs, dict):
                    reason = "invalid_attributes"
                    attrs = {}
                if attrs.get(JOB_ATTEMPT_ATTRIBUTE) != attempt:
                    reason = reason or "attempt_mismatch"
                if span.ended_at is None or _intake_time(span.ended_at) < _intake_time(span.started_at):
                    reason = reason or "invalid_timestamp"
                key = (span.trace_id, span.span_id)
                decision = _decision(attrs) if not reason else None
                if decision is not None:
                    group = (route_label(attrs.get(ROUTER_SESSION)), route_label(attrs.get("nemo.virtual_model")))
                    outcomes[group].append((_intake_time(span.started_at), span.span_id, decision))
                if parent:
                    if reason:
                        usage.unattributed_routing[reason] = usage.unattributed_routing.get(reason, 0) + 1
                    else:
                        parents[key] = span
                        if decision is not None:
                            decisions[key] = decision
                    continue
                has_calls = True
                model = route_label(attrs.get("gen_ai.response.model") or span.model)
                if reason or not model:
                    reason = reason or "missing_model"
                    usage.unattributed[reason] = usage.unattributed.get(reason, 0) + 1
                else:
                    usage.models.setdefault(model, ModelUsage()).add(
                        span, attrs.get("nemo.usage.uncached_input_tokens")
                    )
                    leaves.append((span, attrs, model))
                    if decision is not None:
                        decision.models.setdefault(model, ModelUsage()).add(
                            span, attrs.get("nemo.usage.uncached_input_tokens")
                        )
        except Exception as exc:
            logger.info("Incomplete gateway span read (%s)", type(exc).__name__)
            if session not in usage.incomplete_sessions:
                usage.incomplete_sessions.append(session)
    # Use trace and parent IDs, never router labels, to attach callback usage. Multiple models (e.g. a judge
    # and generation model) remain separate; provider_model stays absent when the choice is ambiguous.
    for span, attrs, model in leaves:
        parent_id = span.parent_span_id
        visited: set[str] = set()
        while span.trace_id is not None and parent_id is not None and parent_id not in visited:
            visited.add(parent_id)
            key = (span.trace_id, parent_id)
            if (parent := parents.get(key)) is None:
                break
            if (decision := decisions.get(key)) is not None:
                decision.models.setdefault(model, ModelUsage()).add(span, attrs.get("nemo.usage.uncached_input_tokens"))
            parent_id = parent.parent_span_id
    if not has_calls:
        usage.missing_sessions.append(session)
    for (affinity, virtual_model), rows in outcomes.items():
        ordered = [item for _, _, item in sorted(rows, key=lambda row: row[:2])]
        for decision in ordered:
            if not decision.models:
                usage.unattributed_routing["missing_provider_usage"] = (
                    usage.unattributed_routing.get("missing_provider_usage", 0) + 1
                )
            if len(decision.models) == 1:
                decision.provider_model = next(iter(decision.models))
        switches = sum(a.selected_model != b.selected_model for a, b in zip(ordered, ordered[1:], strict=False))
        usage.routing.append(
            RoutingSession(
                session_id=session,
                router_session_id=affinity,
                virtual_model=virtual_model,
                decisions=ordered,
                switches=switches,
            )
        )


def _finish_status(usage: TaskModelUsage) -> None:
    if usage.models or usage.unattributed or usage.unattributed_routing or usage.routing:
        incomplete = (
            usage.collection_error
            or usage.missing_sessions
            or usage.incomplete_sessions
            or usage.unattributed
            or usage.unattributed_routing
            or any(m.calls_missing_usage for m in usage.models.values())
        )
        usage.status = "partial" if incomplete else "observed"


async def _read_task(
    usage: TaskModelUsage, source: UsageSource, intake: AsyncIntakeClient, workspace: str, run_id: str
) -> None:
    _, path = _bundle_path(workspace, source.bundle_ref.rstrip("/"))
    parts = path.split("/")
    if len(parts) < 3 or parts[-3] != "results" or parts[-1] != "agent-eval-results":
        usage.collection_error = "missing_attempt"
        return
    attempt = parts[-2]
    job = task_job_name(run_id, source.task_index)
    counts = Counter(trial.id for trial in source.trials)
    for trial_id in counts:
        session = session_id_for(job, trial_id)
        await _read_session(
            usage, intake, workspace, session, attempt, "ambiguous_trial" if counts[trial_id] > 1 else None
        )


async def read_model_usage(
    *, intake: AsyncIntakeClient, workspace: str, run_id: str, sources: Sequence[UsageSource]
) -> dict[int, TaskModelUsage]:
    """Collect once in the bundle Job, preserving completed counts and making timeouts explicit."""
    results = {source.task_index: TaskModelUsage(collection_error="timeout") for source in sources}
    limit = asyncio.Semaphore(8)

    async def read(source: UsageSource) -> None:
        usage = results[source.task_index]
        try:
            async with limit:
                usage.collection_error = None
                async with asyncio.timeout(_TASK_READ_TIMEOUT_SECONDS):
                    await _read_task(usage, source, intake, workspace, run_id)
        except (TimeoutError, asyncio.CancelledError) as exc:
            usage.collection_error = "timeout"
            if isinstance(exc, asyncio.CancelledError):
                raise
        except Exception as exc:
            usage.collection_error = "read_failed"
            logger.info("Cannot read task %d model usage (%s)", source.task_index, type(exc).__name__)
        finally:
            _finish_status(usage)

    try:
        async with asyncio.timeout(_READ_TIMEOUT_SECONDS):
            await asyncio.gather(*(read(source) for source in sources))
    except TimeoutError:
        logger.info("Model usage collection timed out, preserving completed counts")
    return results
