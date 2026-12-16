# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Join accepted Harbor task bundles to the gateway calls recorded in their trial sessions."""

import asyncio
import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import IPv4Address, IPv6Address, ip_address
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
from nemo_evals.intake.mapping import session_id_for
from nemo_evals.taskset_runs.identifiers import task_job_name
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.intake.client import AsyncIntakeClient
from nemo_helix_plugin.intake.span_attributes import GATEWAY_CALL_ATTRIBUTE
from nemo_helix_plugin.intake.types import Span
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial
from nhx_sandbox.harbor_sessions import sandbox_role
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

logger = logging.getLogger(__name__)

# One budget for the entire optional read, including retries and queueing, even when merging hundreds of tasks.
_READ_TIMEOUT_SECONDS = 10
_MAX_PAGES = 50
_MAX_SANDBOXES = 16
_MAX_TRIAL_BYTES = 16 * 1024 * 1024
_MAX_RECORD_BYTES = 256 * 1024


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
    judge_verdict: JudgeVerdict | None = None


class RoutingSession(BaseModel):
    """Selections in request order within one trial and optional router affinity session."""

    session_id: str
    router_session_id: str | None = None
    decisions: list[RoutingDecision]
    switches: int


class TaskModelUsage(BaseModel):
    """A best-effort snapshot. No readable gateway calls does not imply a free run."""

    status: Literal["observed", "partial", "unavailable"] = "unavailable"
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
    # The bundle Job has already parsed these rows and qualified their evidence references.
    trials: list[AgentEvalTrial] | None = None


class _Sandbox(BaseModel):
    role: Literal["agent", "verifier"]
    session_id: str
    ip: IPv4Address | IPv6Address | None
    started_at: AwareDatetime | None
    stopped_at: AwareDatetime | None


def _intake_time(value: datetime) -> datetime:
    # ClickHouse's default DateTime64 decoder returns naive UTC. Sandbox records must carry their offset.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _exclusion(span: Span, address: object, sandboxes: list[_Sandbox]) -> str | None:
    # Trial tokens identify the session even without a socket peer (e.g. router callbacks).
    # Incomplete records can make another match ambiguous, but can never authorize attribution.
    if not sandboxes:
        return "missing_evidence"
    start = _intake_time(span.started_at)
    if span.ended_at is None or (end := _intake_time(span.ended_at)) < start:
        return "invalid_timestamp"
    candidates = [
        box
        for box in sandboxes
        if (box.started_at is None or box.started_at <= start) and (box.stopped_at is None or end <= box.stopped_at)
    ]
    if not candidates:
        return "outside_lifetime"
    if address is not None:
        try:
            peer = ip_address(str(address))
        except ValueError:
            return "invalid_address"
        candidates = [box for box in candidates if box.ip is None or box.ip == peer]
        if not candidates:
            return "address_mismatch"
    if len(candidates) != 1:
        return "ambiguous_sandbox"
    box = candidates[0]
    if box.ip is None:
        return "missing_ip"
    if box.started_at is None or box.stopped_at is None:
        return "incomplete_lifetime"
    return None


async def _download(files: AsyncFilesClient, workspace: str, bundle_ref: str, name: str, limit: int) -> bytes:
    owner, fileset, path = parse_fileset_ref(f"{bundle_ref}/{name}", workspace_fallback=None)
    if (
        owner != workspace
        or not fileset
        or "#" not in bundle_ref
        or any(c in bundle_ref for c in "%?\\")
        or any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        raise ValueError("Invalid task bundle reference")
    response = await files.download_file(workspace=workspace, name=fileset, path=path)
    data = bytearray()
    async with response.stream(chunk_size=65536) as chunks:
        async for chunk in chunks:
            if len(data) + len(chunk) > limit:
                raise ValueError("Oversized task evidence")
            data.extend(chunk)
    return bytes(data)


async def _sandboxes(files: AsyncFilesClient, workspace: str, bundle_ref: str, trial: AgentEvalTrial) -> list[_Sandbox]:
    """Only follow root records under evidence/harbor/<job>/<trial>, never an agent's artifact alias."""
    descriptors = trial.evidence.descriptors if trial.evidence else {}
    directory = descriptors.get("trial_dir")
    if not directory or not directory.ref:
        return []
    relative = directory.ref.removeprefix(f"{bundle_ref}/")
    parts = relative.split("/")
    if (
        len(parts) != 4
        or parts[:2] != ["evidence", "harbor"]
        or parts[-1] != trial.id
        or any(part in {"", ".", ".."} for part in parts)
        or any(c in relative for c in "#%\\?\x00")
    ):
        return []
    names = [
        key.removeprefix("artifact:")
        for key, descriptor in descriptors.items()
        if re.fullmatch(r"artifact:nemo-applied-egress-[\w.-]+\.json", key)
        and descriptor.ref == f"{directory.ref}/{key.removeprefix('artifact:')}"
    ]
    if len(names) > _MAX_SANDBOXES:
        raise ValueError("Too many sandbox records")
    boxes = []
    for name in names:
        record = await _download(files, workspace, bundle_ref, f"{relative}/{name}", _MAX_RECORD_BYTES)
        box = _Sandbox.model_validate_json(record, strict=True)
        if box.role != "agent":
            continue
        if sandbox_role(box.session_id, trial.id) != "agent":
            raise ValueError("Sandbox session does not belong to this trial")
        if box.started_at and box.stopped_at and box.started_at > box.stopped_at:
            raise ValueError("Invalid sandbox lifetime")
        boxes.append(box)
    return boxes


async def _gateway_spans(intake: AsyncIntakeClient, workspace: str, session: str, marker: str) -> AsyncIterator[Span]:
    # Intake projects the gateway marker out of raw_attributes. Its typed client encodes the boolean as JSON.
    response = await intake.list_spans(
        workspace=workspace,
        query_params={
            "mode": "detailed",
            "sort": "started_at",
            "page_size": 100,
            "filter": {"session_id": session, "source": "otel", "attributes": {marker: True}},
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
    boxes: list[_Sandbox],
    evidence_error: str | None,
) -> None:
    outcomes: dict[str | None, list[tuple[datetime, str, RoutingDecision]]] = defaultdict(list)
    has_calls = False
    # A callback router's CHAIN parent supplies decisions only. Its leaves own all token usage.
    for marker in (GATEWAY_CALL_ATTRIBUTE, ROUTER_OUTCOME):
        try:
            async for span in _gateway_spans(intake, workspace, session, marker):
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
                reason = reason or _exclusion(span, attrs.get("client.address"), boxes)
                if not reason and (decision := _decision(attrs)):
                    outcomes[route_label(attrs.get(ROUTER_SESSION))].append(
                        (_intake_time(span.started_at), span.span_id, decision)
                    )
                if parent:
                    if reason:
                        usage.unattributed_routing[reason] = usage.unattributed_routing.get(reason, 0) + 1
                    continue
                has_calls = True
                # Intake exposes a distinct response model in raw attributes, otherwise the forwarded model.
                model = route_label(attrs.get("gen_ai.response.model") or span.model)
                if reason or not model:
                    reason = reason or "missing_model"
                    usage.unattributed[reason] = usage.unattributed.get(reason, 0) + 1
                else:
                    usage.models.setdefault(model, ModelUsage()).add(
                        span, attrs.get("nemo.usage.uncached_input_tokens")
                    )
        except Exception as exc:
            logger.info("Incomplete gateway span read (%s)", type(exc).__name__)
            if session not in usage.incomplete_sessions:
                usage.incomplete_sessions.append(session)
    if not has_calls:
        usage.missing_sessions.append(session)
    for affinity, rows in outcomes.items():
        decisions = [item for _, _, item in sorted(rows, key=lambda row: row[:2])]
        switches = sum(a.selected_model != b.selected_model for a, b in zip(decisions, decisions[1:], strict=False))
        usage.routing.append(
            RoutingSession(session_id=session, router_session_id=affinity, decisions=decisions, switches=switches)
        )


async def _read_task(
    source: UsageSource, files: AsyncFilesClient, intake: AsyncIntakeClient, workspace: str, run_id: str
) -> TaskModelUsage:
    usage = TaskModelUsage()
    bundle_ref = source.bundle_ref.rstrip("/")
    trials = source.trials
    if trials is None:
        data = await _download(files, workspace, bundle_ref, "trials.jsonl", _MAX_TRIAL_BYTES)
        trials = [AgentEvalTrial.model_validate_json(row) for row in data.splitlines() if row.strip()]
    job = task_job_name(run_id, source.task_index)
    counts = Counter(trial.id for trial in trials)
    for trial_id, trial in {trial.id: trial for trial in trials}.items():
        session = session_id_for(job, trial_id)
        boxes = []
        error = None
        if counts[trial_id] > 1:
            error = "ambiguous_trial"
        else:
            try:
                boxes = await _sandboxes(files, workspace, bundle_ref, trial)
            except Exception as exc:
                logger.info("Cannot read task %d sandbox evidence (%s)", source.task_index, type(exc).__name__)
                error = "unreadable_evidence"
        await _read_session(usage, intake, workspace, session, boxes, error)
    if usage.models or usage.unattributed or usage.unattributed_routing or usage.routing:
        incomplete = (
            usage.missing_sessions
            or usage.incomplete_sessions
            or usage.unattributed
            or usage.unattributed_routing
            or any(m.calls_missing_usage for m in usage.models.values())
        )
        usage.status = "partial" if incomplete else "observed"
    return usage


async def read_model_usage(
    *, files: AsyncFilesClient, intake: AsyncIntakeClient, workspace: str, run_id: str, sources: Sequence[UsageSource]
) -> dict[int, TaskModelUsage]:
    """Share a bounded optional read between task pages and the bundle Job. Never invalidate scores."""
    results = {source.task_index: TaskModelUsage() for source in sources}
    limit = asyncio.Semaphore(8)

    async def read(source: UsageSource) -> None:
        async with limit:
            try:
                results[source.task_index] = await _read_task(source, files, intake, workspace, run_id)
            except Exception as exc:
                logger.info("Cannot read task %d model usage (%s)", source.task_index, type(exc).__name__)

    try:
        async with asyncio.timeout(_READ_TIMEOUT_SECONDS):
            await asyncio.gather(*(read(source) for source in sources))
    except TimeoutError:
        logger.info("Model usage read timed out, returning completed tasks")
    return results
