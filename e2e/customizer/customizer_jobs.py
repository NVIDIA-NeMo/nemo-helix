# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Job submission, vLLM deploy, and teardown helpers for customizer GPU e2e tests."""

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote

import httpx
import pytest
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import NemoHTTPError, NemoTransportError, NotFoundError
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.inference_gateway.client import InferenceGatewayClient
from nemo_helix_plugin.inference_gateway.types import JsonBody
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.types import HelixJobResponse
from nemo_helix_plugin.models.client import ModelsClient
from nemo_helix_plugin.models.types import (
    ContainerExecutorConfig,
    CreateModelDeploymentConfigRequest,
    CreateModelDeploymentRequest,
    Engine,
    ListDeploymentConfigsQueryParams,
    ListDeploymentsQueryParams,
    ModelDeploymentConfigModelSpec,
    ToolCallConfig,
)
from nhx.customization_common.sdk.client import CustomizationClient
from nhx.customization_common.sdk.types import CustomizationJobCreateRequest
from nhx.testing.e2e import wait_for_platform_job
from pydantic import BaseModel

from e2e.customizer.customization_helpers import _format_status, unique_name

if TYPE_CHECKING:
    from kubernetes.client import CoreV1Api, V1Pod

logger = logging.getLogger(__name__)

MODEL_FREE_NIM_IMAGE = os.environ.get("E2E_MODEL_FREE_NIM_IMAGE", "nvcr.io/nim/nvidia/vllm-model-free-nim")
MODEL_FREE_NIM_TAG = os.environ.get("E2E_MODEL_FREE_NIM_TAG", "latest")

_DOCKER_LOG_TAIL_LINES = 300
_K8S_TIMEOUT_SECONDS = 60
_MODEL_STORE_MOUNT_PATH = "/model-store"
_MODEL_STORE_LISTING_LINES = 200
_SENSITIVE_ASSIGNMENT_RE = re.compile(
    r"(?i)\b("
    r"HF_TOKEN|NGC_API_KEY|NEMO_JOBS_IMAGE_REGISTRY_PASSWORD|AWS_SECRET_ACCESS_KEY|"
    r"TOKEN|PASSWORD|SECRET|API_KEY"
    r")=([^\s,;]+)"
)
_SAFE_FILENAME_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


def get_job_failure_details(client: NemoClient, job_name: str, workspace: str) -> str:
    """Fetch job status and recent logs for a failed customization job."""
    details = [f"Job {job_name} failed. Details:"]
    jobs = JobsClient.from_client(client)

    try:
        job_status = jobs.get_job_status(name=job_name, workspace=workspace).data()
        details.append(f"\nJob Status: {job_status.model_dump_json(indent=2)}")
    except Exception as exc:
        details.append(f"\nFailed to get job status: {exc}")

    try:
        entries = list(jobs.list_job_logs(name=job_name, workspace=workspace).items())
        if entries:
            details.append("\nJob Logs (last 20 entries):")
            for entry in entries[-20:]:
                details.append(f"  [{entry.job_step}] {entry.message}")
        else:
            details.append("\nNo logs available")
    except Exception as exc:
        details.append(f"\nFailed to get job logs: {exc}")

    return "\n".join(details)


def get_deployment_failure_details(
    client: NemoClient,
    workspace: str,
    deployment_name: str,
    deployment_config_name: str | None = None,
) -> str:
    """Fetch deployment/config details for a failed inference deployment."""
    details = [f"Deployment {deployment_name} failed. Details:"]
    models = ModelsClient.from_client(client)

    try:
        deployment_status = models.get_deployment(name=deployment_name, workspace=workspace).data()
        details.extend(["", "Deployment Status:", _format_status(deployment_status)])
    except Exception as exc:
        details.extend(["", f"Failed to get deployment status: {exc}"])

    _append_substrate_deployment_details(client, workspace, deployment_name, details)

    if deployment_config_name:
        try:
            deployment_config = models.get_deployment_config(name=deployment_config_name, workspace=workspace).data()
            details.extend(["", "Deployment Config:", _format_status(deployment_config)])
        except Exception as exc:
            details.extend(["", f"Failed to get deployment config: {exc}"])

    return "\n".join(details)


def _append_substrate_deployment_details(
    client: NemoClient,
    workspace: str,
    deployment_name: str,
    details: list[str],
) -> None:
    """Append raw deployments-plugin status for model deployment substrate."""
    base_url = str(client.base_url).rstrip("/")
    for substrate_name in _substrate_deployment_names(deployment_name):
        path = (
            f"{base_url}/apis/deployments/v2/workspaces/{quote(workspace, safe='')}"
            f"/deployments/{quote(substrate_name, safe='')}"
        )
        try:
            # The client's transport carries its auth headers; a bare httpx call gets a 401 on auth clusters.
            response = client.http_client.get(path, timeout=5.0)
            if response.status_code == 404:
                continue
            response.raise_for_status()
            details.extend(
                [
                    "",
                    f"Substrate Deployment {substrate_name}:",
                    json.dumps(response.json(), indent=2, sort_keys=True),
                ]
            )
        except Exception as exc:
            details.extend(["", f"Failed to get substrate deployment {substrate_name}: {exc}"])


def _substrate_deployment_names(deployment_name: str) -> tuple[str, str]:
    return (f"{deployment_name}-puller", f"{deployment_name}-server")


def _collect_substrate_logs(workspace: str, deployment_name: str) -> None:
    """Collect deployments-plugin container logs before model cleanup removes them.

    Docker containers are read through the Docker SDK. Any substrate with no Docker
    container (the Kubernetes backend, or no reachable Docker daemon) falls back to
    the Kubernetes client so a crash-looping server pod still leaves its logs behind.
    """
    try:
        _save_substrate_logs(workspace, deployment_name)
    except Exception:
        # Even mkdir/write failures must not skip teardown or mask the readiness failure.
        logger.warning("Could not save substrate diagnostics for %s", deployment_name, exc_info=True)


def _save_substrate_logs(workspace: str, deployment_name: str) -> None:
    log_dir = Path(os.environ.get("JOB_LOGS_DIR", "docker/customizer-logs"))
    log_dir.mkdir(parents=True, exist_ok=True)

    missing = set(_substrate_deployment_names(deployment_name))
    try:
        import docker

        client = docker.from_env()
    except Exception as exc:
        logger.warning("Docker unavailable; trying Kubernetes for substrate logs: %s", exc)
    else:
        try:
            for substrate_name in list(missing):
                containers = client.containers.list(all=True, filters=_substrate_filters(workspace, substrate_name))
                for container in containers:
                    _write_container_diagnostics(log_dir, container, substrate_name)
                if containers:
                    missing.discard(substrate_name)
        except Exception as exc:
            logger.warning("Failed to collect substrate Docker logs: %s", exc, exc_info=True)
        finally:
            try:
                client.close()
            except Exception:
                pass

    for substrate_name in sorted(missing):
        if not _collect_substrate_k8s_logs(workspace, substrate_name, log_dir):
            (log_dir / f"containers-{_safe_filename(substrate_name)}.txt").write_text(
                f"No Docker containers or Kubernetes pods found for {workspace}/{substrate_name}\n"
            )


def _substrate_filters(workspace: str, substrate_name: str) -> dict[str, list[str]]:
    return {
        "label": [
            "managed-by=nemo-deployments",
            f"nemo.nvidia.com/deployment-workspace={workspace}",
            f"nemo.nvidia.com/deployment-name={substrate_name}",
        ]
    }


def _collect_substrate_k8s_logs(workspace: str, substrate_name: str, log_dir: Path) -> bool:
    """Read pod status, events and logs via the runner's current kubeconfig."""
    selector = ",".join(_substrate_filters(workspace, substrate_name)["label"])
    try:
        from kubernetes import client, config

        with config.new_client_from_config() as api_client:
            api = client.CoreV1Api(api_client)
            pods = api.list_pod_for_all_namespaces(label_selector=selector, _request_timeout=_K8S_TIMEOUT_SECONDS).items
            for pod in pods:
                try:
                    _save_pod_diagnostics(api, pod, log_dir)
                except Exception:
                    logger.warning("Could not save diagnostics for pod %s", pod.metadata.name, exc_info=True)
            return bool(pods)
    except Exception as exc:
        logger.warning("Could not collect Kubernetes diagnostics for %s: %s", substrate_name, exc)
        return False


def _save_pod_diagnostics(api: "CoreV1Api", pod: "V1Pod", log_dir: Path) -> None:
    namespace, name = pod.metadata.namespace, pod.metadata.name
    stem = _safe_filename(name)
    # Don't dump the pod spec: container env can hold literal credentials.
    status = json.dumps(pod.status.to_dict(), indent=2, default=str)
    try:
        events = api.list_namespaced_event(
            namespace, field_selector=f"involvedObject.uid={pod.metadata.uid}", _request_timeout=_K8S_TIMEOUT_SECONDS
        )
        status += "\n" + "\n".join(f"{event.reason}: {event.message}" for event in events.items)
    except Exception as exc:
        status += f"\nCould not list pod events: {exc}"
    (log_dir / f"k8s-describe-{stem}.txt").write_text(_redact_sensitive_values(status))
    for container in (pod.spec.init_containers or []) + pod.spec.containers:
        for previous in (False, True):
            try:
                text = api.read_namespaced_pod_log(
                    name,
                    namespace,
                    container=container.name,
                    previous=previous,
                    timestamps=True,
                    tail_lines=_DOCKER_LOG_TAIL_LINES,
                    _request_timeout=_K8S_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                text = f"Could not read pod logs: {exc}\n"
            suffix = "-previous" if previous else ""
            (log_dir / f"k8s-logs-{stem}-{_safe_filename(container.name)}{suffix}.txt").write_text(
                _redact_sensitive_values(text)
            )
    _write_model_store_listing(api, pod, log_dir / f"k8s-model-store-{stem}.txt")


def _model_store_claim_name(pod: "V1Pod") -> str | None:
    """Return the PVC a pod mounts at the model store, if any."""
    volume_names = {
        mount.name
        for container in pod.spec.containers
        for mount in container.volume_mounts or []
        if mount.mount_path == _MODEL_STORE_MOUNT_PATH
    }
    for volume in pod.spec.volumes or []:
        if volume.persistent_volume_claim and volume.name in volume_names:
            return volume.persistent_volume_claim.claim_name
    return None


def _write_model_store_listing(api: "CoreV1Api", pod: "V1Pod", path: Path) -> None:
    """List what the weight puller left on the model store.

    A weights puller can exit 0 while leaving no model behind, and its pod is deleted
    within a minute of finishing, so a server that then cannot find its model shows
    nothing but its own error. A short read-only pod on the same volume records it.
    """
    claim = _model_store_claim_name(pod)
    if claim is None:
        return
    from kubernetes.client.exceptions import ApiException

    namespace = pod.metadata.namespace
    name = unique_name("model-store-ls")
    manifest = {
        "metadata": {"name": name},
        "spec": {
            **({"nodeName": pod.spec.node_name} if pod.spec.node_name else {}),
            "tolerations": pod.spec.tolerations or [],
            "automountServiceAccountToken": False,
            "activeDeadlineSeconds": _K8S_TIMEOUT_SECONDS,
            "restartPolicy": "Never",
            "volumes": [{"name": "model-store", "persistentVolumeClaim": {"claimName": claim, "readOnly": True}}],
            "containers": [
                {
                    "name": "ls",
                    "image": "docker.io/library/busybox:latest",
                    "command": [
                        "sh",
                        "-c",
                        f"ls -laR {_MODEL_STORE_MOUNT_PATH} | head -n {_MODEL_STORE_LISTING_LINES}",
                    ],
                    "volumeMounts": [
                        {"name": "model-store", "mountPath": _MODEL_STORE_MOUNT_PATH, "readOnly": True},
                    ],
                }
            ],
        },
    }
    text = ""
    try:
        api.create_namespaced_pod(namespace, manifest, _request_timeout=_K8S_TIMEOUT_SECONDS)
        deadline = time.monotonic() + _K8S_TIMEOUT_SECONDS
        while (remaining := deadline - time.monotonic()) > 0:
            phase = api.read_namespaced_pod_status(name, namespace, _request_timeout=remaining).status.phase
            if phase in {"Succeeded", "Failed"}:
                text = api.read_namespaced_pod_log(name, namespace, _request_timeout=_K8S_TIMEOUT_SECONDS)
                break
            time.sleep(min(1, remaining))
        else:
            raise TimeoutError(f"{name} did not finish within {_K8S_TIMEOUT_SECONDS}s")
    except Exception as exc:
        text = f"model store listing failed: {exc}\n"
    finally:
        # Creation can time out after the API server accepted it. Always delete by our unique name.
        try:
            api.delete_namespaced_pod(name, namespace, grace_period_seconds=0, _request_timeout=_K8S_TIMEOUT_SECONDS)
        except Exception as exc:
            if not isinstance(exc, ApiException) or exc.status != 404:
                text += f"\nFailed to delete inspection pod {name}: {exc}"
    path.write_text(_redact_sensitive_values(f"PVC {claim} mounted at {_MODEL_STORE_MOUNT_PATH}:\n{text}"))


def _write_container_diagnostics(log_dir: Path, container: Any, substrate_name: str) -> None:
    name = _safe_filename(getattr(container, "name", "") or substrate_name)
    try:
        container.reload()
    except Exception:
        logger.debug("Could not reload container %s before diagnostics", name, exc_info=True)

    attrs = getattr(container, "attrs", {}) or {}
    config = attrs.get("Config") if isinstance(attrs, dict) else {}
    state = attrs.get("State") if isinstance(attrs, dict) else {}
    image = config.get("Image") if isinstance(config, dict) else None
    labels = config.get("Labels") if isinstance(config, dict) else None
    summary = {
        "id": getattr(container, "id", None),
        "name": getattr(container, "name", None),
        "status": getattr(container, "status", None),
        "image": image,
        "state": state,
        "labels": labels,
    }
    (log_dir / f"inspect-{name}.json").write_text(json.dumps(summary, indent=2, sort_keys=True, default=str))

    try:
        raw_logs = container.logs(stdout=True, stderr=True, timestamps=True, tail=_DOCKER_LOG_TAIL_LINES)
        text = raw_logs.decode("utf-8", errors="replace") if isinstance(raw_logs, bytes) else str(raw_logs)
    except Exception as exc:
        text = f"Failed to get logs for {substrate_name}: {exc}\n"
    (log_dir / f"logs-{name}.txt").write_text(_redact_sensitive_values(text))


def _safe_filename(value: str) -> str:
    return _SAFE_FILENAME_RE.sub("-", value).strip("-") or "container"


def _redact_sensitive_values(text: str) -> str:
    return _SENSITIVE_ASSIGNMENT_RE.sub(lambda match: f"{match.group(1)}=<redacted>", text)


def require_kubernetes_backend(client: NemoClient) -> None:
    """Skip unless the platform has a Kubernetes job backend, which rl jobs require."""
    try:
        profiles = JobsClient.from_client(client).list_execution_profiles()
    except Exception as exc:
        pytest.skip(f"could not list execution profiles to verify rl backend: {exc}")
    backends = {profile.backend for profile in profiles}
    if not backends & {"kubernetes_job", "volcano_job"}:
        pytest.skip("rl requires a kubernetes_job or volcano_job execution backend")


def submit_and_wait_customization_job(
    client: NemoClient,
    backend: str,
    spec: BaseModel,
    workspace: str,
    *,
    name: str | None = None,
    timeout: float = 3600,
    image_pull_timeout: float = 1800,
    poll_interval: float = 30,
) -> tuple[str, HelixJobResponse]:
    """Submit a customization job to ``backend`` and wait for a terminal state."""
    job = (
        CustomizationClient.from_client(client)
        .create_customization_job(
            workspace=workspace,
            backend=backend,
            # exclude_unset: a default sent explicitly would count as set, and skip the
            # server-side defaults that depend on other fields (e.g. learning_rate).
            body=CustomizationJobCreateRequest(spec=spec.model_dump(mode="json", exclude_unset=True), name=name),
        )
        .data()
    )
    logger.info("Submitted %s customization job: %s", backend, job.name)
    final_job = wait_for_platform_job(
        client,
        job.name,
        workspace,
        timeout=timeout,
        image_pull_timeout=image_pull_timeout,
        poll_interval=poll_interval,
    )
    logger.info("Customization job %s finished with status: %s", job.name, final_job.status)
    return job.name, final_job


def deploy_vllm_model(
    client: NemoClient,
    workspace: str,
    model_entity: str,
    *,
    lora_enabled: bool = False,
    max_lora_rank: int = 16,
    gpu: int = 1,
    disk_size: str | None = None,
    additional_args: list[str] | None = None,
    ready_timeout: int = 3600,
    gateway_timeout: int = 120,
) -> tuple[str, str]:
    """Deploy ``model_entity`` with vLLM and wait until inference is routable.

    The models service picks the vLLM image, injects ``--enable-lora`` when
    ``lora_enabled`` is set, and sizes ``--tensor-parallel-size`` from ``gpu`` and the
    model spec unless ``additional_args`` sets it.
    """
    args = list(additional_args or [])
    if lora_enabled:
        args.extend(["--max-lora-rank", str(max_lora_rank)])
    executor_config: dict[str, object] = {"gpu": gpu, "additional_args": args}
    if disk_size is not None:
        executor_config["disk_size"] = disk_size

    deployment_config_name = unique_name("e2e-vllm-config")
    deployment_name = unique_name("e2e-vllm")
    models = ModelsClient.from_client(client)

    logger.info("Deploying %s/%s on vLLM (lora_enabled=%s, gpu=%s)", workspace, model_entity, lora_enabled, gpu)
    models.create_deployment_config(
        workspace=workspace,
        body=CreateModelDeploymentConfigRequest(
            name=deployment_config_name,
            description=f"E2E vLLM deployment for {model_entity}",
            model_entity_id=f"{workspace}/{model_entity}",
            engine=Engine.VLLM,
            model_spec=ModelDeploymentConfigModelSpec(
                model_name=model_entity,
                model_namespace=workspace,
                lora_enabled=lora_enabled,
            ),
            executor_config=ContainerExecutorConfig.model_validate(executor_config),
        ),
    )
    return _deploy_and_wait(
        client,
        workspace,
        deployment_name,
        deployment_config_name,
        ready_timeout=ready_timeout,
        gateway_timeout=gateway_timeout,
    )


def deploy_model_free_nim(
    client: NemoClient,
    workspace: str,
    model_entity: str,
    *,
    lora_enabled: bool = False,
    chat_template: str | None = None,
    tool_call_config: ToolCallConfig | None = None,
    gpu: int = 1,
    ready_timeout: int = 3600,
    gateway_timeout: int = 120,
) -> tuple[str, str]:
    """Deploy ``model_entity`` on the model-free NIM (NIM 2.x) and wait until inference is routable.

    NIM 2.x reads the weights path, the ``vllm serve`` flags (LoRA, tool calling), and the chat
    template from what the models service compiles from this config, not from NIM 1.x variables.
    """
    deployment_config_name = unique_name("e2e-nim-config")
    deployment_name = unique_name("e2e-nim")
    logger.info(
        "Deploying %s/%s on %s:%s (lora_enabled=%s, gpu=%s)",
        workspace,
        model_entity,
        MODEL_FREE_NIM_IMAGE,
        MODEL_FREE_NIM_TAG,
        lora_enabled,
        gpu,
    )
    ModelsClient.from_client(client).create_deployment_config(
        workspace=workspace,
        body=CreateModelDeploymentConfigRequest(
            name=deployment_config_name,
            description=f"E2E model-free NIM deployment for {model_entity}",
            model_entity_id=f"{workspace}/{model_entity}",
            engine=Engine.NIM,
            model_spec=ModelDeploymentConfigModelSpec(
                model_name=model_entity,
                model_namespace=workspace,
                lora_enabled=lora_enabled,
                chat_template=chat_template,
                tool_call_config=tool_call_config,
            ),
            executor_config=ContainerExecutorConfig(
                gpu=gpu, image_name=MODEL_FREE_NIM_IMAGE, image_tag=MODEL_FREE_NIM_TAG
            ),
        ),
    )
    return _deploy_and_wait(
        client,
        workspace,
        deployment_name,
        deployment_config_name,
        ready_timeout=ready_timeout,
        gateway_timeout=gateway_timeout,
    )


def _deploy_and_wait(
    client: NemoClient,
    workspace: str,
    deployment_name: str,
    deployment_config_name: str,
    *,
    ready_timeout: int,
    gateway_timeout: int,
) -> tuple[str, str]:
    """Create a deployment of an existing config and wait until the gateway routes to it."""
    ModelsClient.from_client(client).create_deployment(
        workspace=workspace,
        body=CreateModelDeploymentRequest(name=deployment_name, config=deployment_config_name),
    )
    try:
        wait_until_routable(
            client,
            workspace,
            deployment_name,
            deployment_config_name,
            ready_timeout=ready_timeout,
            gateway_timeout=gateway_timeout,
        )
    except BaseException:
        # Readiness helpers raise (pytest.fail) before we can return the names to the
        # caller, so the caller's try/finally never runs — clean up here to avoid
        # leaking a GPU deployment on every readiness failure.
        logger.warning("Deployment %s failed to become ready; tearing it down", deployment_name)
        _collect_substrate_logs(workspace, deployment_name)
        delete_deployment(client, workspace, deployment_name, deployment_config_name)
        raise
    logger.info("Deployment %s ready and routable", deployment_name)
    return deployment_name, deployment_config_name


def wait_until_routable(
    client: NemoClient,
    workspace: str,
    deployment_name: str,
    deployment_config_name: str | None = None,
    *,
    ready_timeout: int = 3600,
    gateway_timeout: int = 120,
) -> None:
    """Wait until a deployment is READY and the inference gateway routes to it."""
    _wait_for_deployment_ready(
        client,
        workspace,
        deployment_name,
        deployment_config_name=deployment_config_name,
        timeout=ready_timeout,
    )
    _wait_for_gateway_ready(client, workspace, deployment_name, timeout=gateway_timeout)


def wait_until_entity_routable(
    client: NemoClient,
    workspace: str,
    model_id: str,
    *,
    timeout: int = 600,
    poll_interval: float = 5.0,
) -> None:
    """Wait until the gateway answers for ``model_id`` on the route users call.

    A ready deployment is not enough: the gateway maps a model's entity ID, and a LoRA
    adapter's composite ID, only once its reconciler has seen the served model.
    """
    gateway = InferenceGatewayClient.from_client(client)
    body = JsonBody({"model": model_id, "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 1})
    deadline = time.time() + timeout
    while True:
        try:
            gateway.openai_post(trailing_uri="v1/chat/completions", workspace=workspace, body=body)
            logger.info("Gateway routes %s", model_id)
            return
        except (NemoHTTPError, NemoTransportError) as error:
            if time.time() >= deadline:
                pytest.fail(f"Gateway did not route {model_id} within {timeout}s: {error}")
            time.sleep(poll_interval)


def delete_deployment(
    client: NemoClient,
    workspace: str,
    deployment_name: str,
    deployment_config_name: str | None = None,
    *,
    timeout: float = 300,
    poll_interval: float = 5,
) -> None:
    """Best-effort teardown of a deployment and its config.

    The platform refuses to delete a config while a deployment that uses it is not yet DELETED,
    so wait up to ``timeout`` seconds for the deployment to reach DELETED before deleting the config.
    """
    models = ModelsClient.from_client(client)
    try:
        models.delete_deployment(name=deployment_name, workspace=workspace)
        logger.info("Deleted deployment %s", deployment_name)
        _wait_for_deployment_deleted(models, workspace, deployment_name, timeout=timeout, poll_interval=poll_interval)
    except Exception as exc:
        logger.warning("Failed to delete deployment %s: %s", deployment_name, exc)
    if deployment_config_name:
        try:
            models.delete_deployment_config(name=deployment_config_name, workspace=workspace)
            logger.info("Deleted deployment config %s", deployment_config_name)
        except Exception as exc:
            logger.warning("Failed to delete deployment config %s: %s", deployment_config_name, exc)


def _wait_for_deployment_deleted(
    models: ModelsClient, workspace: str, deployment_name: str, *, timeout: float, poll_interval: float
) -> None:
    """Wait until the deployment is DELETED or gone; log and return if it is not by ``timeout``."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            status = models.get_deployment(name=deployment_name, workspace=workspace).data().status
        except NotFoundError:
            return
        if status == "DELETED":
            return
        if time.monotonic() >= deadline:
            logger.warning("Deployment %s still %s after %.0fs", deployment_name, status, timeout)
            return
        time.sleep(poll_interval)


def create_vllm_deployment_template(
    client: NemoClient,
    workspace: str,
    *,
    lora_enabled: bool,
    max_lora_rank: int = 16,
    gpu: int = 1,
) -> str:
    """Create an unbound vLLM deployment config to pass as a job's ``deployment_config``.

    It names no model, so the job's model_entity step binds it to the trained output: a
    full-weight output gets its own deployment, and a LoRA adapter is served from a
    deployment of its base model.
    """
    name = unique_name("e2e-vllm-template")
    args = ["--max-lora-rank", str(max_lora_rank)] if lora_enabled else []
    ModelsClient.from_client(client).create_deployment_config(
        workspace=workspace,
        body=CreateModelDeploymentConfigRequest(
            name=name,
            description="E2E vLLM template for customization auto-deploy",
            engine=Engine.VLLM,
            model_spec=ModelDeploymentConfigModelSpec(lora_enabled=lora_enabled),
            executor_config=ContainerExecutorConfig.model_validate({"gpu": gpu, "additional_args": args}),
        ),
    )
    logger.info("Created vLLM deployment template %s/%s (lora_enabled=%s)", workspace, name, lora_enabled)
    return name


def wait_for_auto_deployment(
    client: NemoClient,
    workspace: str,
    model_entity: str,
    *,
    find_timeout: int = 300,
    ready_timeout: int = 3600,
    gateway_timeout: int = 120,
) -> tuple[str, str]:
    """Wait for the deployment a customization job created for ``model_entity`` to serve.

    The job's model_entity step only creates the deployment. Find it the way that step
    does (configs by ``model_entity_id``, then deployments by config), then wait until it
    is ready and routable through the inference gateway.
    """
    deployment_name, config_name = _find_model_deployment(client, workspace, model_entity, timeout=find_timeout)
    try:
        _wait_for_deployment_ready(
            client, workspace, deployment_name, deployment_config_name=config_name, timeout=ready_timeout
        )
        _wait_for_gateway_ready(client, workspace, deployment_name, timeout=gateway_timeout)
    except BaseException:
        logger.warning("Deployment %s failed to become ready; tearing it down", deployment_name)
        _collect_substrate_logs(workspace, deployment_name)
        delete_deployment(client, workspace, deployment_name, config_name)
        raise
    logger.info("Deployment %s ready and routable", deployment_name)
    return deployment_name, config_name


def _find_model_deployment(
    client: NemoClient, workspace: str, model_entity: str, *, timeout: int, poll_interval: int = 10
) -> tuple[str, str]:
    models = ModelsClient.from_client(client)
    config_query = ListDeploymentConfigsQueryParams(
        filter=json.dumps({"model_entity_id": f"{workspace}/{model_entity}"})
    )
    deadline = time.time() + timeout
    while True:
        for config in models.list_deployment_configs(workspace=workspace, query_params=config_query).items():
            deployment_query = ListDeploymentsQueryParams(
                filter=json.dumps({"config": config.name, "workspace": workspace})
            )
            for deployment in models.list_deployments(workspace=workspace, query_params=deployment_query).items():
                logger.info(
                    "Found deployment %s (config %s) for %s/%s", deployment.name, config.name, workspace, model_entity
                )
                return deployment.name, config.name
        if time.time() > deadline:
            pytest.fail(
                f"No deployment for {workspace}/{model_entity} appeared within {timeout}s of the job finishing."
            )
        time.sleep(poll_interval)


# The question every served smoke model must answer, and what a correct answer contains: every
# model that trained correctly answers "2 + 2 = 4", while broken weights answer with noise.
SMOKE_QUESTION = "What is 2 + 2?"
# The same question as plain text, for a model trained from a Base checkpoint. A few steps cannot teach
# a Base model the chat format, so through a chat template it answers with noise even untrained;
# as plain text it answers " 4".
SMOKE_TEXT_PROMPT = f"Question: {SMOKE_QUESTION}\nAnswer:"
_SMOKE_ANSWER_RE = re.compile(r"\b(4|four)\b", re.IGNORECASE)


def provider_chat(client: NemoClient, workspace: str, deployment_name: str, **body: Any) -> dict[str, Any]:
    """Send one chat completion on a deployment's gateway provider route and return the response."""
    request = {
        "messages": [{"role": "user", "content": SMOKE_QUESTION}],
        "max_tokens": 32,
        "temperature": 0,
        "chat_template_kwargs": {"enable_thinking": False},
        **body,
    }
    return cast(
        dict[str, Any],
        InferenceGatewayClient.from_client(client)
        .provider_post(
            trailing_uri="v1/chat/completions", name=deployment_name, workspace=workspace, body=JsonBody(request)
        )
        .data(),
    )


def assert_chat_completion(client: NemoClient, workspace: str, deployment_name: str, model_field: str) -> None:
    """Ask :data:`SMOKE_QUESTION` through the inference gateway and assert the answer contains 4."""
    response = provider_chat(client, workspace, deployment_name, model=model_field)
    content = response["choices"][0]["message"]["content"]
    logger.info("%s answered: %r", model_field, content)
    assert isinstance(content, str) and _SMOKE_ANSWER_RE.search(content), (
        f"{model_field} answered {content!r} to {SMOKE_QUESTION!r}, which does not contain 4: {response}"
    )


def assert_text_completion(client: NemoClient, workspace: str, deployment_name: str, model_field: str) -> None:
    """Complete :data:`SMOKE_TEXT_PROMPT` through the inference gateway, with no chat template, and assert the
    answer contains 4."""
    response = cast(
        dict[str, Any],
        InferenceGatewayClient.from_client(client)
        .provider_post(
            trailing_uri="v1/completions",
            name=deployment_name,
            workspace=workspace,
            body=JsonBody({"model": model_field, "prompt": SMOKE_TEXT_PROMPT, "max_tokens": 8, "temperature": 0}),
        )
        .data(),
    )
    text = response["choices"][0]["text"]
    logger.info("%s completed: %r", model_field, text)
    assert isinstance(text, str) and _SMOKE_ANSWER_RE.search(text), (
        f"{model_field} completed {SMOKE_TEXT_PROMPT!r} with {text!r}, which does not contain 4: {response}"
    )


def assert_embeddings(client: NemoClient, workspace: str, deployment_name: str, model_field: str) -> None:
    """Embed one query through the inference gateway and assert it returns a vector."""
    response = cast(
        dict[str, Any],
        InferenceGatewayClient.from_client(client)
        .provider_post(
            trailing_uri="v1/embeddings",
            name=deployment_name,
            workspace=workspace,
            body=JsonBody({"model": model_field, "input": ["query: What does NeMo Helix customize?"]}),
        )
        .data(),
    )
    embedding = response["data"][0]["embedding"]
    assert embedding, f"{model_field} returned an empty embedding: {response}"
    logger.info("%s returned a %d-dimensional embedding", model_field, len(embedding))


def training_metrics(client: NemoClient, workspace: str, job_name: str) -> dict[str, list[float]]:
    """Return every training metric series a job recorded, each in step order.

    Training tasks store each metric's history under ``status_details.metrics`` as
    ``{"step", "epoch", "value"}`` points.
    """
    status = JobsClient.from_client(client).get_job_status(name=job_name, workspace=workspace).data()
    series: dict[str, list[float]] = {}
    for step in status.steps:
        for task in step.tasks:
            for name, points in (task.status_details.get("metrics") or {}).items():
                if not series.get(name):
                    series[name] = [float(point["value"]) for point in sorted(points, key=lambda point: point["step"])]
    return series


def require_metric(metrics: dict[str, list[float]], metric: str, job_name: str) -> list[float]:
    """Return one series from :func:`training_metrics`, failing the test if the job recorded none."""
    if values := metrics.get(metric):
        return values
    pytest.fail(f"Job {job_name} recorded no {metric!r} series; recorded metrics: {sorted(metrics)}")


# The line the Automodel training task logs when it sizes packs from the training data. It logs
# "... with fallback pack_size=" instead when it could not measure the data.
_PACKING_ESTIMATE_RE = re.compile(r"Sequence packing enabled: pack_size=(\d+), avg_seq=(\d+), max_seq=(\d+)")


def assert_pack_size_matches_dataset(
    client: NemoClient,
    workspace: str,
    job_name: str,
    rows: list[dict[str, Any]],
    tokenizer_dir: Path,
    *,
    max_seq_length: int,
    tolerance: float = 0.1,
) -> None:
    """Check the job sized its packs from the real token lengths of ``rows``, the rows it trained on.

    The average and longest lengths the job logged must be within ``tolerance`` of the lengths this
    test measures with the model's own tokenizer. A pack must fit the longest sample, unless that
    is above ``max_seq_length``, the limit a pack is clamped to.
    """
    messages = [
        entry.message
        for entry in JobsClient.from_client(client).list_job_logs(workspace=workspace, name=job_name).items()
    ]
    match = next((m for m in map(_PACKING_ESTIMATE_RE.search, messages) if m), None)
    if match is None:
        fallback = [message for message in messages if "Sequence packing enabled" in message]
        pytest.fail(f"Job {job_name} did not size its packs from the training data; packing log: {fallback}")
    pack_size, avg_seq, max_seq = (int(group) for group in match.groups())

    tokenizer = load_tokenizer(tokenizer_dir)
    lengths = [len(tokenizer.apply_chat_template(row["messages"], tokenize=True, return_dict=False)) for row in rows]
    expected_avg, expected_max = sum(lengths) / len(lengths), max(lengths)
    logger.info(
        "Job %s packing: pack_size=%d avg_seq=%d max_seq=%d; measured avg=%.1f max=%d over %d rows",
        job_name,
        pack_size,
        avg_seq,
        max_seq,
        expected_avg,
        expected_max,
        len(rows),
    )
    assert abs(avg_seq - expected_avg) <= tolerance * expected_avg, (
        f"job measured an average of {avg_seq} tokens per sample, this test {expected_avg:.1f}"
    )
    assert abs(max_seq - expected_max) <= tolerance * expected_max, (
        f"job measured a longest sample of {max_seq} tokens, this test {expected_max}"
    )
    assert min(max_seq, max_seq_length) <= pack_size <= max_seq_length, (
        f"pack_size {pack_size} must fit the longest sample ({max_seq}) within max_seq_length {max_seq_length}"
    )


def load_tokenizer(model_dir: Path) -> Any:
    """The tokenizer of a local model snapshot."""
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(model_dir)
    assert tokenizer is not None, f"no tokenizer in {model_dir}"
    return tokenizer


def exported_eos_token_ids(client: NemoClient, workspace: str, model_entity: str) -> list[int]:
    """The stop token ids in an output model's ``generation_config.json``."""
    model = ModelsClient.from_client(client).get_model(name=model_entity, workspace=workspace).data()
    assert model.fileset, f"model {workspace}/{model_entity} has no fileset"
    fileset_workspace, _, fileset = model.fileset.rpartition("/")
    content = (
        FilesClient.from_client(client)
        .download_file(workspace=fileset_workspace or workspace, name=fileset, path="generation_config.json")
        .read()
    )
    eos = json.loads(content).get("eos_token_id")
    return eos if isinstance(eos, list) else [eos]


def _wait_for_gateway_ready(
    client: NemoClient,
    workspace: str,
    deployment_name: str,
    *,
    timeout: int = 120,
    poll_interval: float = 2.0,
) -> None:
    logger.info("Waiting for inference gateway to sync...")
    gateway = InferenceGatewayClient.from_client(client)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            gateway.provider_ready(name=deployment_name, workspace=workspace)
            logger.info("Inference gateway is ready")
            return
        except (NotFoundError, NemoTransportError):
            time.sleep(poll_interval)
    pytest.fail(f"Inference gateway did not become ready for deployment '{deployment_name}' within {timeout}s.")


def _wait_for_deployment_ready(
    client: NemoClient,
    workspace: str,
    deployment_name: str,
    *,
    deployment_config_name: str | None = None,
    timeout: int = 3600,
    poll_interval: int = 30,
    max_consecutive_errors: int = 5,
    ready_statuses: tuple[str, ...] = ("READY",),
) -> None:
    logger.info("Waiting for deployment to be ready...")
    models = ModelsClient.from_client(client)
    start_time = time.time()
    consecutive_errors = 0

    while True:
        try:
            deployment_status = models.get_deployment(name=deployment_name, workspace=workspace).data()
            consecutive_errors = 0
        except (NemoTransportError, httpx.TimeoutException, httpx.ConnectError, ConnectionError, OSError) as exc:
            consecutive_errors += 1
            elapsed = time.time() - start_time
            logger.warning(
                "Transient error polling deployment (attempt %d/%d, elapsed %.0fs): %s",
                consecutive_errors,
                max_consecutive_errors,
                elapsed,
                exc,
            )
            if consecutive_errors >= max_consecutive_errors:
                pytest.fail(
                    f"Deployment API unreachable after {consecutive_errors} consecutive errors "
                    f"(elapsed: {elapsed:.0f}s). Last error: {exc}"
                )
            time.sleep(poll_interval)
            continue

        if deployment_status.status in ready_statuses:
            break
        if deployment_status.status in ("ERROR", "LOST"):
            logger.error("Deployment entered terminal failure state: %s", deployment_status.status)
            pytest.fail(get_deployment_failure_details(client, workspace, deployment_name, deployment_config_name))
        if time.time() - start_time > timeout:
            pytest.fail(
                f"Deployment did not become ready within timeout.\n\n"
                f"{get_deployment_failure_details(client, workspace, deployment_name, deployment_config_name)}"
            )

        logger.info("Deployment status: %s, waiting...", deployment_status.status)
        time.sleep(poll_interval)

    logger.info("Deployment is ready")
