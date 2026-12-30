# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Persist eval-run results as queryable entities.

Both evaluator jobs persist the *full* result bundle (rows/trials) to the job's fileset via
``ctx.results.save``. This module adds the other half the legacy service had: a concise, queryable
**result entity** (aggregated scores + traits to filter on), with ``bundle_ref`` pointing back at the
fileset bundle. The entity is the evaluator's source of truth.

The Job doesn't write the entity itself: under workload token exchange the Entity Store refuses a Job's token
(``entities.*`` is service-only). It sends the record's content to the Evals job-runtime result route, which writes
the record as ``service:evals`` for the Job's submitter (:mod:`nemo_evals.result_reports`). The write is driven
with ``run_sync``; an in-process run without an async task client simply skips it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from functools import partial
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from filesets import parse_fileset_ref
from nemo_evals.api.schemas import AgentEvalResultSummary
from nemo_evals.entities import AgentEvalResultEntity, EvaluateResultEntity
from nemo_evals.jobs.agent_spec import (
    AgentTarget,
    FabricRunnerTarget,
    GymRunnerTarget,
    HarborRunnerTarget,
    ModelTarget,
    Target,
    registered_agent_name,
)
from nemo_evals.jobs.run_outcome import row_eval_outcome
from nemo_evals.jobs.utils import run_with_isolated_async_client
from nemo_evals.result_reports import AgentEvalResultReport, EvaluateResultReport, ResultRuntimeClient
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.job_context import JobContext
from nhx_evals_sdk.agent_eval.results import AgentEvalResult, AgentEvalSummary
from nhx_evals_sdk.values import Agent, AgentBase, Model
from nhx_evals_sdk.values.multi_metric_results import BenchmarkEvaluationResult
from nhx_evals_sdk.values.results import EvaluationResult

logger = logging.getLogger(__name__)


#: The whole write, retries and backoff included: the Job holds its slot until it exits. Best effort, not a
#: wall-clock bound: a token refresh runs in a thread that the event loop waits for when it shuts down.
RECORD_TIMEOUT_SECONDS = 10.0

#: One retry, on an unavailable Evals or a transport error. Never 500 or any 4xx: the route answers a refusal once.
_RECORD_RETRY = RetryPolicy(max_retries=1, retryable_status_codes=(502, 503, 504))


#: Query-parameter keys whose values are redacted before a target URL is persisted/returned.
_SENSITIVE_QUERY_KEY = re.compile(r"token|key|secret|password|passwd|pwd|auth|credential|sig", re.IGNORECASE)


def _safe_target_url(url: object) -> str | None:
    """Render a target endpoint URL for persistence with credentials stripped.

    ``target_url`` is stored on the result entity and returned by the read APIs, so any userinfo
    (``user:pass@``) or sensitive query values (api keys/tokens) the endpoint URL carries would leak.
    Drop userinfo, redact sensitive query values, and omit the URL entirely when it has no host (i.e.
    can't be safely normalized).
    """
    if url is None:
        return None
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return None
    if not parts.hostname:
        return None
    netloc = parts.hostname if parts.port is None else f"{parts.hostname}:{parts.port}"
    query = urlencode(
        [
            (key, "REDACTED" if _SENSITIVE_QUERY_KEY.search(key) else value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
        ]
    )
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def _agent_target_fields(target: Target | None) -> tuple[str | None, str | None, str | None]:
    """(kind, name, url) flat target traits for an agent-eval target."""
    if isinstance(target, ModelTarget):
        return "model", target.model.name, _safe_target_url(target.model.url)
    if isinstance(target, AgentTarget):
        return "agent", target.agent.name, _safe_target_url(target.agent.url)
    if isinstance(target, FabricRunnerTarget):
        return "fabric", registered_agent_name(target) or target.model, None
    if isinstance(target, GymRunnerTarget):
        # A registered agent runs as the one platform component; its own name is the identity.
        return "gym", registered_agent_name(target) or target.agent, None
    if isinstance(target, HarborRunnerTarget):
        # A registered agent runs as the shared installed-Fabric import path; its own name is the identity.
        return "harbor", registered_agent_name(target) or target.agent_import_path or target.agent_name, None
    return None, None, None


def _row_target_fields(target: Model | Agent | None) -> tuple[str | None, str | None, str | None]:
    """(kind, name, url) flat target traits for a row-eval target."""
    if isinstance(target, Model):
        return "model", target.name, _safe_target_url(target.url)
    if isinstance(target, AgentBase):
        return "agent", target.name, _safe_target_url(target.url)
    return None, None, None


def _persist(
    entity: AgentEvalResultEntity | EvaluateResultEntity, *, ctx: JobContext, async_client: AsyncNemoClient | None
) -> None:
    """Ask Evals to write the Job's record. Best effort: the eval succeeded and its bundle is saved, so a failure
    is logged and the Job still returns its output. The record is created once; a repeat of the same write is a
    replay."""
    if async_client is None:
        logger.info("No async task client injected; skipping result-entity persistence.")
        return
    try:
        run_with_isolated_async_client(async_client, partial(_record_within_deadline, entity, ctx.attempt_id))
    except Exception:
        logger.exception(
            "Failed to persist result entity %r in workspace %r; the result bundle is still saved",
            entity.name,
            entity.workspace,
        )


async def _record_within_deadline(
    entity: AgentEvalResultEntity | EvaluateResultEntity, attempt_id: str | None, client: AsyncNemoClient
) -> None:
    # The client's timeout is per request, inside its retry loop: bound the whole call.
    started = time.monotonic()
    try:
        async with asyncio.timeout(RECORD_TIMEOUT_SECONDS):
            await _record(entity, attempt_id, client)
    finally:
        logger.info("Result record %r: write took %.2f s", entity.name, time.monotonic() - started)


async def _record(
    entity: AgentEvalResultEntity | EvaluateResultEntity, attempt_id: str | None, client: AsyncNemoClient
) -> None:
    _, _, path = parse_fileset_ref(entity.bundle_ref, workspace_fallback=entity.workspace)
    if attempt_id is not None and f"results/{attempt_id}/" not in f"{path}/":
        # Jobs keeps one result per Job-wide name, so a rerun's save() returned an earlier attempt's result.
        logger.warning("Result %s is from an earlier attempt of the Job; record not saved", entity.bundle_ref)
        return
    runtime = ResultRuntimeClient.from_client(client).with_retry(_RECORD_RETRY)
    if isinstance(entity, AgentEvalResultEntity):
        body = AgentEvalResultReport.of(entity)
        await runtime.record_agent_eval_result(workspace=entity.workspace, job=entity.job_id, body=body)
    else:
        await runtime.record_evaluate_result(
            workspace=entity.workspace, job=entity.job_id, body=EvaluateResultReport.of(entity)
        )


def persist_agent_eval_result(
    result: AgentEvalResult,
    *,
    target: Target | None,
    ctx: JobContext,
    bundle_ref: str,
    async_client: AsyncNemoClient | None,
) -> None:
    """Persist an ``AgentEvalJob`` run as an :class:`AgentEvalResultEntity` (aggregate scores rollup)."""
    if ctx.job_id is None:
        logger.info("No job id; skipping result-entity persistence.")
        return
    entity = agent_eval_result_entity(
        result.summary,
        name=ctx.job_id,
        workspace=ctx.workspace,
        job_id=ctx.job_id,
        target=target,
        bundle_ref=bundle_ref,
    )
    _persist(entity, ctx=ctx, async_client=async_client)


def agent_eval_result_entity(
    summary: AgentEvalSummary,
    *,
    name: str,
    workspace: str,
    job_id: str,
    target: Target | None,
    bundle_ref: str,
) -> AgentEvalResultEntity:
    """The queryable record of an agent-eval run: aggregate scores, target traits and the bundle it rolls up.

    Shared by the agent-evaluate Job and the taskset run controller, which saves a run's record
    (``name`` = run id, ``job_id`` = the bundle Job) from the merged bundle's summary.
    """
    target_kind, target_name, target_url = _agent_target_fields(target)
    return AgentEvalResultEntity(
        name=name,
        workspace=workspace,
        job_id=job_id,
        target_kind=target_kind,
        target_name=target_name,
        target_url=target_url,
        scores=summary.scores,
        bundle_ref=bundle_ref,
        summary=AgentEvalResultSummary.from_summary(summary),
        gym_version=target.gym_version if isinstance(target, GymRunnerTarget) else None,
    )


def persist_evaluate_result(
    result: EvaluationResult | BenchmarkEvaluationResult,
    *,
    target: Model | Agent | None,
    dataset_ref: str | None,
    metric_types: list[str],
    ctx: JobContext,
    bundle_ref: str,
    async_client: AsyncNemoClient | None,
) -> None:
    """Persist an ``EvaluateJob`` (row-eval) run as an :class:`EvaluateResultEntity` (aggregates)."""
    if ctx.job_id is None:
        logger.info("No job id; skipping result-entity persistence.")
        return
    target_kind, target_name, target_url = _row_target_fields(target)
    outcome = row_eval_outcome(result)
    entity = EvaluateResultEntity(
        name=ctx.job_id,
        workspace=ctx.workspace,
        job_id=ctx.job_id,
        target_kind=target_kind,
        target_name=target_name,
        target_url=target_url,
        scores=result.aggregate_scores,
        bundle_ref=bundle_ref,
        row_count=outcome.total,
        error_row_count=outcome.errored,
        dataset_ref=dataset_ref,
        metric_types=metric_types,
    )
    _persist(entity, ctx=ctx, async_client=async_client)
