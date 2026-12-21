# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""ATIF trajectory ingest for ClickHouse-backed Intake spans."""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool, ProcessPoolExecutor
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response, status
from nemo_helix_plugin.intake.span_attributes import EVAL_SESSION_ATTRIBUTE
from nhx.common.entities.client import EntityClient
from nhx.common.service.dependencies import get_entity_client
from nhx.intake.dependencies import IntakeConfigDep, IntakeServiceDep, get_atif_ingest_executor
from nhx.intake.spans.api.dependencies import DenormalizerDep, SpansServiceDep, require_workspace_access
from nhx.intake.spans.ingest.atif_domain import (
    AtifAgent,
    AtifFinalMetrics,
    AtifSchemaVersion,
    AtifStep,
    AtifTrajectory,
    validate_atif_step_ids,
    validate_atif_subagent_trajectory_ids,
    validate_atif_tool_call_references,
    validate_atif_v17_subagent_ref_resolution_keys,
)
from nhx.intake.spans.ingest.atif_mapping import AtifTrajectoryDepthError
from nhx.intake.spans.ingest.atif_offload import PreparedAtifBatch, prepare_atif_batch
from nhx.intake.spans.ingest.evaluation_context import EvaluationContext
from nhx.intake.spans.ingest.evaluation_context_validation import validate_evaluation_context
from nhx.intake.spans.ingest.metrics import record_ingest_records
from nhx.intake.spans.storage import utc_now
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, model_validator

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_workspace_access)])
API_TAG = "Ingest"
EntityClientDep = Annotated[EntityClient, Depends(get_entity_client)]


def _evaluation_context_from_extra(extra: dict[str, Any] | None) -> EvaluationContext | None:
    """Read the spec-valid evaluation identity from ``extra.evaluation_context``.

    JSON null and an object with no evaluation or test-case name are absent. They
    do not override a top-level alias and they are not promoted.
    """
    if extra is None or "evaluation_context" not in extra:
        return None
    raw = extra["evaluation_context"]
    if raw is None:
        return None
    context = EvaluationContext.model_validate(raw)
    if not context.has_values():
        return None
    return context


class AtifIngestRequest(BaseModel):
    """Span-based ATIF ingest request.

    ATIF project scoping is intentionally not accepted here; use the workspace
    route. Evaluation identity is an Intake extension: spec-valid ATIF puts it
    at ``extra.evaluation_context``. The top-level field is a compatibility alias
    for existing callers.
    """

    model_config = ConfigDict(extra="forbid")

    evaluation_context: EvaluationContext | None = Field(
        default=None,
        description=(
            "Intake extension outside ATIF. Spec-valid producers put the same object at "
            "extra.evaluation_context. Existing callers may keep sending this top-level alias."
        ),
    )
    schema_version: AtifSchemaVersion
    session_id: str | None = None
    trajectory_id: str | None = None
    agent: AtifAgent
    final_metrics: AtifFinalMetrics | None = None
    continued_trajectory_ref: str | None = None
    notes: str | None = None
    extra: dict[str, Any] | None = None
    steps: list[AtifStep] = Field(default_factory=list)
    subagent_trajectories: list[AtifTrajectory] | None = None
    _evaluation_context_from_agent: bool = PrivateAttr(default=False)

    @property
    def evaluation_context_from_agent(self) -> bool:
        """Whether the evaluation identity came only from ``agent.extra``, where the agent's exporter put it.

        The agent takes that identity from the request that invoked it and cannot check it, so ingest
        drops it, rather than the trace, when its Evaluation does not exist.
        """
        return self._evaluation_context_from_agent

    @model_validator(mode="after")
    def validate_steps(self) -> AtifIngestRequest:
        """Validate step references and embedded subagent trajectory IDs."""
        validate_atif_step_ids(self.steps)
        validate_atif_tool_call_references(self.steps)
        if self.schema_version == "ATIF-v1.7":
            validate_atif_v17_subagent_ref_resolution_keys(self.steps)
        validate_atif_subagent_trajectory_ids(self.subagent_trajectories)
        return self

    @model_validator(mode="after")
    def promote_extra_evaluation_context(self) -> AtifIngestRequest:
        """Honor ``extra.evaluation_context`` and keep it in ``extra``.

        The top-level field stays as a compatibility alias. When both carry an
        evaluation or test-case name, the normalized objects must be identical,
        including a name present on only one side. A null or empty copy on either
        side is ignored.

        NeMo Relay writes its configured ATIF ``extra`` onto ``agent.extra``, so an
        ``agent.extra.evaluation_context`` is honored too when the request states none of its own.
        The agent copies it from the request that invoked it and cannot check it, and ``agent.extra``
        is otherwise free-form, so a copy that is not a valid evaluation context or that disagrees with
        the one the request states is dropped with a warning rather than failing the trace. The agent's
        ``nemo.eval.session_id`` names the row of that copy, so it is dropped with it.
        """
        from_extra = _evaluation_context_from_extra(self.extra)
        agent_context_dropped = False
        try:
            from_agent = _evaluation_context_from_extra(self.agent.extra)
        except ValidationError:
            logger.warning("Ignoring agent.extra.evaluation_context: it is not a valid evaluation context.")
            from_agent = None
            agent_context_dropped = True
        top_level = (
            self.evaluation_context
            if self.evaluation_context is not None and self.evaluation_context.has_values()
            else None
        )
        if top_level is not None and from_extra is not None and top_level.model_dump() != from_extra.model_dump():
            raise ValueError(
                "evaluation_context "
                f"({top_level.evaluation_name!r}, {top_level.test_case_name!r}) "
                "and extra.evaluation_context "
                f"({from_extra.evaluation_name!r}, {from_extra.test_case_name!r}) must match"
            )
        stated = top_level or from_extra
        if stated is not None and from_agent is not None and stated.model_dump() != from_agent.model_dump():
            logger.warning(
                "Ignoring agent.extra.evaluation_context: it disagrees with the evaluation context the request states."
            )
            agent_context_dropped = True
        if agent_context_dropped and self.agent.extra is not None:
            self.agent.extra.pop(EVAL_SESSION_ATTRIBUTE, None)
        if stated is not None:
            self.evaluation_context = stated
        elif from_agent is not None:
            self.evaluation_context = from_agent
            self._evaluation_context_from_agent = True
        return self

    def to_trajectory(self) -> AtifTrajectory:
        """Convert this API request into the recursive ATIF domain model."""
        kwargs: dict[str, Any] = {} if self.session_id is None else {"session_id": self.session_id}
        return AtifTrajectory(
            schema_version=self.schema_version,
            trajectory_id=self.trajectory_id,
            agent=self.agent,
            steps=self.steps,
            final_metrics=self.final_metrics,
            continued_trajectory_ref=self.continued_trajectory_ref,
            notes=self.notes,
            extra=self.extra,
            subagent_trajectories=self.subagent_trajectories,
            evaluation_context=self.evaluation_context,
            **kwargs,
        )


def _submit_atif_batch(
    executor: ProcessPoolExecutor,
    workspace: str,
    trajectory: AtifTrajectory,
    ingested_at: datetime,
    max_subagent_depth: int,
) -> Future[PreparedAtifBatch]:
    try:
        return executor.submit(prepare_atif_batch, workspace, trajectory, ingested_at, max_subagent_depth)
    except BrokenProcessPool:
        raise
    except RuntimeError as error:
        # Shut down by on_shutdown after this request read the pool.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ATIF ingest is unavailable; the intake service is not running or is shutting down",
        ) from error


@router.post(
    "/v2/workspaces/{workspace}/ingest/atif",
    tags=[API_TAG],
    status_code=status.HTTP_201_CREATED,
    response_class=Response,
)
async def ingest_atif(
    workspace: str,
    body: AtifIngestRequest,
    config: IntakeConfigDep,
    service: SpansServiceDep,
    entity_client: EntityClientDep,
    denormalizer: DenormalizerDep,
    intake: IntakeServiceDep,
) -> Response:
    try:
        await validate_evaluation_context(
            workspace=workspace,
            context=body.evaluation_context,
            entity_client=entity_client,
        )
    except HTTPException as error:
        if not body.evaluation_context_from_agent:
            record_ingest_records(format="atif", outcome="rejected", reason="evaluation_context")
            raise
        session_id, reason = (
            str(value).replace("\r", "").replace("\n", "") for value in (body.session_id, error.detail)
        )
        logger.warning("Ingesting ATIF session %s without its agent's evaluation tag: %s", session_id, reason)
        body.evaluation_context = None
    if intake.atif_ingest_pending >= config.atif_ingest_max_pending:
        record_ingest_records(format="atif", outcome="rejected", reason="capacity")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ATIF ingest is at capacity; retry the request",
            headers={"Retry-After": "1"},
        )
    ingested_at = utc_now()
    trajectory = body.to_trajectory()
    # Read the pool only now: the validation await above can outlast a rebuild or shutdown.
    try:
        executor = get_atif_ingest_executor(intake)
    except HTTPException:
        record_ingest_records(format="atif", outcome="failed", reason="worker_unavailable")
        raise
    intake.atif_ingest_pending += 1
    try:
        future = _submit_atif_batch(executor, workspace, trajectory, ingested_at, config.atif_max_subagent_depth)
        prepared = await asyncio.wrap_future(future)
    except AtifTrajectoryDepthError as error:
        record_ingest_records(format="atif", outcome="rejected", reason="trajectory_validation")
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)) from error
    except BrokenProcessPool as error:
        record_ingest_records(format="atif", outcome="failed", reason="worker_failure")
        # Nothing is stored yet, so the producer's retry of this 503 lands on the rebuilt pool.
        logger.error("ATIF ingest worker died; rebuilding the pool", exc_info=error)
        intake.rebuild_atif_ingest_executor(broken=executor)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ATIF ingest worker failed; retry the request",
        ) from error
    except HTTPException:
        record_ingest_records(format="atif", outcome="failed", reason="worker_unavailable")
        raise
    except Exception:
        record_ingest_records(format="atif", outcome="failed", reason="worker_failure")
        raise
    finally:
        intake.atif_ingest_pending -= 1
    # The 201 and mark_dirty wait for both inserts. A failure between them leaves spans without
    # evaluator results; stable ids make the producer's retry converge.
    try:
        await service.ingest_prepared_batch(
            span_rows=prepared.span_rows,
            evaluator_result_rows=prepared.evaluator_result_rows,
        )
    except Exception:
        record_ingest_records(format="atif", outcome="failed", reason="storage_write")
        raise
    record_ingest_records(format="atif", outcome="accepted", reason="none")
    context = body.evaluation_context
    if denormalizer is not None and context is not None and context.evaluation_name:
        denormalizer.mark_dirty(workspace=workspace, evaluation_name=context.evaluation_name)
    return Response(status_code=status.HTTP_201_CREATED)
