# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from typing import Any, Literal

from nemo_helix_plugin.jobs.execution_profiles import (
    BaseKubernetesExecutionProfileConfig as PluginBaseKubernetesExecutionProfileConfig,
)
from nemo_helix_plugin.jobs.execution_profiles import (
    KubernetesConfigMapVolume as PluginKubernetesConfigMapVolume,
)
from nemo_helix_plugin.jobs.execution_profiles import (
    KubernetesJobStorageConfig as PluginKubernetesJobStorageConfig,
)
from nemo_helix_plugin.jobs.execution_profiles import (
    KubernetesSecretVolume as PluginKubernetesSecretVolume,
)
from nemo_helix_plugin.jobs.execution_profiles import (
    KubernetesVolume as PluginKubernetesVolume,
)
from nemo_helix_plugin.jobs.execution_profiles import (
    KubernetesVolumeMount as PluginKubernetesVolumeMount,
)
from nhx.core.jobs.app.schemas import BaseExecutionProfile
from pydantic import AnyHttpUrl, ConfigDict, Field

# Must not import the ``kubernetes`` client: platform startup loads these models; conversions live in ``common``.


class KubernetesSecretVolume(PluginKubernetesSecretVolume):
    """Kubernetes Secret volume definition."""


class KubernetesConfigMapVolume(PluginKubernetesConfigMapVolume):
    """Kubernetes ConfigMap volume definition."""


class KubernetesVolume(PluginKubernetesVolume):
    """Kubernetes Volume definition with secret and config_map support."""

    model_config = ConfigDict(
        json_schema_extra={
            "oneOf": [
                {
                    "required": ["persistent_volume_claim"],
                    "properties": {"persistent_volume_claim": {"not": {"type": "null"}}},
                },
                {"required": ["empty_dir"], "properties": {"empty_dir": {"not": {"type": "null"}}}},
                {"required": ["secret"], "properties": {"secret": {"not": {"type": "null"}}}},
                {"required": ["config_map"], "properties": {"config_map": {"not": {"type": "null"}}}},
            ]
        }
    )

    secret: KubernetesSecretVolume | None = Field(default=None, description="Secret Volume configuration")
    config_map: KubernetesConfigMapVolume | None = Field(default=None, description="ConfigMap Volume configuration")


class KubernetesVolumeMount(PluginKubernetesVolumeMount):
    """Kubernetes Volume Mount definition."""


class KubernetesJobStorageConfig(PluginKubernetesJobStorageConfig):
    """Configuration for persistent storage in Kubernetes jobs."""

    additional_volumes: list[KubernetesVolume] = Field(default_factory=list, description="Additional volumes to mount")
    additional_volume_mounts: list[KubernetesVolumeMount] = Field(
        default_factory=list, description="Additional volume mounts"
    )


class BaseKubernetesExecutionProfileConfig(PluginBaseKubernetesExecutionProfileConfig):
    """Kubernetes execution config whose storage uses the server-side volume models."""

    storage: KubernetesJobStorageConfig = Field(
        default_factory=KubernetesJobStorageConfig, description="Storage configuration for the Kubernetes job pods."
    )
    task_io_otlp_logs_endpoint: AnyHttpUrl | None = Field(
        default=None,
        exclude=True,
        description="Platform-managed OTLP/HTTP logs endpoint for launcher task I/O observations.",
    )


class KubernetesJobExecutionProfileConfig(BaseKubernetesExecutionProfileConfig):
    """Configuration for Kubernetes execution environment."""

    pod_replacement_policy: Literal["Failed"] | None = Field(
        default=None,
        description="Wait for a Pod to fail before creating a replacement. Unset keeps the cluster default.",
    )

    queue: str | None = Field(
        default=None,
        description="KAI Scheduler queue the job runs in, set as a label (key `queue_label_key`) on the Job and its "
        "pods. Unset adds no label. The Helm chart sets it from `scheduling.kai.queue`.",
    )

    queue_label_key: str = Field(
        default="kai.scheduler/queue",
        description="Label key that carries `queue`. NVIDIA Run:ai reads `runai/queue`.",
    )

    priority_class_name: str | None = Field(
        default=None,
        description="Priority class, set as the `priorityClassName` label on the Job and its pods. KAI ignores it "
        "unless a PriorityClass of that name exists. Unset adds no label.",
    )

    ttl_seconds_waiting_for_capacity: int | None = Field(
        default=None,
        ge=1,
        description="Seconds a step may stay pending once its pods exist, for example while a node autoscaler adds "
        "nodes. Replaces `ttl_seconds_before_active` when longer. Unset keeps `ttl_seconds_before_active`.",
    )

    max_preemptions: int = Field(
        default=5,
        ge=0,
        description="How many times a preempted step resumes automatically before it fails. 0 turns it off.",
    )

    enable_multi_node_networking: bool = Field(
        default=False,
        description="Annotate multi-node job pods so the Kyverno policies from the Helm chart inject the multi-node "
        "networking resources, such as EFA or RDMA devices. Needs the `multinodeNetworking` policies installed; see "
        "the Multinode Networking page of the Helm setup docs.",
    )


class KubernetesJobExecutionProfile(BaseExecutionProfile):
    """
    Execution configuration for a Kubernetes Job.
    This is used to define the executor type, provider, profile, and any additional configuration
    required for the executor to run the job on Kubernetes
    """

    backend: Literal["kubernetes_job"] = "kubernetes_job"
    config: KubernetesJobExecutionProfileConfig = Field(
        description="Additional configuration for the kubernetes executor",
    )

    @property
    def supports_persistent_storage(self) -> bool:
        """Indicates if the execution profile supports persistent storage."""
        return self.config.storage is not None and self.config.storage.pvc_name != ""


class VolcanoJobExecutionProfileConfig(BaseKubernetesExecutionProfileConfig):
    """Configuration for Volcano Job Execution Profile"""

    queue: str = Field(
        default="default",
        description="The Volcano queue to submit the job to.",
    )
    scheduler_name: str = Field(
        default="volcano",
        description="The scheduler name to use for the Volcano job.",
    )

    max_retry: int = Field(default=0, description="maxRetry indicates the maximum number of retries allowed by the job")

    plugins: dict[str, Any] = Field(
        default_factory=dict,
        description="plugins indicates the plugins used by Volcano when the job is scheduled. We always add the pytorch plugin if more than one node.",
    )

    enable_multi_node_networking: bool = Field(
        default=True,
        description="Enable multi-node networking injection. Sets annotations to trigger Kyverno policy mutations.",
    )


class VolcanoJobExecutionProfile(BaseExecutionProfile):
    """Volcano Job Execution Profile"""

    backend: Literal["volcano_job"] = "volcano_job"
    config: VolcanoJobExecutionProfileConfig = Field(
        description="Additional configuration for the kubernetes executor",
    )

    @property
    def supports_persistent_storage(self) -> bool:
        """Indicates if the execution profile supports persistent storage."""
        return self.config.storage is not None and self.config.storage.pvc_name != ""
