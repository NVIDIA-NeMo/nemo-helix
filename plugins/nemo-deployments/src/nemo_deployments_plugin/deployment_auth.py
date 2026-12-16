# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared deployment auth planning helpers."""

from __future__ import annotations

from dataclasses import dataclass

from nemo_deployments_plugin.auth_proxy import auth_proxy_port
from nemo_deployments_plugin.entities import DeploymentConfig, WorkloadIdentitySpec
from nemo_helix_plugin.auth import AuthContext, platform_auth_enabled
from nemo_helix_plugin.auth.workload_identity import is_workload_identity_token_exchange_enabled
from nemo_helix_plugin.community_plugins.callback_identity import CREDENTIALLESS_COMPONENTS
from nemo_helix_plugin.community_plugins.invocation import INVOCATION_KIND


def resolve_deployment_auth_config(
    config: DeploymentConfig, *, allow_invocation_api: bool = False, kubernetes_api: bool = False
) -> DeploymentConfig:
    """Apply server-owned auth requirements, including to persisted configs."""
    enabled = platform_auth_enabled()
    identity = config.workload_identity
    if identity and identity.workload_kind in CREDENTIALLESS_COMPONENTS:
        if not allow_invocation_api and not (kubernetes_api and identity.workload_kind == INVOCATION_KIND):
            raise ValueError("Credentialless plugin deployments require the Docker executor")
        # This marker requests *no* credentials. The Docker compiler separately
        # checks workload provenance before admitting the single component container.
        return config.model_copy(
            update={
                "workload_identity": identity.model_copy(update={"enabled": False}),
                "auth_proxy_sidecar": False,
                "auth_proxy_sidecar_identity": None,
                "auth_proxy_sidecar_on_behalf_of": None,
            }
        )
    if enabled and is_workload_identity_token_exchange_enabled():
        identity = identity.model_copy(update={"enabled": True}) if identity else WorkloadIdentitySpec(enabled=True)
    proxy_identity = config.auth_proxy_sidecar_identity or ("deployments" if enabled else None)
    if (
        config.auth_proxy_sidecar is enabled
        and config.auth_proxy_sidecar_identity == proxy_identity
        and config.workload_identity == identity
    ):
        return config
    return DeploymentConfig.model_validate(
        config.model_copy(
            update={
                "auth_proxy_sidecar": enabled,
                "auth_proxy_sidecar_identity": proxy_identity,
                "workload_identity": identity,
            }
        )
    )


@dataclass(frozen=True)
class DeploymentAuthPlan:
    """Resolved platform-auth wiring for a deployment workload."""

    auth_proxy_base_url: str | None = None
    auth_proxy_identity: str | None = None
    auth_proxy_on_behalf_of: str | None = None
    workload_identity_enabled: bool = False
    error: str | None = None
    warning: str | None = None


def plan_deployment_auth(
    *,
    service_identity: str,
    on_behalf_of: str | None,
    auth_context: AuthContext | None,
    workload_name: str,
    workload_label: str,
) -> DeploymentAuthPlan:
    """Return the auth-proxy/workload-identity plan for a deployment workload.

    Platform auth always enables the proxy. The workload profile selects token
    exchange; without it, the proxy delegates using the saved creator context.
    """
    token_exchange_enabled = is_workload_identity_token_exchange_enabled()
    workload_identity_enabled = token_exchange_enabled and auth_context is not None

    if not platform_auth_enabled():
        return DeploymentAuthPlan(workload_identity_enabled=workload_identity_enabled)

    creator_id = (auth_context.principal_on_behalf_of or auth_context.principal_id) if auth_context else None
    if not creator_id:
        return DeploymentAuthPlan(
            error=(
                f"{workload_label} {workload_name!r} requires creator auth context when platform auth is enabled. "
                "Recreate the deployment under the intended creator so Helix can capture that identity."
            )
        )

    auth_proxy_on_behalf_of = None if token_exchange_enabled else creator_id
    if not token_exchange_enabled and on_behalf_of and on_behalf_of != creator_id:
        return DeploymentAuthPlan(error=f"{workload_label} on-behalf-of identity does not match its creator.")

    return DeploymentAuthPlan(
        auth_proxy_base_url=f"http://127.0.0.1:{auth_proxy_port()}",
        auth_proxy_identity=service_identity,
        auth_proxy_on_behalf_of=auth_proxy_on_behalf_of,
        workload_identity_enabled=workload_identity_enabled,
    )
