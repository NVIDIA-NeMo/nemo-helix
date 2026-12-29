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

from nemo_agents_plugin.entities import (
    Agent,
    AgentComputeSpec,
    AgentDeployment,
    AgentEnvironment,
    AgentEnvironmentSpec,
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
from nemo_helix_plugin.agents.types import (
    UpdateAgentRequest as UpdateAgentRequest,
)
from nemo_helix_plugin.api.filter import ComparisonOperation, FilterOperation, LogicalOperation
from nemo_helix_plugin.api.parsed_filter import ENTITY_BASE_FIELDS
from nemo_helix_plugin.schema import NemoFilter, NemoListResponse
from pydantic import Field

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
    agent: str | None = Field(
        default=None,
        description="Filter to sessions for this agent, across all of its deployments.",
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
