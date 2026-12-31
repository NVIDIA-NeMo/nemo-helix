# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Configuration for the Jobs service."""

from typing import Self

from nhx.common.config import (
    Runtime,
    create_service_config_class,
    get_platform_config,
    get_service_config,
    internal_field,
)
from nhx.core.jobs.app.profiles import ExecutionProfileT
from nhx.core.jobs.controllers.backends.config import (
    DefaultExecutionProfileConfig,
    DistributedScheduler,
    get_default_executor_profiles_for_runtime,
    merge_executor_profiles,
)
from pydantic import BaseModel, Field, model_validator


class JobsStorageConfig(BaseModel):
    """How long a paused or failed job keeps its storage, and how often that is checked.

    These are platform settings under ``jobs.storage`` in the platform config, and
    each deployment can set its own values. The numbers here are only the defaults.
    A job may set its own pause window, up to ``maximum_pause_ttl_seconds``. A failed
    job always uses ``failed_storage_ttl_seconds``.
    """

    paused_storage_ttl_seconds: int = Field(
        default=7 * 24 * 3600,
        ge=0,
        description="How long storage is kept after a job pauses, unless that job sets its own pause window. "
        "Measured from the paused step's stopped_at. 0 reclaims on the next retention pass.",
    )
    maximum_pause_ttl_seconds: int = Field(
        default=30 * 24 * 3600,
        ge=0,
        description="Longest pause window a job may set, measured from stopped_at. "
        "A longer pause_ttl_seconds is rejected. The platform paused-storage TTL still applies when a job "
        "does not set its own window, and that default is also capped by this maximum.",
    )
    failed_storage_ttl_seconds: int = Field(
        default=4 * 3600,
        ge=0,
        description="How long storage is kept after a job fails, measured from the failed step's stopped_at. "
        "0 reclaims on the next retention pass.",
    )
    creation_timeout_seconds: int = Field(
        default=900,
        ge=1,
        description="Grace before the controller abandons a CREATION_PENDING Job; accepted deletion does not wait.",
    )
    retention_interval_seconds: int = Field(
        default=300,
        ge=1,
        description="How often the jobs controller checks paused, failed and cancelled jobs for storage to reclaim. "
        "Storage of deleted jobs is reclaimed on every reconcile tick instead.",
    )


class JobsServiceConfig(create_service_config_class("jobs")):  # type: ignore
    """
    Configuration for the Jobs Service.

    Environment variables use the NHX_JOBS_ prefix.
    """

    executors: list[ExecutionProfileT] = Field(
        default_factory=list, description="List of executor profiles for the Jobs service"
    )
    executor_defaults: DefaultExecutionProfileConfig = Field(
        default_factory=DefaultExecutionProfileConfig, description="Default executor profile configurations"
    )
    distributed_scheduler: DistributedScheduler = Field(
        default="volcano",
        description=(
            "Scheduler for the default multi-node (gpu_distributed) profile: Volcano Jobs, or an indexed "
            "Kubernetes Job scheduled by KAI Scheduler. 'kai' needs 'executor_defaults.kubernetes_job.scheduler_name'."
        ),
    )
    reconcile_interval_seconds: int = Field(default=2, description="Interval in seconds for the job reconciler to run")
    group_reconcile_interval_seconds: float = Field(
        default=2,
        gt=0,
        description="Interval in seconds for the independent JobGroup reconciliation loop.",
    )
    group_reconcile_budget_seconds: float = Field(
        default=10,
        gt=0,
        description="Time budget for listing and reconciling one page of JobGroups. At most 16 groups run "
        "concurrently; interrupted groups get up to 5 additional seconds to report acknowledged work.",
    )
    housekeeping_interval_seconds: int = Field(
        default=30,
        ge=0,
        description=(
            "Minimum seconds between reconciler housekeeping scans (unstarted-rerun recovery and "
            "delegation grant sweep). Set to 0 to run on every reconcile tick."
        ),
    )
    max_concurrent_step_syncs: int = internal_field(
        default=1,
        ge=1,
        le=16,
        description="Maximum job steps the reconciler syncs concurrently per tick (1 keeps serial sync).",
    )
    max_concurrent_step_schedules: int = internal_field(
        default=8,
        ge=1,
        le=32,
        description="Maximum job steps the scheduler dispatches concurrently per pass (1 keeps serial dispatch).",
    )
    schedule_interval_seconds: int = Field(default=5, description="Interval in seconds for the job scheduler to run")
    max_active_jobs_per_user: int = Field(
        default=50,
        ge=1,
        description="Default maximum number of jobs a single user may have admitted concurrently.",
    )
    max_active_jobs_per_workspace: int = Field(
        default=200,
        ge=1,
        description="Default maximum number of jobs a single workspace may have admitted concurrently.",
    )
    enable_subprocess_executor: bool | None = Field(
        default=None,
        description=(
            "Register the subprocess/default execution profile. When unset, defaults to true for "
            "docker/none runtimes and false for kubernetes."
        ),
    )
    storage: JobsStorageConfig = Field(
        default_factory=JobsStorageConfig,
        description="How long paused and failed jobs keep their storage.",
    )
    include_job_logs_in_diagnostics: bool = Field(
        default=False,
        description=(
            "Include raw job log lines in controller diagnostics snapshots. Disabled by default because "
            "job logs may contain secrets or PII. Enable only for local debugging or test environments."
        ),
    )

    def resolved_enable_subprocess_executor(self) -> bool:
        """Whether host subprocess execution is registered for default profiles."""
        if self.enable_subprocess_executor is not None:
            return self.enable_subprocess_executor
        return get_platform_config().runtime != Runtime.KUBERNETES

    @model_validator(mode="after")
    def validate_distributed_scheduler(self) -> Self:
        """KAI gangs a Job's pods only when the Job names its scheduler."""
        if self.distributed_scheduler == "kai" and not self.executor_defaults.kubernetes_job.scheduler_name:
            raise ValueError("distributed_scheduler 'kai' requires executor_defaults.kubernetes_job.scheduler_name")
        return self

    @model_validator(mode="after")
    def validate_executors(self) -> Self:
        """
        Validates that executor profiles have unique (provider, profile) combinations.
        Raises a ValueError if duplicates are found.
        """
        seen_keys = set()
        for executor in self.executors:
            key = (executor.provider, executor.profile)
            if key in seen_keys:
                raise ValueError(
                    f"Duplicate executor profile found for provider '{executor.provider}' and profile '{executor.profile}'"
                )
            seen_keys.add(key)
        return self


# Module-level singleton instances
config = get_service_config(JobsServiceConfig)
platform_runtime = get_platform_config().runtime
# Capability-filtered at merge time (probe_docker). In local standalone the
# controller may further prune this list in place after backend registration.
# Split topologies (API vs controller pods) advertise this merge result from the
# API process — do not gate on controller-only process state.
profiles = merge_executor_profiles(
    config.executors,
    get_default_executor_profiles_for_runtime(
        runtime=platform_runtime,
        defaults=config.executor_defaults,
        enable_subprocess_executor=config.resolved_enable_subprocess_executor(),
        distributed_scheduler=config.distributed_scheduler,
    ),
    runtime=platform_runtime,
)
