# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shared anonymous telemetry event models for NeMo Helix clients.

Field names and aliases follow the shared NeMo telemetry schema
(aire/microservices/nemo-telemetry, schemas/anonymous_events.json, v1.12).
"""

from __future__ import annotations

import os
from enum import Enum
from typing import ClassVar, Literal
from uuid import uuid4

from pydantic import UUID4, BaseModel, ConfigDict, Field

_CI_ENV_VARS = (
    "CI",
    "GITLAB_CI",
    "GITHUB_ACTIONS",
    "BUILDKITE",
    "CIRCLECI",
    "JENKINS_URL",
    "TEAMCITY_VERSION",
    "TF_BUILD",
    "TRAVIS",
)
_FALSEY = ("", "0", "false", "no", "off")


def is_ci_environment() -> bool:
    return any(os.getenv(v, "").lower() not in _FALSEY for v in _CI_ENV_VARS)


class TaskStatusEnum(str, Enum):
    COMPLETED = "completed"
    ERROR = "error"
    CANCELED = "canceled"
    UNDEFINED = "undefined"


class DeploymentTypeEnum(str, Enum):
    CLI = "cli"
    SDK = "sdk"
    NVIDIA_INTERNAL = "nvidia-internal"
    UNDEFINED = "undefined"


def _deployment_type() -> DeploymentTypeEnum:
    raw = os.getenv("NEMO_DEPLOYMENT_TYPE", "cli").lower()
    try:
        return DeploymentTypeEnum(raw)
    except ValueError:
        return DeploymentTypeEnum.UNDEFINED


InvocationOrigin = Literal["human", "agent", "unknown"]
ToolCategory = Literal[
    "agents",
    "agent-optimization",
    "anonymizer",
    "garak",
    "post-training",
    "data-designer",
    "evals",
    "guardrails",
    "inference",
    "safe-synthesizer",
    "other",
    "unknown",
]


def invocation_origin() -> InvocationOrigin:
    """Read an explicit caller declaration, never infer identity from the environment."""
    value = os.getenv("NEMO_INVOCATION_ORIGIN", "").strip().lower()
    if value == "human":
        return "human"
    if value == "agent":
        return "agent"
    return "unknown"


# Exact operation labels only. Administrative commands are not workload use.
_CLI_TOOL_CATEGORIES: dict[str, ToolCategory] = {
    "chat": "inference",
    "guardrail check": "guardrails",
    "data-designer create": "data-designer",
    "data-designer retrieval-generate": "data-designer",
    "safe-synthesizer generate": "safe-synthesizer",
    "anonymizer run": "anonymizer",
    "agents optimize run-strategy": "agent-optimization",
}


def command_tool_category(command: str) -> ToolCategory:
    return _CLI_TOOL_CATEGORIES.get(command, "unknown")


# Recognized job sources/plugin references, not arbitrary plugin or customer names.
_JOB_TOOL_CATEGORIES: dict[str, ToolCategory] = {
    "agent": "agents",
    "agents": "agents",
    "agents-plugin-execute": "agents",
    "agents-plugin-package": "agents",
    "agent-hardener": "other",
    "anonymizer": "anonymizer",
    "anonymizer-plugin": "anonymizer",
    "audit": "garak",
    "auditor": "garak",
    "builder": "other",
    "garak": "garak",
    "customization": "post-training",
    "post-training": "post-training",
    "data-designer": "data-designer",
    "evaluation": "evals",
    "evaluator": "evals",
    "evals": "evals",
    "guardrails": "guardrails",
    "safe-synthesizer": "safe-synthesizer",
    "agent-optimization": "agent-optimization",
    "agent-optimization-plugin-run-strategy": "agent-optimization",
    "user-sim": "other",
}


# Hugging Face organizations that publish base models. A repo name is sent only under one of these.
# This checks the publisher only. The post-training task also requires that the Hub reported the repo
# as public before it passes a name on. Add a publisher here to have its models named.
PUBLIC_MODEL_PUBLISHERS = frozenset(
    {
        "apple",
        "baai",
        "bigcode",
        "codellama",
        "deepseek-ai",
        "facebook",
        "google",
        "google-bert",
        "huggingfacetb",
        "ibm-granite",
        "intfloat",
        "meta-llama",
        "microsoft",
        "mistralai",
        "nvidia",
        "openai",
        "qwen",
        "sentence-transformers",
        "tiiuae",
        "unsloth",
    }
)


def job_tool_category(source: str, plugins: list[str]) -> ToolCategory:
    # Plugins name each job collection "<plugin>.<job>"; the category belongs to the plugin.
    labels = [label.split(".", 1)[0] for label in [source, *plugins]]
    categories = {_JOB_TOOL_CATEGORIES[label] for label in labels if label in _JOB_TOOL_CATEGORIES}
    # Do not arbitrarily attribute a composite workload to one of its tools.
    return next(iter(categories)) if len(categories) == 1 else "unknown"


class HelixTelemetryEvent(BaseModel):
    """Base for all platform events. extra="forbid" is a privacy guard."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    _event_name: ClassVar[str] = "undefined"
    _schema_version: ClassVar[str] = "1.12"

    # Construct once per event. Handler retries retain the same event object/ID.
    event_id: UUID4 = Field(default_factory=uuid4, serialization_alias="eventId")
    nemo_source: str = Field(default="platform", serialization_alias="nemoSource")
    task_status: TaskStatusEnum = Field(serialization_alias="taskStatus")
    deployment_type: DeploymentTypeEnum = Field(default_factory=_deployment_type, serialization_alias="deploymentType")
    is_ci: bool = Field(default_factory=is_ci_environment, serialization_alias="isCi")


class OnboardingStepEvent(HelixTelemetryEvent):
    _event_name: ClassVar[str] = "onboarding_step"

    step: str
    onboarding_attempt_id: UUID4 | None = Field(default=None, serialization_alias="onboardingAttemptId")
    provider_type: str = Field(default="undefined", serialization_alias="providerType")
    models_discovered_bucket: str = Field(default="undefined", serialization_alias="modelsDiscoveredBucket")
    skills_target: str = Field(default="undefined", serialization_alias="skillsTarget")
    agent_deployed: bool = Field(default=False, serialization_alias="agentDeployed")


class CommandInvokedEvent(HelixTelemetryEvent):
    _event_name: ClassVar[str] = "command_invoked"

    command: str
    duration_sec: float = Field(serialization_alias="durationSec")
    agent_mode: bool = Field(default=False, serialization_alias="agentMode")
    invocation_origin: InvocationOrigin = Field(default="unknown", serialization_alias="invocationOrigin")
    tool_category: ToolCategory = Field(default="unknown", serialization_alias="toolCategory")


class JobRunEvent(HelixTelemetryEvent):
    _event_name: ClassVar[str] = "job_run"

    job_type: str = Field(serialization_alias="jobType")
    tool_category: ToolCategory = Field(default="unknown", serialization_alias="toolCategory")
    token_counts_source: Literal["job-summary", "unknown"] = Field(
        default="unknown", serialization_alias="tokenCountsSource"
    )
    duration_sec: float = Field(default=-1.0, serialization_alias="durationSec")
    plugins: list[str] = Field(default_factory=list)
    model: str = "undefined"
    input_tokens: int = Field(default=-1, serialization_alias="inputTokens")
    output_tokens: int = Field(default=-1, serialization_alias="outputTokens")
