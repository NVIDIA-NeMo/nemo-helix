# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""An evals Job's result record, sent to the Evals job-runtime result routes for Evals to write.

Under workload token exchange a Job can't write the Entity Store (``entities.*`` is service-only), so it sends its
record's content here and Evals writes it as ``service:evals`` for the Job's submitter. The record's name, workspace
and ``job_id`` come from the route's path, never the body: a Job writes only the record named after itself.
"""

from __future__ import annotations

from abc import abstractmethod
from typing import Self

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


class AgentEvalResultReport(_ResultReport):
    """An agent-eval Job's record content: a standalone ``agent-evaluate`` Job's or a taskset task's."""

    summary: AgentEvalResultSummary | None
    #: Left out when unset, so an Evals service from before this field still accepts the record.
    gym_version: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @classmethod
    def of(cls, entity: AgentEvalResultEntity) -> Self:
        """The report of ``entity``, the record the Job built with the same helpers it always has."""
        return cls(
            target_kind=entity.target_kind,
            target_name=entity.target_name,
            target_url=entity.target_url,
            scores=entity.scores,
            bundle_ref=entity.bundle_ref,
            summary=entity.summary,
            gym_version=entity.gym_version,
        )

    def entity(self, *, name: str, workspace: str) -> AgentEvalResultEntity:
        """The record for the Job named ``name``: ``job_id`` is the name, as the Job itself always set it."""
        return AgentEvalResultEntity(
            name=name,
            workspace=workspace,
            job_id=name,
            target_kind=self.target_kind,
            target_name=self.target_name,
            target_url=self.target_url,
            scores=self.scores,
            bundle_ref=self.bundle_ref,
            summary=self.summary,
            gym_version=self.gym_version,
        )


class EvaluateResultReport(_ResultReport):
    """A row ``evaluate`` Job's record content."""

    dataset_ref: str | None
    metric_types: list[str]
    row_count: int | None = Field(ge=0)
    error_row_count: int | None = Field(ge=0)

    @classmethod
    def of(cls, entity: EvaluateResultEntity) -> Self:
        """The report of ``entity``, the record the Job built with the same helpers it always has."""
        return cls(
            target_kind=entity.target_kind,
            target_name=entity.target_name,
            target_url=entity.target_url,
            scores=entity.scores,
            bundle_ref=entity.bundle_ref,
            dataset_ref=entity.dataset_ref,
            metric_types=entity.metric_types,
            row_count=entity.row_count,
            error_row_count=entity.error_row_count,
        )

    def entity(self, *, name: str, workspace: str) -> EvaluateResultEntity:
        """The record for the Job named ``name``: ``job_id`` is the name, as the Job itself always set it."""
        return EvaluateResultEntity(
            name=name,
            workspace=workspace,
            job_id=name,
            target_kind=self.target_kind,
            target_name=self.target_name,
            target_url=self.target_url,
            scores=self.scores,
            bundle_ref=self.bundle_ref,
            dataset_ref=self.dataset_ref,
            metric_types=self.metric_types,
            row_count=self.row_count,
            error_row_count=self.error_row_count,
        )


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
