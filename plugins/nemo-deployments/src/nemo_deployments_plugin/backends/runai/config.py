# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Executor configuration for the Run:ai backend."""

from typing import Literal

from nemo_deployments_plugin.backends.k8s.config import K8sExecutorConfig
from pydantic import Field, field_validator


class RunaiExecutorConfig(K8sExecutorConfig):
    """Serves ``restart_policy: Always`` deployments as Run:ai Inference workloads; jobs and volumes stay on k8s."""

    base_url: str = Field(description="Run:ai control-plane URL.")
    cluster_id: str = Field(description="UUID of the Run:ai cluster that runs the workloads.")
    project: str = Field(description="Run:ai project that owns the workloads. Its namespace must match the executor's.")
    credentials_secret: str = Field(
        default="runai-deployments-credentials", description="Secret with client-id/client-secret."
    )
    inference_credentials_secret: str = Field(
        default="runai-inference-credentials",
        description=(
            "Secret with client-id/client-secret of a Run:ai application that has no access rules. It mints the "
            "tokens stored for `authenticatedUsers` callers, so readers of those tokens cannot manage the project."
        ),
    )
    verify: bool | str = Field(default=True, description="TLS verification, or a CA bundle path.")
    access: Literal["cluster_local", "external"] = Field(
        default="cluster_local", description="`external` adds the Knative URL."
    )
    authorization_type: Literal["public", "authenticatedUsers"] = Field(
        default="public",
        description="`authenticatedUsers` requires callers to send a Run:ai token, which the gateway does not.",
    )
    preemptibility: Literal["preemptible", "semi-preemptible", "non-preemptible"] | None = Field(
        default=None, description="Unset: Run:ai default."
    )
    priority_class: str | None = Field(default=None, description="Run:ai priority class. Unset: Run:ai default.")
    progress_deadline_seconds: int = Field(
        default=1200,
        ge=1,
        description=(
            "How long Knative lets a revision take to become ready before it fails the workload. It must cover "
            "GPU node scale-up and the image pull on a cold start, which outlast Knative's own 600s default."
        ),
    )
    min_replicas: int = Field(default=1, ge=0, description="0 enables scale to zero.")
    max_replicas: int = Field(default=1, ge=1, description="Keep 1 when the weights volume is ReadWriteOnce.")

    @field_validator("base_url")
    @classmethod
    def _require_https(cls, value: str) -> str:
        if not value.startswith("https://"):
            raise ValueError("base_url must use https: service-account credentials and tokens are sent to it")
        return value
