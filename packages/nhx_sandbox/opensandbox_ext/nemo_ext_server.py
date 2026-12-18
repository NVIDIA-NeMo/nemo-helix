# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""NeMo Compose services extension for the OpenSandbox server's Kubernetes BatchSandbox runtime.

A create request whose ``extensions`` carry ``EXTENSION_KEY`` (a JSON ``ComposeServices``) gets
those services as extra containers in its pod. One that carries ``AGENT_BUNDLE_EXTENSION_KEY`` (a
JSON ``SandboxAgentBundle``) gets an init container that installs the agent into ``/installed-agent``.
One that carries ``OOM_KILL_PROCESS_EXTENSION_KEY`` gets the NRI memory-qos plugin's annotation, when the
server sets ``OOM_KILL_PROCESS_ENV_VAR``, so that an out-of-memory kill takes only the process, not the container.
The stock server copies each extension onto the pod as an annotation (``POD_ANNOTATION``,
``AGENT_BUNDLE_POD_ANNOTATION``, ``OOM_KILL_PROCESS_POD_ANNOTATION``), so the spec travels with the
manifest:

* ``NemoComposeProvider._merge_pod_spec_extras`` runs on the finished manifest, just before the
  stock code creates it, and adds the bundle (``nemo_ext_pod.add_agent_bundle``) and the services
  (``nemo_ext_pod.add_services``). An invalid spec raises ``ValueError``, which the stock server
  returns as a 400.
* The routes below read the same annotations from the pod, so they work for any sandbox and
  survive server restarts. They sit behind the server's API-key middleware, and with tenants
  configured they look in the caller's tenant namespace and don't see another tenant's sandboxes:

  * ``GET /v1/nemo-ext/health``: lets clients check the extension is loaded, and which features
    it has, because a stock server ignores unknown extensions and would create the sandbox
    without the services or the bundle.
  * ``GET /v1/nemo-ext/sandboxes/{id}/services``: whether the bundle or a service failed, and
    which aren't ready yet.
  * ``POST /v1/nemo-ext/sandboxes/{id}/services/{name}/exec``: runs a command in one service.
  * ``GET /v1/nemo-ext/sandboxes/{id}/audit``: the audit sidecar's signed records so far, for a sandbox
    created while the server set ``SANDBOX_AUDIT_IMAGE_ENV_VAR``.
  * ``GET /v1/nemo-ext/jobs/{job}/sandbox-evidence``: what the node collectors (sandbox_evidence_collector.py)
    kept of the job's sandbox pods, signed by each collector, where the server sets
    ``SANDBOX_EVIDENCE_COLLECTORS_ENV_VAR``.

``attach_egress_auth_headers`` replaces the stock service's attachment of the egress token to endpoints, which
only knows port 18080, so that the token follows the egress policy API when a compose service takes 18080.

``NemoComposeProvider.get_status`` reports such a sandbox ``Allocated`` once its pod has an IP,
so create returns while the services start; the client waits for ``main`` (which Kubernetes starts
after the services) itself, and reads failures from the services route. It also reports a sandbox
whose container stopped as ``Failed`` with the container's reason, where the stock status says ``Pending``.

Loaded by ``sitecustomize.py``. Python 3.10, like the server image.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from functools import cache
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse
from kubernetes import client as k8s
from kubernetes.stream import stream
from nemo_ext_pod import (
    SANDBOX_AUDIT_CONTAINER,
    SANDBOX_AUDIT_LABEL,
    SANDBOX_CONTAINER,
    add_agent_bundle,
    add_process_oom_kill,
    add_sandbox_audit,
    add_services,
    agent_bundle_state,
    move_egress_api,
    service_states,
)
from nhx_sandbox.harbor_opensandbox_services import (
    AGENT_BUNDLE_CONTAINER,
    AGENT_BUNDLE_EXTENSION_KEY,
    AGENT_BUNDLE_POD_ANNOTATION,
    EGRESS_API_PORT_ANNOTATION,
    EXTENSION_FEATURES,
    EXTENSION_KEY,
    OOM_KILL_PROCESS_POD_ANNOTATION,
    POD_ANNOTATION,
    ComposeServices,
    SandboxAgentBundle,
)
from opensandbox_server.config import CONFIG_ENV_VAR
from opensandbox_server.services.constants import (
    SANDBOX_EGRESS_AUTH_TOKEN_METADATA_KEY,
    SANDBOX_ID_LABEL,
    SandboxErrorCodes,
)
from opensandbox_server.services.endpoint_auth import build_egress_auth_headers, merge_endpoint_headers
from opensandbox_server.services.k8s import kubernetes_service, provider_factory
from opensandbox_server.services.k8s.batchsandbox_provider import BatchSandboxProvider
from opensandbox_server.services.k8s.endpoint_resolver import (
    _attach_egress_auth_headers as stock_attach_egress_auth_headers,
)
from pydantic import BaseModel, ConfigDict, Field

try:
    from opensandbox_server.tenants.context import get_current_tenant
except ImportError:  # Servers before multi-tenancy (opensandbox-server 0.2.2) have no tenants.

    def get_current_tenant() -> Any:
        """No tenant: every sandbox is in the provider's namespace."""
        return None


# Under the server's logger tree, which is the only one its logging config enables.
logger = logging.getLogger("opensandbox_server.nemo_ext")

# How the NRI memory-qos plugin refuses a container whose annotation its config doesn't list.
_REFUSED = "invalid annotation"
_stock_is_unschedulable_status = kubernetes_service._is_unschedulable_status
# Where a fetched workload carries its pod's stopped or refused container, for get_status to read without I/O.
_FAILED_CONTAINER_KEY = "nemoFailedContainer"

# Set to "true" only where every sandbox node's NRI memory-qos plugin allows memory.oom.group: a plugin that doesn't
# rejects the container.
OOM_KILL_PROCESS_ENV_VAR = "NEMO_EXT_OOM_KILL_PROCESS"

# Set to an image with python3 to add the audit sidecar to every sandbox with a network policy; unset, nothing changes.
# The optional Secret, in the sandbox namespace, holds the HMAC key (key ``key``) the sidecar signs its records with.
SANDBOX_AUDIT_IMAGE_ENV_VAR = "NEMO_EXT_SANDBOX_AUDIT_IMAGE"
SANDBOX_AUDIT_KEY_SECRET_ENV_VAR = "NEMO_EXT_SANDBOX_AUDIT_KEY_SECRET"
# The audit route returns at most this much of the sidecar's log.
AUDIT_LOG_LIMIT_BYTES = 8 * 1024 * 1024
# ``host:port`` of the node collectors' headless Service, and the file holding the bearer token they accept. Unset,
# the sandbox-evidence route answers 404.
SANDBOX_EVIDENCE_COLLECTORS_ENV_VAR = "NEMO_EXT_SANDBOX_EVIDENCE_COLLECTORS"
SANDBOX_EVIDENCE_TOKEN_FILE_ENV_VAR = "NEMO_EXT_SANDBOX_EVIDENCE_TOKEN_FILE"
# The longest a caller may ask the sandbox-evidence route to wait for the job's pods to be collected in full.
SANDBOX_EVIDENCE_MAX_WAIT_S = 300.0

# The label a server with tenants puts on a tenant's sandboxes and their pods. Spelled out here because
# ``SANDBOX_TENANT_LABEL`` doesn't exist in servers without tenants, and importing it would stop them.
TENANT_LABEL = "opensandbox.io/tenant"

# Exec buffers a command's output in memory; this caps it per call.
EXEC_OUTPUT_LIMIT_BYTES = 16 * 1024 * 1024
# Concurrent execs; more get a 429. The pool has headroom for the services route.
EXEC_CONCURRENCY = 16
_pool = ThreadPoolExecutor(max_workers=EXEC_CONCURRENCY * 2, thread_name_prefix="nemo-ext")
_exec_slots = asyncio.Semaphore(EXEC_CONCURRENCY)
LOG_TAIL_LINES = 20

# The provider the server built; None if it runs another runtime.
_provider: NemoComposeProvider | None = None


def attach_egress_auth_headers(endpoint: Any, workload: Any, port: int) -> None:
    """Put the egress token on ``endpoint`` for the port the egress policy API listens on, and no other.

    The stock service calls this (as its own ``_attach_egress_auth_headers``) on every endpoint it hands out,
    and only ever targets 18080. When we moved the API because a compose service listens on 18080, the token
    must follow it: an endpoint for the service on 18080 that carried the token would let a client pass it on
    to the service, which could then reach the sidecar on localhost and widen the sandbox's network access.
    A sandbox whose API wasn't moved is handled by the stock code.
    """
    annotations = (workload.get("metadata") or {}).get("annotations") or {} if isinstance(workload, dict) else {}
    moved_egress_port = annotations.get(EGRESS_API_PORT_ANNOTATION)
    if moved_egress_port is None:
        stock_attach_egress_auth_headers(endpoint, workload, port)
        return

    token = annotations.get(SANDBOX_EGRESS_AUTH_TOKEN_METADATA_KEY)
    if token and moved_egress_port == str(port):
        endpoint.headers = merge_endpoint_headers(endpoint.headers, build_egress_auth_headers(token))


def _stopped_or_refused(container: k8s.V1ContainerStatus) -> tuple[str, str] | None:
    """The status reason and message for ``container`` if it stopped or the runtime refused to create it, else None."""
    terminated = container.state.terminated if container.state is not None else None
    # A service container that finished its work exits 0; the sandbox container never stops on its own.
    if terminated is not None and (container.name == SANDBOX_CONTAINER or terminated.exit_code != 0):
        return (
            "CONTAINER_TERMINATED",
            f"container {container.name}: {terminated.reason or 'Terminated'} (exit {terminated.exit_code})",
        )
    waiting = container.state.waiting if container.state is not None else None
    if waiting is not None and waiting.reason == "CreateContainerError" and _REFUSED in (waiting.message or ""):
        return "CONTAINER_REFUSED", f"container {container.name}: CreateContainerError: {waiting.message}"
    return None


class NemoComposeProvider(BatchSandboxProvider):
    """The stock BatchSandbox provider, plus the Compose services of a create request that carries them."""

    def __init__(self, k8s_client: Any, app_config: Any = None) -> None:
        """Build the stock provider and register it as the one the extension's routes use."""
        super().__init__(k8s_client, app_config=app_config)
        kube = app_config.kubernetes if app_config is not None else None
        self.namespace: str = (kube.namespace if kube is not None else None) or "default"
        global _provider
        _provider = self

    def _merge_pod_spec_extras(self, batchsandbox: dict[str, Any], *args: Any, **kwargs: Any) -> None:
        """The stock merge, then the services from the pod annotation, if the request carried them.

        The stock code calls this on the finished BatchSandbox manifest right before creating it,
        so the services are added to exactly the pod the server would otherwise create.
        """
        super()._merge_pod_spec_extras(batchsandbox, *args, **kwargs)
        template = batchsandbox["spec"]["template"]
        annotations = (template.get("metadata") or {}).get("annotations", {})
        pull_policy = self.image_pull_policy or "IfNotPresent"

        if OOM_KILL_PROCESS_POD_ANNOTATION in annotations and os.environ.get(OOM_KILL_PROCESS_ENV_VAR) == "true":
            add_process_oom_kill(template.setdefault("metadata", {}))

        # pydantic's ValidationError is a ValueError, so the client gets a 400 with every problem listed.
        # The bundle goes first, so the agent is installed before any service starts.
        raw_bundle = annotations.get(AGENT_BUNDLE_POD_ANNOTATION)
        if raw_bundle is not None:
            add_agent_bundle(template["spec"], SandboxAgentBundle.model_validate_json(raw_bundle), pull_policy)

        raw = annotations.get(POD_ANNOTATION)
        if raw is not None:
            services = ComposeServices.model_validate_json(raw)
            add_services(template["spec"], services, pull_policy)

            # A service needs 18080, so move the egress policy API out of its way. A sandbox without a network policy
            # has no egress sidecar, so there's nothing to move or record.
            if services.egress_api_port is not None and move_egress_api(template["spec"], services.egress_api_port):
                # Record the moved port on the BatchSandbox, next to the egress token the server stores there, so
                # attach_egress_auth_headers can find both later.
                workload_annotations = batchsandbox.setdefault("metadata", {}).setdefault("annotations", {})
                workload_annotations[EGRESS_API_PORT_ANNOTATION] = str(services.egress_api_port)

        audit_image = os.environ.get(SANDBOX_AUDIT_IMAGE_ENV_VAR)
        if audit_image:
            add_sandbox_audit(
                batchsandbox,
                audit_image,
                _audit_source(),
                os.environ.get(SANDBOX_AUDIT_KEY_SECRET_ENV_VAR),
                pull_policy,
            )

    def get_workload(self, sandbox_id: str, namespace: str) -> dict[str, Any] | None:
        """The stock workload, with its pod's stopped or refused container if it has one."""
        workload = super().get_workload(sandbox_id, namespace)
        return self._with_failed_container(workload) if workload else workload

    def list_workloads(self, namespace: str, label_selector: str) -> list[dict[str, Any]]:
        """The stock workloads, each with its pod's stopped or refused container if it has one."""
        return [self._with_failed_container(workload) for workload in super().list_workloads(namespace, label_selector)]

    def _with_failed_container(self, workload: dict[str, Any]) -> dict[str, Any]:
        """``workload``, carrying its pod's stopped or refused container when it has been allocated but isn't ready.

        The pod is read here, not in get_status: the stock create wait fetches the workload in a thread but
        calls get_status on the server's event loop. The container goes on a copy: with the server's informer on,
        ``workload`` is its cached object, which every later read shares.
        """
        status = workload.get("status") or {}
        if status.get("allocated", 0) > 0 and not status.get("ready") and status.get("phase") in (None, "", "Pending"):
            failed = self._failed_container(workload)
            if failed is not None:
                return {**workload, _FAILED_CONTAINER_KEY: list(failed)}
        return workload

    def get_status(self, workload: dict[str, Any]) -> dict[str, Any]:
        """The stock status, except where the pod says more than the BatchSandbox does.

        A Pending or Allocated sandbox whose pod has a stopped container, or one the runtime refused to create, is
        ``Failed``, with the container's reason (``OOMKilled``, say) as its message, so a client can
        tell why its sandbox died. get_workload and list_workloads read the pod; this does no I/O.

        A sandbox with services or a bundle is ``Allocated`` once its pod has an IP. Kubernetes starts
        the sandbox container only after every init container and sidecar is up, and the stock create
        waits for that. Reporting the pod as allocated once it has an IP instead
        lets create return (the client looks up its endpoints next, so the IP must be known), and a
        failing or slow service or bundle is seen by the client's wait, not hidden behind the create call.
        """
        status = super().get_status(workload)
        failed = workload.get(_FAILED_CONTAINER_KEY)
        if failed is not None and status["state"] in ("Pending", "Allocated"):
            reason, message = failed
            return {**status, "state": "Failed", "reason": reason, "message": message}
        if status["state"] != "Pending":
            return status

        if not self._parse_pod_ip(workload):
            return status

        template = (workload.get("spec") or {}).get("template") or {}
        annotations = (template.get("metadata") or {}).get("annotations") or {}
        if POD_ANNOTATION in annotations:
            return {
                **status,
                "state": "Allocated",
                "reason": "SERVICES_STARTING",
                "message": "Compose services are starting",
            }
        if AGENT_BUNDLE_POD_ANNOTATION in annotations:
            return {
                **status,
                "state": "Allocated",
                "reason": "AGENT_BUNDLE_INSTALLING",
                "message": "The agent bundle is installing",
            }
        return status

    def _failed_container(self, workload: dict[str, Any]) -> tuple[str, str] | None:
        """The status reason and message for the sandbox pod's stopped or refused container, else None.

        The sandbox container comes first: a service that stopped along with it most likely stopped because of it,
        and the kubelet lists containers by name, so a service such as ``api`` comes before it.

        Never raises: a failed lookup leaves the stock status as it was.
        """
        metadata = workload.get("metadata") or {}
        sandbox_id = (metadata.get("labels") or {}).get(SANDBOX_ID_LABEL)
        if not sandbox_id:
            return None
        try:
            pods = self.k8s_client.list_pods(
                namespace=metadata.get("namespace") or self.namespace, label_selector=f"{SANDBOX_ID_LABEL}={sandbox_id}"
            )
        except Exception:
            logger.warning("Could not read sandbox %s's pod to tell why it stopped", sandbox_id, exc_info=True)
            return None
        service_failure = None
        for pod in pods:
            for container in (pod.status.container_statuses if pod.status is not None else None) or []:
                failure = _stopped_or_refused(container)
                if failure is not None and container.name == SANDBOX_CONTAINER:
                    return failure
                service_failure = service_failure or failure
        return service_failure

    def _create_workload_from_pool(self, *args: Any, **kwargs: Any) -> Any:
        """The stock pooled create, refused for a request with services.

        A pooled pod already exists, so there is no pod spec to add services to.
        """
        annotations = kwargs.get("annotations") or {}

        if POD_ANNOTATION in annotations:
            raise ValueError(f"extensions[{EXTENSION_KEY!r}] can't be combined with poolRef")
        if AGENT_BUNDLE_POD_ANNOTATION in annotations:
            raise ValueError(f"extensions[{AGENT_BUNDLE_EXTENSION_KEY!r}] can't be combined with poolRef")
        return super()._create_workload_from_pool(*args, **kwargs)

    def find_pod(
        self, sandbox_id: str, namespace: str, tenant: str | None = None
    ) -> tuple[Any, ComposeServices | None, SandboxAgentBundle | None]:
        """The sandbox's pod, its services and its agent bundle; 404 if it has no pod or neither.

        ``namespace`` is where the caller's sandboxes are, and ``tenant`` the caller's tenant name when the
        server has tenants (see ``_caller_scope``). Tenants can share a namespace, and the stock server hides
        one tenant's sandbox from the others as not found, so a pod labeled for another tenant is not found here too.
        """
        pod = self._sandbox_pod(sandbox_id, namespace, tenant)
        annotations = (pod.metadata.annotations or {}) if pod is not None else {}
        raw_services = annotations.get(POD_ANNOTATION)
        raw_bundle = annotations.get(AGENT_BUNDLE_POD_ANNOTATION)

        # A sandbox the extension added nothing to isn't one these routes know about.
        if pod is None or (raw_services is None and raw_bundle is None):
            raise _error(404, "NOT_FOUND", f"sandbox {sandbox_id} has no pod with compose services or an agent bundle")

        return (
            pod,
            ComposeServices.model_validate_json(raw_services) if raw_services is not None else None,
            SandboxAgentBundle.model_validate_json(raw_bundle) if raw_bundle is not None else None,
        )

    def _sandbox_pod(self, sandbox_id: str, namespace: str, tenant: str | None) -> Any:
        """The sandbox's pod, or None if it has none or it's another tenant's."""
        pods = self.k8s_client.list_pods(namespace=namespace, label_selector=f"{SANDBOX_ID_LABEL}={sandbox_id}")
        pod = pods[0] if pods else None
        if pod is not None and tenant is not None:
            owner = (pod.metadata.labels or {}).get(TENANT_LABEL)
            # An unlabeled pod isn't any tenant's, as in the stock server.
            if owner is not None and owner != tenant:
                pod = None
        return pod

    def audit_log(self, sandbox_id: str, namespace: str, tenant: str | None = None) -> str:
        """The audit sidecar's log: one signed JSON record per line. 404 if the sandbox has no audit sidecar.

        Records only reach the log once written, so a read before the sandbox stops lacks the end records.
        """
        pod = self._sandbox_pod(sandbox_id, namespace, tenant)
        if pod is None or (pod.metadata.labels or {}).get(SANDBOX_AUDIT_LABEL) != "enabled":
            raise _error(404, "NOT_FOUND", f"sandbox {sandbox_id} has no audit sidecar")
        return self.k8s_client.get_core_v1_api().read_namespaced_pod_log(
            pod.metadata.name,
            pod.metadata.namespace,
            container=SANDBOX_AUDIT_CONTAINER,
            limit_bytes=AUDIT_LOG_LIMIT_BYTES,
        )

    def services_status(self, sandbox_id: str, namespace: str, tenant: str | None = None) -> dict[str, Any]:
        """``{"failure": str | None, "not_ready": [names]}`` for the sandbox's agent bundle and services.

        A failure names the first container that can't come up, in start order, and includes its
        last log lines, so the client can fail the trial with the cause instead of a timeout. The
        bundle's init container is listed in ``not_ready`` as ``agent-bundle`` until it exits 0.
        """
        pod, services, bundle = self.find_pod(sandbox_id, namespace, tenant)
        not_ready: list[str] = []

        # The bundle's init container runs before any service, so it's checked first.
        if bundle is not None:
            bundle_failure, installed = agent_bundle_state(pod)
            if bundle_failure is not None:
                return {
                    "failure": self._failure(pod, AGENT_BUNDLE_CONTAINER, "agent bundle", bundle_failure),
                    "not_ready": [],
                }
            if not installed:
                not_ready.append(AGENT_BUNDLE_CONTAINER)

        if services is not None:
            failure, services_not_ready = service_states(pod, services)
            not_ready.extend(services_not_ready)
            if failure is not None:
                name, why = failure
                return {"failure": self._failure(pod, name, f"service {name!r}", why), "not_ready": not_ready}
        return {"failure": None, "not_ready": not_ready}

    def _failure(self, pod: Any, container: str, label: str, reason: str) -> str:
        """``"<label> <reason>"`` for a container that can't come up, with its last log lines."""
        # A container that never started has no logs; report the failure anyway.
        try:
            tail = self.k8s_client.get_core_v1_api().read_namespaced_pod_log(
                pod.metadata.name, pod.metadata.namespace, container=container, tail_lines=LOG_TAIL_LINES
            )
        except Exception as exc:
            tail = f"<logs unavailable: {exc.__class__.__name__}>"
        return f"{label} {reason}. Last log lines:\n{tail}"

    def exec(
        self, sandbox_id: str, service: str, req: ExecRequest, namespace: str, tenant: str | None = None
    ) -> ExecResponse:
        """Run ``req.command`` in one of the sandbox's services through the Kubernetes exec API.

        Blocking; the route runs it on the extension's thread pool. 404 if ``service`` isn't one of
        the sandbox's services, 504 on timeout, 413 if the output passes the limit.
        """
        pod, services, _ = self.find_pod(sandbox_id, namespace, tenant)
        # Only the task's services, never sandbox, egress, execd or the agent bundle.
        if services is None or service not in services.names():
            raise _error(404, "NOT_FOUND", f"{service!r} is not a compose service of sandbox {sandbox_id}")

        # stream() patches the ApiClient it runs on, so each exec gets its own.
        with k8s.ApiClient() as api_client:
            ws = stream(
                k8s.CoreV1Api(api_client).connect_get_namespaced_pod_exec,
                pod.metadata.name,
                pod.metadata.namespace,
                container=service,
                command=req.command,
                stderr=True,
                stdin=False,
                stdout=True,
                tty=False,
                _preload_content=False,
            )
            try:
                out, err = _read_output(ws, req.timeout)
                code = ws.returncode
            finally:
                ws.close()
        return ExecResponse(exit_code=code if code is not None else -1, stdout=out, stderr=err)


def _read_output(ws: Any, timeout: float) -> tuple[str, str]:
    """Read an exec stream's stdout and stderr until the command exits.

    Raises a 504 after ``timeout`` seconds and a 413 once the output passes
    ``EXEC_OUTPUT_LIMIT_BYTES``, since it's all held in memory.
    """
    out: list[str] = []
    err: list[str] = []
    size = 0
    deadline = time.monotonic() + timeout
    while ws.is_open():
        if time.monotonic() > deadline:
            raise _error(504, "EXEC_TIMEOUT", f"command timed out after {timeout}s")
        # Wait up to a second for frames, so the deadline is checked at least that often.
        ws.update(timeout=1)
        if ws.peek_stdout():
            out.append(ws.read_stdout())
            size += len(out[-1])
        if ws.peek_stderr():
            err.append(ws.read_stderr())
            size += len(err[-1])
        if size > EXEC_OUTPUT_LIMIT_BYTES:
            raise _error(413, "EXEC_OUTPUT_TOO_LARGE", f"command output exceeds {EXEC_OUTPUT_LIMIT_BYTES} bytes")
    return "".join(out), "".join(err)


def end_create_wait(status_info: dict[str, Any]) -> bool:
    """The stock create wait's unschedulable check, which also ends the wait with the message of a Failed sandbox."""
    if _stock_is_unschedulable_status(status_info):
        return True
    if status_info.get("state") == "Failed":
        raise HTTPException(
            status_code=500,
            detail={
                "code": SandboxErrorCodes.K8S_POD_FAILED,
                "message": f"Sandbox failed to start: {status_info.get('message') or 'no message'}",
            },
        )
    return False


def _error(status: int, code: str, message: str) -> HTTPException:
    """An HTTPException in the server's error shape."""
    return HTTPException(status_code=status, detail={"code": f"NEMO::{code}", "message": message})


def _require_provider() -> NemoComposeProvider:
    """The extension's provider; 503 if the server built another runtime's provider instead."""
    if _provider is None:
        raise _error(503, "EXTENSION_INACTIVE", "the server is not using the batchsandbox runtime")
    return _provider


def _caller_scope(provider: NemoComposeProvider) -> tuple[str, str | None]:
    """``(namespace, tenant name)`` for the request being served.

    A server with tenants resolves the caller's API key to a tenant and creates its sandboxes in that tenant's
    namespace. Without tenants every sandbox is in the provider's namespace, and there is no tenant name.
    Read this in the route, not in the thread pool, which doesn't carry the request's context.
    """
    tenant = get_current_tenant()
    if tenant is None:
        return provider.namespace, None
    return tenant.namespace, tenant.name


class ExecRequest(BaseModel):
    """The argv to run, without a shell, and how many seconds to wait for it."""

    model_config = ConfigDict(extra="forbid")

    command: list[str] = Field(min_length=1)
    timeout: float = Field(default=300, gt=0, le=3600)


class ExecResponse(BaseModel):
    """``exit_code`` is -1 when Kubernetes reported none."""

    exit_code: int
    stdout: str
    stderr: str


router = APIRouter(prefix="/v1/nemo-ext")


@router.get("/health")
async def health() -> dict[str, Any]:
    """200 when the extension is loaded and its provider is active; clients check this before create."""
    _require_provider()
    return {"status": "ok", "extension": "nemo-compose-services", "features": list(EXTENSION_FEATURES)}


@router.get("/sandboxes/{sandbox_id}/services")
async def services_status(sandbox_id: str) -> dict[str, Any]:
    """Which of the sandbox's services failed or aren't ready; see ``NemoComposeProvider.services_status``."""
    provider = _require_provider()
    namespace, tenant = _caller_scope(provider)
    # The Kubernetes client blocks, so it runs off the event loop.
    return await asyncio.get_running_loop().run_in_executor(
        _pool, provider.services_status, sandbox_id, namespace, tenant
    )


@router.post("/sandboxes/{sandbox_id}/services/{service}/exec", response_model=ExecResponse)
async def exec_in_service(sandbox_id: str, service: str, req: ExecRequest) -> ExecResponse:
    """Run a command in one service; see ``NemoComposeProvider.exec``. 429 when all exec slots are busy."""
    provider = _require_provider()
    namespace, tenant = _caller_scope(provider)
    # Refuse rather than queue, so a burst of execs can't tie up the server's threads.
    if _exec_slots.locked():
        raise _error(429, "EXEC_BUSY", f"{EXEC_CONCURRENCY} execs are already running; retry later")
    async with _exec_slots:
        return await asyncio.get_running_loop().run_in_executor(
            _pool, provider.exec, sandbox_id, service, req, namespace, tenant
        )


@router.get("/sandboxes/{sandbox_id}/audit", response_class=PlainTextResponse)
async def audit_log(sandbox_id: str) -> str:
    """The sandbox's audit records as JSON lines; see ``NemoComposeProvider.audit_log``."""
    provider = _require_provider()
    namespace, tenant = _caller_scope(provider)
    return await asyncio.get_running_loop().run_in_executor(_pool, provider.audit_log, sandbox_id, namespace, tenant)


@router.get("/jobs/{job_id}/sandbox-evidence")
async def sandbox_evidence(job_id: str, since: float = 0, wait_s: float = 0) -> dict[str, Any]:
    """Every node collector's signed evidence for ``job_id``'s pods created at or after ``since`` (epoch seconds).

    Waits up to ``wait_s`` (at most ``SANDBOX_EVIDENCE_MAX_WAIT_S``) for every pod to be collected in full, that is
    gone and its last records read. ``complete`` says whether that happened. A collector that can't be reached is
    listed with its error, so a reader can tell missing evidence from no evidence.
    """
    provider = _require_provider()
    namespace, tenant = _caller_scope(provider)
    target = os.environ.get(SANDBOX_EVIDENCE_COLLECTORS_ENV_VAR)
    if not target:
        raise _error(404, "NOT_FOUND", "this server has no sandbox evidence collectors")
    loop = asyncio.get_running_loop()
    deadline = time.monotonic() + min(max(wait_s, 0.0), SANDBOX_EVIDENCE_MAX_WAIT_S)
    while True:
        result = await loop.run_in_executor(_pool, collect_sandbox_evidence, target, job_id, since, namespace, tenant)
        if result["complete"] or time.monotonic() >= deadline:
            return result
        await asyncio.sleep(2)


def collect_sandbox_evidence(
    target: str, job_id: str, since: float, namespace: str, tenant: str | None
) -> dict[str, Any]:
    """Ask every collector behind ``target`` (``host:port``) for ``job_id``'s evidence.

    Collectors answer for their own namespace; one that serves another namespace, or holds a pod labeled for another
    tenant, is reported as refused rather than returned, since its evidence is signed whole.
    """
    host, _, port = target.rpartition(":")
    token_file = os.environ.get(SANDBOX_EVIDENCE_TOKEN_FILE_ENV_VAR)
    token = Path(token_file).read_text().strip() if token_file else ""
    try:
        addresses = sorted({info[4][0] for info in socket.getaddrinfo(host, int(port), proto=socket.IPPROTO_TCP)})
    except OSError as exc:
        return {"job_id": job_id, "complete": False, "collectors": [], "error": f"resolving {host}: {exc}"}
    collectors: list[dict[str, Any]] = []
    path = f"/v1/jobs/{urllib.parse.quote(job_id, safe='')}/evidence?{urllib.parse.urlencode({'since': since})}"
    for address in addresses:
        url = f"http://{f'[{address}]' if ':' in address else address}:{port}{path}"
        try:
            request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(request, timeout=60) as response:
                body = json.load(response)
        except Exception as exc:
            collectors.append({"address": address, "error": f"{type(exc).__name__}: {exc}"})
            continue
        evidence = body.get("evidence") or {}
        other_tenant = tenant is not None and any(
            (pod.get("pod", {}).get("labels") or {}).get(TENANT_LABEL, tenant) != tenant
            for pod in evidence.get("pods", [])
        )
        if evidence.get("namespace") != namespace or other_tenant:
            collectors.append({"address": address, "node": evidence.get("node"), "error": "refused: another scope"})
            continue
        collectors.append({"address": address, "node": evidence.get("node"), **body})
    pods = [pod for c in collectors for pod in (c.get("evidence") or {}).get("pods", [])]
    complete = all("error" not in c for c in collectors) and bool(pods) and all(pod["complete"] for pod in pods)
    return {"job_id": job_id, "since": since, "complete": complete, "collectors": collectors}


@cache
def _audit_source() -> str:
    """The audit sidecar's program, shipped beside this file in the extension ConfigMap."""
    return Path(__file__).with_name("sandbox_audit.py").read_text()


def install(argv: list[str]) -> None:
    """Load the extension into the server process that ``argv`` starts. Raises if it can't."""
    # Overriding a method the server no longer has would silently drop the services.
    for name in (
        "_merge_pod_spec_extras",
        "_create_workload_from_pool",
        "get_status",
        "_parse_pod_ip",
    ):
        if not callable(getattr(BatchSandboxProvider, name, None)):
            raise RuntimeError(f"BatchSandboxProvider.{name} is missing; this server version is unsupported")
    if not callable(getattr(kubernetes_service, "_is_unschedulable_status", None)):
        raise RuntimeError("KubernetesSandboxService's create wait has changed; this server version is unsupported")
    if not callable(getattr(kubernetes_service, "_attach_egress_auth_headers", None)):
        raise RuntimeError(
            "KubernetesSandboxService no longer attaches the egress token; this server version is unsupported"
        )
    if "--reload" in argv:
        raise RuntimeError("--reload starts the server in a subprocess, without the extension")
    if os.environ.get(SANDBOX_AUDIT_IMAGE_ENV_VAR) and not Path(__file__).with_name("sandbox_audit.py").is_file():
        raise RuntimeError(f"{SANDBOX_AUDIT_IMAGE_ENV_VAR} is set, but the ConfigMap's sandbox_audit.py isn't mounted")

    # Importing the server's main module loads its config and builds the provider, so register
    # ours and point it at the config file first, as the server CLI would.
    if "--config" in argv:
        os.environ[CONFIG_ENV_VAR] = argv[argv.index("--config") + 1]
    provider_factory.register_provider(provider_factory.PROVIDER_TYPE_BATCHSANDBOX, NemoComposeProvider)
    # The service looks this up by name in its own module on every endpoint request, so this takes effect there.
    kubernetes_service._attach_egress_auth_headers = attach_egress_auth_headers
    kubernetes_service._is_unschedulable_status = end_create_wait
    import opensandbox_server.main as server_main

    server_main.app.include_router(router)
    logger.info("nemo-ext: compose services extension loaded (provider active: %s)", _provider is not None)
