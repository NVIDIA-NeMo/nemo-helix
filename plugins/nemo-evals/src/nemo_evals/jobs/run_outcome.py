# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Decide whether an evaluation run produced a usable result, and report the counts to the job.

Both evaluator jobs tolerate per-unit failures (``ignore_request_failure``, failed metric scores) so
one bad row cannot abort a run. The cost is that a run where *nothing* scored still ends with every
artifact written. :class:`RunOutcome` is the rollup that tells the two apart: it is written to the
job's status details under :data:`STATUS_DETAILS_KEY` and decides the job's final status.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import threading
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Literal

from nemo_evals.api.schemas import TaskResultScores
from nemo_evals.jobs.utils import run_with_isolated_async_client
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nhx_evals_sdk.agent_eval.results import AgentEvalResult
from nhx_evals_sdk.agent_eval.scores import AgentEvalScoreStatus
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrialStatus
from nhx_evals_sdk.values.multi_metric_results import BenchmarkEvaluationResult
from nhx_evals_sdk.values.protocol import MetricOutput
from nhx_evals_sdk.values.results import EvaluationResult, row_status
from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger(__name__)

#: Key under which the outcome is merged into the job's ``status_details``.
STATUS_DETAILS_KEY = "evaluation"
PUBLISH_TIMEOUT_SEC = 15.0
"""How long a progress report is waited for; a slower one keeps going in the background."""
PUBLICATION_STATUS_KEY = "publication"
"""Where an agent evaluation that publishes to Intake records the publish outcome in its status details."""
TASK_RESULT_STATUS_KEY = "agent_eval_result"
"""Where a taskset task's Job reports its scores in its status details; the run controller stores them on the task."""
MAX_TASK_SCORES_BYTES = 256 * 1024
"""Largest stored form of a task's scores: they are stored on the run's member, which is listed every controller cycle.

About 570 range scores with every statistic, far above a task's realistic count; it bounds a bad report, which any
``jobs:write`` caller can post.
"""


class RunOutcome(BaseModel):
    """Did the run score anything? Counts over its units (agent-eval trials or row-eval rows)."""

    model_config = ConfigDict(extra="forbid")

    unit: Literal["trials", "rows"] = Field(description="What ``total``, ``errored`` and ``scored`` count.")
    total: int = Field(ge=0, description="Units the run produced.")
    errored: int = Field(ge=0, description="Units that reported an error while being produced or scored.")
    scored: int = Field(ge=0, description="Units with at least one usable (non-failed, non-NaN) metric value.")

    @property
    def failed(self) -> bool:
        """True when the run produced units but none of them scored."""
        return self.total > 0 and self.scored == 0

    @property
    def message(self) -> str:
        if self.failed:
            return (
                f"No usable scores across {self.total} {self.unit} ({self.errored} reported errors). "
                "See the job logs for the underlying request or metric failures."
            )
        return f"{self.scored} of {self.total} {self.unit} scored; {self.errored} reported errors."

    def details(self) -> dict[str, object]:
        return {**self.model_dump(), "failed": self.failed, "message": self.message}

    def status_details(self) -> dict[str, object]:
        return {STATUS_DETAILS_KEY: self.details()}


def agent_eval_outcome(result: AgentEvalResult) -> RunOutcome:
    """Trials count as errored when they failed to produce or carry a producer error."""
    errored = sum(
        1 for trial in result.trials if trial.status is AgentEvalTrialStatus.FAILED or trial.error is not None
    )
    # Trial ids may repeat (Gym derives them from a rollout index), and a score names only the id,
    # so a usable score cannot be pinned to one duplicate. Cap scored trials per id at the number of
    # usable scores for that id: exact for one metric per trial, never above the trial count otherwise.
    usable_scores_by_id: Counter[str] = Counter(
        score.trial_id
        for score in result.scores
        if score.status is not AgentEvalScoreStatus.FAILED and _has_usable_value(score.outputs)
    )
    trials_by_id = Counter(trial.id for trial in result.trials)
    scored = sum(min(count, usable_scores_by_id[trial_id]) for trial_id, count in trials_by_id.items())
    return RunOutcome(unit="trials", total=len(result.trials), errored=errored, scored=scored)


def row_eval_outcome(result: EvaluationResult | BenchmarkEvaluationResult) -> RunOutcome:
    """Rows count as errored when inference or any metric recorded an error for them."""
    rows = result.row_scores
    errored = sum(1 for row in rows if row_status(row) == "error" or "inference_error" in row.sample)
    scored = sum(1 for row in rows if any(_has_usable_value(outputs) for outputs in row.metrics.values()))
    return RunOutcome(unit="rows", total=len(rows), errored=errored, scored=scored)


def _has_usable_value(outputs: Iterable[MetricOutput]) -> bool:
    for output in outputs:
        value = output.value
        if value is None or (isinstance(value, float) and math.isnan(value)):
            continue
        return True
    return False


def reportable_scores(scores: TaskResultScores) -> TaskResultScores | None:
    """``scores`` as a task's member will store them; None when over :data:`MAX_TASK_SCORES_BYTES` or not readable.

    Measures UTF-8 bytes of the stored form, every field included, then validates that form: serializing can turn
    a value into one that doesn't read back (a ``"nan"`` scalar coerced to a float is written as ``null``).
    """
    stored = scores.model_dump_json().encode()
    if len(stored) > MAX_TASK_SCORES_BYTES:
        return None
    try:
        return TaskResultScores.model_validate_json(stored)
    except ValidationError:
        return None


def report_run_outcome(
    outcome: RunOutcome,
    *,
    ctx: JobContext,
    async_client: AsyncNemoClient | None,
    extra: dict[str, object] | None = None,
) -> None:
    """Merge the outcome, and ``extra`` in the same update, into the platform job's status details.

    Best-effort; local runs skip it.
    """
    report_status_details({**outcome.status_details(), **(extra or {})}, ctx=ctx, async_client=async_client)


def report_status_details(details: dict[str, object], *, ctx: JobContext, async_client: AsyncNemoClient | None) -> None:
    """Merge ``details`` into the platform job's status details. Best-effort; local runs skip it."""
    if ctx.job_id is None or async_client is None:
        return
    job_id = ctx.job_id
    attempt_id = ctx.attempt_id
    if attempt_id is None:
        logger.warning("Cannot report the evaluation outcome for job %r without an attempt ID", job_id)
        return

    async def _update(client: AsyncNemoClient) -> None:
        jobs = AsyncJobsClient.from_client(client)
        await jobs.update_attempt_status_details(
            job_id,
            attempt_id,
            workspace=ctx.workspace,
            body=details,
        )

    try:
        run_with_isolated_async_client(async_client, _update)
    except Exception:
        logger.warning("Failed to report status details %s for job %r", sorted(details), job_id, exc_info=True)


def status_details_writer(
    ctx: JobContext, async_client: AsyncNemoClient | None
) -> Callable[[dict[str, Any]], Awaitable[None]]:
    """Writes snapshots of the job's progress to its status details, in order, keeping only the newest pending one.

    Each snapshot replaces the one before under the same keys, so a snapshot still pending when a newer one
    arrives is dropped: one worker writes the newest pending snapshot until none is left, so at most one write
    is in flight and one snapshot waits, however slow the writes are. ``publish`` returns once the write that
    carried its snapshot, or a newer one, is done, even while later snapshots keep arriving. The worker is a
    daemon thread: progress is not worth holding the job's process open at exit, and the job's outcome is
    written separately.
    """
    lock = threading.Lock()
    pending: dict[str, Any] | None = None
    waiting: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []
    running = False

    def resolve(loop: asyncio.AbstractEventLoop, written: asyncio.Future[None]) -> None:
        with contextlib.suppress(RuntimeError):  # the loop closed while the write ran
            loop.call_soon_threadsafe(lambda: written.done() or written.set_result(None))

    def drain() -> None:
        nonlocal pending, waiting, running
        try:
            while True:
                with lock:
                    details, pending = pending, None
                    carried, waiting = waiting, []
                    if details is None:
                        running = False
                        return
                try:
                    report_status_details(details, ctx=ctx, async_client=async_client)
                finally:
                    for loop, written in carried:
                        resolve(loop, written)
        except BaseException:
            with lock:
                running = False
            raise

    async def publish(details: dict[str, Any]) -> None:
        nonlocal pending, running
        loop = asyncio.get_running_loop()
        written = loop.create_future()
        with lock:
            pending = details
            waiting.append((loop, written))
            start, running = not running, True
        if start:
            threading.Thread(target=drain, name="status-details", daemon=True).start()
        # When the caller stops waiting, only the wait stops: the snapshot is still written.
        await written

    return publish


async def publish_best_effort(
    publish: Callable[[dict[str, Any]], Awaitable[None]], details: dict[str, Any], *, timeout: float
) -> None:
    """Publish ``details``, logging rather than raising when the write fails or outlasts ``timeout``."""
    try:
        async with asyncio.timeout(timeout):
            await publish(details)
    except TimeoutError:
        logger.warning("Reporting progress took over %ss; continuing", timeout)
    except Exception:
        logger.warning("Could not report progress", exc_info=True)


__all__ = [
    "MAX_TASK_SCORES_BYTES",
    "PUBLICATION_STATUS_KEY",
    "PUBLISH_TIMEOUT_SEC",
    "STATUS_DETAILS_KEY",
    "TASK_RESULT_STATUS_KEY",
    "RunOutcome",
    "agent_eval_outcome",
    "publish_best_effort",
    "report_run_outcome",
    "report_status_details",
    "reportable_scores",
    "row_eval_outcome",
    "status_details_writer",
]
