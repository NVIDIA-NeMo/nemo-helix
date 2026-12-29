# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compile consented Docker APIs and reconcile one step at a time via Deployments."""

import os
import re
import ssl
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from nemo_helix_plugin.client.errors import ConflictError, NotFoundError
from nemo_helix_plugin.client.tls import client_certificate_authority_from_env
from nemo_helix_plugin.deployable_plugins.deployable import DeploymentManifest, EnvSetting, ImageSource
from nemo_helix_plugin.deployable_plugins.token_contract import (
    PLUGIN_AUDIENCE_ENV,
    PLUGIN_ISSUER_ENV,
    PLUGIN_JWKS_ENV,
    PLUGIN_JWKS_PATH,
    PLUGIN_KEY_ID_ENV,
    plugin_audience,
)
from nemo_helix_plugin.deployable_plugins.workload import API_WORKLOAD_KIND, REGISTRY_PRINCIPAL, api_name
from nemo_helix_plugin.deployments.client import AsyncDeploymentsClient
from nemo_helix_plugin.deployments.types import (
    ContainerPort,
    CreateDeploymentConfigRequest,
    CreateDeploymentRequest,
    Deployment,
    DeploymentConfig,
    HTTPGetAction,
    Probe,
    RequestContainer,
    RequestEnvVar,
    WorkloadIdentitySpec,
)
from nhx.common.auth.access_keys import platform_token_issuer
from nhx.common.auth.plugin_tokens import get_plugin_signing_key
from nhx.common.config import get_auth_config, get_platform_config
from nhx.common.entities.constants import SYSTEM_WORKSPACE
from nhx.platform_runner.deployable_plugins.publisher import PluginsConfig
from pydantic import BaseModel, Field


class Rollout(BaseModel, frozen=True):
    installation_id: UUID = Field(default_factory=uuid4)
    executor: str
    issuer: str
    key_id: str
    jwks_url: str
    config_id: str | None = None
    deployment_id: str | None = None
    phase: Literal["pending", "ready", "stopping", "disabled", "removed", "failed"] = "pending"


def local_executor(name: str) -> tuple[int, int]:
    from nemo_deployments_plugin.backends.docker.config import DockerExecutorConfig
    from nemo_deployments_plugin.config import DeploymentsConfig

    entry = next((e for e in DeploymentsConfig.get().executors if e.name == name and e.backend == "docker"), None)
    if entry is None:
        raise ValueError("Configure a named local Docker executor")
    cfg = DockerExecutorConfig.model_validate(entry.config)
    host = cfg.docker_host or os.getenv("DOCKER_HOST")
    if (
        (host and not host.startswith("unix://"))
        or cfg.endpoint_mode != "host"
        or cfg.additional_volume_mounts
        or cfg.network == "host"
    ):
        raise ValueError("Plugin APIs require a host-local Docker executor")
    return cfg.port_range_start, cfg.port_range_end


async def approve_rollout(manifest: DeploymentManifest[EnvSetting]) -> Rollout:
    plugin = manifest.plugin
    api = plugin.components.api
    if (
        not api
        or not isinstance(api.source, ImageSource)
        or api.replicas != 1
        or plugin.components.controller
        or plugin.components.tasks
        or plugin.permissions
        or api.secrets
    ):
        raise ValueError(
            "Deployment supports one pinned API image; controllers, tasks, callbacks, and secrets are not supported yet"
        )
    if any(e.name.startswith("NHX_") for e in api.env):
        raise ValueError("NHX_* workload settings are managed by Helix")
    if any(
        e.method not in {"GET", "POST"} or not e.path.startswith("/v2/workspaces/{workspace}/")
        for e in plugin.endpoints
    ):
        raise ValueError("Deployment supports declared workspace GET/POST endpoints only")
    executor = PluginsConfig.get().docker_executor
    if not executor:
        raise ValueError("Set plugins.docker_executor to deploy images")
    local_executor(executor)
    origin = get_platform_config().effective_advertised_base_url.rstrip("/")
    parsed = urlsplit(origin)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        or parsed.path
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Set platform.advertised_base_url to a workload-reachable HTTPS origin")
    auth = get_auth_config()
    key = await get_plugin_signing_key(auth)
    async with httpx.AsyncClient(
        trust_env=False,
        follow_redirects=False,
        verify=ssl.create_default_context(cafile=client_certificate_authority_from_env()),
        timeout=5,
    ) as client:
        doc = (await client.get(origin + PLUGIN_JWKS_PATH)).raise_for_status().json()
    matches = [k for k in doc.get("keys", []) if k.get("kid") == key.kid]
    if len(matches) != 1 or any(matches[0].get(f) != key.public_jwk[f] for f in ("kty", "alg", "n", "e")):
        raise ValueError("Auth JWKS does not advertise the gateway signer")
    return Rollout(
        executor=executor, issuer=platform_token_issuer(auth), key_id=key.kid, jwks_url=origin + PLUGIN_JWKS_PATH
    )


def config_request(manifest: DeploymentManifest[EnvSetting], state: Rollout) -> CreateDeploymentConfigRequest:
    api = manifest.plugin.components.api
    assert api and isinstance(api.source, ImageSource)
    env = [RequestEnvVar(name=e.name, value=e.value) for e in api.env]
    env += [
        RequestEnvVar(name=PLUGIN_AUDIENCE_ENV, value=plugin_audience(manifest.plugin.name)),
        RequestEnvVar(name=PLUGIN_ISSUER_ENV, value=state.issuer),
        RequestEnvVar(name=PLUGIN_JWKS_ENV, value=state.jwks_url),
        RequestEnvVar(name=PLUGIN_KEY_ID_ENV, value=state.key_id),
    ]
    return CreateDeploymentConfigRequest(
        name=api_name(state.installation_id),
        containers=[
            RequestContainer(
                name="api",
                image=api.source.image,
                env=env,
                ports=[ContainerPort(name="http", containerPort=api.port)],
                readinessProbe=Probe(httpGet=HTTPGetAction(path=api.health, port=api.port)),
            )
        ],
        restartPolicy="Always",
        workloadIdentity=WorkloadIdentitySpec(
            enabled=False, workloadKind=API_WORKLOAD_KIND, workloadId=str(state.installation_id)
        ),
        labels={"nhx.nvidia.com/plugin-installation": str(state.installation_id)},
    )


def ready_origin(dep: Deployment, state: Rollout) -> str:
    lo, hi = local_executor(state.executor)
    name = api_name(state.installation_id)
    if (
        not state.config_id
        or (dep.auth_context or {}).get("principal_id") != REGISTRY_PRINCIPAL
        or (dep.auth_context or {}).get("principal_on_behalf_of")
        or not state.deployment_id
        or dep.id != state.deployment_id
        or dep.name != name
        or dep.workspace != SYSTEM_WORKSPACE
        or dep.deployment_config != name
        or dep.executor != state.executor
        or dep.status != "READY"
        or dep.desired_state != "READY"
        or len(dep.endpoints) != 1
    ):
        raise ValueError("Plugin deployment is not ready")
    endpoint = dep.endpoints[0]
    match = re.fullmatch(r"http://(?:localhost|127\.0\.0\.1):([0-9]{1,5})/?", endpoint.url)
    if endpoint.protocol != "http" or not match or not lo <= int(match[1]) <= hi:
        raise ValueError("Unexpected local plugin endpoint")
    return f"http://127.0.0.1:{int(match[1])}"


def verify_config(cfg: DeploymentConfig, request: CreateDeploymentConfigRequest, state: Rollout) -> None:
    if (
        not cfg.id
        or cfg.workspace != SYSTEM_WORKSPACE
        or cfg.name != request.name
        or (state.config_id and cfg.id != state.config_id)
        or cfg.workload_identity != request.workload_identity
        or cfg.auth_proxy_sidecar
        or cfg.labels != request.labels
        or len(cfg.containers) != 1
        or cfg.containers[0].model_dump(mode="json", by_alias=True)
        != request.containers[0].model_dump(mode="json", by_alias=True)
        or cfg.init_containers
        or cfg.volume_mounts
        or cfg.config_files
        or cfg.backend_config != request.backend_config
        or cfg.restart_policy != request.restart_policy
    ):
        raise ValueError("Foreign plugin config")


async def reconcile(
    client: AsyncDeploymentsClient,
    manifest: DeploymentManifest[EnvSetting],
    state: Rollout,
    *,
    enabled: bool,
    removing: bool,
) -> Rollout:
    name = api_name(state.installation_id)
    ws = SYSTEM_WORKSPACE
    request = config_request(manifest, state)
    try:
        cfg = (await client.get_deployment_config(workspace=ws, name=name)).data()
    except NotFoundError:
        cfg = None
    if cfg:
        verify_config(cfg, request, state)
    try:
        dep = (await client.get_deployment(workspace=ws, name=name)).data()
    except NotFoundError:
        dep = None
    if dep and (
        not cfg
        or not dep.id
        or dep.workspace != ws
        or dep.name != name
        or dep.deployment_config != name
        or dep.executor != state.executor
        or (state.deployment_id and dep.id != state.deployment_id)
        or (dep.auth_context or {}).get("principal_id") != REGISTRY_PRINCIPAL
        or (dep.auth_context or {}).get("principal_on_behalf_of")
    ):
        raise ValueError("Foreign plugin deployment")
    state = state.model_copy(update={"config_id": cfg.id if cfg else None, "deployment_id": dep.id if dep else None})
    if dep and dep.status == "DELETING":
        return state.model_copy(update={"phase": "stopping"})
    if not enabled or removing:
        if dep:
            await client.delete_deployment(workspace=ws, name=name)
        elif cfg and removing:
            await client.delete_deployment_config(workspace=ws, name=name)
        else:
            return state.model_copy(update={"phase": "removed" if removing else "disabled"})
        return state.model_copy(update={"phase": "stopping"})
    local_executor(state.executor)
    try:
        if not cfg:
            cfg = (await client.create_deployment_config(workspace=ws, body=request)).data()
            return state.model_copy(update={"phase": "pending", "config_id": cfg.id})
        if not dep:
            dep = (
                await client.create_deployment(
                    workspace=ws,
                    body=CreateDeploymentRequest(
                        name=name, deployment_config=name, executor=state.executor, desired_state="READY"
                    ),
                )
            ).data()
            return state.model_copy(update={"phase": "pending", "deployment_id": dep.id})
    except ConflictError:
        return state.model_copy(update={"phase": "pending"})  # re-read and check ownership
    if dep.status == "READY":
        ready_origin(dep, state)
        return state.model_copy(update={"phase": "ready"})
    return state.model_copy(update={"phase": "failed" if dep.status in {"SUCCEEDED", "FAILED"} else "pending"})
