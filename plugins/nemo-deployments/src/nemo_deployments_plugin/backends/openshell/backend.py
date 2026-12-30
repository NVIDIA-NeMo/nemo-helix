# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""OpenShell substrate backend for the deployments plugin.

Runs a deployment as an OpenShell sandbox: create the sandbox from the container
image, launch the serve command as a detached process (the supervisor is PID 1, so
the workload is started via ``ExecSandbox`` rather than the image entrypoint), and
publish each container port with ``ExposeService`` to obtain a gateway-routable URL.

The proto stubs and gRPC client come from the ``openshell`` SDK (``openshell._proto``).
Each sandbox gets a ``SandboxPolicy``: either a hand-written YAML (``default_policy_path``)
or a generated default-deny policy built from the platform egress + the sandbox
filesystem defaults, with the platform egress rule always injected as mandatory so
the agent's own fs paths and its path back to the platform are permitted. Not yet
covered and tracked separately:
- persistent volumes;
- supervisor-managed (restartable) workload command; the detached exec is not
  supervised, so the reconciler probes its liveness and reports FAILED when it
  dies, rather than restarting it.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import posixpath
import shlex
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, cast
from urllib.parse import urlsplit

from nemo_deployments_plugin.auth_proxy import auth_proxy_port
from nemo_deployments_plugin.backends.base import (
    BackendStatusUpdate,
    DeploymentBackend,
    LogResult,
    MissingBackendDependencyError,
    VolumeStatusUpdate,
)
from nemo_deployments_plugin.backends.labels import (
    CONFIG_NAME_LABEL,
    DEPLOYMENT_NAME_LABEL,
    DEPLOYMENT_WORKSPACE_LABEL,
    MANAGED_BY_KEY,
    deployment_identity_labels,
    managed_by_label_selector,
)
from nemo_deployments_plugin.backends.openshell.config import OpenShellExecutorConfig
from nemo_deployments_plugin.backends.openshell.policy import (
    DEFAULT_EGRESS_BINARIES,
    HelixEgress,
    SandboxFilesystem,
    build_sandbox_policy,
    generate_policy_dict,
    inject_platform_egress,
    load_policy_dict,
    normalize_loaded_policy,
)
from nemo_deployments_plugin.backends.workload_identity import (
    workload_delegation_scope,
    workload_identity_activation_error,
    workload_identity_requested,
)
from nemo_deployments_plugin.constants import MANAGED_BY_LABEL
from nemo_deployments_plugin.deployment_auth import resolve_deployment_auth_config
from nemo_deployments_plugin.entities import (
    ConfigFile,
    Container,
    Deployment,
    DeploymentConfig,
    OpenShellDeploymentConfig,
)
from nemo_deployments_plugin.secrets import SecretResolutionError, resolve_deployment_config_secrets
from nemo_deployments_plugin.types import NON_TERMINAL_DEPLOYMENT_STATUSES, DeploymentStatus, Endpoint
from nemo_helix_plugin.auth import AuthContext, platform_auth_enabled
from nemo_helix_plugin.auth.workload_delegations import (
    WorkloadDelegationConflictError,
    WorkloadDelegationEntity,
    WorkloadDelegationStore,
    as_aware_utc,
)
from nemo_helix_plugin.auth.workload_identity import (
    WorkloadIdentityConfigError,
    build_docker_opaque_workload_delegation,
    get_workload_delegation_audience,
    is_workload_identity_token_exchange_enabled,
    workload_delegation_expires_at,
)
from nemo_helix_plugin.client_provider import get_async_nemo_client
from nemo_helix_plugin.config import get_platform_config
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entity_client import NemoEntitiesClient, NemoEntityNotFoundError
from nemo_helix_plugin.openshell.types import (
    PLATFORM_ACCESS_TOKEN_ENV,
    GatewayProviderBinding,
    GatewayWorkload,
    ProviderAccessRevoked,
)
from nemo_helix_plugin.secrets.client import AsyncSecretsClient

_OPENSHELL_IMPORT_ERROR: ImportError | None = None
try:
    import grpc
    from google.protobuf.message import Message
    from grpc import insecure_channel, secure_channel, ssl_channel_credentials
    from grpc.aio import insecure_channel as aio_insecure_channel
    from grpc.aio import secure_channel as aio_secure_channel
    from nemo_helix_plugin.openshell.isolation import (
        bind_platform_access,
        restricted_platform_policy,
        validate_provider_environment,
    )
    from openshell._proto import datamodel_pb2 as dm
    from openshell._proto import openshell_pb2 as pb
    from openshell._proto import openshell_pb2_grpc as pb_grpc

    from .provisioning import DeploymentProviderProvisioner
except ImportError as exc:
    _OPENSHELL_IMPORT_ERROR = exc

logger = logging.getLogger(__name__)

_OPENSHELL_INSTALL_HINT = (
    "The 'openshell' package is required for OpenShellDeploymentBackend. "
    'Install it with: uv pip install "openshell>=0.1.12" "grpcio>=1.78.0" "protobuf>=6.31.1"'
)

# Sandbox label naming the deployment's workload delegation. A lookup hint only: the
# delegation record and the gateway's sandbox ID decide ownership.
WORKLOAD_DELEGATION_ID_LABEL = "nemo-helix/workload-delegation-id"
# One sandbox per deployment, so one grant per deployment.
_PLATFORM_ACCESS_GENERATION = "sandbox"
# The proof stays with the credential driver, so this only bounds how long a grant
# outlives a controller that stopped renewing it.
_DEFAULT_DELEGATION_TTL_SECONDS = 3600

_SERVE_LOG = "/tmp/nemo-serve.log"
# Marker the serve launcher writes so read_status (stateless across reconcile polls)
# does not relaunch the workload on a later poll. Holds the launch time as epoch
# seconds, which is the only clock the probe has for deciding whether a missing
# pidfile is a slow start or a launcher that never ran.
# The marker and pidfile describe the current boot, so they live on /dev/shm, a tmpfs
# the sandbox gets fresh on every start: a stopped-then-started sandbox keeps /tmp,
# and a surviving marker would suppress the relaunch while its pidfile named a dead
# (or reused) pid. Both paths are in the policy's read-write set.
_LAUNCH_MARKER = "/dev/shm/nemo-serve.launched"
_SERVE_PIDFILE = "/dev/shm/nemo-serve.pid"
# Written once this boot's workload has passed its readiness probe. Exposure outlives a
# stop/start, so an exposed port alone does not prove the current workload is ready.
_READY_MARKER = "/dev/shm/nemo-serve.ready"

# Token the config-delivery script prints on stdout only after mkdir+cat+chmod all
# succeed (guarded by set -e). Requiring it in the drained output makes delivery
# self-attesting: a stream that ends without an exit event (exit_code is None) or
# otherwise cannot prove the write happened is a failed, not a silent, delivery.
_CONFIG_DELIVERED_MARKER = "__nhx_config_delivered__"


def _delivery_script(path: str, mode: int) -> str:
    """Shell one-liner that writes a config file from stdin and self-attests the write.

    ``set -e`` aborts before ``cat`` if the parent directory cannot be made; the content
    arrives on stdin so it stays opaque bytes to the shell (no escaping, no argv/env size
    limit, no metacharacter interpretation). The trailing ``printf`` runs only if every
    step succeeded, so its marker on stdout is positive proof the file was written.
    """
    directory = posixpath.dirname(path) or "/"
    return (
        f"set -e; mkdir -p {shlex.quote(directory)}; "
        f"cat > {shlex.quote(path)}; chmod {mode:o} {shlex.quote(path)}; "
        f"printf %s {_CONFIG_DELIVERED_MARKER}"
    )


# OpenShell rejects a longer sandbox or service name with INVALID_ARGUMENT: three
# segments plus two "--" delimiters must fit a 63-char DNS label.
_MAX_ROUTABLE_NAME_LEN = 19

# Seconds after launch that a missing pidfile stops being a slow start and becomes proof
# the launcher's background shell never ran.
_SERVE_PID_GRACE_SECONDS = 30

# Liveness probe exit codes. The launcher backgrounds the workload and marks the launch
# unconditionally, so the marker only proves the shell accepted the `&`. The pidfile is
# what proves something actually started, hence the third state: absent-but-recent is
# pending (wait another poll), absent-past-grace is dead.
_SERVE_DEAD_EXIT = 9
_SERVE_PENDING_EXIT = 10
_LIVENESS_PROBE = f"""
if test -f {_SERVE_PIDFILE}; then
  kill -0 "$(cat {_SERVE_PIDFILE})" 2>/dev/null || exit {_SERVE_DEAD_EXIT}
  exit 0
fi
started=$(cat {_LAUNCH_MARKER} 2>/dev/null) || exit {_SERVE_PENDING_EXIT}
case "$started" in '' | *[!0-9]*) exit {_SERVE_PENDING_EXIT} ;; esac
if [ "$(($(date +%s) - started))" -ge {_SERVE_PID_GRACE_SECONDS} ]; then
  exit {_SERVE_DEAD_EXIT}
fi
exit {_SERVE_PENDING_EXIT}
"""
_LOG_TAIL_LINES = 20

# Timeout for the default (no-declared-probe) loopback reachability probe. A declared
# readinessProbe uses its own timeout_seconds instead.
_DEFAULT_READINESS_TIMEOUT_SECONDS = 3

_READINESS_EXEC_TIMEOUT_MARGIN_SECONDS = 5

_CURL_ABS = "/usr/bin/curl"

# Cached on first status read; needs the proto enums so it cannot be built at import
# time (see _ensure_openshell). None until built.
_PHASE_TO_STATUS: dict[int, DeploymentStatus] | None = None


class UnaryRpc[Request: Message, Response: Message](Protocol):
    """The unary portion of a generated gRPC callable, preserving message types."""

    def __call__(self, request: Request, *, timeout: float) -> Response: ...


def _ensure_openshell() -> None:
    """Report missing optional dependencies when this backend is selected."""
    if _OPENSHELL_IMPORT_ERROR is not None:
        raise MissingBackendDependencyError(_OPENSHELL_INSTALL_HINT) from _OPENSHELL_IMPORT_ERROR


def _phase_to_status(phase: int) -> DeploymentStatus:
    global _PHASE_TO_STATUS
    if _PHASE_TO_STATUS is None:
        _PHASE_TO_STATUS = {
            pb.SANDBOX_PHASE_UNSPECIFIED: "UNKNOWN",
            pb.SANDBOX_PHASE_PROVISIONING: "STARTING",
            pb.SANDBOX_PHASE_READY: "READY",
            pb.SANDBOX_PHASE_ERROR: "FAILED",
            pb.SANDBOX_PHASE_DELETING: "DELETING",
            pb.SANDBOX_PHASE_UNKNOWN: "UNKNOWN",
            pb.SANDBOX_PHASE_STARTING: "STARTING",
            # A stop is an operator taking the sandbox offline while keeping its state, not a
            # workload failure: report drift so drift recovery (or the operator) brings it back.
            pb.SANDBOX_PHASE_STOPPING: "LOST",
            pb.SANDBOX_PHASE_STOPPED: "LOST",
            # The main process exited successfully; matches the docker backend's exit-code-0 mapping.
            pb.SANDBOX_PHASE_COMPLETED: "SUCCEEDED",
        }
    return _PHASE_TO_STATUS.get(phase, "UNKNOWN")


def _serve_launch_script(serve_command: list[str], workdir: str) -> str:
    """Return the shell script that starts *serve_command* detached in *workdir*.

    The inner shell records its own pid and then execs, so the pidfile holds the
    workload's pid whether or not setsid forks. The marker is written synchronously
    so a poll racing the background start does not relaunch, and holds the launch
    time so the probe can age out a pidfile that never appears. A workdir of ``~``
    is the sandbox identity's home. A workdir the identity cannot enter fails the
    launch before the marker is written.
    """
    inner = f"echo $$ >{_SERVE_PIDFILE}; exec {shlex.join(serve_command)} >{_SERVE_LOG} 2>&1"
    launch = f"setsid /bin/sh -c {shlex.quote(inner)} </dev/null >/dev/null 2>&1 & date +%s >{_LAUNCH_MARKER}"
    if workdir:
        target = "" if workdir == "~" else f" {shlex.quote(workdir)}"
        launch = f"cd{target} || exit 1; {launch}"
    return launch


class OpenShellDeploymentBackend(DeploymentBackend):
    """Manage deployments as OpenShell sandboxes via the gateway gRPC API."""

    supports_gateway_providers = True

    def init(self) -> None:
        _ensure_openshell()
        self._executor_config = OpenShellExecutorConfig.model_validate(self._config)
        self._entities = NemoEntitiesClient(AsyncEntitiesClient.from_client(self._nemo_client))
        self._workload_delegations = WorkloadDelegationStore(self._entities)
        # Build the policy once (fail fast on a bad path/shape). The gateway default
        # policy would not permit the agent's own exec paths, so we always apply one.
        self._policy = self._build_executor_policy()
        self._channel = self._create_channel()
        self._stub = pb_grpc.OpenShellStub(self._channel)

    def _build_executor_policy(self) -> Any:
        """The SandboxPolicy applied to created sandboxes.

        A hand-written YAML (``default_policy_path``) if given, else a generated
        default-deny policy. When ``platform_egress`` is configured, its rule is
        injected as mandatory so the sandbox can always reach the platform.
        When ``platform_egress`` is null the sandbox gets no direct
        egress at all, correct for gateway-managed inference (inference.local),
        which the supervisor brokers so no policy egress rule is needed. The
        supervisor still dials the platform itself, at the sandbox network's
        gateway address, so the platform must listen there (``--host 0.0.0.0``).
        """
        cfg = self._executor_config.platform_egress
        egress = (
            HelixEgress(
                host=cfg.host,
                port=cfg.port,
                protocol=cfg.protocol,
                tls=cfg.tls,
                access=cfg.access,
                binaries=tuple(cfg.binaries) or DEFAULT_EGRESS_BINARIES,
            )
            if cfg is not None
            else None
        )
        compat = self._executor_config.landlock_compatibility
        path = self._executor_config.default_policy_path
        if path:
            policy_dict = normalize_loaded_policy(load_policy_dict(path), landlock_compatibility=compat)
        else:
            policy_dict = generate_policy_dict(
                filesystem=SandboxFilesystem(landlock_compatibility=compat), egress=egress
            )
        if egress is not None:
            inject_platform_egress(policy_dict, egress)
        return build_sandbox_policy(policy_dict)

    def _build_deployment_policy(self, policy_path_override: str | None) -> Any:
        """Return the effective policy for a single deployment.

        Uses the per-deployment ``policy_path`` if set; otherwise falls back to
        the executor-level default built at init time (``self._policy``).
        The executor's egress rule is always re-injected so the deployment can
        never lose its path back to the platform, even with a hand-written policy.
        """
        if not policy_path_override:
            return self._policy
        cfg = self._executor_config.platform_egress
        egress = (
            HelixEgress(
                host=cfg.host,
                port=cfg.port,
                protocol=cfg.protocol,
                tls=cfg.tls,
                access=cfg.access,
                binaries=tuple(cfg.binaries) or DEFAULT_EGRESS_BINARIES,
            )
            if cfg is not None
            else None
        )
        compat = self._executor_config.landlock_compatibility
        policy_dict = normalize_loaded_policy(load_policy_dict(policy_path_override), landlock_compatibility=compat)

        if egress is not None:
            inject_platform_egress(policy_dict, egress)

        return build_sandbox_policy(policy_dict)

    def _create_channel(self) -> grpc.Channel:
        target = self._executor_config.grpc_target()
        if self._executor_config.use_insecure():
            return insecure_channel(target)
        return secure_channel(target, self._channel_credentials())

    def _channel_credentials(self) -> grpc.ChannelCredentials:
        tls = self._executor_config.tls
        ca = client_cert = client_key = None
        if tls is not None:
            ca = _read_bytes(tls.ca_cert_path)
            client_cert = _read_bytes(tls.client_cert_path)
            client_key = _read_bytes(tls.client_key_path)
        return ssl_channel_credentials(
            root_certificates=ca,
            private_key=client_key,
            certificate_chain=client_cert,
        )

    def _workspace_scope(self) -> dm.WorkspaceSelector:
        return dm.WorkspaceSelector(workspace=self._executor_config.workspace)

    def shutdown(self) -> None:
        channel = getattr(self, "_channel", None)
        if channel is not None:
            channel.close()

    async def _load_deployment_config(self, workspace: str, config_name: str) -> DeploymentConfig:
        return await self._entities.get(DeploymentConfig, config_name, workspace=workspace)

    async def create_deployment(
        self,
        *,
        workspace: str,
        name: str,
        config_name: str,
        labels: dict[str, str],
        backend_config: dict[str, Any],
        auth_context: AuthContext | None = None,
    ) -> BackendStatusUpdate:
        openshell_cfg = OpenShellDeploymentConfig.model_validate(backend_config.get("openshell") or {})
        sandbox_name = _sandbox_name(workspace, name)

        existing = await self._try_get_sandbox(sandbox_name)
        if existing is not None:
            if _sandbox_matches(existing, workspace, name):
                if self._executor_config.gateway_credentials is not None:
                    config = await self._load_deployment_config(workspace, config_name)
                    if config.gateway_providers:
                        deployment = await self._entities.get(Deployment, name, workspace=workspace)
                        if (
                            existing.metadata.labels.get("nemo-helix/workload-id") != deployment.id
                            or existing.metadata.labels.get(CONFIG_NAME_LABEL) != config_name
                        ):
                            return BackendStatusUpdate(
                                status="FAILED",
                                status_message="Existing sandbox belongs to another provider workload generation.",
                            )
                # Drift recovery lands here: restart a stopped sandbox in place, keeping its state.
                if existing.status.phase == pb.SANDBOX_PHASE_STOPPED:
                    return await self._start_stopped_sandbox(sandbox_name)
                return await self.read_status(workspace=workspace, name=name)
            return BackendStatusUpdate(
                status="FAILED",
                status_message=f"Sandbox name collision: {sandbox_name} exists with different labels",
            )

        try:
            config = await self._load_deployment_config(workspace, config_name)
            config = resolve_deployment_auth_config(config)
            if platform_auth_enabled():
                creator_id = (
                    (auth_context.principal_on_behalf_of or auth_context.principal_id) if auth_context else None
                )
                if not creator_id:
                    raise ValueError("Authenticated deployments require captured creator auth context.")
                if config.auth_proxy_sidecar_on_behalf_of and config.auth_proxy_sidecar_on_behalf_of != creator_id:
                    raise ValueError("Proxy delegation must match the captured creator auth context.")
            if any(var.secret_ref is not None for container in config.containers for var in container.env):
                raise ValueError(
                    "OpenShell secrets require gateway provider bindings; process-env injection is not supported."
                )
            provider_bindings = config.gateway_providers
            if provider_bindings:
                if self._executor_config.gateway_credentials is None:
                    raise ValueError("This OpenShell executor has no gateway_credentials configuration.")
                validate_provider_environment(
                    provider_bindings,
                    workspace=workspace,
                    secret_env={
                        var.name: f"{var.secret_ref.workspace}/{var.secret_ref.name}"
                        for container in config.containers
                        for var in container.env
                        if var.secret_ref is not None
                    },
                    env_names={var.name for container in config.containers for var in container.env},
                )
            config = await resolve_deployment_config_secrets(self._nemo_client, config)
        except NemoEntityNotFoundError:
            return BackendStatusUpdate(
                status="FAILED",
                status_message=f"DeploymentConfig '{config_name}' not found in workspace '{workspace}'",
            )
        except SecretResolutionError as exc:
            return BackendStatusUpdate(status="FAILED", status_message=str(exc))
        except Exception as exc:
            logger.exception("Failed to load deployment config %s/%s", workspace, config_name)
            return BackendStatusUpdate(
                status="FAILED",
                status_message=f"Failed to load deployment config: {exc}",
            )

        try:
            platform_access = self._platform_access_required()
        except WorkloadIdentityConfigError as exc:
            return BackendStatusUpdate(status="FAILED", status_message=str(exc))
        identity_error = workload_identity_activation_error(config=config, auth_context=auth_context)
        if identity_error is None and workload_identity_requested(config) and not platform_access:
            identity_error = "workload_identity on the openshell backend requires platform auth."
        if identity_error is None and platform_access:
            identity_error = self._platform_access_problem(auth_context)
        if identity_error is not None:
            return BackendStatusUpdate(status="FAILED", status_message=identity_error)

        if not config.containers:
            return BackendStatusUpdate(status="FAILED", status_message="DeploymentConfig has no containers")
        container = config.containers[0]
        if not container.image:
            return BackendStatusUpdate(status="FAILED", status_message="containers[0].image is required")

        serve_command = list(container.command) + list(container.args)
        if not serve_command:
            return BackendStatusUpdate(
                status="FAILED",
                status_message=(
                    "openshell backend requires containers[0].command (the serve command); "
                    "the image entrypoint is not run by the sandbox supervisor"
                ),
            )

        if platform_auth_enabled():
            try:
                self._platform_proxy_upstream(config)
            except ValueError as exc:
                return BackendStatusUpdate(status="FAILED", status_message=str(exc))

        env: dict[str, str] = {}
        unresolved: list[str] = []
        for var in container.env:
            if var.value is not None:
                env[var.name] = var.value
            elif var.value_from is not None or var.secret_ref is not None:
                unresolved.append(var.name)
        if unresolved:
            return BackendStatusUpdate(
                status="FAILED",
                status_message=(
                    "Cannot resolve a value for environment variable(s): "
                    f"{', '.join(sorted(unresolved))}. valueFrom is not supported by the openshell "
                    "backend and secret references must resolve to a value."
                ),
            )
        if "PATH" not in env:
            env["PATH"] = self._executor_config.serve_path
        if "VIRTUAL_ENV" not in env and self._executor_config.serve_virtual_env:
            env["VIRTUAL_ENV"] = self._executor_config.serve_virtual_env
        all_labels: dict[str, str] = {
            **labels,
            **config.labels,
            **deployment_identity_labels(
                workspace,
                name,
                config.restart_policy,
                config_name=config_name,
                backoff_limit=config.backoff_limit,
            ),
        }

        policy = self._build_deployment_policy(openshell_cfg.policy_path)
        provider_names: list[str] = []
        if provider_bindings:
            egress = self._executor_config.platform_egress
            if egress is None:
                return BackendStatusUpdate(
                    status="FAILED", status_message="Provider deployments require platform egress."
                )
            try:
                deployment = await self._entities.get(Deployment, name, workspace=workspace)
                all_labels["nemo-helix/workload-id"] = deployment.id
                if platform_auth_enabled() and auth_context is None:
                    raise ValueError("Provider deployments require creator auth context.")
                policy = restricted_platform_policy(
                    policy,
                    host=egress.host,
                    port=egress.port,
                    workspace=workspace,
                    binaries=list(egress.binaries or DEFAULT_EGRESS_BINARIES),
                )
                async with get_async_nemo_client(
                    as_service="deployments",
                    internal=True,
                    on_behalf_of=auth_context.to_principal() if platform_auth_enabled() and auth_context else None,
                ) as requester:
                    async with self._provider_provisioner() as provisioner:
                        provider_names = await provisioner.prepare(
                            provider_bindings,
                            workload_workspace=workspace,
                            workload_id=sandbox_name,
                            workload=GatewayWorkload(
                                kind="deployment", workspace=workspace, name=name, id=deployment.id
                            ),
                            auth_context=auth_context,
                            auth_enabled=platform_auth_enabled(),
                            secrets_client=AsyncSecretsClient.from_client(requester),
                            platform_host=egress.host,
                        )
            except Exception:
                logger.warning("Provider provisioning failed for deployment %s/%s", workspace, name)
                return BackendStatusUpdate(status="FAILED", status_message="Gateway provider provisioning failed.")
        delegation_id: str | None = None
        if platform_access:
            egress = self._executor_config.platform_egress
            assert egress is not None and auth_context is not None
            try:
                delegation_id, provider = await self._register_platform_access(
                    workspace=workspace, name=name, sandbox_name=sandbox_name, config=config, auth_context=auth_context
                )
                policy = bind_platform_access(policy, host=egress.host, port=egress.port, provider=provider)
                provider_names.append(provider)
            except Exception:
                # RPC errors can carry the registration ticket, which holds the proof.
                logger.warning("Platform access provisioning failed for deployment %s/%s", workspace, name)
                await self._revoke_workload_delegations(workspace, name)
                return await self._cleanup_provisioning_failure(
                    sandbox_name,
                    workspace,
                    config,
                    BackendStatusUpdate(status="FAILED", status_message="Platform access provisioning failed."),
                )
            all_labels[WORKLOAD_DELEGATION_ID_LABEL] = delegation_id
        # Identity labels go on the sandbox record only. The driver copies template labels
        # onto the workload container/pod, where the docker and k8s backends' orphan sweeps
        # would claim them as their own deployments and delete them.
        template = pb.SandboxTemplate(image=container.image, environment=env)
        spec = pb.SandboxSpec(template=template, environment=env, policy=policy, providers=provider_names)
        request = pb.CreateSandboxRequest(
            workspace_scope=self._workspace_scope(), spec=spec, name=sandbox_name, labels=all_labels
        )

        try:
            created: pb.SandboxResponse = await self._unary(self._stub.CreateSandbox, request)
        except grpc.RpcError as exc:
            if delegation_id is not None:
                # A sandbox this request did create must not keep Helix access.
                await self._revoke_workload_delegations(workspace, name)
            # The request may have succeeded remotely; preserve cleanup intent.
            return BackendStatusUpdate(
                status="DELETING" if provider_names else "FAILED",
                status_message=f"CreateSandbox failed: {_rpc_detail(exc)}",
                error_details={"reason": "provider_cleanup_pending"} if provider_names else None,
            )

        if delegation_id is not None:
            try:
                # Bound once to the ID the gateway minted; names and labels only locate the grant.
                await self._workload_delegations.bind_docker_container(delegation_id, created.sandbox.metadata.id)
            except Exception:
                logger.warning("Could not bind the workload delegation of deployment %s/%s", workspace, name)
                await self._revoke_workload_delegations(workspace, name)
                return await self._cleanup_provisioning_failure(
                    sandbox_name,
                    workspace,
                    config,
                    BackendStatusUpdate(
                        status="FAILED", status_message="Could not bind the workload delegation to its sandbox."
                    ),
                )

        # Return as soon as the sandbox is created. Provisioning (wait for READY, launch
        # the serve command, expose ports) is driven by read_status across the reconciler's
        # poll cycles, so a slow sandbox never blocks the serial reconcile loop.
        return BackendStatusUpdate(
            status="STARTING",
            status_message=f"Sandbox {sandbox_name} created; awaiting READY",
        )

    async def renew_gateway_credentials(
        self,
        *,
        workload: GatewayWorkload,
        bindings: dict[str, GatewayProviderBinding],
        auth_context: AuthContext | None,
    ) -> None:
        config = self._executor_config.gateway_credentials
        if config is None or config.renewal_mode != "helix":
            return
        egress = self._executor_config.platform_egress
        if (platform_auth_enabled() and auth_context is None) or egress is None:
            raise ValueError("Incomplete provider workload context.")
        async with get_async_nemo_client(
            as_service="deployments",
            internal=True,
            on_behalf_of=auth_context.to_principal() if platform_auth_enabled() and auth_context else None,
        ) as requester:
            async with self._provider_provisioner() as provisioner:
                await provisioner.prepare(
                    bindings,
                    workload_workspace=workload.workspace,
                    workload_id=_sandbox_name(workload.workspace, workload.name),
                    workload=workload,
                    auth_context=auth_context,
                    auth_enabled=platform_auth_enabled(),
                    secrets_client=AsyncSecretsClient.from_client(requester),
                    platform_host=egress.host,
                    renew=True,
                )

    async def read_status(self, *, workspace: str, name: str) -> BackendStatusUpdate:
        update = await self._read_sandbox_status(workspace=workspace, name=name)
        await self._sync_platform_access(workspace, name, update)
        return update

    async def _read_sandbox_status(self, *, workspace: str, name: str) -> BackendStatusUpdate:
        sandbox_name = _sandbox_name(workspace, name)
        try:
            response: pb.SandboxResponse = await self._unary(
                self._stub.GetSandbox, pb.GetSandboxRequest(workspace_scope=self._workspace_scope(), name=sandbox_name)
            )
        except grpc.RpcError as exc:
            if _rpc_code(exc) == grpc.StatusCode.NOT_FOUND:
                return BackendStatusUpdate(status="LOST", status_message=f"Sandbox {sandbox_name} not found")
            return BackendStatusUpdate(
                status="UNKNOWN",
                status_message=f"GetSandbox error: {_rpc_detail(exc)}",
                error_details={"error": _rpc_detail(exc), "sandbox": sandbox_name},
            )

        sandbox = response.sandbox
        phase = sandbox.status.phase
        # Not READY yet: report the phase and let the reconciler keep polling.
        if phase != pb.SANDBOX_PHASE_READY:
            status = _phase_to_status(phase)
            message = _condition_message(sandbox.status) or f"Sandbox phase {pb.SandboxPhase.Name(phase)}"
            return BackendStatusUpdate(status=status, status_message=message)

        # Sandbox READY: drive provisioning (launch the serve command, expose ports) on
        # the reconciler's poll cycles rather than blocking create.
        try:
            return await self._advance_provisioning(sandbox, sandbox_name, workspace)
        except grpc.RpcError as exc:
            # A transient gateway error mid-provisioning (e.g. the serve-marker probe) must not
            # escape raw into the reconciler; report UNKNOWN and let the next poll retry. The
            # deliberate provisioning-failure paths already return FAILED and clean up, so this
            # only catches unhandled transients.
            return BackendStatusUpdate(
                status="UNKNOWN",
                status_message=f"Provisioning RPC error: {_rpc_detail(exc)}",
                error_details={"error": _rpc_detail(exc), "sandbox": sandbox_name},
            )

    async def delete_deployment(self, workspace: str, name: str) -> BackendStatusUpdate:
        sandbox_name = _sandbox_name(workspace, name)
        needs_provider_cleanup = self._executor_config.gateway_credentials is not None
        if needs_provider_cleanup and not self._platform_access_configured():
            try:
                deployment = await self._entities.get(Deployment, name, workspace=workspace)
                config = await self._load_deployment_config(workspace, deployment.deployment_config)
            except NemoEntityNotFoundError:
                pass
            else:
                needs_provider_cleanup = bool(config.gateway_providers)
        if self._platform_access_configured():
            # Delete the grant first: from here the proof exchanges for nothing.
            await self._revoke_workload_delegations(workspace, name)
        try:
            await self._unary(
                self._stub.DeleteSandbox,
                pb.DeleteSandboxRequest(workspace_scope=self._workspace_scope(), name=sandbox_name),
            )
        except grpc.RpcError as exc:
            if _rpc_code(exc) == grpc.StatusCode.NOT_FOUND:
                pass
            else:
                return BackendStatusUpdate(
                    status="DELETING" if needs_provider_cleanup else "FAILED",
                    status_message=f"DeleteSandbox failed: {_rpc_detail(exc)}",
                    error_details={"reason": "provider_cleanup_pending"} if needs_provider_cleanup else None,
                )
        if needs_provider_cleanup:
            try:
                async with self._provider_provisioner() as provisioner:
                    await provisioner.cleanup(workload_workspace=workspace, workload_id=sandbox_name)
            except Exception:
                return BackendStatusUpdate(
                    status="DELETING",
                    status_message="Sandbox deleted; retrying gateway provider cleanup.",
                    error_details={"reason": "provider_cleanup_pending"},
                )
        return BackendStatusUpdate(status="SUCCEEDED", status_message=f"Sandbox {sandbox_name} deleted")

    # --- workload delegation ---

    @staticmethod
    def _platform_access_required() -> bool:
        """Whether sandboxes must reach Helix with a gateway-injected delegated token.

        With workload token exchange enabled Helix refuses trusted identity
        headers, so the loopback proxy cannot stamp the creator onto requests.
        """
        return platform_auth_enabled() and is_workload_identity_token_exchange_enabled()

    def _platform_access_configured(self) -> bool:
        credentials = self._executor_config.gateway_credentials
        return credentials is not None and credentials.platform_profile is not None

    def _platform_access_problem(self, auth_context: AuthContext | None) -> str | None:
        """Why this deployment cannot get delegated Helix access, checked before anything is created."""
        egress = self._executor_config.platform_egress
        if auth_context is None:
            return "Workload token exchange requires the deployment creator's auth context."
        if not self._platform_access_configured() or egress is None:
            return (
                "Workload token exchange on OpenShell deployments requires "
                "gateway_credentials.platform_profile and platform egress."
            )
        credentials = self._executor_config.gateway_credentials
        if credentials is None or not credentials.credential_refresh_verified:
            # The delegated token lives for minutes. A gateway that does not refresh it cuts the agent off.
            return (
                "Workload token exchange on OpenShell deployments requires "
                "gateway_credentials.credential_refresh_verified: verify that the selected renewal_mode "
                "refreshes expiring credentials on this gateway."
            )
        if egress.tls == "skip":
            return "Workload token exchange requires TLS inspection on the platform egress endpoint."
        return None

    @staticmethod
    def _delegation_ttl_seconds(config: DeploymentConfig) -> int:
        spec = config.workload_identity
        return spec.token_expiration_seconds if spec is not None and spec.enabled else _DEFAULT_DELEGATION_TTL_SECONDS

    async def _register_platform_access(
        self, *, workspace: str, name: str, sandbox_name: str, config: DeploymentConfig, auth_context: AuthContext
    ) -> tuple[str, str]:
        """Register the deployment's grant and its gateway provider; return the grant ID and provider name.

        Called only when no sandbox exists for the deployment, so a grant found
        here belongs to a sandbox that is gone and is deleted before a new proof
        is minted. The proof goes to the credential driver and nowhere else.
        """
        deployment = await self._entities.get(Deployment, name, workspace=workspace)
        await self._workload_delegations.revoke_by_workload(
            workload_delegation_scope(workspace=workspace, deployment_name=name, config=None)
        )
        delegation, proof = build_docker_opaque_workload_delegation(
            scope=workload_delegation_scope(workspace=workspace, deployment_name=name, config=config),
            workload_audience=get_workload_delegation_audience(),
            workload_generation=_PLATFORM_ACCESS_GENERATION,
            auth_context=auth_context,
            ttl_seconds_active=self._delegation_ttl_seconds(config),
        )
        saved = await self._workload_delegations.register(delegation, require_opaque_subject_token_hash=True)
        async with self._provider_provisioner() as provisioner:
            provider = await provisioner.prepare_platform_access(
                workload_workspace=workspace,
                workload_id=sandbox_name,
                workload=GatewayWorkload(kind="deployment", workspace=workspace, name=name, id=deployment.id),
                auth_context=auth_context,
                proof=proof,
            )
        return saved.id, provider

    async def _revoke_workload_delegations(self, workspace: str, name: str) -> None:
        try:
            await self._workload_delegations.revoke_by_workload(
                workload_delegation_scope(workspace=workspace, deployment_name=name, config=None)
            )
        except Exception:
            # An unrenewed grant expires on its own.
            logger.warning("Failed to revoke workload delegations for deployment %s/%s", workspace, name)

    async def _sync_platform_access(self, workspace: str, name: str, update: BackendStatusUpdate) -> None:
        """Keep a live deployment's grant from expiring and drop a finished one's.

        Renewal extends the grant's expiry and, with ``renewal_mode: helix``,
        advances the provider so the gateway resolves a fresh access token. The
        proof is never rotated: the driver keeps the one it was given.
        """
        if not self._platform_access_configured():
            return
        try:
            if not self._platform_access_required():
                return
            if update.status not in NON_TERMINAL_DEPLOYMENT_STATUSES:
                await self._revoke_workload_delegations(workspace, name)
                return
            if update.status not in ("STARTING", "READY"):
                return
            deployment = await self._entities.get(Deployment, name, workspace=workspace)
            config = await self._load_deployment_config(workspace, deployment.deployment_config)
            config = resolve_deployment_auth_config(config)
            grants = await self._workload_delegations.list_by_workload(
                workload_delegation_scope(workspace=workspace, deployment_name=name, config=None)
            )
            grant = next(
                (
                    grant
                    for grant in grants
                    if grant.job_id is None
                    and grant.workload_generation == _PLATFORM_ACCESS_GENERATION
                    and grant.revoked_at is None
                    and grant.opaque_subject_token_hash
                ),
                None,
            )
            if grant is None:
                return
            await self._renew_workload_delegation(grant, self._delegation_ttl_seconds(config))
            async with self._provider_provisioner() as provisioner:
                await provisioner.renew_platform_access(
                    workload_workspace=workspace,
                    workload_id=_sandbox_name(workspace, name),
                    workload=GatewayWorkload(kind="deployment", workspace=workspace, name=name, id=deployment.id),
                    auth_context=grant.auth_context,
                )
        except ProviderAccessRevoked:
            update.status_message = "Platform access was removed. Start a new workload to restore access."
        except Exception:
            # Do not expose RPC errors containing registration tickets. Retry on the next poll.
            logger.warning("Platform access renewal failed for deployment %s/%s; retrying.", workspace, name)
            update.status_message = "Platform access renewal failed; retrying. Helix access may lapse."

    async def _renew_workload_delegation(self, grant: WorkloadDelegationEntity, ttl_seconds: int) -> None:
        remaining = (as_aware_utc(grant.expires_at) - datetime.now(UTC)).total_seconds()
        if remaining > ttl_seconds / 2:
            return
        try:
            await self._workload_delegations.renew(
                grant.id,
                expected_db_version=grant.db_version,
                expires_at=workload_delegation_expires_at(ttl_seconds_active=ttl_seconds),
            )
        except WorkloadDelegationConflictError:
            logger.debug("Skipping stale workload delegation renewal", extra={"delegation_name": grant.name})

    @asynccontextmanager
    async def _provider_provisioner(self) -> AsyncGenerator[DeploymentProviderProvisioner]:
        config = self._executor_config.gateway_credentials
        if config is None:
            raise ValueError("Gateway credentials are not configured.")
        target = self._executor_config.grpc_target()
        channel = (
            aio_insecure_channel(target)
            if self._executor_config.use_insecure()
            else aio_secure_channel(target, self._channel_credentials())
        )
        async with channel:
            yield DeploymentProviderProvisioner(
                config,
                self._executor_config.workspace,
                channel,
                timeout=self._executor_config.request_timeout_seconds,
            )

    async def list_managed_deployment_names(self) -> list[str]:
        if self._executor_config.gateway_credentials is not None:
            try:
                async with self._provider_provisioner() as provisioner:
                    await provisioner.cleanup_unused()
            except Exception:
                logger.warning("Gateway provider cleanup will be retried.")
        try:
            sandboxes = await self._list_all(
                self._stub.ListSandboxes,
                lambda token: pb.ListSandboxesRequest(
                    workspace_scope=self._workspace_scope(),
                    label_selector=managed_by_label_selector(),
                    page_token=token,
                ),
                "sandboxes",
            )
        except grpc.RpcError:
            logger.warning("Failed to list managed sandboxes", exc_info=True)
            return []

        seen: set[str] = set()
        for sandbox in sandboxes:
            sandbox_labels = dict(sandbox.metadata.labels)
            if sandbox_labels.get(MANAGED_BY_KEY) != MANAGED_BY_LABEL:
                continue
            ws = sandbox_labels.get(DEPLOYMENT_WORKSPACE_LABEL)
            dep_name = sandbox_labels.get(DEPLOYMENT_NAME_LABEL)
            if ws and dep_name:
                seen.add(f"{ws}/{dep_name}")
        return sorted(seen)

    async def get_logs(self, *, workspace: str, name: str, tail: int = 100) -> LogResult:
        """Tail the workload's own output, falling back to the supervisor log.

        ``GetSandboxLogs`` cannot see ``_SERVE_LOG``: it is fed by the supervisor's
        tracing layer, not by the workload's stdout.
        """
        sandbox_name = _sandbox_name(workspace, name)
        try:
            exit_code, output = await self._exec_detached(
                sandbox_name, ["/bin/sh", "-lc", f"tail -n {int(tail)} {_SERVE_LOG}"]
            )
            if exit_code == 0:
                lines = output.splitlines()
                return LogResult(lines=lines, truncated=len(lines) >= tail)
            response: pb.GetSandboxLogsResponse = await self._unary(
                self._stub.GetSandboxLogs,
                pb.GetSandboxLogsRequest(workspace_scope=self._workspace_scope(), sandbox=sandbox_name, lines=tail),
            )
        except grpc.RpcError as exc:
            if _rpc_code(exc) == grpc.StatusCode.NOT_FOUND:
                return LogResult(lines=[f"Sandbox {sandbox_name} not found"])
            return LogResult(lines=[f"Failed to fetch logs: {_rpc_detail(exc)}"])
        lines = [_format_log_line(line) for line in response.logs]
        return LogResult(lines=lines, truncated=response.buffer_total > len(lines))

    async def create_volume(
        self,
        *,
        workspace: str,
        name: str,
        size: str,
        access_modes: list[str],
        backend_config: dict[str, Any],
    ) -> VolumeStatusUpdate:
        del workspace, name, size, access_modes, backend_config
        return VolumeStatusUpdate(
            status="FAILED",
            status_message="Volumes are not yet supported by the openshell backend",
        )

    async def read_volume_status(
        self,
        *,
        workspace: str,
        name: str,
        backend_config: dict[str, Any] | None = None,
    ) -> VolumeStatusUpdate:
        del workspace, name, backend_config
        return VolumeStatusUpdate(
            status="FAILED",
            status_message="Volumes are not yet supported by the openshell backend",
        )

    async def delete_volume(
        self,
        workspace: str,
        name: str,
        *,
        backend_config: dict[str, Any] | None = None,
    ) -> VolumeStatusUpdate:
        del workspace, name, backend_config
        return VolumeStatusUpdate(status="RELEASED", status_message="No openshell volume to delete")

    # --- helpers ---

    async def _unary[Request: Message, Response: Message](
        self, method: UnaryRpc[Request, Response], request: Request
    ) -> Response:
        return await asyncio.to_thread(method, request, timeout=self._executor_config.request_timeout_seconds)

    async def _advance_provisioning(
        self, sandbox: pb.Sandbox, sandbox_name: str, workspace: str
    ) -> BackendStatusUpdate:
        """Advance a READY sandbox toward a serving deployment, idempotently.

        Called from read_status on each poll once the sandbox is READY: launch the
        detached serve command (once, guarded by a marker file) and expose its ports.
        Provisioning thus happens across reconcile cycles instead of blocking create.
        On a provisioning failure the sandbox is deleted so it does not leak behind a
        terminal FAILED deployment.
        """

        # Fast path: this boot's workload passed readiness and its ports are exposed -> the
        # deployment is serving, as long as the workload is alive. An exposed service proves
        # routing, not health, and survives a sandbox stop/start that the workload does not.
        endpoints = await self._list_endpoints(sandbox_name)
        if endpoints and await self._marker_exists(sandbox_name, _READY_MARKER):
            failure = await self._serve_failure(sandbox_name)
            if failure is not None:
                return failure
            return BackendStatusUpdate(status="READY", status_message="Sandbox serving", endpoints=endpoints)

        config_name = dict(sandbox.metadata.labels).get(CONFIG_NAME_LABEL)
        if not config_name:
            return BackendStatusUpdate(status="FAILED", status_message="Sandbox is missing its deployment-config label")
        deployment_name = sandbox.metadata.labels.get(DEPLOYMENT_NAME_LABEL)
        try:
            config = await self._load_deployment_config(workspace, config_name)
            config = resolve_deployment_auth_config(config)
        except Exception as exc:
            return BackendStatusUpdate(status="FAILED", status_message=f"Failed to load deployment config: {exc}")
        container = config.containers[0]

        # Launch the serve command once; the launcher writes a marker so a later poll
        # does not relaunch it (read_status keeps no state across calls). Config files are
        # delivered inside this once-only guard, immediately before launch, so the serve
        # process finds them on disk and they are written exactly once per deployment.
        if not await self._marker_exists(sandbox_name, _LAUNCH_MARKER):
            failure = await self._deliver_config_files(sandbox_name, config.config_files)
            if failure is not None:
                return await self._cleanup_provisioning_failure(sandbox_name, workspace, config, failure)
            command = list(container.command) + list(container.args)
            try:
                platform_access = self._platform_access_required()
            except WorkloadIdentityConfigError as exc:
                return BackendStatusUpdate(status="UNKNOWN", status_message=str(exc))
            virtual_env = next(
                (var.value for var in container.env if var.name == "VIRTUAL_ENV"),
                self._executor_config.serve_virtual_env,
            )
            launcher = [
                posixpath.join(virtual_env, "bin/python") if virtual_env else "python",
                "-m",
                "nemo_helix_plugin.openshell.launch",
            ]
            if platform_access:
                # The proxy sends the gateway placeholder as its bearer and no identity
                # headers; the gateway swaps in the creator's delegated access token.
                try:
                    upstream = self._platform_proxy_upstream(config)
                    if WORKLOAD_DELEGATION_ID_LABEL not in sandbox.metadata.labels:
                        raise ValueError("Sandbox has no delegated Helix access. Recreate the deployment.")
                except ValueError as exc:
                    return await self._cleanup_provisioning_failure(
                        sandbox_name, workspace, config, BackendStatusUpdate(status="FAILED", status_message=str(exc))
                    )
                command = [
                    *launcher,
                    "--upstream",
                    upstream,
                    "--bearer-env",
                    PLATFORM_ACCESS_TOKEN_ENV,
                    "--port",
                    str(auth_proxy_port()),
                    "--",
                    *command,
                ]
            elif platform_auth_enabled():
                try:
                    upstream = self._platform_proxy_upstream(config)
                    if not deployment_name:
                        raise ValueError("Sandbox is missing its deployment-name label for proxy delegation.")
                    deployment = await self._entities.get(Deployment, deployment_name, workspace=workspace)
                    if deployment.auth_context is None:
                        raise ValueError("Authenticated deployments require captured creator auth context.")
                    creator = AuthContext.from_principal(deployment.auth_context.to_principal().effective_principal)
                    if not creator.principal_id:
                        raise ValueError("Authenticated deployments require a captured creator identity.")
                except (ValueError, NemoEntityNotFoundError) as exc:
                    return await self._cleanup_provisioning_failure(
                        sandbox_name, workspace, config, BackendStatusUpdate(status="FAILED", status_message=str(exc))
                    )
                command = [
                    *launcher,
                    "--upstream",
                    upstream,
                    "--principal",
                    config.auth_proxy_sidecar_identity or "deployments",
                    "--on-behalf-of",
                    creator.principal_id,
                    "--creator-context",
                    creator.model_dump_json(),
                    "--port",
                    str(auth_proxy_port()),
                    "--",
                    *command,
                ]
            failure = await self._launch_serve(sandbox_name, command)
            if failure is not None:
                return await self._cleanup_provisioning_failure(sandbox_name, workspace, config, failure)
            return BackendStatusUpdate(status="STARTING", status_message="Serve command launched")

        # Never expose a port to a workload that is not demonstrably running. The launch
        # marker only proves the launcher shell accepted the `&`, so a live pid is what
        # stops a launch that started nothing from advancing to READY.
        state = await self._serve_state(sandbox_name)
        if state == "dead":
            return await self._serve_dead_update(sandbox_name)
        if state == "pending":
            return BackendStatusUpdate(status="STARTING", status_message="Serve launched; awaiting serve pid")

        # A live pid has bound its pidfile, not necessarily its socket. Do not expose
        # (which reads as READY) until the workload actually accepts a connection, so a
        # caller trusting READY does not 502 against a process still starting up.
        pending = await self._readiness_pending(sandbox_name, container)
        if pending is not None:
            return pending

        await self._exec_detached(sandbox_name, ["/bin/sh", "-c", f"touch {_READY_MARKER}"])

        # Ports exposed before a sandbox restart stay exposed; reuse them.
        if endpoints:
            return BackendStatusUpdate(status="READY", status_message="Sandbox serving", endpoints=endpoints)

        # Serve launched but ports not yet exposed: expose them.
        try:
            endpoints = await self._expose_ports(sandbox_name, container)
        except grpc.RpcError as exc:
            return await self._cleanup_provisioning_failure(
                sandbox_name,
                workspace,
                config,
                BackendStatusUpdate(status="FAILED", status_message=f"ExposeService failed: {_rpc_detail(exc)}"),
            )
        if not endpoints:
            return BackendStatusUpdate(status="STARTING", status_message="Serve launched; awaiting endpoints")
        return BackendStatusUpdate(status="READY", status_message="Sandbox serving", endpoints=endpoints)

    async def _marker_exists(self, sandbox_name: str, marker: str) -> bool:
        """Whether this boot has written *marker* (a per-boot file under /dev/shm)."""
        exit_code, _ = await self._exec_detached(sandbox_name, ["/bin/sh", "-lc", f"test -f {marker}"])
        return exit_code == 0

    async def _serve_state(self, sandbox_name: str) -> Literal["alive", "dead", "pending"]:
        """Whether the serve process is running, known dead, or not yet accounted for.

        Only a probe that positively proves death reports ``dead``, so a flaky exec RPC
        or an unreadable marker never flaps a healthy deployment. Everything undecided is
        ``pending``, which callers treat as "not yet safe to expose".
        """
        exit_code, _ = await self._exec_detached(sandbox_name, ["/bin/sh", "-lc", _LIVENESS_PROBE])
        if exit_code == _SERVE_DEAD_EXIT:
            return "dead"
        if exit_code in (None, 0):
            return "alive"
        return "pending"

    async def _serve_dead_update(self, sandbox_name: str) -> BackendStatusUpdate:
        """A FAILED update carrying the workload's own last output.

        The sandbox is kept (unlike the provisioning-failure paths) so its log stays
        readable through ``get_logs``.
        """
        tail = await self._serve_log_tail(sandbox_name)
        message = "Serve process exited; deployment is not serving"
        if tail:
            message = f"{message}. Last output: {tail}"
        return BackendStatusUpdate(status="FAILED", status_message=message)

    async def _serve_failure(self, sandbox_name: str) -> BackendStatusUpdate | None:
        """A FAILED update when the serve process is known dead, else None.

        Used where the deployment is already serving, so only positive evidence of death
        demotes it; a pending probe leaves it alone.
        """
        if await self._serve_state(sandbox_name) != "dead":
            return None
        return await self._serve_dead_update(sandbox_name)

    async def _serve_log_tail(self, sandbox_name: str, lines: int = _LOG_TAIL_LINES) -> str:
        """Last lines of the workload log, or "" when it cannot be read."""
        try:
            exit_code, output = await self._exec_detached(
                sandbox_name, ["/bin/sh", "-lc", f"tail -n {int(lines)} {_SERVE_LOG}"]
            )
        except grpc.RpcError:
            logger.warning("Failed to read the serve log for sandbox %s", sandbox_name, exc_info=True)
            return ""
        return output.strip() if exit_code in (None, 0) else ""

    async def _launch_serve(self, sandbox_name: str, serve_command: list[str]) -> BackendStatusUpdate | None:
        """Launch the detached serve command, writing the launch marker on success.

        Returns None on success, or a FAILED update if the launcher itself failed (bad
        workdir/shell or a non-zero launcher exit). The backgrounded serve process is
        not supervised, so this catches launch-time failures, not later serve crashes.
        """
        launch = _serve_launch_script(serve_command, self._executor_config.serve_workdir)
        try:
            exit_code, output = await self._exec_detached(sandbox_name, ["/bin/sh", "-lc", launch])
        except grpc.RpcError as exc:
            return BackendStatusUpdate(
                status="FAILED", status_message=f"Failed to launch serve command: {_rpc_detail(exc)}"
            )
        if exit_code not in (None, 0):
            detail = output.strip()
            message = f"Serve command launch exited with code {exit_code}"
            if detail:
                message = f"{message}: {detail}"
            return BackendStatusUpdate(status="FAILED", status_message=message)
        return None

    async def _start_stopped_sandbox(self, sandbox_name: str) -> BackendStatusUpdate:
        request = pb.StartSandboxRequest(workspace_scope=self._workspace_scope(), name=sandbox_name)
        try:
            await self._unary(self._stub.StartSandbox, request)
        except grpc.RpcError as exc:
            return BackendStatusUpdate(status="LOST", status_message=f"StartSandbox failed: {_rpc_detail(exc)}")
        return BackendStatusUpdate(status="STARTING", status_message=f"Sandbox {sandbox_name} was stopped; restarting")

    def _platform_proxy_upstream(self, config: DeploymentConfig) -> str:
        upstream = next((var.value for var in config.containers[0].env if var.name == "NHX_BASE_URL"), None)
        upstream = upstream or get_platform_config().base_url
        egress = self._executor_config.platform_egress
        host = urlsplit(upstream).hostname if upstream else None
        expected = egress.host if egress else None
        if host and expected and ":" in host and ":" in expected:
            # URL parsers remove brackets, but the executor accepts either spelling.
            if expected.startswith("[") and expected.endswith("]"):
                expected = expected[1:-1]
            host = str(ipaddress.IPv6Address(host))
            expected = str(ipaddress.IPv6Address(expected))
        if not upstream or not host or host != expected:
            raise ValueError("Platform proxy upstream must match the executor egress host.")
        return upstream

    async def _cleanup_provisioning_failure(
        self, sandbox_name: str, workspace: str, config: DeploymentConfig, failure: BackendStatusUpdate
    ) -> BackendStatusUpdate:
        """Delete failed resources, retaining cleanup intent when provider cleanup is incomplete."""
        has_providers = bool(config.gateway_providers) or self._platform_access_configured()
        try:
            try:
                await self._unary(
                    self._stub.DeleteSandbox,
                    pb.DeleteSandboxRequest(workspace_scope=self._workspace_scope(), name=sandbox_name),
                )
            except grpc.RpcError as exc:
                if _rpc_code(exc) != grpc.StatusCode.NOT_FOUND:
                    raise
            if has_providers:
                async with self._provider_provisioner() as provisioner:
                    await provisioner.cleanup(workload_workspace=workspace, workload_id=sandbox_name)
        except Exception:
            logger.warning("Failed to clean up sandbox %s after provisioning failure", sandbox_name, exc_info=True)
            if has_providers:
                return BackendStatusUpdate(
                    status="DELETING",
                    status_message=f"{failure.status_message} Retrying sandbox and provider cleanup.",
                    error_details={"reason": "provider_cleanup_pending"},
                )
        return failure

    async def _try_get_sandbox(self, sandbox_name: str) -> pb.Sandbox | None:
        try:
            response: pb.SandboxResponse = await self._unary(
                self._stub.GetSandbox, pb.GetSandboxRequest(workspace_scope=self._workspace_scope(), name=sandbox_name)
            )
        except grpc.RpcError as exc:
            if _rpc_code(exc) == grpc.StatusCode.NOT_FOUND:
                return None
            raise
        return response.sandbox

    async def _exec_detached(
        self, sandbox_name: str, command: list[str], *, timeout: int | None = None, stdin: bytes | None = None
    ) -> tuple[int | None, str]:
        """Run *command* to completion, returning (exit_code, stdout+stderr merged);
        ``exit_code`` is None when the stream carried no exit event.

        *timeout* bounds both the RPC and the sandbox-side command, defaulting to the
        executor's control-plane ``request_timeout_seconds``; readiness probes pass a much
        shorter bound so a hung probe cannot stall the serial reconcile loop.

        When *stdin* is given it is streamed to the command as its standard input. The
        ExecSandboxRequest carries a first-class ``stdin`` bytes field, so config-file
        content is piped verbatim into ``cat``: the bytes never touch the argv nor the
        (single-line-only, size-capped) sandbox environment.
        """
        timeout = timeout if timeout is not None else self._executor_config.request_timeout_seconds
        request = pb.ExecSandboxRequest(
            workspace_scope=self._workspace_scope(),
            sandbox=sandbox_name,
            command=command,
        )
        request.execution_timeout.seconds = timeout
        if stdin is not None:
            request.stdin = stdin

        def _drain() -> tuple[int | None, str]:
            exit_code: int | None = None
            chunks: list[str] = []
            for event in self._stub.ExecSandbox(request, timeout=timeout):
                if event.HasField("stdout"):
                    chunks.append(event.stdout.data.decode("utf-8", errors="replace"))
                elif event.HasField("stderr"):
                    chunks.append(event.stderr.data.decode("utf-8", errors="replace"))
                elif event.HasField("exit"):
                    exit_code = event.exit.exit_code
            return exit_code, "".join(chunks)

        return await asyncio.to_thread(_drain)

    async def _deliver_config_files(
        self, sandbox_name: str, config_files: list[ConfigFile]
    ) -> BackendStatusUpdate | None:
        """Write each declared config file into the sandbox before serve launch.

        Returns None on success, or a terminal FAILED update naming the file when a write
        does not succeed. A file that cannot be written fails loudly and the provisioning
        caller tears the sandbox down; it never reaches READY with the file absent.

        Delivery runs through ``ExecSandbox`` as the sandbox user (the RPC pins
        ``run_as_user`` to the non-root sandbox user), so it can only write paths that
        user can write -- ``/home/sandbox``, ``/sandbox``, ``/tmp`` -- and not existing
        ``/workspace`` contents, which the packaged agent image owns as its ``agent``
        user even though the sandbox policy lists the tree read-write. A path that user
        cannot write to fails here with the shell's own error. When OpenShell grows a native file-transfer RPC, swap
        the ``cat`` for it; callers only ever emit a first-class ``ConfigFile(path,
        content)`` and never learn how the bytes arrived.
        """
        for config_file in config_files:
            path = config_file.path
            script = _delivery_script(path, config_file.mode)
            try:
                exit_code, output = await self._exec_detached(
                    sandbox_name, ["/bin/sh", "-c", script], stdin=config_file.content.encode("utf-8")
                )
            except grpc.RpcError as exc:
                return BackendStatusUpdate(
                    status="FAILED", status_message=f"Failed to write config file {path}: {_rpc_detail(exc)}"
                )
            # A definitively non-zero exit is a failure (e.g. a write denied by the sandbox
            # user's permissions); surface the shell's own error with the path.
            if exit_code not in (None, 0):
                detail = output.strip()
                message = f"Failed to write config file {path} (exit {exit_code})"
                if detail:
                    message = f"{message}: {detail}"
                return BackendStatusUpdate(status="FAILED", status_message=message)
            # Require the completion marker rather than trusting a zero/None exit: a stream
            # can end without an exit event (exit_code None) while the write never happened.
            # An unconfirmed delivery fails loudly instead of advancing to READY file-less.
            if _CONFIG_DELIVERED_MARKER not in output:
                return BackendStatusUpdate(
                    status="FAILED",
                    status_message=f"Config file {path} delivery could not be confirmed (no completion marker)",
                )
        return None

    async def _readiness_pending(self, sandbox_name: str, container: Container) -> BackendStatusUpdate | None:
        """A STARTING update while the workload is not yet reachable, else None.

        Probed from inside the sandbox against loopback, so readiness does not depend on
        the gateway route or its TLS. Because a port is exposed only once this passes,
        the fast path's "endpoints exist -> READY" stays sticky and never re-probes, so a
        momentarily refusing port cannot flap a serving deployment. A workload that never
        becomes reachable stays STARTING; the reconciler's starting-timeout is the
        progress deadline that eventually fails it.
        """
        probe_command = _readiness_probe_command(container)
        if probe_command is None:
            return None
        command, description, exec_timeout = probe_command
        exit_code, _ = await self._exec_detached(sandbox_name, command, timeout=exec_timeout)
        # Readiness fails closed (liveness fails open): the gate admits only positive
        # proof of reachability, so a flaky probe never exposes an unready workload.
        #   - exit 0        -> reachable; expose the port and read READY
        #   - nonzero       -> not reachable yet; stay STARTING
        #   - no exit event -> undecidable; stay STARTING and re-probe next poll (the port
        #                      is not exposed while pending, so this self-heals)
        # A workload that can never be probed never claims READY -- the contract this gate
        # keeps. Timeouts and RPC errors surface as UNKNOWN upstream, not as a None exit.
        if exit_code == 0:
            return None
        return BackendStatusUpdate(status="STARTING", status_message=f"Awaiting readiness: {description}")

    async def _list_endpoints(self, sandbox_name: str) -> list[Endpoint]:
        """Return the sandbox's currently exposed services as endpoints."""
        try:
            services = await self._list_all(
                self._stub.ListServices,
                lambda token: pb.ListServicesRequest(
                    workspace_scope=self._workspace_scope(), sandbox=sandbox_name, page_token=token
                ),
                "services",
            )
        except grpc.RpcError:
            logger.warning("Failed to list services for sandbox %s", sandbox_name, exc_info=True)
            return []
        return [Endpoint(name=svc.endpoint.name, url=svc.url, protocol="http") for svc in services]

    async def _list_all(self, method: Any, make_request: Callable[[str], Any], field: str) -> list[Any]:
        """Collect *field* across every page of a paginated list RPC."""
        items: list[Any] = []
        token = ""
        while True:
            response = await self._unary(method, make_request(token))
            items.extend(getattr(response, field))
            token = response.next_page_token
            if not token:
                return items

    async def _expose_ports(self, sandbox_name: str, container: Container) -> list[Endpoint]:
        endpoints: list[Endpoint] = []
        for port in container.ports:
            service = _service_name(port)
            request = pb.ExposeServiceRequest(
                workspace_scope=self._workspace_scope(),
                sandbox=sandbox_name,
                name=service,
                target_port=port.container_port,
            )
            response: pb.ServiceEndpointResponse = await self._unary(self._stub.ExposeService, request)
            endpoints.append(Endpoint(name=service, url=response.url, protocol="http"))
        return endpoints


def _resolve_probe_port(port: int | str, container: Container) -> int | None:
    """Resolve a probe port (a number, or a container-port name) to a number, or None."""
    if isinstance(port, int):
        return port
    for declared in container.ports:
        if declared.name == port:
            return declared.container_port
    return None


def _default_probe_port(container: Container) -> int | None:
    """The first TCP container port, used for the default reachability probe.

    UDP ports are skipped: a TCP connect against a UDP listener never succeeds and would
    wedge a healthy workload in STARTING until the progress deadline.
    """
    for declared in container.ports:
        if declared.protocol == "TCP":
            return declared.container_port
    return None


def _curl_probe_script(curl_args: str, *, tcp_connect: bool = False) -> str:
    preamble = (
        f"if [ -x {_CURL_ABS} ]; then _curl={_CURL_ABS}; "
        "elif command -v curl >/dev/null 2>&1; then _curl=curl; "
        "else exit 1; fi; "
    )
    invocation = f'"$_curl" {curl_args}'
    if tcp_connect:
        return f'{preamble}{invocation}; _rc=$?; [ "$_rc" -eq 7 ] && exit 1; exit 0'
    return preamble + invocation


def _readiness_probe_command(container: Container) -> tuple[list[str], str, int] | None:
    """The in-sandbox probe: (command, description, exec_timeout_seconds), or None.

    Succeeds (exit 0) once the workload is reachable. Honours a declared readinessProbe
    (exec/httpGet/tcpSocket); with no probe declared, falls back to a TCP connect on the
    first TCP container port. Returns None when there is nothing to probe (no declared
    probe and no TCP port), meaning "treat as ready" -- a portless (or UDP-only) workload
    has no TCP socket a caller could reach anyway.

    ``exec_timeout_seconds`` bounds the ExecSandbox RPC so a hung probe cannot stall the
    serial reconcile loop: an exec probe is bounded by its own ``timeoutSeconds``; a
    network probe self-times in curl, so the RPC is given that timeout plus headroom.
    """
    probe = container.readiness_probe
    timeout = probe.timeout_seconds if probe is not None else _DEFAULT_READINESS_TIMEOUT_SECONDS
    network_exec_timeout = timeout + _READINESS_EXEC_TIMEOUT_MARGIN_SECONDS

    if probe is not None and probe.exec_action is not None and probe.exec_action.command:
        return list(probe.exec_action.command), "exec readiness probe", timeout

    # A declared probe naming a port that does not resolve falls back to the first TCP
    # port rather than skipping the gate, so a misconfigured probe cannot silently
    # re-open the bind race.
    if probe is not None and probe.http_get is not None:
        port = _resolve_probe_port(probe.http_get.port, container) or _default_probe_port(container)
        if port is None:
            return None
        path = probe.http_get.path if probe.http_get.path.startswith("/") else f"/{probe.http_get.path}"
        url = f"{probe.http_get.scheme.lower()}://127.0.0.1:{port}{path}"
        args = (
            f"--fail --silent --show-error --insecure --noproxy '*' "
            f"--max-time {shlex.quote(str(timeout))} --output /dev/null {shlex.quote(url)}"
        )
        return ["/bin/sh", "-c", _curl_probe_script(args)], f"httpGet {url}", network_exec_timeout

    if probe is not None and probe.tcp_socket is not None:
        port = _resolve_probe_port(probe.tcp_socket.port, container) or _default_probe_port(container)
    else:
        port = _default_probe_port(container)
    if port is None:
        return None
    url = f"http://127.0.0.1:{port}/"
    args = f"--silent --output /dev/null --noproxy '*' --max-time {shlex.quote(str(timeout))} {shlex.quote(url)}"
    script = _curl_probe_script(args, tcp_connect=True)
    return ["/bin/sh", "-c", script], f"tcp 127.0.0.1:{port}", network_exec_timeout


def _sandbox_name(workspace: str, name: str) -> str:
    """OpenShell sandbox name, within ``_MAX_ROUTABLE_NAME_LEN``.

    The limit rules out the shared ``dep-<ws>-<name>-<hash>`` scheme, so the human-readable
    workspace/name mapping is carried in identity labels (used by list/idempotency) instead.

    The digest is a non-crypto short id; the length is chosen to fit the routable-name limit.
    """
    digest = hashlib.sha256(f"{workspace}/{name}".encode()).hexdigest()[:14]
    return f"nhx-{digest}"


def _service_name(port: Any) -> str:
    """Routable service name for a container port, within ``_MAX_ROUTABLE_NAME_LEN``.

    Port names are author-supplied, so an over-long one is truncated with a digest suffix:
    the digest keeps distinct names distinct, and avoids the trailing ``-`` a bare
    truncation can leave behind (invalid as a DNS label).
    """
    raw = port.name or f"port-{port.container_port}"
    if len(raw) <= _MAX_ROUTABLE_NAME_LEN:
        return raw
    digest = hashlib.sha256(raw.encode()).hexdigest()[:6]
    prefix = raw[: _MAX_ROUTABLE_NAME_LEN - len(digest) - 1].rstrip("-")
    return f"{prefix}-{digest}"


def _sandbox_matches(sandbox: Any, workspace: str, name: str) -> bool:
    sandbox_labels = dict(sandbox.metadata.labels)
    return (
        sandbox_labels.get(MANAGED_BY_KEY) == MANAGED_BY_LABEL
        and sandbox_labels.get(DEPLOYMENT_WORKSPACE_LABEL) == workspace
        and sandbox_labels.get(DEPLOYMENT_NAME_LABEL) == name
    )


def _condition_message(status: Any) -> str:
    for condition in reversed(status.conditions):
        if condition.message:
            return condition.message
    return ""


def _format_log_line(line: Any) -> str:
    source = getattr(line, "source", "")
    message = getattr(line, "message", "") or getattr(line, "line", "")
    return f"[{source}] {message}".strip() if source else str(message)


def _rpc_code(exc: grpc.RpcError) -> grpc.StatusCode | None:
    getter = getattr(exc, "code", None)
    if not callable(getter):
        return None
    return cast("grpc.StatusCode", getter())


def _rpc_detail(exc: grpc.RpcError) -> str:
    code = _rpc_code(exc)
    details_getter = getattr(exc, "details", None)
    details = details_getter() if callable(details_getter) else str(exc)
    return f"{code.name if code is not None else 'UNKNOWN'}: {details}"


def _read_bytes(path: str | None) -> bytes | None:
    if not path:
        return None
    with open(path, "rb") as handle:
        return handle.read()
