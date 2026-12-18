# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serves ``restart_policy: Always`` deployments as Run:ai Inference workloads; jobs and volumes stay on k8s."""

import asyncio
import base64
import logging
import time
from functools import partial
from typing import Any, NamedTuple

from nemo_deployments_plugin.backends import labels as lb
from nemo_deployments_plugin.backends.base import BackendStatusUpdate, LogResult
from nemo_deployments_plugin.backends.k8s import compiler as k8s_compiler
from nemo_deployments_plugin.backends.k8s import jobs
from nemo_deployments_plugin.backends.k8s.backend import K8sDeploymentBackend, _prefer_failed_delete_result
from nemo_deployments_plugin.backends.k8s.status import missing_deployment_status
from nemo_deployments_plugin.backends.runai import models as m
from nemo_deployments_plugin.backends.runai.client import RunaiApiError, RunaiClient
from nemo_deployments_plugin.backends.runai.compiler import RunaiConfigError, compile_inference_spec
from nemo_deployments_plugin.backends.runai.config import RunaiExecutorConfig
from nemo_deployments_plugin.entities import DeploymentConfig
from nemo_deployments_plugin.secrets import (
    SecretResolutionError,
    delete_secret,
    resolve_deployment_secret_env,
    write_secret,
)
from nemo_deployments_plugin.types import DeploymentStatus, Endpoint
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.entity_client import NemoEntityNotFoundError
from nemo_helix_plugin.k8s_naming import k8s_safe_name

logger = logging.getLogger(__name__)


def runai_workload_name(workspace: str, name: str) -> str:
    """Name of the Run:ai workload and its Knative Service (<= 50 chars so Knative's derived names fit in 63)."""
    return k8s_safe_name(f"dep-{workspace}-{name}", max_length=50, hash_input=lb.deployment_key(workspace, name))


def without_platform_auth(config: DeploymentConfig) -> DeploymentConfig:
    """The config without the auth settings the platform adds to every deployment.

    Run:ai cannot run an auth proxy sidecar or workload identity, and authenticates callers itself
    (`authorization_type`). The platform adds both whenever platform auth is on. Callers cannot request the auth
    proxy, so it is always removed. A workload identity is removed only if the platform added it. One the
    caller asked for stays, and the compiler rejects it. Jobs, which run on the Kubernetes backend, never go
    through this: it needs both.
    """
    update: dict[str, Any] = {
        "auth_proxy_sidecar": False,
        "auth_proxy_sidecar_identity": None,
        "auth_proxy_sidecar_on_behalf_of": None,
    }
    if not config.explicit_workload_identity:
        update["workload_identity"] = None
    return config.model_copy(update=update)


# A token is rewritten into its secret once less than this is left, well before consumers see it expire.
TOKEN_MIN_TTL_SECONDS = 600
# The token secret is rewritten at least this often, so one deleted or edited behind our back is restored.
TOKEN_SECRET_REWRITE_SECONDS = 60


class WrittenToken(NamedTuple):
    token: str
    expires_at: float  # time.monotonic()
    written_at: float  # time.monotonic()


def runai_token_secret_name(workspace: str, name: str) -> str:
    """Platform secret holding the Run:ai token that callers of an `authenticatedUsers` deployment must send."""
    return k8s_safe_name(f"runai-token-{name}", max_length=63, hash_input=lb.deployment_key(workspace, name))


def knative_endpoints(ksvc: m.KnativeService, *, external: bool, auth_secret: str | None) -> list[Endpoint]:
    """Endpoints as reported by Knative: the cluster-local address first, then the external URL when requested."""
    local, url = ksvc.local_url, ksvc.external_url
    endpoints = [Endpoint(name="http", url=local, protocol="http", auth_secret=auth_secret)] if local else []
    if external and url and url != local:
        protocol = "https" if url.startswith("https:") else "http"
        endpoints.append(Endpoint(name="external", url=url, protocol=protocol, auth_secret=auth_secret))
    return endpoints


def status_from_workload(
    workload: m.Workload | None,
    name: str,
    endpoints: list[Endpoint],
    *,
    external: bool,
    token_required: bool,
    token_error: str | None = None,
) -> BackendStatusUpdate:
    if workload is None:
        return missing_deployment_status(deployment_name=name)
    status: DeploymentStatus = "STARTING"
    if workload.phase == "Running":
        status = "READY"
    elif workload.phase == "Deleting":
        status = "DELETING"
    elif workload.phase in {"Failed", "Stopped", "Stopping", "Completed"}:
        status = "FAILED"
    detail = next((c.message for c in workload.conditions if c.status != "True" and c.message), "")
    message = f"Run:ai workload {name} is {workload.phase}" + (f": {detail}" if detail else "")
    if status == "READY" and len(endpoints) < 1 + external:  # Not routable until Knative reports its address(es).
        status, message = "STARTING", f"Run:ai workload {name} is Running; waiting for its Knative endpoint"
    elif status == "READY" and token_required and not endpoints[0].auth_secret:
        # Retried every poll. Models counts its pending timeout from when the deployment left READY, so a
        # lapsed token does not fail a long-running deployment at once.
        status, message = (
            "STARTING",
            f"Run:ai workload {name} is Running; waiting for a valid inference token"
            + (f": {token_error}" if token_error else ""),
        )
    return BackendStatusUpdate(status=status, status_message=message, endpoints=endpoints if status == "READY" else [])


class RunaiDeploymentBackend(K8sDeploymentBackend):
    def init(self) -> None:
        super().init()
        self._runai_config = RunaiExecutorConfig.model_validate(self._config)
        self._runai_client: RunaiClient | None = None
        self._caller_client: RunaiClient | None = None
        self._project: m.Project | None = None
        self._written_tokens: dict[str, WrittenToken] = {}  # by token secret name

    def shutdown(self) -> None:
        for client in (getattr(self, "_runai_client", None), getattr(self, "_caller_client", None)):
            if client is None:
                continue
            try:
                asyncio.get_running_loop().create_task(client.aclose())
            except RuntimeError:
                asyncio.run(client.aclose())
        super().shutdown()

    async def _credentials(self, secret_name: str) -> tuple[str, str]:
        cfg = self._runai_config
        secret = await asyncio.to_thread(
            self._clients.core_v1.read_namespaced_secret,
            name=secret_name,
            namespace=cfg.effective_namespace,
            _request_timeout=self._clients.request_timeout,
        )
        data = {key: base64.b64decode(value).decode() for key, value in (secret.data or {}).items()}
        if not {"client-id", "client-secret"} <= data.keys():
            raise RunaiConfigError(f"Secret '{secret_name}' needs keys client-id and client-secret")
        return data["client-id"], data["client-secret"]

    def _runai(self) -> RunaiClient:
        if self._runai_client is None:
            cfg = self._runai_config
            self._runai_client = RunaiClient(
                cfg.base_url, partial(self._credentials, cfg.credentials_secret), cfg.verify
            )
        return self._runai_client

    def _caller(self) -> RunaiClient:
        """Client for the role-less identity that mints caller tokens: they are readable from platform secrets."""
        if self._caller_client is None:
            cfg = self._runai_config
            self._caller_client = RunaiClient(
                cfg.base_url, partial(self._credentials, cfg.inference_credentials_secret), cfg.verify
            )
        return self._caller_client

    async def _find(self, workspace: str, name: str, namespace: str) -> tuple[RunaiClient, str, m.Workload | None]:
        """The client, project id and this deployment's workload (if any); never a foreign one of the same name."""
        runai, cfg = self._runai(), self._runai_config
        if self._project is None:
            self._project = await runai.get_project(cfg.project, cfg.cluster_id)
        project_namespace = self._project.namespace
        if project_namespace != namespace:
            raise RunaiConfigError(
                f"Run:ai project '{cfg.project}' uses namespace '{project_namespace}', not '{namespace}'"
            )
        project_id, workload_name = self._project.id, runai_workload_name(workspace, name)
        workload = await runai.find_inference(name=workload_name, project_id=project_id)
        if workload is not None:
            owner = await runai.get_inference_labels(workload.id)
            if (owner.get(lb.DEPLOYMENT_WORKSPACE_LABEL), owner.get(lb.DEPLOYMENT_NAME_LABEL)) != (workspace, name):
                raise RunaiConfigError(
                    f"Run:ai workload '{workload_name}' exists but is not managed by {workspace}/{name}"
                )
        return runai, project_id, workload

    async def _sync_token_secret(self, runai: RunaiClient, workspace: str, name: str) -> tuple[str | None, str | None]:
        """Keep the platform secret behind an `authenticatedUsers` deployment's provider holding a live token.

        Returns the secret name, or None if no written token is still valid, and the last renewal error. A failed
        renewal keeps the previous token until it expires.
        """
        secret_name, error = runai_token_secret_name(workspace, name), None
        try:
            token, expires_at = await runai.token(TOKEN_MIN_TTL_SECONDS)
            written = self._written_tokens.get(secret_name)
            now = time.monotonic()
            if written is None or written.token != token or now - written.written_at >= TOKEN_SECRET_REWRITE_SECONDS:
                await write_secret(self._nemo_client, workspace, secret_name, token, f"Run:ai token for {name}")
                written = WrittenToken(token, expires_at, now)
            self._written_tokens[secret_name] = written
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            logger.warning("Could not refresh Run:ai token secret %s/%s", workspace, secret_name, exc_info=True)
        written = self._written_tokens.get(secret_name)
        return (secret_name if written and time.monotonic() < written.expires_at else None), error

    def _knative(self, operation: str, namespace: str, *args: str, **kwargs: str) -> Any:
        api, timeout = (
            getattr(self._clients.custom_objects, f"{operation}_namespaced_custom_object"),
            self._clients.request_timeout,
        )
        return asyncio.to_thread(
            api, "serving.knative.dev", "v1", namespace, "services", *args, _request_timeout=timeout, **kwargs
        )

    def _resolve_deployment_auth_config(self, config: DeploymentConfig) -> DeploymentConfig:
        # Inference uses Run:ai auth, including when Kubernetes cleanup reads its config.
        if config.restart_policy == "Always":
            return config
        return super()._resolve_deployment_auth_config(config)

    async def _runai_namespace(self, workspace: str, name: str, *, orphans: bool = False) -> str | None:
        """The namespace if Run:ai serves this deployment, else None. `orphans`: also if its entity is gone."""
        try:
            _, config, backend_config = await self._load_deployment_context(workspace, name)
        except NemoEntityNotFoundError:
            return self._namespace({}) if orphans else None
        return self._namespace(backend_config) if config.restart_policy == "Always" else None

    def _namespace(self, backend_config: dict[str, Any]) -> str:
        return jobs.resolve_deployment_namespace(
            default_namespace=self._runai_config.effective_namespace,
            k8s_config=jobs.resolve_k8s_deployment_config(backend_config),
        )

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
        try:
            config = await self._read_deployment_config(workspace, config_name)
        except Exception as exc:  # No fallback to the Kubernetes backend: that would run it as a plain Deployment.
            return BackendStatusUpdate(status="FAILED", status_message=f"Failed to load DeploymentConfig: {exc}")
        if config.restart_policy != "Always":
            return await super().create_deployment(
                workspace=workspace,
                name=name,
                config_name=config_name,
                labels=labels,
                backend_config=backend_config,
                auth_context=auth_context,
            )
        config = without_platform_auth(config)
        workload_name = runai_workload_name(workspace, name)
        try:
            secret_env = await resolve_deployment_secret_env(self._nemo_client, config, auth_context=auth_context)
            namespace = self._namespace(backend_config)
            if (
                namespace != self._runai_config.effective_namespace
            ):  # Reads, deletes and orphan cleanup use the default.
                raise RunaiConfigError(
                    f"Run:ai deployments run in namespace '{self._runai_config.effective_namespace}'"
                )
            identity = lb.deployment_identity_labels(
                workspace, name, config.restart_policy, config_name=config_name, backoff_limit=config.backoff_limit
            )
            secret = k8s_compiler.build_secret_body(
                workspace=workspace, deployment_name=name, labels=identity, secret_env=secret_env
            )
            spec = compile_inference_spec(
                config,
                workspace,
                {**labels, **config.labels, **identity},
                jobs.resolve_k8s_deployment_config(backend_config),
                self._runai_config,
                lb.k8s_deployment_secret_name(workspace, name) if secret is not None else None,
                set(secret_env),
            )
            runai, project_id, existing = await self._find(workspace, name, namespace)
            if secret is not None:
                await asyncio.to_thread(
                    k8s_compiler.create_secret,
                    self._clients.core_v1,
                    namespace=namespace,
                    body=secret,
                    expected_labels=identity,
                    timeout=self._clients.request_timeout,
                )
            if existing is None:
                try:
                    await runai.create_inference(
                        m.CreateInference(
                            name=workload_name,
                            project_id=project_id,
                            cluster_id=self._runai_config.cluster_id,
                            spec=spec,
                        )
                    )
                except RunaiApiError as exc:
                    if exc.status_code != 409:
                        raise
                    _, _, winner = await self._find(workspace, name, namespace)  # Lost a race: it must be ours.
                    if winner is None:
                        raise RunaiConfigError(f"Run:ai workload {workload_name} conflicts with an existing workload")
        except (RunaiConfigError, SecretResolutionError) as exc:
            return BackendStatusUpdate(status="FAILED", status_message=str(exc))
        except Exception as exc:
            logger.exception("Failed to create Run:ai workload %s", workload_name)
            return BackendStatusUpdate(status="FAILED", status_message=f"Failed to create Run:ai workload: {exc}")
        return BackendStatusUpdate(status="STARTING", status_message=f"Run:ai workload {workload_name} created")

    async def read_status(self, *, workspace: str, name: str) -> BackendStatusUpdate:
        workload_name, external = runai_workload_name(workspace, name), self._runai_config.access == "external"
        try:
            namespace = await self._runai_namespace(workspace, name)
            if namespace is None:
                return await super().read_status(workspace=workspace, name=name)
            _, _, workload = await self._find(workspace, name, namespace)
            token_required = self._runai_config.authorization_type == "authenticatedUsers"
            auth_secret, token_error = None, None
            if workload and workload.phase == "Running" and token_required:
                auth_secret, token_error = await self._sync_token_secret(self._caller(), workspace, name)
            ksvc = m.KnativeService()
            if workload:
                try:
                    ksvc = m.KnativeService.model_validate(await self._knative("get", namespace, workload_name))
                except Exception:  # E.g. missing Knative RBAC: reported below as waiting for the endpoint.
                    logger.warning("Could not read Knative Service %s/%s", namespace, workload_name, exc_info=True)
        except RunaiConfigError as exc:
            return BackendStatusUpdate(status="FAILED", status_message=str(exc))
        except Exception as exc:  # Transient (API, network, entity store): keep polling rather than going terminal.
            return BackendStatusUpdate(status="UNKNOWN", status_message=f"Failed to read Run:ai workload: {exc}")
        endpoints = knative_endpoints(ksvc, external=external, auth_secret=auth_secret)
        return status_from_workload(
            workload,
            workload_name,
            endpoints,
            external=external,
            token_required=token_required,
            token_error=token_error,
        )

    async def delete_deployment(self, workspace: str, name: str) -> BackendStatusUpdate:
        workload_name = runai_workload_name(workspace, name)
        try:
            namespace = await self._runai_namespace(workspace, name, orphans=True)
        except Exception as exc:
            return BackendStatusUpdate(status="FAILED", status_message=f"Failed to load deployment: {exc}")
        if namespace is None:
            return await super().delete_deployment(workspace, name)
        result = BackendStatusUpdate(status="SUCCEEDED", status_message=f"Run:ai workload {workload_name} deleted")
        try:
            runai, _, workload = await self._find(workspace, name, namespace)
            if workload is not None:
                await runai.delete_inference(workload.id)
            secret_name = runai_token_secret_name(workspace, name)
            await delete_secret(self._nemo_client, workspace, secret_name)
            self._written_tokens.pop(secret_name, None)
            await asyncio.to_thread(
                k8s_compiler.delete_secret_best_effort,
                self._clients.core_v1,
                namespace=namespace,
                name=lb.k8s_deployment_secret_name(workspace, name),
                expected_labels={lb.DEPLOYMENT_WORKSPACE_LABEL: workspace, lb.DEPLOYMENT_NAME_LABEL: name},
                timeout=self._clients.request_timeout,
            )
        except Exception as exc:
            result = BackendStatusUpdate(status="FAILED", status_message=f"Failed to delete Run:ai workload: {exc}")
        # The k8s delete also removes a Job-backed deployment, or an orphan once the entity is gone.
        return _prefer_failed_delete_result(result, await super().delete_deployment(workspace, name))

    async def list_managed_deployment_names(self) -> list[str]:
        names = set(await super().list_managed_deployment_names())
        try:
            services = m.KnativeServiceList.model_validate(
                await self._knative(
                    "list",
                    self._runai_config.effective_namespace,
                    label_selector=f"{lb.managed_by_label_selector()},{lb.RESTART_POLICY_LABEL}=Always",
                )
            )
        except Exception:
            logger.warning("Failed to list managed Knative Services", exc_info=True)
            return sorted(names)
        ws_label, name_label = lb.DEPLOYMENT_WORKSPACE_LABEL, lb.DEPLOYMENT_NAME_LABEL
        found = [svc.labels for svc in services.items]
        return sorted(names | {f"{x[ws_label]}/{x[name_label]}" for x in found if ws_label in x and name_label in x})

    async def get_logs(self, *, workspace: str, name: str, tail: int = 100) -> LogResult:
        try:
            namespace = await self._runai_namespace(workspace, name)
        except Exception as exc:
            return LogResult(lines=[f"Failed to load deployment: {exc}"])
        if namespace is None:
            return await super().get_logs(workspace=workspace, name=name, tail=tail)
        workload_name = runai_workload_name(workspace, name)
        try:
            _, _, workload = await self._find(workspace, name, namespace)  # Never read a foreign workload's logs.
        except Exception as exc:
            return LogResult(lines=[f"Failed to read workload logs: {exc}"])
        if workload is None:
            return LogResult(lines=[])
        core_v1, timeout = self._clients.core_v1, self._clients.request_timeout

        def _logs() -> str:
            selector = f"serving.knative.dev/service={workload_name}"
            pods = core_v1.list_namespaced_pod(namespace, label_selector=selector, _request_timeout=timeout).items
            pod = jobs.newest_pod(list(pods or []))
            if pod is None or pod.metadata is None or pod.spec is None:
                return ""
            names = (c.name for c in pod.spec.containers)  # Skip the Knative and Run:ai auth sidecars.
            container = next((n for n in names if n != "queue-proxy" and "oauth2-proxy" not in n), workload_name)
            return jobs.read_pod_log_text(
                core_v1,
                name=pod.metadata.name,
                namespace=namespace,
                container=container,
                tail_lines=tail,
                timestamps=True,
                _request_timeout=timeout,
            )

        try:
            lines, truncated = jobs.trim_log_text(await asyncio.to_thread(_logs))
        except Exception as exc:
            return LogResult(lines=[f"Failed to read workload logs: {exc}"])
        return LogResult(lines=lines, truncated=truncated)
