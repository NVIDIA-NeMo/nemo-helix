# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import datetime
import json
import logging
import os
import re
from abc import ABC, abstractmethod
from bisect import bisect_right
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import Enum
from time import monotonic
from typing import Generic, Literal, Optional, TypeVar
from urllib.parse import SplitResult, quote, urlsplit

import nhx.common.auth.workload_identity as _workload_identity
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import NemoClientError
from nemo_helix_plugin.client.errors import NotFoundError as ClientNotFoundError
from nemo_helix_plugin.jobs import execution_profiles as _execution_profiles
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.constants import (
    JOB_LAUNCHER_CONSOLE_LOGS_ENVVARS,
    NHX_JOB_LAUNCHER_APPLICATION_LOG_ENVVAR,
    NHX_JOB_LAUNCHER_CONSOLE_LOGS_ENDPOINT_ENVVAR,
    NHX_JOB_LAUNCHER_CONSOLE_LOGS_INSECURE_ENVVAR,
    NHX_JOB_LAUNCHER_CONSOLE_LOGS_PROTOCOL_ENVVAR,
    NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT_ENVVAR,
    NHX_JOB_LOG_SOURCE_ENVVAR,
)
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from nemo_helix_plugin.jobs.types import HelixJobStepResponse, HelixJobStepWithContext
from nemo_helix_plugin.refs import parse_entity_ref
from nhx.common.auth import WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR
from nhx.common.auth.models import NHX_PRINCIPAL_ENVVAR
from nhx.common.config.base import (
    LOOPBACK_ADDRESSES,
    NHX_CONFIG_WARNINGS_DISABLED_ENV_VAR,
    HelixConfig,
    determine_loopback_override,
    get_common_service_config,
)
from nhx.common.jobs.constants import (
    CONFIG_TASK_STORAGE_PATH_ENVVAR,
    EPHEMERAL_TASK_STORAGE_PATH_ENVVAR,
    NEMO_JOB_ARTIFACT_BASE_PATH_ENVVAR,
    NEMO_JOB_ATTEMPT_ID_ENVVAR,
    NEMO_JOB_FILESET_ENVVAR,
    NEMO_JOB_ID_ENVVAR,
    NEMO_JOB_SECRETS_ENVVAR,
    NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR,
    NEMO_JOB_STEP_ENVVAR,
    NEMO_JOB_TASK_ENVVAR,
    NEMO_JOB_UID_ENVVAR,
    NEMO_JOB_WORKSPACE_ENVVAR,
    PERSISTENT_JOB_STORAGE_PATH_ENVVAR,
    TASK_CONFIG_ENVVAR,
)
from nhx.common.observability.otel import settings as otel_settings
from nhx.common.platform_endpoint import parse_platform_endpoint
from nhx.core.jobs.app.constants import DEFAULT_PROFILE as DEFAULT_PROFILE
from nhx.core.jobs.app.constants import DEFAULT_PROVIDER as DEFAULT_PROVIDER
from nhx.core.jobs.app.constants import (
    JOB_ATTEMPT_ID_LABEL,
    JOB_ID_LABEL,
    JOB_MANAGED_BY_JOBS_CONTROLLER,
    JOB_MANAGED_BY_LABEL,
    JOB_STEP_ID_LABEL,
    JOB_STEP_NAME_LABEL,
    JOB_TYPE_JOB,
    JOB_TYPE_LABEL,
    JOB_WORKSPACE_ID_LABEL,
)
from nhx.core.jobs.app.lifecycle import active_ttl_anchor, ensure_aware, step_provider_profile
from nhx.core.jobs.app.providers import ComputeResources
from nhx.core.jobs.app.schemas import HelixJobEnvironmentVariable
from nhx.core.jobs.entities import get_step_spec_name, is_final_platform_step
from pydantic import BaseModel, model_validator

logger = logging.getLogger(__name__)
# Steps in these states must not have a running workload.
STOPPED_STEP_STATUSES = frozenset((*HelixJobStatus.terminals(), HelixJobStatus.PAUSED))
CANCELLED_WORKLOAD_BATCH_SIZE = 5
CANCELLED_WORKLOAD_BUDGET_SECONDS = 2

WORKLOAD_IDENTITY_TOKEN_FILE_PATH = _workload_identity.WORKLOAD_IDENTITY_TOKEN_FILE_PATH
WORKLOAD_IDENTITY_VOLUME_NAME = _workload_identity.WORKLOAD_IDENTITY_VOLUME_NAME
WORKLOAD_IDENTITY_VOLUME_PATH = _workload_identity.WORKLOAD_IDENTITY_VOLUME_PATH
get_workload_identity_token_audience = _workload_identity.get_workload_identity_token_audience
is_workload_identity_token_exchange_enabled = _workload_identity.is_workload_identity_token_exchange_enabled

ExecutionProviderConfigT = TypeVar("ExecutionProviderConfigT")
ExecutionProfileConfigT = TypeVar("ExecutionProfileConfigT")


# The base ``JobExecutionProfileConfig`` lives in the shared plugin leaf node
# (imported above) so that both the server and the typed HTTP client agree on
# the wire shape.

JOB_LOGS_ENDPOINT_ENVVAR = _execution_profiles.JOB_LOGS_ENDPOINT_ENVVAR

RESERVED_MANAGED_JOB_AUTH_ENVIRONMENT_VARIABLE_NAMES: frozenset[str] = frozenset(
    {
        JOB_LOGS_ENDPOINT_ENVVAR,
        "NHX_ACCESS_TOKEN",
        "NHX_ACCESS_TOKEN_FILE",
        "NEMO_WORKLOAD_TOKEN",
        "NEMO_WORKLOAD_TOKEN_FILE",
        WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR,
        # Delegated identity and secret references are injected by the platform; a step must not override them.
        NHX_PRINCIPAL_ENVVAR,
        NEMO_JOB_SECRETS_ENVVAR,
    }
)

NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR = "NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT"
NHX_JOB_LAUNCHER_OTLP_LOGS_SOCKET_PATH_ENVVAR = "NHX_JOB_LAUNCHER_OTLP_LOGS_SOCKET_PATH"
NHX_JOB_LAUNCHER_OTLP_LOGS_TRANSPORT_ENVVAR = "NHX_JOB_LAUNCHER_OTLP_LOGS_TRANSPORT"

JOB_RUNTIME_SERVICE_NAMES = ("auth", "jobs", "files", "models", "secrets")


def job_runtime_service_url_envvar(service_name: str) -> str:
    """Return the env var name a job runtime reads for a platform service's URL."""
    return f"NHX_{service_name.upper()}_URL"


# Platform endpoints the backends inject (``get_job_runtime_shared_envvars``, ``to_shared_envvars`` and the
# launcher OTLP logs settings). The launcher sends the step's credentials to these, so a step must not override them.
RESERVED_MANAGED_JOB_PLATFORM_ENDPOINT_ENVIRONMENT_VARIABLE_NAMES: frozenset[str] = frozenset(
    {
        "NHX_BASE_URL",
        "NHX_ADVERTISED_BASE_URL",
        *(job_runtime_service_url_envvar(service_name) for service_name in JOB_RUNTIME_SERVICE_NAMES),
        NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR,
        NHX_JOB_LAUNCHER_OTLP_LOGS_SOCKET_PATH_ENVVAR,
        NHX_JOB_LAUNCHER_OTLP_LOGS_TRANSPORT_ENVVAR,
    }
)

RESERVED_MANAGED_JOB_ENVIRONMENT_VARIABLE_NAMES = (
    RESERVED_MANAGED_JOB_AUTH_ENVIRONMENT_VARIABLE_NAMES
    | RESERVED_MANAGED_JOB_PLATFORM_ENDPOINT_ENVIRONMENT_VARIABLE_NAMES
    | {
        NHX_JOB_LAUNCHER_APPLICATION_LOG_ENVVAR,
        NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT_ENVVAR,
        *JOB_LAUNCHER_CONSOLE_LOGS_ENVVARS,
    }
)

RESERVED_MANAGED_JOB_ENVIRONMENT_VARIABLE_PREFIXES: tuple[str, ...] = (
    "NEMO_WORKLOAD_",
    "NHX_WORKLOAD_",
    "NEMO_WORKFLOW_",
    "NHX_WORKFLOW_",
)

# Env var names set by the platform during job creation; user-provided profile environment must not conflict.
RESERVED_JOB_ENVIRONMENT_VARIABLE_NAMES: frozenset[str] = (
    frozenset(
        {
            # From nhx.common.jobs.constants
            CONFIG_TASK_STORAGE_PATH_ENVVAR,
            EPHEMERAL_TASK_STORAGE_PATH_ENVVAR,
            NEMO_JOB_ARTIFACT_BASE_PATH_ENVVAR,
            NEMO_JOB_ATTEMPT_ID_ENVVAR,
            NEMO_JOB_FILESET_ENVVAR,
            NEMO_JOB_ID_ENVVAR,
            NEMO_JOB_SECRETS_ENVVAR,
            NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR,
            NEMO_JOB_STEP_ENVVAR,
            NEMO_JOB_TASK_ENVVAR,
            NEMO_JOB_UID_ENVVAR,
            NEMO_JOB_WORKSPACE_ENVVAR,
            PERSISTENT_JOB_STORAGE_PATH_ENVVAR,
            TASK_CONFIG_ENVVAR,
            # Auth
            NHX_PRINCIPAL_ENVVAR,
            # Platform launcher logs
            JOB_LOGS_ENDPOINT_ENVVAR,
            # Platform shared envvars (to_shared_envvars with NHX_ prefix)
            NHX_CONFIG_WARNINGS_DISABLED_ENV_VAR,
        }
    )
    | RESERVED_MANAGED_JOB_ENVIRONMENT_VARIABLE_NAMES
)


def find_reserved_managed_job_environment_variable_names(env_names: Iterable[str]) -> list[str]:
    """Return user-provided managed-job env names reserved for platform-managed injection."""
    return sorted(
        {
            name
            for name in env_names
            if name in RESERVED_MANAGED_JOB_ENVIRONMENT_VARIABLE_NAMES
            or name.startswith(RESERVED_MANAGED_JOB_ENVIRONMENT_VARIABLE_PREFIXES)
        }
    )


_VALID_ENVIRONMENT_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ENVIRONMENT_VARIABLE_NAME_UNSAFE_CHARS = re.compile(r"[=\x00]")


def validate_no_reserved_managed_job_environment_variable_names(env_names: Iterable[str], *, source: str) -> None:
    """Reject user-provided platform-managed env names for managed jobs."""
    conflicting = find_reserved_managed_job_environment_variable_names(env_names)
    if conflicting:
        raise ValueError(f"{source} must not use platform-reserved managed environment keys: {conflicting}")


def validate_step_environment(environment: Iterable[HelixJobEnvironmentVariable], *, source: str) -> None:
    """Reject platform-reserved step env names, unsafe names, and non-identifier secret-backed names.

    Secret-backed names are joined into NEMO_JOB_SECRETS with ``,`` and ``=`` separators, so they must
    be plain identifiers. Every name is later rendered as ``NAME=value`` (docker), so ``=`` or NUL in a
    name could shift that boundary and spoof a reserved name such as NHX_PRINCIPAL.
    """
    environment = list(environment)
    names = {envvar.name for envvar in environment}
    if NHX_JOB_LOG_SOURCE_ENVVAR in names:
        raise ValueError(f"{source} must not set {NHX_JOB_LOG_SOURCE_ENVVAR}; set it on the execution profile")
    validate_no_reserved_managed_job_environment_variable_names(names, source=source)
    malformed = sorted(
        {
            envvar.name
            for envvar in environment
            if envvar.from_secret is not None and not _VALID_ENVIRONMENT_VARIABLE_NAME.fullmatch(envvar.name)
        }
    )
    if malformed:
        raise ValueError(f"{source} for secrets must match {_VALID_ENVIRONMENT_VARIABLE_NAME.pattern}: {malformed}")
    unsafe = sorted(
        {envvar.name for envvar in environment if _ENVIRONMENT_VARIABLE_NAME_UNSAFE_CHARS.search(envvar.name)}
    )
    if unsafe:
        raise ValueError(f"{source} must not contain '=' or NUL: {unsafe}")


@dataclass(frozen=True)
class OtlpLogsEndpointConfig:
    endpoint: str
    transport: Literal["tcp", "uds"]
    socket_path: str | None = None

    def to_env(self) -> dict[str, str]:
        env = {
            NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR: self.endpoint,
            NHX_JOB_LAUNCHER_OTLP_LOGS_TRANSPORT_ENVVAR: self.transport,
        }
        if self.socket_path is not None:
            env[NHX_JOB_LAUNCHER_OTLP_LOGS_SOCKET_PATH_ENVVAR] = self.socket_path
        return env


class JobUpdate(BaseModel):
    """A backend status update.

    ``status_details["links"]`` may contain a list of ``{"label": str, "url": str}``
    entries for the Job details page. Omitting the key keeps the saved links for
    the step. A supplied list replaces them; an empty list clears them.
    """

    status: HelixJobStatus
    status_details: dict | None = None
    error_details: dict | None = None
    # Internal placement identity, not written to step status.
    placement_task_id: str | None = None


class JobExecutionProfileConfig(_execution_profiles.JobExecutionProfileConfig):
    """Server-side extension adding workload-identity managed-auth env validation."""

    @model_validator(mode="after")
    def validate_env_no_reserved_names(self) -> JobExecutionProfileConfig:
        conflicting = [k for k in self.env if k in RESERVED_JOB_ENVIRONMENT_VARIABLE_NAMES]
        if conflicting:
            raise ValueError(
                f"Profile environment keys must not conflict with platform-reserved names: {sorted(conflicting)}"
            )
        return self

    @model_validator(mode="after")
    def validate_env_no_reserved_managed_names(self) -> JobExecutionProfileConfig:
        conflicting = find_reserved_managed_job_environment_variable_names(self.env)
        if conflicting:
            raise ValueError(
                f"Profile environment keys must not conflict with platform-reserved auth environment keys: {sorted(conflicting)}"
            )
        return self


_DEFAULT_TASK_IMAGE_NAME = "nhx-tasks"
# The platform API image ships the jobs-launcher at the default launcher_tool_path.
_DEFAULT_LAUNCHER_IMAGE_NAME = "nhx-api"


def resolve_task_image(container_image: str | None, default_task_image: str | None) -> str:
    """Resolve the container image for a job task.

    Priority:
    1. Explicit container.image from the job step
    2. default_task_image from the execution profile config
    3. Platform CPU tasks image derived from platform.image_registry / image_tag
    """
    from nemo_helix_plugin.jobs.image import get_qualified_image

    return container_image or default_task_image or get_qualified_image(_DEFAULT_TASK_IMAGE_NAME)


def resolve_launcher_image(launcher_image: str | None) -> str:
    """The image to take the jobs-launcher from: the execution profile's ``launcher_image``, else the platform API
    image derived from platform.image_registry / image_tag."""
    from nemo_helix_plugin.jobs.image import get_qualified_image

    return launcher_image or get_qualified_image(_DEFAULT_LAUNCHER_IMAGE_NAME)


def resolve_gpu_job_shm_size(
    executor_resources: ComputeResources | None,
    profile_resources: ComputeResources | None,
    num_gpus: int,
) -> str:
    """Pick SHM size for GPU workloads: the larger of the executor and profile shm_size, then 8Gi x GPU count."""
    sizes = [res.shm_size for res in (executor_resources, profile_resources) if res is not None and res.shm_size]
    if sizes:
        # Lazy: importing ``kubernetes`` costs ~2s of platform startup.
        from kubernetes.utils import parse_quantity

        return max(sizes, key=parse_quantity)
    return f"{8 * max(1, num_gpus)}Gi"


def _split_url(url: str) -> SplitResult | None:
    try:
        parsed = urlsplit(url)
        parsed.hostname
        parsed.port
    except ValueError:
        return None
    return parsed


def _is_loopback_url(url: str) -> bool:
    parsed = _split_url(url)
    return parsed is not None and parsed.hostname in LOOPBACK_ADDRESSES


def _format_netloc_with_hostname(parsed: SplitResult, hostname: str) -> str:
    host = hostname[1:-1] if hostname.startswith("[") and hostname.endswith("]") else hostname
    if ":" in host:
        host = f"[{host}]"

    userinfo = ""
    if parsed.username is not None:
        userinfo = parsed.username
        if parsed.password is not None:
            userinfo = f"{userinfo}:{parsed.password}"
        userinfo = f"{userinfo}@"

    netloc = userinfo + host
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return netloc


def _replace_loopback_address(url: str, loopback_address: str | None) -> str:
    if not loopback_address:
        return url

    parsed = _split_url(url)
    if parsed is None or parsed.hostname not in LOOPBACK_ADDRESSES:
        return url

    netloc = _format_netloc_with_hostname(parsed, loopback_address)
    return parsed._replace(netloc=netloc).geturl()


def _contains_loopback_address(url: str) -> bool:
    return _is_loopback_url(url)


def _job_runtime_base_url(platform_config: HelixConfig) -> str:
    service_discovery_url = platform_config.service_discovery.get("platform") or platform_config.service_discovery.get(
        "base"
    )
    if service_discovery_url:
        return service_discovery_url

    return platform_config.base_url


def _has_workload_log_export_settings(
    environment_names: Iterable[str],
    step_environment: Iterable[HelixJobEnvironmentVariable],
) -> bool:
    names = set(environment_names)
    names.update(variable.name for variable in step_environment)
    # Keep an explicitly configured workload exporter together, including any
    # headers retrieved by the launcher. Mixing it with the deployment endpoint
    # could send workload credentials to a different destination.
    return any(
        name
        in {
            "OTEL_LOGS_EXPORTER",
            "OTEL_PYTHON_EXPORTER_OTLP_GRPC_CREDENTIAL_PROVIDER",
            "OTEL_PYTHON_EXPORTER_OTLP_GRPC_LOGS_CREDENTIAL_PROVIDER",
            "OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER",
            "OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER",
        }
        or (
            name.startswith("OTEL_EXPORTER_OTLP_")
            and not name.startswith(("OTEL_EXPORTER_OTLP_METRICS_", "OTEL_EXPORTER_OTLP_TRACES_"))
        )
        for name in names
    )


def _deployment_logs_insecure() -> str | None:
    return os.getenv("OTEL_EXPORTER_OTLP_LOGS_INSECURE", os.getenv("OTEL_EXPORTER_OTLP_INSECURE"))


def _is_task_log_endpoint(endpoint: str, protocol: str) -> bool:
    # Validate before either exporter puts the URL in a workload environment.
    # Kubernetes can expand references to other environment variables.
    if any(delimiter in endpoint for delimiter in ("?", "#", "$(")):
        return False
    if any(ord(char) <= 32 or ord(char) == 127 for char in endpoint):
        return False
    address = f"//{endpoint}" if protocol == "grpc" and "://" not in endpoint else endpoint
    parsed = _split_url(address)
    if parsed is None or not parsed.hostname or parsed.username is not None:
        return False
    if protocol == "grpc":
        return parsed.scheme in {"", "http", "https"} and parsed.path in {"", "/"}
    return parsed.scheme in {"http", "https"}


def get_job_log_export_envvars(
    environment_names: Iterable[str],
    step_environment: Iterable[HelixJobEnvironmentVariable],
) -> dict[str, str]:
    """Inherit the deployment's log export defaults for managed task processes."""
    if _has_workload_log_export_settings(environment_names, step_environment):
        return {}

    if (
        otel_settings.otel_logs_exporter != "otlp"
        or otel_settings.otel_sdk_disabled
        or not otel_settings.otel_python_log_auto_instrumentation
    ):
        # A task image may already set an exporter. Apply the disabled default
        # explicitly without changing the task's trace and metric settings.
        return {"OTEL_LOGS_EXPORTER": "none"}

    protocol = otel_settings.logs_export_protocol
    endpoint = (otel_settings.logs_export_endpoint or "").strip()
    if endpoint and not _is_task_log_endpoint(endpoint, protocol):
        return {"OTEL_LOGS_EXPORTER": "none"}

    env = {"OTEL_LOGS_EXPORTER": "otlp", "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": protocol}
    if endpoint:
        env["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] = endpoint
    insecure = _deployment_logs_insecure()
    if insecure is not None:
        env["OTEL_EXPORTER_OTLP_LOGS_INSECURE"] = insecure
    return env


def get_launcher_job_log_export_envvars(
    profile_environment: Mapping[str, str],
    environment_names: Iterable[str],
    step_environment: Iterable[HelixJobEnvironmentVariable],
) -> dict[str, str]:
    """Select the deployment's direct log path for tasks run by jobs-launcher."""
    # Runtime configuration must also mask settings baked into an arbitrary image.
    env = dict.fromkeys(sorted(JOB_LAUNCHER_CONSOLE_LOGS_ENVVARS), "")
    env[NHX_JOB_LOG_SOURCE_ENVVAR] = ""
    env[NHX_JOB_LAUNCHER_APPLICATION_LOG_ENVVAR] = ""
    protocol = otel_settings.logs_export_protocol
    endpoint = (otel_settings.logs_export_endpoint or "").strip()
    if (
        profile_environment.get(NHX_JOB_LOG_SOURCE_ENVVAR) != "console"
        or otel_settings.otel_logs_exporter != "otlp"
        or otel_settings.otel_sdk_disabled
        or not endpoint
        or protocol not in {"grpc", "http/protobuf"}
        or not _is_task_log_endpoint(endpoint, protocol)
    ):
        application_env = get_job_log_export_envvars(environment_names, step_environment)
        if application_env.get("OTEL_LOGS_EXPORTER") == "otlp":
            # Image defaults are visible only inside the container. Let the
            # launcher keep the image's endpoint and credentials together.
            env[NHX_JOB_LAUNCHER_APPLICATION_LOG_ENVVAR] = json.dumps(application_env)
        else:
            env.update(application_env)
        return env
    if _has_workload_log_export_settings(environment_names, step_environment):
        return env

    # One managed collector path per Job: the launcher exports the child streams,
    # so the child must not also inherit the deployment's application exporter.
    env["OTEL_LOGS_EXPORTER"] = "none"
    env[NHX_JOB_LAUNCHER_CONSOLE_LOGS_ENDPOINT_ENVVAR] = endpoint
    env[NHX_JOB_LAUNCHER_CONSOLE_LOGS_PROTOCOL_ENVVAR] = protocol
    if (insecure := _deployment_logs_insecure()) is not None:
        env[NHX_JOB_LAUNCHER_CONSOLE_LOGS_INSECURE_ENVVAR] = (
            "true" if insecure.strip().lower() in {"true", "1"} else "false"
        )
    return env


def get_job_runtime_shared_envvars(
    platform_config: HelixConfig,
    *,
    disable_warnings: bool = True,
    loopback_address: str | None = None,
) -> dict[str, str]:
    """Return platform URLs for job containers/pods.

    Jobs run outside the API server process. When services run in-process,
    HelixConfig.get_service_url() intentionally returns a local server URL,
    but job runtimes need URLs reachable from their own network, usually the
    configured service_discovery gateway.
    """
    effective_loopback_address = loopback_address or platform_config.loopback_address or determine_loopback_override()
    base_url = _job_runtime_base_url(platform_config)
    base_url = _replace_loopback_address(base_url, effective_loopback_address)

    envvars = {"NHX_BASE_URL": base_url}
    for service_name in JOB_RUNTIME_SERVICE_NAMES:
        service_url = platform_config.service_discovery.get(service_name) or base_url
        envvars[job_runtime_service_url_envvar(service_name)] = _replace_loopback_address(
            service_url,
            effective_loopback_address,
        )

    if disable_warnings:
        envvars[NHX_CONFIG_WARNINGS_DISABLED_ENV_VAR] = "1"

    # A task container does not get the platform config file, so the deployment's
    # logging settings would otherwise not reach it: a chart configured with
    # ``service.log_format: json`` would still start its tasks on ``plain``.
    # Resolve them here, where the file *is* readable, and pass the answer down.
    # Best-effort - logging configuration is not worth failing a schedule over,
    # and the task falls back to its own defaults.
    try:
        service_config = get_common_service_config()
    except Exception:
        logger.warning("Could not resolve logging settings for job runtime env.", exc_info=True)
    else:
        envvars["LOG_LEVEL"] = service_config.log_level
        envvars["LOG_FORMAT"] = service_config.log_format

    return envvars


class JobBackend(Generic[ExecutionProviderConfigT, ExecutionProfileConfigT], ABC):
    BACKEND_NAME: str = "generic_backend"

    def __init__(
        self,
        nemo_client: NemoClient,
        execution_profile_config: ExecutionProfileConfigT,
        profile_name: str,
    ):
        self._nemo_client = nemo_client
        # Typed Jobs client sharing the platform client's transport/headers. Built once; every
        # call passes ``workspace=`` explicitly (including the cross-workspace "-"),
        # so the client's default workspace is never relied upon.
        self._jobs = JobsClient.from_client(nemo_client)
        self._execution_profile_config = execution_profile_config
        self._profile_name = profile_name
        self._cancelled_workload_cursor = ""
        self.init()

    def init(self): ...

    @abstractmethod
    def schedule(
        self,
        executor_config: ExecutionProviderConfigT,
        step: HelixJobStepWithContext,
    ) -> JobUpdate: ...

    @abstractmethod
    def sync(self, step: HelixJobStepWithContext) -> JobUpdate: ...

    def stop_after_placement_conflict(self, step: HelixJobStepWithContext, update: JobUpdate) -> None:
        self.sync(step.model_copy(update={"status": HelixJobStatus.CANCELLING}))

    @abstractmethod
    def cleanup_steps(self, on_progress: Callable[[], None] | None = None): ...

    @abstractmethod
    def shutdown(self): ...

    def reclaim_persistent_storage(self, workspace: str, job: str, *, job_id: str) -> bool:
        """Delete a job's persistent storage. Backends with durable storage override this.

        Return True once the storage is gone, and False while its removal is still running, so the
        caller calls again later. Raise if the removal failed.
        """
        return True

    def __str__(self) -> str:
        return self.BACKEND_NAME

    def get_secrets_environment_variable_for_injection(self, step: HelixJobStepWithContext) -> str:
        """Fetch the secret value for an inline secret environment variable.

        Args:
            step: The job step containing the environment variable reference.
        Returns:
            The environment variable to create to inform the job which secrets to fetch.
            It has the format "ENV_VAR1=workspace/secret_name1#secret_id1,ENV_VAR2=workspace/secret_name2#secret_id2",
            with the workspace and name percent-encoded, where each ID is the one the Jobs service recorded when it authorized the job, so the fetcher can refuse a
            Secret deleted and created again under the name. The ID is empty for the environment-backed default NGC
            API key. A Secret with no recorded ID (a step authorized before IDs were recorded) has no ``#``, and the
            fetcher refuses it.
        """
        if step.step_spec is None:
            return ""
        entries: list[str] = []
        for envvar in step.step_spec.environment or []:
            if envvar.from_secret is not None:
                secret_ref = parse_entity_ref(envvar.from_secret.name, default_workspace=step.workspace)
                key = f"{secret_ref.workspace}/{secret_ref.name}"
                binding = f"#{step.step_spec.secret_ids[key] or ''}" if key in step.step_spec.secret_ids else ""
                # Encoded, a configured name's ',', '=', '/', '#', spaces and '$' cannot shift the format's
                # boundaries or be expanded by Kubernetes in the container's environment.
                reference = f"{quote(secret_ref.workspace, safe='')}/{quote(secret_ref.name, safe='')}"
                entries.append(f"{envvar.name}={reference}{binding}")
        return ",".join(entries)

    def get_step(self, job: str, step_name: str, workspace: str, attempt_id: str | None = None) -> HelixJobStepResponse:
        """Fetch the latest state of a job step via the typed Jobs client."""
        if attempt_id is not None:
            return self._jobs.get_attempt_step(
                name=step_name,
                workspace=workspace,
                job=job,
                attempt=attempt_id,
            ).data()
        return self._jobs.get_job_step(name=step_name, workspace=workspace, job=job).data()

    def get_step_safe(
        self, job: str, step_name: str, workspace: str, attempt_id: str | None = None
    ) -> Optional[HelixJobStepResponse]:
        """Fetch the job step, or None if not found (e.g. 404, workspace deleted)."""
        try:
            return self.get_step(job=job, step_name=step_name, workspace=workspace, attempt_id=attempt_id)
        except ClientNotFoundError:
            return None
        except Exception as e:
            raise e

    def check_step_is_terminal(self, job: str, step_name: str, workspace: str, attempt_id: str | None = None) -> bool:
        """Return True if the job step is terminal (cancelled/error/completed) or the step entity is not found (e.g. 404).

        Used by cleanup: when the entity is missing (e.g. workspace deleted) but the backend job is terminal and
        has our labels, we treat as terminal so we can clean up backend resources.
        """
        try:
            step = self.get_step(job=job, step_name=step_name, workspace=workspace, attempt_id=attempt_id)
            return step.status in ("cancelled", "error", "completed")
        except ClientNotFoundError:
            # If the job step entity is not found, we treat it as terminal so cleanup can proceed.
            return True
        except Exception as e:
            raise RuntimeError(f"Could not fetch job step '{job}/{step_name}' to check if terminal") from e

    def cancelled_step_workloads(
        self, workloads: Mapping[str, Mapping[str, str]], on_progress: Callable[[], None] | None = None
    ) -> Iterator[str]:
        return self._workloads_in_statuses(workloads, frozenset({HelixJobStatus.CANCELLED}), on_progress)

    def _workloads_in_statuses(
        self,
        workloads: Mapping[str, Mapping[str, str]],
        statuses: frozenset[HelixJobStatus],
        on_progress: Callable[[], None] | None,
    ) -> Iterator[str]:
        """Select a bounded, rotating batch by the exact step identity and its current status."""
        identity = (JOB_ID_LABEL, JOB_STEP_NAME_LABEL, JOB_WORKSPACE_ID_LABEL, JOB_ATTEMPT_ID_LABEL, JOB_STEP_ID_LABEL)
        names = sorted(
            name
            for name, labels in workloads.items()
            if labels.get(JOB_MANAGED_BY_LABEL) == JOB_MANAGED_BY_JOBS_CONTROLLER
            and labels.get(JOB_TYPE_LABEL) == JOB_TYPE_JOB
            and all(labels.get(key) for key in identity)
        )
        start = bisect_right(names, self._cancelled_workload_cursor)
        batch = names[start : start + CANCELLED_WORKLOAD_BATCH_SIZE] or names[:CANCELLED_WORKLOAD_BATCH_SIZE]
        deadline = monotonic() + CANCELLED_WORKLOAD_BUDGET_SECONDS
        progress = on_progress or (lambda: None)
        for index, name in enumerate(batch):
            if index and monotonic() >= deadline:
                break
            self._cancelled_workload_cursor = name
            labels = workloads[name]
            try:
                step = self.get_step_safe(
                    job=labels[JOB_ID_LABEL],
                    step_name=labels[JOB_STEP_NAME_LABEL],
                    workspace=labels[JOB_WORKSPACE_ID_LABEL],
                    attempt_id=labels[JOB_ATTEMPT_ID_LABEL],
                )
            except NemoClientError:
                logger.warning("Could not check step status; will retry", extra={"workload": name}, exc_info=True)
                continue
            finally:
                progress()
            if step is not None and step.id == labels[JOB_STEP_ID_LABEL] and step.status in statuses:
                yield name

    def check_job_persistent_storage_cleanup_allowed(
        self, job: str, step_name: str, workspace: str, attempt_id: str | None = None
    ) -> bool:
        """Return whether a completed step may delete persistent job storage.

        Persistent storage is shared by every attempt of a job, so cleanup requires the current job and selected
        attempt to be terminal. The selected attempt's spec determines whether the resource belongs to its final step.
        """
        try:
            job_response = self._jobs.get_job(name=job, workspace=workspace).data()
        except ClientNotFoundError:
            # If the job entity is gone (e.g. workspace deletion), allow backend cleanup to reclaim storage.
            return True
        except Exception as e:
            raise RuntimeError(f"Failed to fetch job '{workspace}/{job}' to check storage cleanup eligibility") from e

        job_status = getattr(job_response.status, "value", job_response.status)
        # Failed jobs keep storage until the retention pass. Completed and cancelled jobs reclaim here.
        if job_status not in ("cancelled", "completed"):
            return False

        execution = job_response
        if attempt_id is not None:
            try:
                execution = self._jobs.get_job_attempt(
                    job=job,
                    attempt=attempt_id,
                    workspace=workspace,
                ).data()
            except ClientNotFoundError:
                return True
            except Exception as e:
                raise RuntimeError(
                    f"Failed to fetch attempt '{attempt_id}' for job '{workspace}/{job}' "
                    "to check storage cleanup eligibility"
                ) from e

        execution_status = getattr(execution.status, "value", execution.status)
        if execution_status not in ("cancelled", "error", "completed"):
            return False

        try:
            step = self.get_step(job=job, step_name=step_name, workspace=workspace, attempt_id=attempt_id)
        except ClientNotFoundError:
            return True
        except Exception as e:
            raise RuntimeError(
                f"Could not fetch job step '{job}/{step_name}' to check storage cleanup eligibility"
            ) from e

        step_spec_name = get_step_spec_name(step.config, step.name or step_name)

        platform_spec = execution.platform_spec
        steps = platform_spec.steps
        if not steps:
            return True

        if is_final_platform_step(platform_spec, step_spec_name):
            return True

        logger.debug(
            "Skipping persistent storage cleanup because completed step is not the final job step",
            extra={
                "workspace": workspace,
                "job": job,
                "step": step_name,
                "step_spec_name": step_spec_name,
                "final_step_name": getattr(steps[-1], "name", None),
            },
        )
        return False

    def check_step_ttl(
        self,
        step: HelixJobStepWithContext,
        ttl_seconds: int,
        now: datetime.datetime | None = None,
    ) -> bool:
        """Return whether the step exceeded ``ttl_seconds`` of active time.

        The clock is ``max(created_at, resumed_at)``, so time spent paused does
        not count. Kubernetes ``activeDeadlineSeconds`` restarts with each pod;
        this clock is for backends that measure the TTL themselves.
        """
        anchor = active_ttl_anchor(step)
        if anchor is None:
            return False
        current = ensure_aware(now) or datetime.datetime.now(datetime.timezone.utc)
        return (anchor + datetime.timedelta(seconds=ttl_seconds)) < current

    @staticmethod
    def should_enforce_before_active_ttl(step: HelixJobStepWithContext) -> bool:
        """Whether ttl_seconds_before_active applies. Skipped while resuming from pause."""
        if step.status is None:
            return True
        if isinstance(step.status, str):
            status_val = step.status
        elif isinstance(step.status, Enum):
            status_val = step.status.value
        else:
            status_val = str(step.status)
        return status_val != "resuming"

    def check_step_ttl_before_active(self, step: HelixJobStepWithContext, ttl_seconds: int) -> bool:
        """Return True if the step exceeded ttl_seconds in a pre-active (pending) state.

        Uses max(created_at, updated_at) so pause/resume does not consume the scheduling
        budget; updated_at advances on lifecycle transitions (e.g. resume, PENDING).
        """
        if step.created_at is None:
            return False

        created_at = step.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=datetime.timezone.utc)

        anchor = created_at
        if step.updated_at is not None:
            updated_at = step.updated_at
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=datetime.timezone.utc)
            anchor = max(created_at, updated_at)

        return (anchor + datetime.timedelta(seconds=ttl_seconds)) < datetime.datetime.now(datetime.timezone.utc)

    def check_step_is_stale(self, step: HelixJobStepWithContext) -> bool:
        """Check if every task of a step has gone stale.

        Returns True if staleness_timeout_seconds is configured in the step lifecycle, a task is still active,
        AND no task, finished ones included, was updated within the staleness threshold.
        """
        staleness_timeout = configured_staleness_timeout_seconds(step)
        if not staleness_timeout or staleness_timeout <= 0:
            return False

        # Skip if step hasn't been alive long enough for staleness to be possible.
        if not self.check_step_ttl(step, staleness_timeout):
            return False

        try:
            tasks = self._jobs.list_attempt_step_tasks(
                step=step.name,
                job=step.job,
                attempt=step.attempt_id,
                workspace=step.workspace,
            ).data()
        except Exception:
            logger.warning("Failed to fetch tasks for staleness check", extra={"step": step.name, "job": step.job})
            return False

        active_tasks = [t for t in tasks.data if t.status == "active"]
        if not active_tasks:
            return False

        now = datetime.datetime.now(datetime.timezone.utc)
        threshold = datetime.timedelta(seconds=staleness_timeout)

        # Finished tasks count too: only a multi-node leader reports progress, so when it completes the workers
        # still look idle, and its completion is the newest update.
        for task in tasks.data:
            if task.updated_at is None:
                if task.status != "active":
                    continue
                logger.error("Task missing updated_at timestamp", extra={"task": task.name, "step": step.name})
                return False
            updated_at = task.updated_at
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=datetime.timezone.utc)
            if (now - updated_at) < threshold:
                return False

        logger.warning(
            "Stale job step detected, job step will be killed",
            extra={
                "step": step.name,
                "job": step.job,
                "staleness_timeout_seconds": staleness_timeout,
                "num_stale_tasks": len(active_tasks),
            },
        )
        return True


def staleness_error_message(staleness_timeout: int) -> str:
    return f"Job terminated: no task updates received within {staleness_timeout}s staleness threshold"


def configured_staleness_timeout_seconds(step: HelixJobStepWithContext) -> int | None:
    if step.step_spec is None or step.step_spec.lifecycle is None:
        return None
    return step.step_spec.lifecycle.staleness_timeout_seconds


def require_staleness_timeout_seconds(step: HelixJobStepWithContext) -> int:
    staleness_timeout = configured_staleness_timeout_seconds(step)
    if staleness_timeout is None or staleness_timeout <= 0:
        raise ValueError("stale job step requires a positive staleness_timeout_seconds")
    return staleness_timeout


def step_ttl_seconds_active(step: HelixJobStepWithContext, profile_ttl_seconds_active: int) -> int:
    """The step's own active TTL when its lifecycle sets one, else the execution profile's."""
    if step.step_spec is None or step.step_spec.lifecycle is None:
        return profile_ttl_seconds_active
    return step.step_spec.lifecycle.ttl_seconds_active or profile_ttl_seconds_active


def extract_provider_profile(step: HelixJobStepWithContext) -> tuple[str, str]:
    step_spec = step.step_spec
    if step_spec is None:
        raise ValueError("Job step requires a step_spec")
    return step_provider_profile(step_spec)


def get_logs_endpoint_from_fileset(
    platform_config: HelixConfig,
    workspace: str,
    fileset_id: str,
    loopback_address: str | None = None,
) -> str:
    """Get the OTLP logs endpoint URL for a fileset.

    Args:
        platform_config: Platform configuration containing files_url and loopback_address
        workspace: Workspace ID
        fileset_id: Fileset ID
        loopback_address: Optional override for loopback address replacement. If omitted, uses
            platform_config.loopback_address, then automatic loopback detection.

    Returns:
        Full OTLP logs endpoint URL with appropriate loopback address applied.
    """
    return get_logs_endpoint_config_from_fileset(
        platform_config,
        workspace,
        fileset_id,
        loopback_address=loopback_address,
    ).endpoint


def get_logs_endpoint_config_from_fileset(
    platform_config: HelixConfig,
    workspace: str,
    fileset_id: str,
    loopback_address: str | None = None,
    artifact_base_path: str | None = None,
) -> OtlpLogsEndpointConfig:
    """Get OTLP logs endpoint config, preserving transport metadata for local UDS runtimes.

    Job telemetry is emitted from a separate process/container/pod. When Files
    runs in-process with the API server, local service URLs are not necessarily
    routable from job runtime networks, so fall back through the same
    workload-facing base URL used for job SDK env vars.
    """
    # Check service_discovery for a files-specific URL first, then fall back to
    # the job runtime base URL (service_discovery["platform"] / base_url).
    files_discovery_url = platform_config.service_discovery.get("files")
    if files_discovery_url:
        platform_endpoint = parse_platform_endpoint(files_discovery_url)
    else:
        runtime_base = _job_runtime_base_url(platform_config)
        platform_endpoint = parse_platform_endpoint(runtime_base)

    base_url = platform_endpoint.connect_base_url

    # Use configured loopback_address, or fall back to automatic detection
    effective_override = loopback_address or platform_config.loopback_address or determine_loopback_override()
    base_url = _replace_loopback_address(base_url, effective_override)

    endpoint = f"{base_url}/apis/files/v2/workspaces/{workspace}/filesets/{fileset_id}/otlp/v1/logs"
    if artifact_base_path:
        endpoint = f"{endpoint}?artifact_base_path={quote(artifact_base_path, safe='')}"

    return OtlpLogsEndpointConfig(
        endpoint=endpoint,
        transport=platform_endpoint.transport,
        socket_path=str(platform_endpoint.socket_path) if platform_endpoint.socket_path is not None else None,
    )
