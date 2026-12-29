# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Agent plugin API schema definitions — request bodies and filters.

This module contains only API-layer Pydantic models.  Entity definitions
(classes stored in the entity store) live in :mod:`nemo_agents_plugin.entities`.

Entity objects (subclasses of :class:`~nemo_helix_plugin.entity.NemoEntity`) are
returned directly from route handlers as the API response — no separate
response model is needed.  Use ``NemoListResponse[Agent]`` /
``NemoListResponse[AgentDeployment]`` for list endpoints.

Naming conventions:
- ``CreateXRequest`` / ``UpdateXRequest`` — plain :class:`~pydantic.BaseModel`
  for request bodies.
- ``XFilter`` — extends :class:`~nemo_helix_plugin.schema.NemoFilter` to inherit
  ``extra="forbid"``.
"""

from __future__ import annotations

from datetime import UTC, datetime

from nemo_agents_plugin.entities import (
    Agent,
    AgentComputeSpec,
    AgentDeployment,
    AgentEnvironment,
    AgentEnvironmentSpec,
    AgentSchedule,
    AgentSession,
    DeploymentStatus,
    SessionStatus,
    Skill,
)
from nemo_helix_plugin.agents.types import (
    CreateComputeSpecRequest as CreateComputeSpecRequest,
)
from nemo_helix_plugin.agents.types import (
    CreateDeploymentRequest as CreateDeploymentRequest,
)
from nemo_helix_plugin.agents.types import (
    CreateEnvironmentRequest as CreateEnvironmentRequest,
)
from nemo_helix_plugin.agents.types import (
    CreateEnvironmentSpecRequest as CreateEnvironmentSpecRequest,
)
from nemo_helix_plugin.agents.types import (
    CreateScheduleRequest as CreateScheduleRequest,
)
from nemo_helix_plugin.agents.types import (
    CreateSessionRequest as CreateSessionRequest,
)
from nemo_helix_plugin.agents.types import (
    CreateSkillRequest as CreateSkillRequest,
)
from nemo_helix_plugin.agents.types import (
    DeploymentModeAvailability as DeploymentModeAvailability,
)
from nemo_helix_plugin.agents.types import (
    DeploymentModeList as DeploymentModeList,
)
from nemo_helix_plugin.agents.types import (
    RegisterAgentRequest as RegisterAgentRequest,
)
from nemo_helix_plugin.api.filter import ComparisonOperation, FilterOperation, FilterOperator, LogicalOperation
from nemo_helix_plugin.api.parsed_filter import ENTITY_BASE_FIELDS
from nemo_helix_plugin.schema import DatetimeFilter, NemoFilter, NemoListResponse, StringFilter
from pydantic import Field, TypeAdapter

# ---------------------------------------------------------------------------
# Filters — extend NemoFilter so extra fields are rejected (extra="forbid")
# ---------------------------------------------------------------------------


_LABELS_FIELD = "labels"
_PLUGIN_MANAGED_AGENT_FIELD = "plugin_managed_agent"
# Fields filtered by sub-path (``labels.<key>``, ``plugin_managed_agent.type``).
_NAMESPACE_FIELDS = (_LABELS_FIELD, _PLUGIN_MANAGED_AGENT_FIELD)


# Implements the hooks ``make_filter_dep`` looks for, so declared fields are
# rewritten to their ``data.*`` entity-store paths and ``labels.<key>`` and
# ``plugin_managed_agent.type`` are accepted as namespace sub-paths.
class AgentFilter(NemoFilter):
    """Query filter for ``GET /v2/workspaces/{workspace}/agents``."""

    config_format: str | None = Field(
        default=None,
        description="Filter to agents with this config format.",
    )
    labels: dict[str, str] | None = Field(
        default=None,
        description="Filter on a label, e.g. `filter[labels.team]=support`.",
    )
    plugin_managed_agent: dict[str, str] | None = Field(
        default=None,
        description="Filter on the plugin-managed agent type ID, e.g. `filter[plugin_managed_agent.type]=<type>`.",
    )

    @classmethod
    def _get_entity_field_map(cls) -> dict[str, str]:
        return {name: f"data.{name}" for name in cls.model_fields if name not in ENTITY_BASE_FIELDS}

    @classmethod
    def _get_entity_namespace_map(cls) -> dict[str, str]:
        return {field: f"data.{field}" for field in _NAMESPACE_FIELDS}

    @classmethod
    def translate_operation(cls, operation: FilterOperation) -> FilterOperation:
        field_map = cls._get_entity_field_map()

        def _walk(op: FilterOperation) -> FilterOperation:
            if isinstance(op, ComparisonOperation):
                if op.field.split(".", 1)[0] in _NAMESPACE_FIELDS and "." in op.field:
                    return op.model_copy(update={"field": f"data.{op.field}"})
                mapped = field_map.get(op.field)
                return op if mapped is None else op.model_copy(update={"field": mapped})
            if isinstance(op, LogicalOperation):
                return op.model_copy(update={"operations": [_walk(child) for child in op.operations]})
            return op

        return _walk(operation)


class DeploymentFilter(NemoFilter):
    """Query filter for ``GET /v2/workspaces/{workspace}/deployments``."""

    agent: str | None = Field(
        default=None,
        description="Filter to deployments for this agent name.",
    )
    status: DeploymentStatus | None = Field(
        default=None,
        description="Filter to deployments in this lifecycle status.",
    )


class SessionFilter(NemoFilter):
    """Query filter for ``GET /v2/workspaces/{workspace}/sessions``."""

    deployment_id: str | None = Field(
        default=None,
        description="Filter to sessions for this deployment ID.",
    )
    status: SessionStatus | None = Field(
        default=None,
        description="Filter to sessions in this lifecycle status.",
    )


class EnvironmentFilter(NemoFilter):
    """Query filter for ``GET /v2/workspaces/{workspace}/environments``."""


class EnvironmentSpecFilter(NemoFilter):
    """Query filter for ``GET /v2/workspaces/{workspace}/environment-specs``."""


class ComputeSpecFilter(NemoFilter):
    """Query filter for ``GET /v2/workspaces/{workspace}/compute-specs``."""


class SkillFilter(NemoFilter):
    """Query filter for ``GET /v2/workspaces/{workspace}/skills``."""


_BOOL = TypeAdapter(bool)
_DATETIME = TypeAdapter(datetime)


def _stored_datetime_operand(operator: FilterOperator, value: object) -> object:
    """Convert a datetime operand to the text form schedules store, so that text order is time order.

    Stored times end in ``Z`` with an optional fraction. Range bounds are whole seconds: one without
    the ``Z`` sorts before every time in its second, and one with it sorts after.
    """
    if value is None:
        return None
    if isinstance(value, list):
        return [_stored_datetime_operand(operator, item) for item in value]
    parsed = _DATETIME.validate_python(value)
    utc = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    if operator in (FilterOperator.GTE, FilterOperator.LT):
        return f"{utc:%Y-%m-%dT%H:%M:%S}"
    if operator in (FilterOperator.LTE, FilterOperator.GT):
        return f"{utc:%Y-%m-%dT%H:%M:%SZ}"
    return _DATETIME.dump_python(utc, mode="json")


class ScheduleFilter(NemoFilter):
    """Query filter for ``GET /v2/workspaces/{workspace}/schedules``."""

    name: str | StringFilter | None = Field(
        default=None,
        description="Filter by schedule name. Use `$like` to match part of it.",
    )
    agent: str | StringFilter | None = Field(
        default=None,
        description="Filter to schedules that run this agent, as `workspace/name`. Use `$like` to match part of it.",
    )
    paused: bool | None = Field(
        default=None,
        description="Filter to paused schedules, or to active ones with `false`.",
    )
    created_at: DatetimeFilter | None = Field(default=None, description="Filter by creation time.")
    next_run_at: DatetimeFilter | None = Field(
        default=None,
        description="Filter by next run time. A paused schedule keeps its old one, so add `paused=false` to skip those.",
    )
    last_run_at: DatetimeFilter | None = Field(
        default=None,
        description="Filter by the time the latest scheduled job was submitted.",
    )

    @classmethod
    def _get_entity_field_map(cls) -> dict[str, str]:
        return {name: f"data.{name}" for name in cls.model_fields if name not in ENTITY_BASE_FIELDS}

    @classmethod
    def translate_operation(cls, operation: FilterOperation) -> FilterOperation:
        if isinstance(operation, LogicalOperation):
            return operation.model_copy(
                update={"operations": [cls.translate_operation(child) for child in operation.operations]}
            )
        if not isinstance(operation, ComparisonOperation):
            return operation
        value = operation.value
        if operation.field == "paused" and operation.operator == FilterOperator.EQ:
            value = _BOOL.validate_python(value)
        elif operation.field in ("next_run_at", "last_run_at"):
            value = _stored_datetime_operand(operation.operator, value)
        field = cls._get_entity_field_map().get(operation.field, operation.field)
        return operation.model_copy(update={"field": field, "value": value})


# ---------------------------------------------------------------------------
# List response type aliases
# ---------------------------------------------------------------------------

AgentPage = NemoListResponse[Agent]
DeploymentPage = NemoListResponse[AgentDeployment]
SessionPage = NemoListResponse[AgentSession]
EnvironmentPage = NemoListResponse[AgentEnvironment]
EnvironmentSpecPage = NemoListResponse[AgentEnvironmentSpec]
ComputeSpecPage = NemoListResponse[AgentComputeSpec]
SkillPage = NemoListResponse[Skill]
SchedulePage = NemoListResponse[AgentSchedule]
