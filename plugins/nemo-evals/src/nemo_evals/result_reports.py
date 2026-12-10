# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""An evals Job's result record, sent to the Evals job-runtime result routes for Evals to write.

Under workload token exchange a Job can't write the Entity Store (``entities.*`` is service-only), so it sends its
record's content here and Evals writes it as ``service:evals`` for the Job's submitter. The record's name, workspace
and ``job_id`` come from the route's path, never the body: a Job writes only the record named after itself.
"""

from __future__ import annotations

from abc import abstractmethod
from typing import Any, Self

from nemo_evals.api.schemas import AgentEvalResultSummary
from nemo_evals.entities import AgentEvalResultEntity, EvaluateResultEntity
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.endpoint import put
from nemo_helix_plugin.client.method import method
from nhx_evals_sdk.values.results import AggregatedMetricResult
from pydantic import BaseModel, ConfigDict, Field

JOB_AGENT_EVAL_RESULT_PATH = "/job-runtime/jobs/{job}/agent-eval-result"
JOB_EVALUATE_RESULT_PATH = "/job-runtime/jobs/{job}/evaluate-result"
_PREFIX = "/apis/evals/v2/workspaces/{workspace}"


class _ResultReport(BaseModel):
    """The content of a Job's result record: every field but its name, workspace and ``job_id``."""

    model_config = ConfigDict(extra="forbid")

    target_kind: str | None
    target_name: str | None
    target_url: str | None
    scores: AggregatedMetricResult
    bundle_ref: str = Field(min_length=1)

    @classmethod
    def of(cls, entity: AgentEvalResultEntity | EvaluateResultEntity) -> Self:
        """The report of ``entity``, the record the Job built with the same helpers it always has."""
        return cls(**{field: getattr(entity, field) for field in cls.model_fields})

    def _entity_fields(self, *, name: str, workspace: str) -> dict[str, Any]:
        content = {field: getattr(self, field) for field in type(self).model_fields}
        return {**content, "name": name, "workspace": workspace, "job_id": name}


class AgentEvalResultReport(_ResultReport):
    """An agent-eval Job's record content: a standalone ``agent-evaluate`` Job's or a taskset task's."""

    summary: AgentEvalResultSummary | None

    def entity(self, *, name: str, workspace: str) -> AgentEvalResultEntity:
        """The record for the Job named ``name``: ``job_id`` is the name, as the Job itself always set it."""
        return AgentEvalResultEntity(**self._entity_fields(name=name, workspace=workspace))


class EvaluateResultReport(_ResultReport):
    """A row ``evaluate`` Job's record content."""

    dataset_ref: str | None
    metric_types: list[str]
    row_count: int | None = Field(ge=0)
    error_row_count: int | None = Field(ge=0)

    def entity(self, *, name: str, workspace: str) -> EvaluateResultEntity:
        """The record for the Job named ``name``: ``job_id`` is the name, as the Job itself always set it."""
        return EvaluateResultEntity(**self._entity_fields(name=name, workspace=workspace))


@put(_PREFIX + JOB_AGENT_EVAL_RESULT_PATH)
@abstractmethod
def _record_agent_eval_result(*, workspace: str, job: str, body: AgentEvalResultReport) -> AgentEvalResultEntity: ...


@put(_PREFIX + JOB_EVALUATE_RESULT_PATH)
@abstractmethod
def _record_evaluate_result(*, workspace: str, job: str, body: EvaluateResultReport) -> EvaluateResultEntity: ...


class ResultRuntimeClient(AsyncNemoClient):
    """The Job's client for the result routes."""

    record_agent_eval_result = method(_record_agent_eval_result)
    record_evaluate_result = method(_record_evaluate_result)


def report_of(entity: AgentEvalResultEntity | EvaluateResultEntity) -> AgentEvalResultReport | EvaluateResultReport:
    """The report a Job sends for ``entity``."""
    if isinstance(entity, AgentEvalResultEntity):
        return AgentEvalResultReport.of(entity)
    return EvaluateResultReport.of(entity)
