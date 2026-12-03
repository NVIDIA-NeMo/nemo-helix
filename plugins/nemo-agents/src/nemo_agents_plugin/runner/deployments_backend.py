# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""DeploymentsRunnerBackend — runs agents as containers via the nemo-deployments plugin.

Translates the :class:`~nemo_agents_plugin.runner.backend.RunnerBackend` interface into
nemo-deployments ``Deployment`` / ``DeploymentConfig`` entity operations. The deployments
controller reconciles those entities onto a configured executor (docker, k8s, openshell, or opensandbox).

Long-running only (``restart_policy=Always``). Finite / run-to-completion belongs to
AgentRun (Razvan RFCs), not AgentDeployment.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from asyncio import sleep as async_sleep
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import PurePosixPath
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

import yaml
from nemo_agents_plugin.config import AgentsConfig, DeploymentsRunnerConfig
from nemo_agents_plugin.entities import (
    AGENT_CONFIG_FILENAME,
    CONTAINER_DEPLOYMENT_MODES,
    NEMO_AGENTS_SPEC_CONFIG_FORMAT,
    ComputeResources,
    DeploymentMode,
    DeploymentStatus,
    Endpoint,
    supports_image_entrypoint,
)
from nemo_agents_plugin.fabric.gateway_credentials import platform_gateway_credential_env
from nemo_agents_plugin.fabric.gateway_models import is_gateway_url, model_configs
from nemo_agents_plugin.runner.backend import DeploymentInfo, ExternalLog, LogLocation, RunnerBackend
from nemo_agents_plugin.runner.fabric_artifact_staging import (
    FabricArtifactStagingError,
    stage_fabric_ethos_config_files,
    staging_principal,
)
from nemo_agents_plugin.spec_revision import SpecRevision, stage_with_spec_revision
from nemo_agents_plugin.telemetry.container_urls import telemetry_url_fields
from nemo_agents_plugin.telemetry.intake_export import (
    configure_intake_atif_export,
    supports_intake_atif_export,
)
from nemo_agents_plugin.utils import get_base_url, get_internal_base_url
from nemo_deployments_plugin.backends.base import DeploymentBackend, LogResult
from nemo_deployments_plugin.backends.docker.config import DockerExecutorConfig
from nemo_deployments_plugin.backends.labels import DEFAULT_RESOURCE_SCOPE
from nemo_deployments_plugin.backends.opensandbox.config import OpenSandboxExecutorConfig
from nemo_deployments_plugin.backends.openshell.config import OpenShellExecutorConfig
from nemo_deployments_plugin.backends.registry import ExecutorRegistry, ExecutorSpec
from nemo_deployments_plugin.config import DeploymentsConfig, ExecutorConfigEntry
from nemo_deployments_plugin.deployment_auth import plan_deployment_auth
from nemo_deployments_plugin.entities import (
    ConfigFile,
    Container,
    ContainerPort,
    Deployment,
    DeploymentConfig,
    EnvVar,
    HTTPGetAction,
    Probe,
    ResourceRequirements,
    SecretRef,
    VolumeMount,
    WorkloadIdentitySpec,
)
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.auth.workload_identity import get_workload_identity_token_audience
from nemo_helix_plugin.capabilities import CapabilityUnavailableError, require_docker
from nemo_helix_plugin.client_provider import get_async_nemo_client
from nemo_helix_plugin.config import LOOPBACK_ADDRESSES
from nemo_helix_plugin.entities.base import parse_qualified_name
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entity_client import NemoEntitiesClient, NemoEntityConflictError, NemoEntityNotFoundError
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.openshell.types import GatewayProviderBinding
from nemo_helix_plugin.refs import FilesetRef
from pydantic import ValidationError

logger = logging.getLogger(__name__)

_CONTAINER_NAME = "agent"
_HTTP_PORT_NAME = "http"
_PLUGIN_WHEELS_VOLUME = "plugin-wheels"
_PLUGIN_WHEELS_MOUNT = "/opt/nemo/plugin-wheels"
_NAT_CONFIG_ENV = "NAT_CONFIG_PATH"
_AGENT_CONFIG_PATH_ENV = "AGENT_CONFIG_PATH"
_FABRIC_SERVER_MODULE = "nemo_agents_plugin.fabric.server"
# Venv the packaged agent image installs into (container/template.py). OpenShell
# launches the serve command through a login shell that can reset PATH, so the
# openshell command names its executables by absolute path.
_AGENT_IMAGE_VENV_BIN = "/workspace/.venv/bin"
_AUTH_PROXY_IDENTITY = "agents"

# Env var names the backend generates on the agent container. A secret env var
# from the environment must not collide with these: docker would apply the
# secret value over the generated one, while k8s ignores the colliding secret
# (explicit ``env`` entries take precedence over the managed Secret's
# ``envFrom``), so the behavior would be inconsistent and surprising. Reject the
# collision at compile time instead. ``PYTHONPATH`` is only injected in the
# k8s plugin-wheels path, but is reserved unconditionally so the guard does not
# depend on the deployment mode.
_RESERVED_ENV_VAR_NAMES = frozenset(
    {
        "NHX_WORKSPACE",
        "NHX_AGENT_NAME",
        "NHX_BASE_URL",
        "PYTHONPATH",
        _AGENT_CONFIG_PATH_ENV,
        _NAT_CONFIG_ENV,
    }
)
_IMAGE_ENTRYPOINT_RESERVED_ENV_VAR_NAMES = _RESERVED_ENV_VAR_NAMES | {"PORT"}


# On delete, wait up to this long for the deployments controller to tear down the
# container and remove the Deployment entity before we drop the DeploymentConfig.
# Short per-reconcile wait: if the Deployment is still present, return False so
# the controller keeps AgentDeployment in ``deleting`` and retries next cycle
# instead of blocking the reconcile loop for tens of seconds. 5s gives docker
# SDK round-trips a bit more headroom than a 2s budget.
_DELETE_CONFIG_WAIT_S = 5.0
_DELETE_CONFIG_POLL_S = 0.5

# agents lifecycle status  <-  deployments-plugin status
_STATUS_MAP: dict[str, DeploymentStatus] = {
    "PENDING": "starting",
    "STARTING": "starting",
    "READY": "running",
    "SUCCEEDED": "failed",  # Always agents should not terminate successfully
    "FAILED": "failed",
    # LOST is non-terminal: drift recovery is bringing the workload back. "failed" is
    # terminal to the agents controller and would abandon a deployment that recovers.
    "LOST": "starting",
    "UNKNOWN": "starting",
    "DELETING": "deleting",
}


def map_status(backend_status: str) -> DeploymentStatus:
    """Return the agents lifecycle status for a deployments-plugin status."""
    return _STATUS_MAP.get(backend_status, "starting")


class UnreachableGatewayURLError(ValueError):
    """Raised when no inference base URL reachable from an agent container can be resolved."""


def resolve_agent_gateway_url(
    base_url: str,
    *,
    mode: DeploymentMode,
    override: str | None = None,
    internal_base_url: str | None = None,
    platform_egress_url: str | None = None,
) -> str:
    """Return the platform base URL an agent should call, reachable from its container.

    An explicit *override* wins for any mode. Otherwise ``k8s`` uses
    *internal_base_url* (the in-cluster API Service DNS), ``openshell`` and ``opensandbox``
    use *platform_egress_url* (the executor's ``platform_egress`` host and port), and
    ``docker`` rewrites a loopback *base_url* to ``host.docker.internal``, passing
    other hosts through.

    Only container modes are supported; ``subprocess`` deployments are served by
    a different backend.

    Raises:
        UnreachableGatewayURLError: k8s mode with no *internal_base_url*, or
            openshell or opensandbox mode with no *platform_egress_url*, and no *override*.
        ValueError: *mode* is not a container deployment mode.
    """
    if mode not in CONTAINER_DEPLOYMENT_MODES:
        raise ValueError(
            f"resolve_agent_gateway_url only supports container deployment modes "
            f"{sorted(CONTAINER_DEPLOYMENT_MODES)}, got {mode!r}."
        )

    if override:
        return override.rstrip("/")

    if mode == "k8s":
        if internal_base_url:
            return internal_base_url.rstrip("/")
        raise UnreachableGatewayURLError(
            f"No container-reachable inference base URL for k8s deployment: platform base URL "
            f"{base_url!r} is not usable from an agent pod and no internal API Service URL is set. "
            "Set NEMO_INTERNAL_BASE_URL / NHX_INTERNAL_BASE_URL (or deployments.k8s_internal_base_url), "
            "or deployments.gateway_url_override."
        )

    if mode in ("openshell", "opensandbox"):
        if platform_egress_url:
            return platform_egress_url.rstrip("/")
        raise UnreachableGatewayURLError(
            f"No sandbox-reachable inference base URL for {mode} deployment: the {mode} "
            "executor has no platform_egress, so the sandbox has no direct route to the platform. "
            f"Set a platform_egress block on the {mode} executor (deployments.executors[].config), "
            "or set deployments.gateway_url_override."
        )

    parts = urlsplit(base_url.rstrip("/"))
    if (parts.hostname or "").lower() in LOOPBACK_ADDRESSES:
        netloc = "host.docker.internal"
        if parts.port is not None:
            netloc = f"{netloc}:{parts.port}"
        return parts._replace(netloc=netloc).geturl()
    return parts.geturl()


def rewrite_config_base_urls(nat_config: dict[str, Any], gateway_url: str) -> dict[str, Any]:
    """Return a copy of *nat_config* with each Inference Gateway LLM base_url rebased onto *gateway_url*.

    Rewrites the scheme, host, and port of ``base_url`` on every ``openai``/``nim``
    LLM that points at the Inference Gateway, preserving the path. LLMs with an
    explicit third-party ``base_url`` are left unchanged.
    """
    reachable = urlsplit(gateway_url.rstrip("/"))
    reachable_origin = f"{reachable.scheme}://{reachable.netloc}"
    config = copy.deepcopy(nat_config)
    for llm_cfg in config.get("llms", {}).values():
        if not isinstance(llm_cfg, dict) or llm_cfg.get("_type") not in ("openai", "nim"):
            continue
        current = llm_cfg.get("base_url")
        if not isinstance(current, str) or "/apis/inference-gateway/" not in current:
            continue
        parts = urlsplit(current)
        llm_cfg["base_url"] = f"{reachable_origin}{parts.path}"
    return config


def rewrite_fabric_config_base_urls(agent_config: dict[str, Any], gateway_url: str) -> dict[str, Any]:
    """Return a copy of *agent_config* with Platform URLs rebased onto *gateway_url*.

    Rewrites ``models.*.base_url`` and harness ``model.base_url`` when the URL
    points at the Inference Gateway. Legacy ``settings.base_url`` values are
    also supported. ATIF, ATOF and OpenTelemetry trace, log and metric endpoints
    in authoring and translated Relay configs that point at Intake are rewritten the same
    way, which lands them on the loopback auth proxy when there is one.

    Every rewrite is keyed on the platform route prefix in the path, whatever
    host the author named: ``localhost``, a Compose service, the public ingress
    and ``host.docker.internal`` all mean "the platform" and all have to reach
    it from the container with the job's identity. Every rewrite takes
    *gateway_url*'s scheme as well as its host. URLs that point elsewhere -- a
    third-party model API, a collector the agent chose for itself -- are left
    unchanged.
    """
    reachable = urlsplit(gateway_url.rstrip("/"))
    reachable_origin = f"{reachable.scheme}://{reachable.netloc}"
    config = copy.deepcopy(agent_config)
    for model_config in model_configs(config):
        if not isinstance(model_config, dict):
            continue
        current = model_config.get("base_url")
        if is_gateway_url(current):
            model_config["base_url"] = f"{reachable_origin}{urlsplit(current).path}"
        settings = model_config.get("settings")
        current = settings.get("base_url") if isinstance(settings, dict) else None
        if isinstance(settings, dict) and is_gateway_url(current):
            settings["base_url"] = f"{reachable_origin}{urlsplit(current).path}"

    for exporter, key in telemetry_url_fields(config):
        endpoint = exporter.get(key)
        if not isinstance(endpoint, str):
            continue
        parts = urlsplit(endpoint)
        if not parts.path.startswith("/apis/intake/"):
            continue
        if parts.scheme in {"ws", "wss"}:
            scheme = "wss" if reachable.scheme == "https" else "ws"
        elif parts.scheme in {"http", "https"}:
            scheme = reachable.scheme
        else:
            continue
        exporter[key] = parts._replace(scheme=scheme, netloc=reachable.netloc).geturl()
    return config


def _is_fabric_agent_config(agent_config: dict[str, Any]) -> bool:
    return agent_config.get("config_format") == NEMO_AGENTS_SPEC_CONFIG_FORMAT


def build_container_resources(resources: ComputeResources | None, *, mode: DeploymentMode) -> ResourceRequirements:
    """Compile a snapshotted compute spec into the container's k8s resources.

    k8s passes both requests and limits through. Docker has no notion of
    scheduling requests, so requests are consolidated into limits (limits win on
    key collision). Returns an empty ``ResourceRequirements`` when no compute
    spec was snapshotted (platform default).
    """
    if resources is None:
        return ResourceRequirements()
    if mode == "docker":
        consolidated = {**resources.requests, **resources.limits}
        return ResourceRequirements(limits=consolidated, requests={})
    return ResourceRequirements(limits=dict(resources.limits), requests=dict(resources.requests))


class ReservedSecretEnvVarError(ValueError):
    """A secret env var name collides with a platform-generated container env var."""


class ImageEntrypointUnsupportedError(ValueError):
    """``use_image_entrypoint`` was requested for a mode whose substrate ignores the entrypoint."""


def image_entrypoint_unsupported_message(mode: str) -> str:
    """Return the user-facing error for ``use_image_entrypoint`` on *mode*."""
    return (
        f"use_image_entrypoint is not supported for deployment_mode {mode!r}: the sandbox does not "
        "run the image ENTRYPOINT/CMD, so the platform must inject the serve "
        "command. Deploy without use_image_entrypoint, or use deployment_mode 'docker' or 'k8s'."
    )


def _secret_env_vars(
    secrets: dict[str, str] | None,
    *,
    workspace: str,
    reserved_env_var_names: frozenset[str] = _RESERVED_ENV_VAR_NAMES,
) -> list[EnvVar]:
    """Compile resolved secret references into secret-backed container env vars.

    ``secrets`` maps ENV_VAR_NAME -> "workspace/secret-name" (an unqualified
    name resolves against the deployment ``workspace``). Each entry becomes an
    ``EnvVar`` carrying a ``secret_ref`` (never a plaintext value); the
    deployments-plugin substrate materializes the value at deploy time.

    Raises :class:`ReservedSecretEnvVarError` when a secret name collides with a
    platform-generated env var (see ``_RESERVED_ENV_VAR_NAMES``): such a
    collision behaves inconsistently across substrates, so it is rejected up
    front rather than silently shadowing platform wiring.
    """
    if not secrets:
        return []
    reserved = sorted(name for name in secrets if name in reserved_env_var_names)
    if reserved:
        raise ReservedSecretEnvVarError(
            "Environment secret variable name(s) collide with platform-reserved container env vars: "
            f"{', '.join(reserved)}. Rename the secret env var(s) to avoid "
            f"{', '.join(sorted(reserved_env_var_names))}."
        )
    env_vars: list[EnvVar] = []
    for env_name, ref in secrets.items():
        secret_workspace, secret_name = parse_qualified_name(ref, default_workspace=workspace)
        env_vars.append(EnvVar(name=env_name, secretRef=SecretRef(workspace=secret_workspace, name=secret_name)))
    return env_vars


def _fabric_config_mount_path(config_mount_path: str) -> str:
    parent = str(PurePosixPath(config_mount_path).parent)
    if parent in ("", "."):
        return f"/{AGENT_CONFIG_FILENAME}"
    return f"{parent}/{AGENT_CONFIG_FILENAME}"


def _serve_executable(name: str, *, mode: DeploymentMode) -> str:
    """Return *name* as the serve command's executable for *mode*."""
    if mode == "openshell":
        return f"{_AGENT_IMAGE_VENV_BIN}/{name}"
    return name


def _fabric_server_cli_args(*, config_path: str, port: int) -> list[str]:
    # If this launch path forwards an idle-timeout override, the gateway must
    # use the same deployment-sourced value when computing ``expires_at``.
    return [
        "-m",
        _FABRIC_SERVER_MODULE,
        "--agent-config",
        config_path,
        "--host",
        "0.0.0.0",
        "--port",
        str(port),
    ]


def executor_for_mode(config: DeploymentsRunnerConfig, mode: DeploymentMode) -> str | None:
    """Resolve the named deployments-plugin executor for *mode*."""
    if mode == "docker":
        return config.docker_executor or config.default_executor
    if mode == "k8s":
        return config.k8s_executor or config.default_executor
    if mode == "openshell":
        return config.openshell_executor or config.default_executor
    if mode == "opensandbox":
        return config.opensandbox_executor or config.default_executor
    return config.default_executor


def executor_backend(name: str | None) -> str | None:
    """Return the backend key the deployments plugin would run *name* on.

    An unset name is not "no executor": ``ExecutorRegistry.resolve`` falls back to
    the deployments plugin's own ``default_executor``, so resolving it here is what
    makes the mode check see the executor that will actually run.
    """
    entry = _executor_entry(_resolve_executor_name(name))
    return entry.backend if entry else None


def _resolve_executor_name(name: str | None) -> str | None:
    return name or DeploymentsConfig.get().default_executor


def _executor_entry(name: str | None) -> ExecutorConfigEntry | None:
    if not name:
        return None
    return next((entry for entry in DeploymentsConfig.get().executors if entry.name == name), None)


def openshell_platform_egress_url(executor: str | None) -> str | None:
    """Return the platform URL a sandbox on openshell *executor* reaches, or None.

    Built from the executor's ``platform_egress`` host and port, the one platform
    route its sandbox policy allows. None when the executor is not an openshell
    executor or grants no platform egress (``platform_egress: null``).
    """
    entry = _executor_entry(_resolve_executor_name(executor))
    if entry is None or entry.backend != "openshell":
        return None
    egress = OpenShellExecutorConfig.model_validate(entry.config).platform_egress
    if egress is None:
        return None
    host = f"[{egress.host}]" if ":" in egress.host and not egress.host.startswith("[") else egress.host
    return f"http://{host}:{egress.port}"


def opensandbox_platform_egress_url(executor: str | None) -> str | None:
    """Return the platform URL a sandbox on opensandbox *executor* reaches, or None."""
    entry = _executor_entry(_resolve_executor_name(executor))
    if entry is None or entry.backend != "opensandbox":
        return None
    egress = OpenSandboxExecutorConfig.model_validate(entry.config).platform_egress
    return egress.url() if egress is not None else None


def _platform_egress_url(executor: str | None, mode: DeploymentMode) -> str | None:
    if mode == "openshell":
        return openshell_platform_egress_url(executor)
    if mode == "opensandbox":
        return opensandbox_platform_egress_url(executor)
    return None


def require_executor_matches_mode(executor: str | None, mode: DeploymentMode) -> None:
    """Refuse a container mode that would run somewhere other than it names.

    ``executor_for_mode`` falls back to ``default_executor``, so asking for k8s
    where none is configured silently lands on docker: the deployment reports
    running while nothing exists in the cluster, and a k8s-only failure cannot
    reproduce. The backend keys and the deployment modes share a vocabulary, so
    the mismatch is checkable here rather than discoverable by counting pods.
    """
    backend = executor_backend(executor)
    if backend is None or backend == mode:
        return
    raise _backend_mismatch(executor, backend, mode)


def _backend_mismatch(executor: str | None, backend: str, mode: DeploymentMode) -> ValueError:
    alternative = f", or deploy with deployment_mode {backend!r}" if backend in CONTAINER_DEPLOYMENT_MODES else ""
    return ValueError(
        f"deployment_mode {mode!r} resolved to executor {executor!r}, which runs on "
        f"{backend!r}. Set 'agents.deployments.{mode}_executor' to an executor whose backend "
        f"is {mode!r}{alternative}."
    )


def require_deployment_mode_available(agents_config: AgentsConfig, mode: DeploymentMode) -> None:
    """Refuse a mode that could not run, before a deployment is persisted for it."""
    if mode == "subprocess":
        if not agents_config.resolved_subprocess_enabled():
            raise ValueError(
                "deployment_mode 'subprocess' is disabled on this platform. Use a container mode "
                f"({', '.join(sorted(CONTAINER_DEPLOYMENT_MODES))}), or set 'agents.subprocess_enabled: true'."
            )
        return
    executor = _resolve_executor_name(executor_for_mode(agents_config.deployments, mode))
    entry = _executor_entry(executor)
    if entry is None:
        if executor:
            raise ValueError(
                f"deployment_mode {mode!r} resolved to executor {executor!r}, which is not listed "
                "in 'deployments.executors'."
            )
        raise ValueError(
            f"deployment_mode {mode!r} has no executor. Set 'agents.deployments.{mode}_executor' or "
            "'agents.deployments.default_executor'."
        )
    if entry.backend != mode:
        raise _backend_mismatch(entry.name, entry.backend, mode)
    if mode == "docker":
        try:
            docker_host = DockerExecutorConfig.model_validate(entry.config).docker_host
        except ValidationError as exc:
            logger.debug("Docker executor %r has invalid config: %s", entry.name, exc)
            raise ValueError(f"Docker executor {entry.name!r} has an invalid configuration.") from exc
        try:
            require_docker(docker_host=docker_host)
        except CapabilityUnavailableError as exc:
            logger.debug("Docker executor %r is unavailable: %s", entry.name, exc)
            # The probe result is cached per process, as the deployments plugin's executor registry is.
            raise ValueError(
                f"The Docker daemon for executor {entry.name!r} was unreachable when last checked. "
                "Start Docker, then restart the platform."
            ) from exc


def docker_resource_scope(agents_config: AgentsConfig) -> str:
    """The docker executor's resource scope, so images built for it are swept only by this platform."""
    entry = _executor_entry(_resolve_executor_name(executor_for_mode(agents_config.deployments, "docker")))
    if entry is None or entry.backend != "docker":
        return DEFAULT_RESOURCE_SCOPE
    try:
        return DockerExecutorConfig.model_validate(entry.config).resource_scope
    except ValidationError:
        return DEFAULT_RESOURCE_SCOPE


_HTTP_PROTOCOLS = frozenset({"http", "https"})


def _project_endpoints(deployment: Deployment) -> list[Endpoint]:
    """Map deployments-plugin endpoints onto the agents entity Endpoint model."""
    return [Endpoint.model_validate(ep.model_dump()) for ep in deployment.endpoints]


def _primary_http_url(endpoints: list[Endpoint]) -> str:
    return next((ep.url for ep in endpoints if ep.protocol in _HTTP_PROTOCOLS and ep.url), "")


def _info_from_deployment(deployment: Deployment) -> DeploymentInfo:
    endpoints = _project_endpoints(deployment)
    info = DeploymentInfo(
        name=deployment.name,
        status=map_status(deployment.status),
        endpoint=_primary_http_url(endpoints),
        endpoints=endpoints,
    )
    if info.status == "failed":
        info.error = deployment.status_message or "Deployment failed."
    elif info.status == "deleting":
        info.error = deployment.status_message
    return info


def build_deployment_config(
    *,
    name: str,
    workspace: str,
    image: str,
    port: int,
    agent_config: dict[str, Any],
    platform_base_url: str,
    config_mount_path: str,
    mode: DeploymentMode,
    plugin_wheels_init_image: str | None = None,
    labels: dict[str, str] | None = None,
    auth_proxy_identity: str | None = None,
    auth_proxy_on_behalf_of: str | None = None,
    config_files: list[ConfigFile] | None = None,
    resources: ComputeResources | None = None,
    secrets: dict[str, str] | None = None,
    use_image_entrypoint: bool = False,
    workload_identity_enabled: bool = False,
    readiness_probe_timeout_seconds: int = 1,
    readiness_probe_failure_threshold: int = 12,
) -> DeploymentConfig:
    """Compile an agent into a long-running ``DeploymentConfig`` (Always).

    *agent_config* is either a NAT workflow config or a Platform-owned Fabric spec.
    NAT workflow configs start ``nat start fastapi`` with workflow YAML at
    *config_mount_path*. Fabric configs start
    ``python -m nemo_agents_plugin.fabric.server`` with ``agent.yaml`` beside the
    NAT config directory. ``openshell`` names the executable by its absolute path
    in the agent image venv. When ``use_image_entrypoint`` is true, the generated
    DeploymentConfig leaves command/args empty so the image ENTRYPOINT/CMD runs
    instead; ``openshell`` rejects that because its sandbox supervisor ignores the
    entrypoint. Docker mode materializes config from env because the docker backend
    ignores ``config_files``; k8s mounts ``config_files`` via ConfigMap subPath.
    The main container binds ``0.0.0.0`` and exposes a readiness probe on
    ``/health``.

    The caller is responsible for rebasing inference ``base_url`` values in
    *agent_config* to a container-reachable gateway before calling this helper.

    ``platform_base_url`` is the container-reachable platform origin used to
    build the Inference Gateway URL. It is also exported as ``NHX_BASE_URL`` so
    SDK calls from inside the agent use the same platform instead of falling
    back to a baked or host CLI context.

    Raises:
        ImageEntrypointUnsupportedError: *use_image_entrypoint* with a *mode* that
            cannot run the image entrypoint.
    """
    if use_image_entrypoint and not supports_image_entrypoint(mode):
        raise ImageEntrypointUnsupportedError(image_entrypoint_unsupported_message(mode))
    is_fabric = _is_fabric_agent_config(agent_config)
    config_yaml = yaml.safe_dump(agent_config, sort_keys=False)
    config_path = _fabric_config_mount_path(config_mount_path) if is_fabric else config_mount_path
    resolved_config_files = config_files or [ConfigFile(path=config_path, content=config_yaml)]
    env = [
        EnvVar(name="NHX_WORKSPACE", value=workspace),
        EnvVar(name="NHX_AGENT_NAME", value=name),
        EnvVar(name="NHX_BASE_URL", value=platform_base_url.rstrip("/")),
    ]
    if is_fabric:
        env.append(EnvVar(name=_AGENT_CONFIG_PATH_ENV, value=config_path))
        env.extend(
            EnvVar(name=env_name, value=env_value)
            for env_name, env_value in platform_gateway_credential_env(agent_config).items()
        )
    else:
        env.append(EnvVar(name=_NAT_CONFIG_ENV, value=config_mount_path))
    # Secret-backed env vars from the resolved environment: emitted as
    # secret_ref (never plaintext). The deployments-plugin substrate resolves
    # them (docker) or mounts a managed Secret via envFrom (k8s).
    reserved_env_var_names = (
        _IMAGE_ENTRYPOINT_RESERVED_ENV_VAR_NAMES if use_image_entrypoint else _RESERVED_ENV_VAR_NAMES
    )
    env.extend(_secret_env_vars(secrets, workspace=workspace, reserved_env_var_names=reserved_env_var_names))
    volume_mounts: list[VolumeMount] = []
    init_containers: list[Container] = []

    # K8s only: init container stages workspace plugin wheels into a shared volume.
    # Docker backend rejects init_containers in v1. The full wheel-source contract is a follow-up.
    # Constructors use camelCase aliases (ty + pydantic alias validation).
    if mode == "k8s" and plugin_wheels_init_image:
        volume_mounts.append(VolumeMount(name=_PLUGIN_WHEELS_VOLUME, mountPath=_PLUGIN_WHEELS_MOUNT, readOnly=True))
        init_containers.append(
            Container(
                name="plugin-wheels",
                image=plugin_wheels_init_image,
                command=["sh", "-c"],
                args=[
                    f"echo 'plugin-wheels init stub' "
                    f"&& mkdir -p {_PLUGIN_WHEELS_MOUNT} && touch {_PLUGIN_WHEELS_MOUNT}/.ready"
                ],
            ).model_copy(
                update={
                    "volume_mounts": [
                        VolumeMount(name=_PLUGIN_WHEELS_VOLUME, mountPath=_PLUGIN_WHEELS_MOUNT, readOnly=False)
                    ]
                }
            )
        )
        env.append(EnvVar(name="PYTHONPATH", value=_PLUGIN_WHEELS_MOUNT))

    if use_image_entrypoint:
        server_command = []
        server_args = []
        env.append(EnvVar(name="PORT", value=str(port)))
    elif is_fabric:
        server_command = [_serve_executable("python", mode=mode)]
        server_args = _fabric_server_cli_args(config_path=config_path, port=port)
    else:
        server_command = [_serve_executable("nat", mode=mode), "start", "fastapi"]
        server_args = [
            "--config_file",
            config_path,
            "--host",
            "0.0.0.0",
            "--port",
            str(port),
        ]

    command = server_command
    args = server_args

    container = Container(
        name=_CONTAINER_NAME,
        image=image,
        command=command,
        args=args,
        ports=[ContainerPort(name=_HTTP_PORT_NAME, containerPort=port)],
        env=env,
    ).model_copy(
        update={
            "volume_mounts": volume_mounts,
            "resources": build_container_resources(resources, mode=mode),
            "readiness_probe": Probe(
                httpGet=HTTPGetAction(path="/health", port=port),
                initialDelaySeconds=2,
                periodSeconds=5,
                timeoutSeconds=readiness_probe_timeout_seconds,
                failureThreshold=readiness_probe_failure_threshold,
            ),
        }
    )

    workload_identity = (
        WorkloadIdentitySpec(
            enabled=True,
            workloadKind="agent_deployment",
            workloadId=name,
            tokenAudience=get_workload_identity_token_audience(),
        )
        if workload_identity_enabled
        else None
    )

    # Request the auth-proxy sidecar via the DeploymentConfig flags; the
    # deployments plugin compiles and injects it (and no-ops when auth is off).
    return DeploymentConfig(
        name=name,
        workspace=workspace,
        containers=[container],
        labels=labels or {},
    ).model_copy(
        update={
            "init_containers": init_containers,
            "config_files": resolved_config_files,
            "restart_policy": "Always",
            "auth_proxy_sidecar": auth_proxy_identity is not None,
            "auth_proxy_sidecar_identity": auth_proxy_identity,
            "auth_proxy_sidecar_on_behalf_of": auth_proxy_on_behalf_of,
            "workload_identity": workload_identity,
        }
    )


class DeploymentsRunnerBackend(RunnerBackend):
    """Runs agent deployments as containers via the nemo-deployments plugin."""

    def __init__(self, config: AgentsConfig) -> None:
        self._config: DeploymentsRunnerConfig = config.deployments
        self._executor_registry: ExecutorRegistry | None = None
        self._executor_registry_lock = asyncio.Lock()
        self._executor_registry_task: asyncio.Task[ExecutorRegistry] | None = None

    @asynccontextmanager
    async def _entity_client(self) -> AsyncGenerator[NemoEntitiesClient]:
        # The controller and API share this backend but run on different event
        # loops. Create and close each operation's client on its calling loop
        # rather than retaining a transport initialized by another loop.
        async with get_async_nemo_client(as_service="agents", internal=True) as client:
            yield NemoEntitiesClient(AsyncEntitiesClient.from_client(client))

    def _build_registry(self) -> ExecutorRegistry:
        config = DeploymentsConfig.get()
        specs = [ExecutorSpec(name=e.name, backend=e.backend, config=e.config) for e in config.executors]
        if specs:
            client = get_async_nemo_client(as_service="deployments", internal=True)
            return ExecutorRegistry.from_config(
                client,
                specs,
                default_executor=config.default_executor,
            )
        return ExecutorRegistry.empty()

    async def _registry(self) -> ExecutorRegistry:
        if self._executor_registry is not None:
            return self._executor_registry
        async with self._executor_registry_lock:
            if self._executor_registry is not None:
                return self._executor_registry
            if self._executor_registry_task is None:
                self._executor_registry_task = asyncio.create_task(asyncio.to_thread(self._build_registry))
            task = self._executor_registry_task
        registry: ExecutorRegistry | None = None
        try:
            registry = await task
        finally:
            async with self._executor_registry_lock:
                if registry is not None and self._executor_registry is None:
                    self._executor_registry = registry
                if self._executor_registry_task is task:
                    self._executor_registry_task = None
        assert self._executor_registry is not None
        return self._executor_registry

    async def deployment_backends(self) -> list[DeploymentBackend]:
        return (await self._registry()).all_backends()

    async def create_deployment(
        self,
        workspace: str,
        name: str,
        config: dict[str, Any],
        port: int,
        *,
        agent: str = "",
        source_fileset: FilesetRef | None = None,
        image: str | None = None,
        deployment_mode: DeploymentMode = "docker",
        created_by: str | None = None,
        auth_context: AuthContext | None = None,
        resources: ComputeResources | None = None,
        secrets: dict[str, str] | None = None,
        providers: dict[str, GatewayProviderBinding] | None = None,
        use_image_entrypoint: bool = False,
    ) -> DeploymentInfo:
        """Create DeploymentConfig + Deployment entities for the agent container."""
        del port  # Host port is allocated by the deployments executor, not agents.
        if providers and deployment_mode != "openshell":
            return DeploymentInfo(name=name, status="failed", error="Gateway providers require OpenShell execution.")
        if deployment_mode not in CONTAINER_DEPLOYMENT_MODES:
            return DeploymentInfo(
                name=name,
                status="failed",
                error=f"DeploymentsRunnerBackend does not support deployment_mode={deployment_mode!r}.",
            )
        if use_image_entrypoint and not supports_image_entrypoint(deployment_mode):
            error = image_entrypoint_unsupported_message(deployment_mode)
            logger.error("Refusing to deploy agent %r: %s", name, error)
            return DeploymentInfo(name=name, status="failed", error=error)

        executor = executor_for_mode(self._config, deployment_mode)
        try:
            require_executor_matches_mode(executor, deployment_mode)
        except ValueError as exc:
            logger.error("Refusing to deploy agent %r: %s", name, exc)
            return DeploymentInfo(name=name, status="failed", error=str(exc))

        resolved_image = image or self._config.default_image
        if not resolved_image:
            return DeploymentInfo(
                name=name,
                status="failed",
                error="No container image provided and no deployments.default_image configured.",
            )

        # Deployment resolution injects the platform's own base URL, which is not
        # necessarily reachable from inside the agent container. Rebase it onto a
        # container-reachable address.
        try:
            internal_base_url = self._config.k8s_internal_base_url or get_internal_base_url()
            gateway = resolve_agent_gateway_url(
                get_base_url(),
                mode=deployment_mode,
                override=self._config.gateway_url_override,
                internal_base_url=internal_base_url,
                platform_egress_url=_platform_egress_url(executor, deployment_mode),
            )
        except UnreachableGatewayURLError as exc:
            logger.error("Refusing to deploy agent %r: %s", name, exc)
            return DeploymentInfo(name=name, status="failed", error=str(exc))

        # The deployments plugin owns auth-proxy/workload-identity mode selection;
        # the agent backend only applies the resulting plan to URL rewriting and
        # DeploymentConfig generation.
        auth_plan = plan_deployment_auth(
            service_identity=_AUTH_PROXY_IDENTITY,
            on_behalf_of=created_by or None,
            auth_context=auth_context,
            workload_name=name,
            workload_label="Agent deployment",
        )
        if auth_plan.error is not None:
            logger.error("Refusing to deploy agent %r: %s", name, auth_plan.error)
            return DeploymentInfo(name=name, status="failed", error=auth_plan.error)
        if auth_plan.warning is not None:
            logger.warning(auth_plan.warning)

        is_fabric = _is_fabric_agent_config(config)
        rewrite_target = auth_plan.auth_proxy_base_url or gateway

        if is_fabric:
            # Wire the trajectory export before the rebase below, so the
            # endpoint it produces is rewritten for reachability alongside the
            # inference URLs. No header_env here: the auth-proxy sidecar stamps
            # identity on the way out, which is why the workload needs none.
            # config is the caller's deployment entity; rewrite_fabric_config_base_urls
            # deep-copies for the same reason, and wiring runs before it.
            if supports_intake_atif_export(config):
                config = copy.deepcopy(config)
                configure_intake_atif_export(config, workspace=workspace, base_url=rewrite_target)
            config = rewrite_fabric_config_base_urls(config, rewrite_target)
        else:
            config = rewrite_config_base_urls(config, rewrite_target)

        deployment_labels = {
            "nemo.agents/deployment": name,
            "nemo.agents/mode": deployment_mode,
        }
        if is_fabric:
            deployment_labels["nemo.agents/runtime"] = "fabric"

        staged_config_files: list[ConfigFile] | None = None
        staged_spec: SpecRevision | None = None
        if is_fabric and (agent or source_fileset):
            agent_yaml_path = _fabric_config_mount_path(self._config.config_mount_path)
            try:
                client = get_async_nemo_client(
                    as_service="agents", internal=True, on_behalf_of=staging_principal(auth_context)
                )
                files_client = AsyncFilesClient.from_client(client)
                staged_config_files, staged_spec = await stage_with_spec_revision(
                    files_client,
                    workspace=workspace,
                    agent_name=agent,
                    source_fileset=source_fileset,
                    stage=lambda: stage_fabric_ethos_config_files(
                        workspace=workspace,
                        agent_name=agent,
                        rewritten_agent_config=config,
                        agent_yaml_path=agent_yaml_path,
                        files_client=files_client,
                        source_fileset=source_fileset,
                    ),
                )
            except FabricArtifactStagingError as exc:
                logger.error("Refusing to deploy Fabric agent %r: %s", name, exc)
                return DeploymentInfo(name=name, status="failed", error=str(exc))

        try:
            deployment_config = build_deployment_config(
                name=name,
                workspace=workspace,
                image=resolved_image,
                port=self._config.container_port,
                agent_config=config,
                platform_base_url=gateway,
                config_mount_path=self._config.config_mount_path,
                mode=deployment_mode,
                plugin_wheels_init_image=self._config.plugin_wheels_init_image,
                labels=deployment_labels,
                auth_proxy_identity=auth_plan.auth_proxy_identity,
                auth_proxy_on_behalf_of=auth_plan.auth_proxy_on_behalf_of,
                config_files=staged_config_files,
                resources=resources,
                secrets=secrets,
                use_image_entrypoint=use_image_entrypoint,
                workload_identity_enabled=auth_plan.workload_identity_enabled,
                readiness_probe_timeout_seconds=self._config.readiness_probe_timeout_seconds,
                readiness_probe_failure_threshold=self._config.readiness_probe_failure_threshold,
            )
        except (ReservedSecretEnvVarError, ImageEntrypointUnsupportedError) as exc:
            logger.error("Refusing to deploy agent %r: %s", name, exc)
            return DeploymentInfo(name=name, status="failed", error=str(exc))
        deployment_config.gateway_providers = providers or {}
        async with self._entity_client() as entities:
            created_config = await entities.create(deployment_config)
            try:
                deployment = Deployment(
                    name=name,
                    workspace=workspace,
                    deployment_config=name,
                    executor=executor,
                    desired_state="READY",
                    status="PENDING",
                ).with_auth_context(auth_context)
                await entities.create(deployment)
            except Exception:
                # Avoid orphaning the config if Deployment create fails.
                try:
                    await entities.delete_by_id(
                        DeploymentConfig, created_config.id, expected_db_version=created_config.db_version
                    )
                except Exception:
                    logger.exception(
                        "Failed to clean up DeploymentConfig '%s/%s' after Deployment create failure",
                        workspace,
                        name,
                    )
                raise

            logger.info(
                "Created deployment entities '%s/%s' (image=%s, mode=%s)",
                workspace,
                name,
                resolved_image,
                deployment_mode,
            )
            return DeploymentInfo(name=name, status="starting", endpoint="", endpoints=[], staged_spec=staged_spec)

    async def get_deployment_status(self, workspace: str, name: str) -> DeploymentInfo | None:
        async with self._entity_client() as entities:
            try:
                deployment = await entities.get(Deployment, name=name, workspace=workspace)
            except NemoEntityNotFoundError:
                return None
            return _info_from_deployment(deployment)

    async def delete_deployment(self, workspace: str, name: str) -> bool:
        """Tear down plugin Deployment (+ Config).

        Returns ``True`` when the Deployment is gone and DeploymentConfig has
        been deleted (or was already absent) — the agents controller may then
        remove ``AgentDeployment``. Returns ``False`` when the Deployment is
        still present so a later reconcile can finish cleanup. A timed-out
        delete is left FAILED; only a new user delete reopens it.
        """
        async with self._entity_client() as entities:
            deployment_present = False
            try:
                deployment = await entities.get(Deployment, name=name, workspace=workspace)
                if deployment.delete_timed_out():
                    return False
                if deployment.status != "DELETING":
                    deployment.status = "DELETING"
                    deployment.desired_state = "STOPPED"
                    await entities.update(deployment)
                deployment_present = True
            except NemoEntityNotFoundError:
                pass

            try:
                deployment_config = await entities.get(DeploymentConfig, name=name, workspace=workspace)
            except NemoEntityNotFoundError:
                deployment_config = None

            if deployment_present:
                gone = await self._wait_for_deployment_gone(workspace, name)
                if not gone:
                    logger.warning(
                        "Deployment '%s/%s' still present after %.1fs; keeping AgentDeployment "
                        "and DeploymentConfig so teardown can finish on a later reconcile.",
                        workspace,
                        name,
                        _DELETE_CONFIG_WAIT_S,
                    )
                    return False

            if deployment_config is not None:
                try:
                    deployment_config = await entities.get_by_id(DeploymentConfig, deployment_config.id)
                    await entities.delete_by_id(
                        DeploymentConfig, deployment_config.id, expected_db_version=deployment_config.db_version
                    )
                except NemoEntityNotFoundError:
                    pass
                except NemoEntityConflictError:
                    logger.warning(
                        "Deployment config '%s/%s' changed during deletion; will retry next reconcile", workspace, name
                    )
                    return False
            return True

    async def _wait_for_deployment_gone(self, workspace: str, dep_name: str) -> bool:
        """Return True if the Deployment entity disappears within the wait budget."""
        async with self._entity_client() as entities:
            deadline = monotonic() + _DELETE_CONFIG_WAIT_S
            while monotonic() < deadline:
                try:
                    await entities.get(Deployment, name=dep_name, workspace=workspace)
                except NemoEntityNotFoundError:
                    return True
                await async_sleep(_DELETE_CONFIG_POLL_S)
            return False

    async def list_deployments(self, workspace: str | None = None) -> list[DeploymentInfo]:
        async with self._entity_client() as entities:
            result = await entities.list(Deployment, workspace=workspace or "-")
            return [_info_from_deployment(deployment) for deployment in result.data]

    async def health_check(self, endpoint: str) -> bool:
        # Container modes trust the deployments-plugin readiness projection; the
        # agents controller should not call this for container modes. Kept for ABC parity.
        del endpoint
        return False

    async def get_logs(self, *, workspace: str, name: str, tail: int = 100) -> LogResult:
        """Fetch container logs through the deployments plugin backend.

        Agents container deployments are projected as deployments-plugin
        ``Deployment`` entities with the same ``(workspace, name)``. The
        deployments backend already knows how to read Docker/Kubernetes pod logs;
        bridge to that implementation so Studio and ``nemo agents`` API callers
        don't have to shell out to substrate-specific CLIs.
        """
        async with self._entity_client() as entities:
            try:
                deployment = await entities.get(Deployment, name=name, workspace=workspace)
                deployment_config = await entities.get(
                    DeploymentConfig, name=deployment.deployment_config, workspace=workspace
                )
            except NemoEntityNotFoundError:
                return LogResult(lines=[])
            if deployment_config.labels.get("nemo.agents/deployment") != name:
                logger.warning("Refusing to read non-agent deployment logs")
                return LogResult(lines=[])
        try:
            backend = (await self._registry()).resolve(deployment.executor)
        except Exception as exc:
            logger.exception("Failed to resolve deployment log backend")
            raise RuntimeError("Failed to resolve deployment log backend.") from exc
        return await backend.get_logs(workspace=workspace, name=name, tail=tail)

    def get_log_location(self, workspace: str, name: str) -> LogLocation:
        del workspace, name
        return ExternalLog(hint="Inspect container logs via the deployments plugin or substrate CLI.")

    async def shutdown(self) -> None:
        if self._executor_registry_task is not None and not self._executor_registry_task.done():
            self._executor_registry_task.cancel()
        self._executor_registry_task = None
        if self._executor_registry is not None:
            self._executor_registry.shutdown_all()
        self._executor_registry = None
