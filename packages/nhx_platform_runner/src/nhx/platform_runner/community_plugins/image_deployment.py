# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compile a consented image API into requests for the Deployments service."""

from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID

from nemo_helix_plugin.auth.workload_delegations import SYSTEM_WORKSPACE
from nemo_helix_plugin.community_plugins.callback_identity import CONTROLLER_KIND, PLUGIN_CALLBACK_URL_ENV
from nemo_helix_plugin.community_plugins.deployable import (
    BootSource,
    ComponentMapping,
    DeploymentManifest,
    EnvSetting,
    ImageSource,
)
from nemo_helix_plugin.community_plugins.invocation import CALLBACK_PREFIX, INVOCATION_KIND
from nemo_helix_plugin.community_plugins.token_contract import (
    PLUGIN_AUDIENCE_ENV,
    PLUGIN_ISSUER_ENV,
    PLUGIN_JWKS_ENV,
    plugin_audience,
)
from nemo_helix_plugin.deployments.types import (
    ContainerPort,
    CreateDeploymentConfigRequest,
    CreateDeploymentRequest,
    DeploymentBackendConfig,
    HTTPGetAction,
    K8sDeploymentConfig,
    Probe,
    RequestContainer,
    RequestEnvVar,
    SecretRef,
    WorkloadIdentitySpec,
)
from nhx.common.auth.access_keys import ACCESS_KEY_JWKS_PATH, platform_token_issuer
from nhx.common.config import get_auth_config, get_platform_config
from pydantic import BaseModel, Field


class KubernetesPlacement(BaseModel, frozen=True):
    executor: str = Field(min_length=1)
    namespace: str = Field(pattern=r"^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$", max_length=63)


@dataclass(frozen=True)
class ApiDeploymentPlan:
    workspace: str
    config: CreateDeploymentConfigRequest
    deployment: CreateDeploymentRequest


def validate_components(
    manifest: DeploymentManifest[EnvSetting], installation_id: UUID | None, placement: KubernetesPlacement | None = None
) -> None:
    plugin = manifest.plugin
    api = plugin.components.api
    if api is None and (
        plugin.endpoints
        or plugin.credential
        or plugin.permissions
        or plugin.callback_workspaces
        or plugin.bundle
        or plugin.navigation
    ):
        raise ValueError(
            "Standalone workloads cannot declare HTTP routes, UI, or invocation credentials and permissions"
        )
    if placement:
        if installation_id is None:
            raise ValueError("Kubernetes plugin APIs require an authenticated installation")
        if api is None or plugin.components.controller or plugin.components.tasks:
            raise ValueError("Kubernetes currently supports API-only plugin installs")
        if api.replicas > 32:
            raise ValueError("Kubernetes plugin APIs support at most 32 replicas")
    elif api and api.replicas != 1:
        raise ValueError("Local plugin deployment supports exactly one API replica")
    controller = plugin.components.controller
    if controller and not isinstance(controller.source, ImageSource):
        raise ValueError("Controller installation requires a digest-pinned image")
    if controller and any(item.name.startswith("NHX_PLUGIN_") for item in (*controller.env, *controller.secrets)):
        raise ValueError("NHX_PLUGIN_* settings are reserved; controllers have no invocation credentials")
    if plugin.permissions and installation_id is None:
        raise ValueError("Installation with plugin callback permissions requires authenticated workload exchange")
    if plugin.permissions and not plugin.callback_workspaces:
        raise ValueError("Callback permissions require consent to concrete callback_workspaces")
    if plugin.credential and any(isinstance(endpoint, ComponentMapping) for endpoint in plugin.endpoints):
        raise ValueError("Component endpoints use gateway JWTs, not workspace bearer credentials")
    if api and any(item.name.startswith("NHX_PLUGIN_") for item in (*api.env, *api.secrets)):
        raise ValueError("NHX_PLUGIN_* verifier settings are managed by Helix")


def plan_image_controller(
    manifest: DeploymentManifest[EnvSetting], *, installation_id: UUID | None
) -> ApiDeploymentPlan:
    validate_components(manifest, installation_id)
    controller = manifest.plugin.components.controller
    if not controller or not isinstance(controller.source, ImageSource):
        raise ValueError("Expected a digest-pinned controller")
    name = f"plugin-{manifest.plugin.name}-controller"
    env = [RequestEnvVar(name=item.name, value=item.value) for item in controller.env]
    env.extend(
        RequestEnvVar(name=item.name, secretRef=SecretRef(workspace=SYSTEM_WORKSPACE, name=item.secret_name))
        for item in controller.secrets
    )
    return ApiDeploymentPlan(
        workspace=SYSTEM_WORKSPACE,
        config=CreateDeploymentConfigRequest(
            name=name,
            containers=[RequestContainer(name="controller", image=controller.source.image, env=env)],
            restartPolicy="Always",
            labels={"nhx.nvidia.com/plugin": manifest.plugin.name, "nhx.nvidia.com/plugin-component": "controller"},
            workloadIdentity=WorkloadIdentitySpec(
                enabled=False, workloadKind=CONTROLLER_KIND, workloadId=str(installation_id)
            )
            if installation_id is not None
            else None,
        ),
        deployment=CreateDeploymentRequest(name=name, deployment_config=name, desired_state="READY"),
    )


def plan_image_api(
    manifest: DeploymentManifest[EnvSetting],
    *,
    installation_id: UUID | None = None,
    resolved_image: ImageSource | None = None,
    placement: KubernetesPlacement | None = None,
) -> ApiDeploymentPlan:
    validate_components(manifest, installation_id, placement)
    plugin = manifest.plugin
    api = plugin.components.api
    assert api is not None
    image = api.source if isinstance(api.source, ImageSource) else resolved_image
    if image is None:
        raise ValueError("Plugin API source requires a resolved digest-pinned image")
    name = f"plugin-{plugin.name}-api"
    env = [RequestEnvVar(name=item.name, value=item.value) for item in api.env]
    env.extend(
        RequestEnvVar(name=item.name, secretRef=SecretRef(workspace=SYSTEM_WORKSPACE, name=item.secret_name))
        for item in api.secrets
    )
    origin = urlsplit(get_platform_config().effective_advertised_base_url)
    if not placement and origin.hostname in {"localhost", "127.0.0.1", "::1"}:
        authority = "host.docker.internal" + (f":{origin.port}" if origin.port else "")
        origin = origin._replace(netloc=authority)
    env.extend(
        [
            RequestEnvVar(name=PLUGIN_AUDIENCE_ENV, value=plugin_audience(plugin.name)),
            RequestEnvVar(name=PLUGIN_ISSUER_ENV, value=platform_token_issuer(get_auth_config())),
            RequestEnvVar(name=PLUGIN_JWKS_ENV, value=origin.geturl().rstrip("/") + ACCESS_KEY_JWKS_PATH),
        ]
    )
    if installation_id is not None:
        env.append(
            RequestEnvVar(
                name=PLUGIN_CALLBACK_URL_ENV, value=origin.geturl().rstrip("/") + CALLBACK_PREFIX + "/" + plugin.name
            )
        )
    if isinstance(api.source, BootSource):
        wheel = api.source.boot.wheel
        env.extend(
            [
                RequestEnvVar(name="NHX_PLUGIN_WHEEL_URL", value=wheel.url),
                RequestEnvVar(name="NHX_PLUGIN_WHEEL_SHA256", value=wheel.sha256),
                RequestEnvVar(name="NHX_PLUGIN_PORT", value=str(api.port)),
            ]
        )
    container = RequestContainer(
        name="api",
        image=image.image,
        env=env,
        ports=[ContainerPort(name="http", containerPort=api.port)],
        readinessProbe=Probe(httpGet=HTTPGetAction(path=api.health, port=api.port)),
    )
    return ApiDeploymentPlan(
        workspace=SYSTEM_WORKSPACE,
        config=CreateDeploymentConfigRequest(
            name=name,
            containers=[container],
            backendConfig=DeploymentBackendConfig(
                k8s=K8sDeploymentConfig(namespace=placement.namespace, replicas=api.replicas)
            )
            if placement
            else DeploymentBackendConfig(),
            restartPolicy="Always",
            workloadIdentity=WorkloadIdentitySpec(
                enabled=False, workloadKind=INVOCATION_KIND, workloadId=str(installation_id)
            )
            if installation_id is not None
            else None,
            labels={"nhx.nvidia.com/plugin": plugin.name, "nhx.nvidia.com/plugin-component": "api"},
        ),
        deployment=CreateDeploymentRequest(
            name=name, deployment_config=name, desired_state="READY", executor=placement.executor if placement else None
        ),
    )
