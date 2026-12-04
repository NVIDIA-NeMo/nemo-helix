# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compass plugin entity definitions — stored in the NeMo Helix entity store."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from nemo_compass_plugin.evidence import EvidenceCompatibility, TraceEvidence
from nemo_helix_plugin.entity import NemoEntity
from pydantic import Field, WithJsonSchema

InsightRating = Literal["low", "med", "high"]
# The shared OpenAPI normalizer collapses nullable anyOf unions. Express the
# nullable enum directly so generated clients match the JSON response/PATCH.
NullableInsightRating = Annotated[
    InsightRating | None,
    WithJsonSchema({"type": ["string", "null"], "enum": ["low", "med", "high", None]}),
]
NullableInsightDate = Annotated[datetime | None, WithJsonSchema({"type": ["string", "null"], "format": "date-time"})]
NullableCompassId = Annotated[str | None, WithJsonSchema({"type": ["string", "null"], "minLength": 1})]


class InsightStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    DELETED = "deleted"


class AnalysisConfigStatus(StrEnum):
    """Lifecycle state for periodic insights analysis of one agent."""

    IDLE = "idle"
    RUNNING = "running"
    ERROR = "error"


NullableResolutionText = Annotated[str | None, WithJsonSchema({"type": ["string", "null"]})]


class InsightFields(EvidenceCompatibility):
    resolved_by_evaluation: NullableResolutionText = Field(
        default=None,
        description="Workspace-local Intake evaluation name. Explicitly set it to record the current evaluation's identity.",
    )
    resolution_note: NullableResolutionText = Field(default=None, description="Optional explanation of the resolution.")


# Keep entity_type identifiers stable so existing insights, runs, and schedules remain readable.
class Insight(NemoEntity, InsightFields, entity_type="insights_insight"):
    """A persistent problem, theme, or category of issues in the agent under test."""

    resolved_by_evaluation_id: NullableResolutionText = Field(
        default=None, description="Store-assigned ID of the resolving evaluation at the time it was attached."
    )
    compass_id: NullableCompassId = Field(
        default=None,
        min_length=1,
        description="Original standalone Compass insight ID, scoped to this workspace and agent; not the platform ID.",
    )
    title: str = Field(
        description=(
            "A short, human-readable sentence naming the core issue common to "
            "the linked traces. Editable by the developer."
        ),
    )
    description: str = Field(
        description=(
            "The problem statement: specific enough to act on. Editable by the "
            "developer. A paragraph or two with detail on what exactly is going "
            "wrong, general enough to apply to many traces rather than to a "
            "single problematic instance."
        ),
    )
    agent: str = Field(
        description=(
            "Name of the registered agent this insight is about, or a local "
            "filesystem path (as a string) to the agent directory when running "
            "offline."
        ),
    )
    status: InsightStatus = Field(
        default=InsightStatus.OPEN,
        description=(
            "An insight starts as open. It can be resolved if the developer "
            "thinks the issue has been fixed. It can be deleted if the "
            "developer thinks the issue is not actually a problem or if it is "
            "not a good insight for their domain."
        ),
    )
    severity: NullableInsightRating = Field(default=None, description="Observed consequence after recovery.")
    confidence: NullableInsightRating = Field(
        default=None, description="How well codebase evidence supports the insight."
    )
    updated_date: NullableInsightDate = Field(
        default=None, description="UTC timestamp when Compass last added trace evidence."
    )
    evidence: list[TraceEvidence] = Field(
        default_factory=list,
        description="Supporting traces, with optional source URLs and relevant spans. No spans means whole-trace evidence.",
    )


class AnalysisConfig(NemoEntity, entity_type="insights_analysis_config"):
    """Per-agent opt-in state for framework-managed periodic analysis.

    The cadence is intentionally global insights configuration. The model pair
    is captured when analysis is enabled because the controller runs in the
    Platform process and cannot read the operator's local CLI configuration.
    Machine-written run state lives on :class:`AnalysisRunStatus` so the
    controller never races the running job.
    """

    agent: str = Field(description="Name of the agent this analysis config targets.")
    enabled: bool = Field(
        default=True,
        description="Whether the periodic insights controller should analyze this agent.",
    )
    default_model: str = Field(
        default="",
        description="Workspace-qualified Model Entity used for quality-critical analysis work.",
    )
    fast_model: str = Field(
        default="",
        description="Workspace-qualified Model Entity used for latency-sensitive analysis work.",
    )


class AnalysisRunStatus(NemoEntity, entity_type="insights_analysis_run_status"):
    """Machine-written run state for periodic analysis of one agent."""

    agent: str = Field(description="Name of the agent this run status targets.")
    status: AnalysisConfigStatus = Field(
        default=AnalysisConfigStatus.IDLE,
        description="Last known periodic analysis state for this agent.",
    )
    last_successful_run_at: datetime | None = Field(
        default=None,
        description=(
            "Cursor for incremental analysis. Scheduled runs only consider telemetry at or after this timestamp."
        ),
    )
    last_attempted_at: datetime | None = Field(
        default=None,
        description="When the controller or job last attempted analysis.",
    )
    last_completed_at: datetime | None = Field(
        default=None,
        description="When the last analysis attempt reached a terminal state.",
    )
    last_submitted_job: str = Field(
        default="",
        description="Most recent platform job name submitted for this agent.",
    )
    last_error: str = Field(
        default="",
        description="Most recent error or skip reason from scheduled analysis.",
    )
