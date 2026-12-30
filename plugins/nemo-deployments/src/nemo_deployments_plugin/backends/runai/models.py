# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Typed payloads: the Run:ai REST API and the Knative Services that Run:ai creates."""

from typing import Any

from pydantic import AliasChoices, AliasPath, BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel


class _Model(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="ignore", coerce_numbers_to_str=True
    )

    @model_validator(mode="before")
    @classmethod
    def _drop_nulls(cls, data: Any) -> Any:
        """Treat `null` as absent so field defaults apply."""
        return {k: v for k, v in data.items() if v is not None} if isinstance(data, dict) else data


def dump(model: BaseModel) -> dict[str, Any]:
    """The JSON body for the Run:ai API: camelCase, without fields left at their defaults."""
    return model.model_dump(by_alias=True, exclude_defaults=True, mode="json")


# --- Requests: `POST /api/v1/workloads/inferences` ---


class Label(_Model):
    name: str
    value: str


class Annotation(_Model):
    name: str
    value: str


class ServingPort(_Model):
    protocol: str
    container: int
    cluster_local_access_only: bool
    authorization_type: str


class Autoscaling(_Model):
    min_replicas: int
    max_replicas: int


class Compute(_Model):
    gpu_devices_request: int | None = None
    cpu_core_request: float | None = None
    cpu_core_limit: float | None = None
    cpu_memory_request: str | None = None
    cpu_memory_limit: str | None = None
    large_shm_request: bool | None = None


class SecretKey(_Model):
    name: str
    key: str


class EnvVar(_Model):
    name: str
    value: str | None = None
    secret: SecretKey | None = None


class Pvc(_Model):
    claim_name: str
    existing_pvc: bool
    path: str
    read_only: bool


class Storage(_Model):
    pvc: list[Pvc]


class HttpGet(_Model):
    path: str
    port: int
    scheme: str


class ProbeHandler(_Model):
    http_get: HttpGet


class Probe(_Model):
    initial_delay_seconds: int
    period_seconds: int
    timeout_seconds: int
    failure_threshold: int
    handler: ProbeHandler


class Probes(_Model):
    readiness: Probe


class PullSecret(_Model):
    name: str
    user_credential: bool


class Toleration(_Model):
    name: str
    operator: str
    key: str | None = None
    value: str | None = None
    effect: str | None = None
    seconds: int | None = None


class Security(_Model):
    uid_gid_source: str
    run_as_uid: int
    run_as_gid: int | None = None


class InferenceSpec(_Model):
    image: str
    serving_port: ServingPort
    autoscaling: Autoscaling
    compute: Compute = Field(default_factory=Compute)
    preemptibility: str | None = None
    priority_class: str | None = None
    labels: list[Label] = Field(default_factory=list)
    annotations: list[Annotation] = Field(default_factory=list)
    environment_variables: list[EnvVar] = Field(default_factory=list)
    storage: Storage | None = None
    command: str | None = None
    args: str | None = None
    probes: Probes | None = None
    image_pull_secrets: list[PullSecret] = Field(default_factory=list)
    tolerations: list[Toleration] = Field(default_factory=list)
    security: Security | None = None


class CreateInference(_Model):
    name: str
    project_id: str
    cluster_id: str
    spec: InferenceSpec


# --- Responses ---


class Token(_Model):
    access_token: str
    expires_in: float = 300


class Page[T: BaseModel](_Model):
    next: int | None = None
    items: list[T] = Field(default_factory=list, validation_alias=AliasChoices("projects", "workloads"))


class Project(_Model):
    id: str
    name: str
    cluster_id: str
    namespace: str | None = Field(default=None, validation_alias=AliasPath("status", "namespace"))


class Condition(_Model):
    status: str = ""
    message: str = ""


class Workload(_Model):
    id: str
    name: str
    type: str
    project_id: str
    phase: str = "Unknown"
    conditions: list[Condition] = Field(default_factory=list)


class InferenceDetail(_Model):
    labels: list[Label] = Field(default_factory=list, validation_alias=AliasPath("spec", "labels"))


class KnativeService(_Model):
    local_url: str | None = Field(default=None, validation_alias=AliasPath("status", "address", "url"))
    external_url: str | None = Field(default=None, validation_alias=AliasPath("status", "url"))
    labels: dict[str, str] = Field(default_factory=dict, validation_alias=AliasPath("metadata", "labels"))


class KnativeServiceList(_Model):
    items: list[KnativeService] = Field(default_factory=list)
