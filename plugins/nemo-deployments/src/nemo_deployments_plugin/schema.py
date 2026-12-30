# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deployments plugin API schema definitions — request bodies and filters."""

from __future__ import annotations

from typing import Any

from nemo_deployments_plugin.docker_network_policy import validate_client_docker_network
from nemo_deployments_plugin.entities import (
    AccessMode,
    ConfigFile,
    ContainerPort,
    Deployment,
    DeploymentBackendConfig,
    DeploymentConfig,
    DeploymentStatus,
    DesiredState,
    DriftRecoveryPolicy,
    EnvVar,
    Prerequisite,
    Probe,
    ResourceRequirements,
    RestartPolicy,
    SecretRef,
    Volume,
    VolumeBackendConfig,
    VolumeMount,
    VolumeStatus,
)
from nemo_deployments_plugin.quantity import quantity_bytes
from nemo_helix_plugin.schema import NemoFilter, NemoListResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_RESERVED_LABEL_PREFIXES: tuple[str, ...] = ("nemo.agents/",)


def _default_request_access_modes() -> list[AccessMode]:
    return ["ReadWriteOnce"]


class RequestEnvVar(BaseModel):
    """Public request env vars.

    An env var carries exactly one value source: a plaintext ``value``, a
    ``valueFrom`` projection, or a ``secretRef`` pointing at a Platform secret.
    ``secretRef`` values are resolved by the substrate backend at deploy time —
    docker injects the resolved value as a plaintext container env var, while
    k8s materializes a single per-deployment ``Secret`` and mounts it via
    ``envFrom`` so the plaintext never lands in the pod manifest.
    """

    name: str
    value: str | None = None
    value_from: dict[str, Any] | None = Field(default=None, alias="valueFrom")
    secret_ref: SecretRef | None = Field(default=None, alias="secretRef")

    model_config = ConfigDict(
        populate_by_name=True,
        extra="forbid",
        json_schema_extra={
            # Keep the OpenAPI contract aligned with validate_single_source.
            "not": {"required": ["value", "valueFrom", "secretRef"]},
        },
    )

    @model_validator(mode="after")
    def validate_single_source(self) -> RequestEnvVar:
        sources = (self.value, self.value_from, self.secret_ref)
        if sum(source is not None for source in sources) > 1:
            raise ValueError("EnvVar may define only one of value, valueFrom, or secretRef")
        return self

    def to_entity(self) -> EnvVar:
        return EnvVar(
            name=self.name,
            value=self.value,
            valueFrom=self.value_from,
            secretRef=self.secret_ref,
        )


class RequestContainer(BaseModel):
    """Public request container."""

    name: str
    image: str
    command: list[str] = Field(default_factory=list)
    args: list[str] = Field(default_factory=list)
    env: list[RequestEnvVar] = Field(default_factory=list)
    ports: list[ContainerPort] = Field(default_factory=list)
    resources: ResourceRequirements = Field(default_factory=ResourceRequirements)
    volume_mounts: list[VolumeMount] = Field(default_factory=list, alias="volumeMounts")
    liveness_probe: Probe | None = Field(default=None, alias="livenessProbe")
    readiness_probe: Probe | None = Field(default=None, alias="readinessProbe")
    restart_policy: RestartPolicy | None = Field(default=None, alias="restartPolicy")

    model_config = ConfigDict(populate_by_name=True)


class CreateDeploymentConfigRequest(BaseModel):
    name: str
    containers: list[RequestContainer] = Field(default_factory=list)
    init_containers: list[RequestContainer] = Field(default_factory=list, alias="initContainers")
    volume_mounts: list[VolumeMount] = Field(default_factory=list, alias="volumeMounts")
    config_files: list[ConfigFile] = Field(default_factory=list, alias="configFiles")
    restart_policy: RestartPolicy = Field(default="Always", alias="restartPolicy")
    backoff_limit: int = Field(
        default=6,
        ge=1,
        alias="backoffLimit",
        description="Retry limit for OnFailure deployments; must be positive. Never deployments disable retries internally.",
    )
    drift_recovery: DriftRecoveryPolicy | None = Field(default=None, alias="driftRecovery")
    labels: dict[str, str] = Field(default_factory=dict)
    backend_config: DeploymentBackendConfig = Field(default_factory=DeploymentBackendConfig, alias="backendConfig")
    shm_size: str | None = Field(
        default="8Gi",
        alias="shmSize",
        description=(
            "Size of /dev/shm in the main containers (e.g. '32Gi'). Defaults to 8Gi because the runtime default "
            "of 64Mi is too small for multi-process workloads. Memory is used only as files are written. "
            "Null keeps the runtime default."
        ),
    )

    model_config = ConfigDict(populate_by_name=True)

    @model_validator(mode="before")
    @classmethod
    def reject_auth_proxy_identity(cls, data: Any) -> Any:
        if isinstance(data, dict) and any(
            key in data
            for key in (
                "authProxySidecarIdentity",
                "auth_proxy_sidecar_identity",
                "authProxySidecarOnBehalfOf",
                "auth_proxy_sidecar_on_behalf_of",
                "workloadIdentity",
                "workload_identity",
                "explicitWorkloadIdentity",
                "explicit_workload_identity",
            )
        ):
            raise ValueError("Auth-proxy identity, delegation, and workload identity are managed by the server")
        return data

    @field_validator("backend_config", mode="before")
    @classmethod
    def reject_kubernetes_service_account(cls, value: Any) -> Any:
        k8s = value.get("k8s") if isinstance(value, dict) else None
        if isinstance(k8s, dict) and ("serviceAccount" in k8s or "service_account" in k8s):
            raise ValueError("Kubernetes workload service accounts are managed by the platform")
        return value

    @field_validator("labels")
    @classmethod
    def reject_reserved_labels(cls, value: dict[str, str]) -> dict[str, str]:
        reserved = sorted(key for key in value if any(key.startswith(prefix) for prefix in _RESERVED_LABEL_PREFIXES))
        if reserved:
            joined = ", ".join(reserved)
            raise ValueError(f"label(s) {joined} use a reserved platform prefix and cannot be set via the public API")
        return value

    @field_validator("shm_size")
    @classmethod
    def validate_shm_size(cls, value: str | None) -> str | None:
        if value is not None:
            quantity_bytes(value)
        return value

    @model_validator(mode="after")
    def validate_docker_network(self) -> CreateDeploymentConfigRequest:
        # Persisted entities remain readable for status, migration, and deletion.
        if self.backend_config.docker is not None:
            validate_client_docker_network(self.backend_config.docker.network)
        return self


class CreateDeploymentRequest(BaseModel):
    name: str
    deployment_config: str = Field(
        description="DeploymentConfig name in this workspace, or workspace/name for cross-workspace refs.",
    )
    desired_state: DesiredState = "READY"
    executor: str | None = None
    prerequisites: list[Prerequisite] = Field(default_factory=list)


class CreateVolumeRequest(BaseModel):
    name: str
    size: str = "1Gi"
    access_modes: list[AccessMode] = Field(default_factory=_default_request_access_modes)
    backend_config: VolumeBackendConfig = Field(default_factory=VolumeBackendConfig)


class UpdateDeploymentStatusRequest(BaseModel):
    status: DeploymentStatus
    status_message: str = ""
    exit_code: int | None = None
    error_details: dict[str, Any] | None = None


class UpdateVolumeStatusRequest(BaseModel):
    status: VolumeStatus
    status_message: str = ""
    error_details: dict[str, Any] | None = None


class DeploymentConfigFilter(NemoFilter):
    restart_policy: RestartPolicy | None = None


class DeploymentFilter(NemoFilter):
    deployment_config: str | None = None
    desired_state: DesiredState | None = None
    executor: str | None = None
    status: DeploymentStatus | None = None


class VolumeFilter(NemoFilter):
    status: VolumeStatus | None = None


DeploymentConfigPage = NemoListResponse[DeploymentConfig]
DeploymentPage = NemoListResponse[Deployment]
VolumePage = NemoListResponse[Volume]
