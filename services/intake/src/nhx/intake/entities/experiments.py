# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Experiment and Evaluation entity definitions for the Intake service.

These are entity-store rows, distinct from ClickHouse telemetry. They hold the
durable, producer-supplied metadata that organizes telemetry into leaderboard
views. Rollups are derived from ClickHouse at read time.

The stored names match the API's: an ``Experiment`` groups many ``Evaluation``s, and each
``Evaluation`` is one run. Before the entities service's ``intake_entity_rename`` migration the
storage names were crossed: the Experiment was stored as ``ExperimentGroup``
(``__entity_type__ = "experiment_group"``) and the Evaluation as ``Experiment``
(``__entity_type__ = "experiment"``, ``parent_experiment_id``). Rows are migrated in place; the
validators below also read the legacy field names, so a row the migration missed still loads.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated, Any, ClassVar, Literal

from nhx.common.entities.client import EntityBase
from pydantic import AnyUrl, BaseModel, Field, WithJsonSchema, field_validator, model_validator


def _stringify_metadata(value: Any) -> Any:
    """Schema-on-read coercion for ``metadata``, which tightened from ``dict[str, Any]`` to
    ``dict[str, str]``. Legacy rows may hold non-string values; stringify them (JSON-encoding
    structured values) so old rows still read. Non-dict values pass through for pydantic to handle."""
    if not isinstance(value, dict):
        return value
    return {key: val if isinstance(val, str) else json.dumps(val) for key, val in value.items()}


ExperimentType = Literal["model", "agent"]
# The shared OpenAPI normalizer collapses nullable anyOf unions into a plain enum, which then
# rejects the null that untyped Experiments return and that an update uses to clear the type.
# Spell the nullable enum out so generated clients match the real responses and requests.
NullableExperimentType = Annotated[
    ExperimentType | None,
    WithJsonSchema({"type": ["string", "null"], "enum": ["model", "agent", None]}),
]
"""What an Experiment's Evaluations are of: a model or an agent. A hint for display and filtering, not a constraint."""


class ParetoConfig(BaseModel):
    """Default X/Y metrics for a group's cost-vs-accuracy Pareto view.

    Metric ids use the same vocabulary as the evaluations list sort/filter fields — ``cost_usd``,
    ``latency_ms``, ``tokens``, or ``evaluators.<name>``. Defaults to cost (x) vs latency (y): both exist for
    every group, so the chart always has something to render before anyone customizes it.
    """

    x_metric: str = Field(default="cost_usd", description="Metric plotted on the Pareto X axis.")
    y_metric: str = Field(default="latency_ms", description="Metric plotted on the Pareto Y axis.")

    @field_validator("x_metric", "y_metric")
    @classmethod
    def _validate_metric(cls, value: str) -> str:
        """Restrict axes to metrics Studio can actually plot: the fixed metrics or a dynamic
        ``evaluators.<name>``. Evaluator names are customer-specific, so only the prefix is checked."""
        if value in ("cost_usd", "latency_ms", "tokens"):
            return value
        if value.startswith("evaluators.") and value != "evaluators.":
            return value
        raise ValueError(
            f"Unsupported Pareto metric {value!r}; expected 'cost_usd', 'latency_ms', 'tokens', or 'evaluators.<name>'."
        )


class ColumnLayout(BaseModel):
    """A saved table layout for a group's evaluations list: column order and which columns are hidden.

    Column ids are Studio's and cannot be enumerated here — the table builds a column per evaluator
    and metadata key found in the rows — so ids are stored and echoed back unvalidated.

    Visibility is stored as the *hidden* ids rather than a map over every column, so a column that
    appears later (a new evaluator, a new metadata key) shows up by default.
    """

    order: list[str] = Field(
        default_factory=list,
        description=(
            "Column ids in display order. Empty means no saved order: the table falls back to its natural column order."
        ),
    )
    hidden: list[str] = Field(
        default_factory=list,
        description="Column ids hidden from the table. Any column not listed is shown.",
    )


class Experiment(EntityBase):
    """A named container of Evaluations pursuing a single optimization goal.

    An Experiment does not constrain dataset or agent identity across its Evaluations.
    """

    __entity_type__: ClassVar[str] = "experiment"

    description: str | None = Field(default=None, description="Human-readable purpose of the group.")
    insight_id: str | None = Field(
        default=None,
        description="Reference to an external insight that seeded this group, if any.",
    )
    summary: str | None = Field(default=None, description="Human- or agent-authored summary of the group's findings.")
    type: ExperimentType | None = Field(
        default=None,
        description=(
            "Whether this Experiment is for models or for agents. Used for display and filtering only, "
            "so an Experiment can still hold evaluations of the other kind. Null when not set."
        ),
    )
    metadata: dict[str, str] | None = Field(default=None, description="Free-form producer metadata for the group.")

    @field_validator("metadata", mode="before")
    @classmethod
    def _coerce_metadata(cls, value: Any) -> Any:
        return _stringify_metadata(value)

    default_sort: str = Field(
        default="-created_at",
        description=(
            "Default sort for this Experiment's evaluations list, as a `sort`-param string: a comma-separated, "
            "ordered list of fields where the first is the primary sort and the rest break ties (leading "
            "'-' on a field = descending), e.g. '-evaluators.reward.mean,cost_usd.mean'. Defaults to "
            "'-created_at'. Accepts any field the evaluations list `sort` param does. The client applies "
            "it as the list `sort` param; this endpoint does not consult it."
        ),
    )

    @field_validator("default_sort", mode="before")
    @classmethod
    def _default_sort_fallback(cls, value: Any) -> Any:
        """Upgrade legacy rows to the default. Groups persisted before this field was a non-null string
        stored ``default_sort`` as ``null`` (or, earlier, a ``SortCriterion`` list); the entity store is
        schema-on-read, so coerce anything that isn't a usable string to the default on read."""
        return value if isinstance(value, str) else "-created_at"

    pareto: ParetoConfig = Field(
        default_factory=ParetoConfig,
        description=(
            "Default X/Y metrics for this group's cost-vs-accuracy Pareto view. Defaults to cost (x) "
            "vs latency (y) so the chart always renders before it's customized."
        ),
    )

    @field_validator("pareto", mode="before")
    @classmethod
    def _pareto_fallback(cls, value: Any) -> Any:
        """Schema-on-read: groups persisted before this field stored no ``pareto`` (or ``null``);
        coerce anything that isn't a config mapping to the cost-vs-latency default."""
        return value if isinstance(value, dict | ParetoConfig) else ParetoConfig()

    column_layout: ColumnLayout | None = Field(
        default=None,
        description=(
            "Saved column order and column visibility for this group's evaluations table. Null when no "
            "layout has been saved, which is distinct from a saved layout that hides nothing: the "
            "client applies its own default hidden columns only in the null case."
        ),
    )

    is_favorite: bool = Field(
        default=False,
        description="Whether this Experiment is marked as a favorite.",
    )
    show_evaluations_over_time: bool = Field(
        default=False,
        description="Whether this Experiment should display Evaluation results over time.",
    )
    baseline_evaluation_name: str | None = Field(
        default=None,
        description="Name of this Experiment's baseline Evaluation, if one has been selected.",
    )

    is_deleted: bool = Field(
        default=False,
        description=(
            "Soft-delete flag. DELETE flips this to true and cascades to child evaluations. "
            "Deleted experiments are hidden from list/get unless `filter[is_deleted]=true` is supplied."
        ),
    )


class Evaluation(EntityBase):
    """A single agent/config run against a dataset: one row on a leaderboard.

    ``name`` is the producer-supplied, workspace-unique evaluation name.
    """

    __entity_type__: ClassVar[str] = "evaluation"

    experiment_ids: list[str] = Field(
        min_length=1,
        description=(
            "Entity ids of the Experiments this Evaluation belongs to (>=1). An Evaluation "
            "always belongs to at least one Experiment. Validated at create/update time. Deleting an "
            "Experiment removes it from this set; an Evaluation whose sole membership was that "
            "Experiment is deleted with it, while one shared with another Experiment survives there."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_legacy_fields(cls, data: Any) -> Any:
        """Schema-on-read: map legacy stored field names onto the current ones.

        - A legacy single ``experiment_group_id`` becomes ``experiment_ids``. Rows written before
          many-to-many membership stored the scalar and no ``experiment_ids``; synthesize the
          one-element list so old rows read back unchanged. When ``experiment_ids`` is already present
          it wins (a re-saved row drops the stale scalar).
        - A legacy ``parent_experiment_id`` becomes ``parent_evaluation_id``. The entities migration
          renames it in place; this covers a row it missed. The current key wins when both are present.

        Non-dict input passes through for pydantic to handle.
        """
        if not isinstance(data, dict):
            return data
        coerced = dict(data)
        if not coerced.get("experiment_ids") and coerced.get("experiment_group_id"):
            coerced["experiment_ids"] = [coerced["experiment_group_id"]]
        if "parent_experiment_id" in coerced:
            legacy_parent = coerced.pop("parent_experiment_id")
            coerced.setdefault("parent_evaluation_id", legacy_parent)
        return coerced

    dataset_name: str = Field(description="Producer-supplied dataset name.")
    dataset_version: str | None = Field(default=None, description="Producer-supplied dataset version.")
    source_link: AnyUrl | None = Field(default=None, description="Optional URL for the source of this evaluation.")

    metadata: dict[str, str] = Field(
        default_factory=dict,
        description="Free-form producer metadata (config snapshot, domain-specific attributes, etc.).",
    )

    @field_validator("metadata", mode="before")
    @classmethod
    def _coerce_metadata(cls, value: Any) -> Any:
        return _stringify_metadata(value)

    description: str | None = Field(default=None, description="Human-readable description of the evaluation.")

    parent_evaluation_id: str | None = Field(
        default=None,
        description="Entity id of the evaluation this one was derived from (e.g. a variant of a baseline), if any.",
    )
    status: str | None = Field(
        default=None,
        description="Producer-defined lifecycle status of the evaluation.",
    )
    root_cause: str | None = Field(
        default=None,
        description="Human- or agent-authored explanation of the evaluation's outcome (e.g. why it was killed).",
    )
    is_deleted: bool = Field(
        default=False,
        description=(
            "Soft-delete flag. DELETE flips this to true; on delete the entity is also renamed "
            "(`<name>-deleted-<utc-iso>`) so the original name is free for reuse. Deleted evaluations "
            "are hidden from list/get and rejected by ATIF ingest unless `filter[is_deleted]=true`."
        ),
    )

    pinned_at: datetime | None = Field(
        default=None,
        description=(
            "Timestamp at which the evaluation was pinned to the top of the list, or null if unpinned. "
            "Managed via POST/DELETE /evaluations/{name}/pin (not via the create or update body). "
            "Pin state is workspace-shared: every user with workspace access sees the same pinned set."
        ),
    )

    # System-managed denormalized name fields. These mirror the distinct name sets that the ClickHouse
    # rollup already derives from this evaluation's sessions; a background refresher writes them here
    # (see nhx.intake.experiments.denormalizer) so the workspace-wide Evaluations list can filter by
    # agent/model name against the entity store ($contains) instead of scanning the session table. Not
    # accepted on the create/update body (the request schemas omit them); default empty until refreshed.
    # Unlike computed rollups, these are raw observed strings with no formula, so they never need a
    # backfill/recompute when aggregation logic changes — only when a new name is ingested.
    agent_names: list[str] = Field(
        default_factory=list,
        description="System-managed: distinct agent names observed across this evaluation's ingested sessions.",
    )
    agent_versions: list[str] = Field(
        default_factory=list,
        description="System-managed: distinct agent versions observed across this evaluation's ingested sessions.",
    )
    model_names: list[str] = Field(
        default_factory=list,
        description="System-managed: distinct model names observed across this evaluation's ingested sessions.",
    )
