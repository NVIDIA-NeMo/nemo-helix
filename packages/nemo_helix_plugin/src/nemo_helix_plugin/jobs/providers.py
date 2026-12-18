# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Execution provider and container spec types for the Jobs service.

These types describe *how* a job step runs (which executor, what container,
what resources).  They are part of the request body for job creation
(``CreateHelixJobRequest.platform_spec``) and are pure pydantic — no
server, docker, or kubernetes runtime dependencies.

This module is the single source of truth for the executor tree.  The Jobs
service (``nhx.core.jobs.app.providers``) re-exports from here so both the
server and the typed HTTP client share one definition.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal, Self, Union

from nemo_helix_plugin.jobs._mapping_access import JobSpecModel
from pydantic import ConfigDict, Field, field_validator, model_validator

# SHM: megabyte/gigabyte scale only — Mi, Gi (binary) or M, G (decimal SI).
# Ki / Ti / Pi / Ei and other suffixes are not accepted for /dev/shm.
_SHM_QUANTITY_RE = re.compile(r"^([+-]?(?:\d+|\d*\.\d+)(?:[eE][+-]?\d+)?)(Mi|Gi|M|G)$")


class ContainerSpec(JobSpecModel):
    """
    Specification for a container configuration.

    Defines the container image and related configuration for job execution.
    """

    image: str | None = Field(default=None, min_length=1)
    """The container image to use for execution. When omitted, resolved from the execution profile's default_task_image or the platform CPU tasks image."""

    entrypoint: list[str] = Field(default_factory=list)
    """The entrypoint for the container as a list of strings (e.g., ['python', 'script.py']). This overrides a container's default entrypoint (e.g. ENTRYPOINT in Docker) if provided."""

    command: list[str] = Field(default_factory=list)
    """The command to execute as a list of strings (e.g., ['python', 'script.py']). This overrides a container's default commands (e.g. CMD in Docker) if provided."""


class ComputeResourceSpec(JobSpecModel):
    """Resource specification."""

    model_config = ConfigDict(validate_assignment=True, populate_by_name=True, serialize_by_alias=True)

    cpu: str | None = Field(default=None, description="CPU specification (e.g., '250m', '1', '2.5').")
    memory: str | None = Field(default=None, description="Memory specification (e.g., '128Mi', '1Gi', '512M').")
    ephemeral_storage: str | None = Field(
        default=None, alias="ephemeral-storage", description="Ephemeral storage specification (e.g., '10Gi')."
    )


class ComputeResources(JobSpecModel):
    """Resource requirements matching k8s ResourceRequirements format."""

    requests: ComputeResourceSpec = Field(
        default_factory=ComputeResourceSpec, description="Minimum resources requested for the container."
    )

    limits: ComputeResourceSpec = Field(
        default_factory=ComputeResourceSpec, description="Maximum resources the container can use."
    )

    num_nodes: int = Field(default=1, ge=1, description="Number of nodes to use.")

    num_gpus: int | None = Field(default=None, description="Step requesting number of GPUs.")

    shm_size: str | None = Field(
        default=None,
        description="Shared memory (/dev/shm) size as a Kubernetes quantity (e.g. '1Gi', '4Gi'). "
        "Used for GPU and distributed-GPU job executors. When both the step and the execution "
        "profile set shm_size, the larger value is used. When neither is set, the size is 8Gi per allocated GPU.",
    )

    @field_validator("shm_size")
    @classmethod
    def validate_shm_size_quantity(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not s:
            raise ValueError("shm_size cannot be empty or whitespace-only")
        if not _SHM_QUANTITY_RE.fullmatch(s):
            raise ValueError(
                "shm_size must use a megabyte/gigabyte-scale suffix: Mi, Gi, M, or G (e.g. '1Gi', '512Mi', '2G')."
            )
        return s


def _reject_step_ephemeral_storage(resources: ComputeResources) -> ComputeResources:
    """No backend applies a step's ephemeral storage; it belongs on the execution profile."""
    if resources.requests.ephemeral_storage is not None or resources.limits.ephemeral_storage is not None:
        raise ValueError("ephemeral-storage is set on the execution profile, not on a job step")
    return resources


class TaskSpec(JobSpecModel):
    """
    Specification for a task to be executed.

    Defines the command and arguments for a job task.
    """

    command: list[str]
    """The command to execute as a list of strings (e.g., ['python', 'script.py'])."""

    args: list[str] | str
    """Arguments to pass to the command. Can be a list of strings or a single string."""


class CPUExecutionProvider(JobSpecModel):
    """
    CPU-based execution provider.

    Provides configuration for running jobs on CPU resources with
    resource requests and limits.
    """

    provider: Literal["cpu"] = "cpu"
    """The provider type, always 'cpu' for CPU execution."""

    profile: str = "default"
    """The execution profile to use. Defaults to 'default'."""

    container: ContainerSpec
    """Container specification defining the execution environment."""

    resources: ComputeResources = Field(
        default_factory=ComputeResources, description="Resource requests and limits for CPU execution."
    )

    _no_step_ephemeral_storage = field_validator("resources")(_reject_step_ephemeral_storage)


class GPUExecutionProvider(JobSpecModel):
    """
    GPU-based execution provider.

    Provides configuration for running jobs on GPU resources with
    resource requests and limits.
    """

    provider: Literal["gpu"] = "gpu"
    """The provider type, always 'gpu' for GPU execution."""

    profile: str = "default"
    """The execution profile to use. Defaults to 'default'."""

    container: ContainerSpec
    """Container specification defining the execution environment."""

    resources: ComputeResources = Field(
        default_factory=ComputeResources, description="Resource requests and limits for GPU execution."
    )

    _no_step_ephemeral_storage = field_validator("resources")(_reject_step_ephemeral_storage)


class DistributedGPUExecutionProvider(JobSpecModel):
    """
    GPU-based execution provider.

    Provides configuration for running jobs on GPU resources with
    resource requests and limits.
    """

    provider: Literal["gpu_distributed"] = "gpu_distributed"
    """The provider type, always 'gpu_distributed' for distributed GPU execution."""

    profile: str = "default"
    """The execution profile to use. Defaults to 'default'."""

    container: ContainerSpec
    """Container specification defining the execution environment."""

    resources: ComputeResources = Field(
        default_factory=ComputeResources, description="Resource requests and limits for distributed GPU execution."
    )

    _no_step_ephemeral_storage = field_validator("resources")(_reject_step_ephemeral_storage)


class SubprocessExecutionProvider(JobSpecModel):
    """Host subprocess execution provider."""

    provider: Literal["subprocess"] = "subprocess"
    """The provider type, always 'subprocess' for host subprocess execution."""

    profile: str = "default"
    """The execution profile to use. Defaults to 'default'."""

    command: list[str]
    """The host command to execute as a list of strings (e.g., ['python', '-m', 'my_task'])."""

    @model_validator(mode="after")
    def validate_command(self) -> Self:
        if not self.command:
            raise ValueError("subprocess execution requires command to be set")
        return self


# Type alias for the current execution provider implementation
ExecutionProviderT = Union[
    CPUExecutionProvider, GPUExecutionProvider, DistributedGPUExecutionProvider, SubprocessExecutionProvider
]
"""Type alias representing the current execution provider type."""

# Discriminated union type for execution providers
Provider = Annotated[
    ExecutionProviderT,
    Field(discriminator="provider"),
]
"""
Discriminated union type for execution providers.

Uses the 'provider' field to determine the specific provider type.
Currently supports CPU execution providers, with extensibility for future provider types.
"""
