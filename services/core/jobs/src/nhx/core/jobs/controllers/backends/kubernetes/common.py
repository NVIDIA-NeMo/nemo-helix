# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import copy
import datetime
import hashlib
import json
import logging
import os
from functools import partial
from typing import Any

from kubernetes import client
from kubernetes.client.models import V1Pod
from kubernetes.client.rest import ApiException
from kubernetes.config import ConfigException, load_incluster_config, load_kube_config
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.constants import (
    NHX_JOB_LAUNCHER_APPLICATION_LOG_ENVVAR,
    NHX_JOB_LAUNCHER_CONSOLE_LOGS_ENDPOINT_ENVVAR,
    NHX_JOB_LAUNCHER_CONSOLE_LOGS_POD_UID_ENVVAR,
    NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT_ENVVAR,
    NHX_JOB_LOG_SOURCE_ENVVAR,
    PAUSE_EXIT_CODE,
)
from nemo_helix_plugin.jobs.constants import job_storage_subpath as build_job_storage_subpath
from nemo_helix_plugin.jobs.execution_profiles import (
    ImagePullSecret as ImagePullSecret,
)
from nemo_helix_plugin.jobs.execution_profiles import (
    KubernetesEmptyDirVolume as KubernetesEmptyDirVolume,
)
from nemo_helix_plugin.jobs.execution_profiles import (
    KubernetesKeyToPath as PluginKubernetesKeyToPath,
)
from nemo_helix_plugin.jobs.execution_profiles import (
    KubernetesObjectMetadata as KubernetesObjectMetadata,
)
from nemo_helix_plugin.jobs.execution_profiles import (
    KubernetesPersistentVolumeClaim as KubernetesPersistentVolumeClaim,
)
from nemo_helix_plugin.jobs.spec import StepIngressRule
from nemo_helix_plugin.jobs.types import HelixJobStepWithContext, HelixJobTaskUpdate
from nhx.common.auth import AuthContext
from nhx.common.config import get_platform_config
from nhx.common.jobs.constants import (
    DEFAULT_CONFIG_STORAGE_PATH,
    DEFAULT_NEMO_JOB_STEP_CONFIG_FILE_PATH,
    DEFAULT_TASK_STORAGE_PATH,
    EPHEMERAL_TASK_STORAGE_PATH_ENVVAR,
    NEMO_JOB_ARTIFACT_BASE_PATH_ENVVAR,
    NEMO_JOB_ATTEMPT_ID_ENVVAR,
    NEMO_JOB_FILESET_ENVVAR,
    NEMO_JOB_ID_ENVVAR,
    NEMO_JOB_SECRETS_ENVVAR,
    NEMO_JOB_STEP_CONFIG_FILE_NAME,
    NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR,
    NEMO_JOB_STEP_ENVVAR,
    NEMO_JOB_TASK_ENVVAR,
    NEMO_JOB_UID_ENVVAR,
    NEMO_JOB_WORKSPACE_ENVVAR,
    PERSISTENT_JOB_STORAGE_PATH_ENVVAR,
    TERMINAL_EXIT_CODES,
)
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.app.constants import (
    JOB_ATTEMPT_ID_LABEL,
    JOB_COMPLETION_INDEX_KEY,
    JOB_EXECUTION_BACKEND_LABEL,
    JOB_EXECUTION_PROFILE_LABEL,
    JOB_ID_LABEL,
    JOB_MANAGED_BY_JOBS_CONTROLLER,
    JOB_MANAGED_BY_LABEL,
    JOB_STEP_ID_LABEL,
    JOB_STEP_NAME_LABEL,
    JOB_TYPE_JOB,
    JOB_TYPE_LABEL,
    JOB_TYPE_STORAGE_CLEANUP,
    JOB_UID_LABEL,
    JOB_USES_PERSISTENT_STORAGE_LABEL,
    JOB_WORKSPACE_ID_LABEL,
    KUBE_JOB_SELECTOR_LABELS,
    NEMO_JOB_TASK_CONTAINER_NAME,
)
from nhx.core.jobs.app.providers import ComputeResources, ContainerSpec
from nhx.core.jobs.controllers.backends.base import (
    NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR,
    WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR,
    WORKLOAD_IDENTITY_TOKEN_FILE_PATH,
    WORKLOAD_IDENTITY_VOLUME_NAME,
    WORKLOAD_IDENTITY_VOLUME_PATH,
    get_job_runtime_shared_envvars,
    get_launcher_job_log_export_envvars,
    get_logs_endpoint_from_fileset,
    get_workload_identity_token_audience,
    is_workload_identity_token_exchange_enabled,
    resolve_gpu_job_shm_size,
    resolve_launcher_image,
    resolve_task_image,
    step_ttl_seconds_active,
    validate_step_environment,
)
from nhx.core.jobs.controllers.backends.exceptions import FailedToScheduleError, JobStorageError
from nhx.core.jobs.controllers.backends.kubernetes.profiles import (
    BaseKubernetesExecutionProfileConfig,
    KubernetesConfigMapVolume,
    KubernetesSecretVolume,
    KubernetesVolume,
    KubernetesVolumeMount,
)
from nhx.core.jobs.controllers.backends.kubernetes.profiles import (
    KubernetesJobStorageConfig as KubernetesJobStorageConfig,
)
from pydantic import BaseModel

logger = logging.getLogger(__name__)

TASK_STORAGE_VOLUME_NAME = "task-storage"
JOB_STORAGE_VOLUME_NAME = "job-storage"
STEP_CONFIG_VOLUME_NAME = "job-step-config"

NVIDIA_VISIBLE_DEVICES_ENVVAR = "NVIDIA_VISIBLE_DEVICES"
# "void" keeps the nvidia container runtime out of the container entirely, unlike
# "none", which still injects the driver.
NVIDIA_VISIBLE_DEVICES_DISABLED = "void"


class PodStatus(BaseModel):
    task_id: str
    name: str
    errors: dict[str, int]
    completed: set[str]
    active: set[str]
    waiting: dict[str, str]
    phase: str
    # Completion index of a pod of an indexed Job (0 is the leader); None for any other pod.
    index: int | None = None
    # Message of the pod's PodScheduled=False, reason=Unschedulable condition, when it has one.
    unschedulable_message: str | None = None
    # The pod has a deletion timestamp and is shutting down.
    terminating: bool = False


_MIN_KUBERNETES_CONNECTION_POOL_MAXSIZE = 20
_load_kubernetes_config_once = False


def _apply_min_kubernetes_connection_pool_size() -> None:
    cfg = client.Configuration.get_default_copy()
    if (cfg.connection_pool_maxsize or 0) < _MIN_KUBERNETES_CONNECTION_POOL_MAXSIZE:
        cfg.connection_pool_maxsize = _MIN_KUBERNETES_CONNECTION_POOL_MAXSIZE
        client.Configuration.set_default(cfg)


def load_kubernetes_config():
    """Load Kubernetes configuration, either from in-cluster config or kubeconfig file.
    This function is idempotent and will only load the configuration once.
    """
    global _load_kubernetes_config_once
    if _load_kubernetes_config_once:
        return

    try:
        # Try to load in-cluster config first (for when running in K8s)
        load_incluster_config()
    except ConfigException:
        # Fall back to kubeconfig file
        load_kube_config()

    _apply_min_kubernetes_connection_pool_size()
    _load_kubernetes_config_once = True


def get_namespace_from_environment() -> str:
    """
    Determine the namespace of the current controller pod.

    Returns:
        str: The namespace of the current pod

    Raises:
        RuntimeError: If the namespace cannot be determined
    """
    # Try to get from environment variable (often set in K8s deployments)
    namespace = os.getenv("POD_NAMESPACE")
    if namespace:
        logger.debug("Determined current namespace from POD_NAMESPACE env var", extra=dict(namespace=namespace))
        return namespace

    # If we get here, we couldn't determine the namespace
    raise RuntimeError("Unable to determine current namespace, POD_NAMESPACE environment variable not set.")


def build_image_pull_secrets(
    image_pull_secrets: list[ImagePullSecret],
) -> list[client.V1LocalObjectReference]:
    """Build Kubernetes image pull secrets from configuration."""
    global_image_pull_secrets = get_platform_config().image_pull_secrets

    # Merge the two lists by secret name, avoiding duplicates. Both the global
    # (platform config) and profile (plugin) ImagePullSecret models expose
    # ``name``; only the name is needed to build the reference.
    merged_names: dict[str, None] = {}
    for secret in global_image_pull_secrets:
        merged_names[secret.name] = None
    for secret in image_pull_secrets:
        merged_names[secret.name] = None

    return [client.V1LocalObjectReference(name=name) for name in merged_names]


def build_resource_requirements(
    resources: ComputeResources | None, num_gpus: int | None
) -> client.V1ResourceRequirements:
    """Build Kubernetes resource requirements from executor config."""
    # Handle new Kubernetes resource structure if available
    resources_dict = {}
    if resources is not None:
        dump = resources.model_dump(exclude_none=True)
        # Not valid V1ResourceRequirements fields (jobs-specific extensions / scheduling hints)
        dump.pop("shm_size", None)
        dump.pop("num_nodes", None)
        dump.pop("num_gpus", None)
        resources_dict.update(dump)

    if num_gpus is not None:
        limits = resources_dict.get("limits", {})
        limits["nvidia.com/gpu"] = num_gpus
        resources_dict["limits"] = limits

    return load_from_dict(resources_dict, klass="V1ResourceRequirements")


def build_tolerations(
    tolerations: list[dict[str, Any]] | None, num_gpus: int | None = None
) -> list[client.V1Toleration]:
    """Build Kubernetes tolerations from configuration."""

    result = []
    if not tolerations:
        return result

    if num_gpus is not None and num_gpus > 0:
        has_nvidia_toleration = next(filter(lambda x: x["key"] == "nvidia.com/gpu", tolerations), None)
        if not has_nvidia_toleration:
            tolerations.append(
                {"key": "nvidia.com/gpu", "operator": "Equal", "value": "true", "effect": "NoSchedule"},
            )

    for toleration_dict in tolerations:
        try:
            toleration: client.V1Toleration = load_from_dict(toleration_dict, klass="V1Toleration")
            if toleration:
                result.append(toleration)
        except Exception as e:
            raise ValueError(f"Invalid affinity configuration: {e}") from e
    return result


def build_affinity(affinity: dict[str, Any] | None) -> client.V1Affinity:
    """Build Kubernetes affinity from configuration."""
    if not affinity:
        return client.V1Affinity()

    try:
        return load_from_dict(affinity, klass="V1Affinity")
    except Exception as e:
        raise ValueError(f"Invalid affinity configuration: {e}") from e


def build_pod_security_context(security_context: dict[str, Any] | None) -> client.V1PodSecurityContext | None:
    """Build Kubernetes pod security context from configuration."""
    if not security_context:
        return None

    try:
        return load_from_dict(security_context, klass="V1PodSecurityContext")
    except Exception as e:
        raise ValueError(f"Invalid security context configuration: {e}") from e


def build_metadata(labels: dict[str, str] | None, metadata: KubernetesObjectMetadata | None) -> client.V1ObjectMeta:
    """Build Kubernetes metadata from configuration."""
    if not metadata:
        return client.V1ObjectMeta(labels=labels)

    merged_labels = copy.deepcopy(labels) if labels else {}

    # merge the labels with the provided metadata labels
    if metadata.labels:
        merged_labels.update(metadata.labels)

    return client.V1ObjectMeta(labels=merged_labels, annotations=metadata.annotations)


# Waiting reasons that cannot resolve without a spec change.
FATAL_WAITING_REASONS = frozenset({"InvalidImageName", "CreateContainerConfigError"})

# Kubelet retries these, so the pod has not started rather than failed. A pull
# that never succeeds is caught by ttl_seconds_image_pull.
RECOVERABLE_WAITING_REASONS = frozenset({"ImagePullBackOff", "ErrImagePull"})


def map_pod_to_pod_status(pod: V1Pod) -> PodStatus:
    """Map Kubernetes job status to PodStatus."""
    statuses = (
        (pod.status.container_statuses or [])  # type: ignore
        + (pod.status.init_container_statuses or [])  # type: ignore
        + (pod.status.ephemeral_container_statuses or [])  # type: ignore
    )
    states = [(status.name, status.state) for status in statuses]

    status = PodStatus(
        name=pod.metadata.name,  # type: ignore
        errors={},
        completed=set(),
        active=set(),
        waiting={},
        phase=pod.status.phase,  # type: ignore
        task_id=f"task-{pod.metadata.uid}",  # type: ignore
        # A label from Kubernetes 1.28, an annotation before that.
        index=next(
            (
                int(source[JOB_COMPLETION_INDEX_KEY])
                for source in (pod.metadata.labels, pod.metadata.annotations)
                if source and JOB_COMPLETION_INDEX_KEY in source
            ),
            None,
        ),
        unschedulable_message=next(
            (
                c.message or "Unschedulable"
                for c in pod.status.conditions or []
                if c.type == "PodScheduled" and c.status == "False" and c.reason == "Unschedulable"
            ),
            None,
        ),
        terminating=pod.metadata.deletion_timestamp is not None,  # type: ignore
    )

    for name, state in states:
        if state.running is not None:
            status.active.add(name)
        elif state.waiting is not None:
            if state.waiting.reason in FATAL_WAITING_REASONS:
                status.errors[name] = state.waiting.reason
            elif state.waiting.reason in RECOVERABLE_WAITING_REASONS:
                status.waiting[name] = state.waiting.reason
            else:
                status.waiting[name] = "waiting"
        elif state.terminated is not None:
            if state.terminated.exit_code in TERMINAL_EXIT_CODES and state.terminated.reason != "Error":
                status.completed.add(name)
            else:
                status.errors[name] = state.terminated.exit_code

    logger.debug("errors %s", [name for name in status.errors.keys()])
    logger.debug("completed %s", [name for name in status.errors.keys()])
    logger.debug("active %s", [name for name in status.errors.keys()])
    logger.debug("waiting %s", [name for name in status.errors.keys()])
    return status


_PULL_FAILURE_PREFIX = "Failed to pull image"
_PULL_FAILURE_REASONS = frozenset({"Failed", "InspectFailed"})


def _parse_event_timestamp(raw: object) -> datetime.datetime | None:
    """Parse a timestamp in the form ``get_pod_events`` stringifies it to."""
    if isinstance(raw, datetime.datetime):
        parsed = raw
    else:
        text = str(raw or "").strip()
        if not text or text == "None":
            return None
        try:
            parsed = datetime.datetime.fromisoformat(text)
        except ValueError:
            return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.timezone.utc)


def image_pull_backoff_age_seconds(events: list[dict[str, Any]], now: datetime.datetime | None = None) -> float | None:
    """Seconds since the kubelet first failed to pull, or ``None`` if it never did.

    The step's own pending age is the wrong clock to bound a pull by: a pod that
    spent minutes unschedulable would have spent the whole budget before its
    first pull attempt, so the very first ``ImagePullBackOff`` would fail it with
    no grace at all. Only the pull's own history answers "how long has this been
    failing", which is the question the budget is asking.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    started = [
        stamp
        for event in events
        if event.get("type") == "Warning" and event.get("reason") in _PULL_FAILURE_REASONS
        for stamp in [
            _parse_event_timestamp(event.get("first_timestamp")) or _parse_event_timestamp(event.get("last_timestamp"))
        ]
        if stamp is not None
    ]
    if not started:
        return None
    return (now - min(started)).total_seconds()


def image_pull_failure_message(events: list[dict[str, Any]]) -> str:
    """The most specific pull failure among a pod's events, or ``""``.

    The kubelet emits several ``Warning``/``Failed`` events per attempt and only
    one of them carries the image ref and the resolver error; the others are the
    bare ``Error: ErrImagePull`` and ``Error: ImagePullBackOff``. They arrive in
    that order, so ``get_pod_details`` -- which keeps the last one it sees --
    reports the least useful of the three.
    """
    warnings = [
        str(event.get("message") or "")
        for event in events
        if event.get("type") == "Warning" and event.get("reason") in _PULL_FAILURE_REASONS
    ]
    for message in warnings:
        if message.startswith(_PULL_FAILURE_PREFIX):
            return message
    return warnings[-1] if warnings else ""


def image_pull_backoff_failure(
    core_v1: client.CoreV1Api,
    namespace: str,
    step: HelixJobStepWithContext,
    ttl_seconds: int,
) -> str | None:
    """Describe a pull the kubelet has been retrying past *ttl_seconds*, else ``None``.

    Shared by the Kubernetes and Volcano backends: deciding that a pull is never
    going to succeed is identical for both, and only the teardown that follows
    differs.
    """
    if ttl_seconds <= 0:
        return None

    stuck = [
        pod for pod in list_pod_status(core_v1, namespace, common_labels_for_step(step)) if is_retrying_image_pull(pod)
    ]
    if not stuck:
        return None

    pod_info, error_details, _ = get_pod_details(core_v1, namespace, stuck[0].name)
    events = pod_info.get("events") or []
    backoff_age = image_pull_backoff_age_seconds(events)
    if backoff_age is None or backoff_age < ttl_seconds:
        return None

    # Only the pull reasons; a sibling container waiting on init is noise here.
    reasons = sorted({r for pod in stuck for r in pod.waiting.values() if r in RECOVERABLE_WAITING_REASONS})
    detail = image_pull_failure_message(events) or error_details.get("failed", "")
    message = f"Image pull did not succeed within {ttl_seconds}s ({', '.join(reasons)})"
    return f"{message}: {detail}" if detail else message


def is_retrying_image_pull(pod_status: PodStatus) -> bool:
    """Whether the pod has not failed and is only held up by a pull the kubelet keeps retrying."""
    if pod_status.errors or pod_status.phase == "Failed":
        return False
    # One or more containers still pulling holds the whole pod back; during init it is a sibling.
    return any(reason in RECOVERABLE_WAITING_REASONS for reason in pod_status.waiting.values())


def map_pod_status_to_platform_status(pod_status: PodStatus) -> HelixJobStatus:
    """Map Kubernetes job status to HelixJobStatus."""

    if pod_status.phase == "Failed":
        return HelixJobStatus.ERROR
    elif pod_status.phase == "Succeeded":
        return HelixJobStatus.COMPLETED
    elif len(pod_status.errors) > 0:
        return HelixJobStatus.ERROR
    elif len(pod_status.active) > 0:
        return HelixJobStatus.ACTIVE
    elif len(pod_status.waiting) > 0:
        return HelixJobStatus.PENDING
    elif len(pod_status.completed) > 0:
        return HelixJobStatus.COMPLETED
    else:
        return HelixJobStatus.PENDING


def aggregate_pod_statuses_for_job_step(pods: list[PodStatus]) -> tuple[HelixJobStatus, dict[str, Any]]:
    """Combine per-pod platform statuses when the Job has no completion_time and no Running/Pending pods.

    Used when Kubernetes pod ``phase`` is not yet Running or Pending but container-level state may still
    indicate progress (for example, Succeeded pods before the Job controller sets ``completion_time``).

    Precedence:

    1. If any pod maps to ERROR → ERROR.
    2. Else if any pod maps to ACTIVE → ACTIVE (for example, phase not Running but containers still running).
    3. Else if every pod maps to COMPLETED → COMPLETED (batch Job ``completion_time`` may lag).
    4. Else → PENDING (Unknown phase, mixed states, and so on).

    Args:
        pods: Non-empty list of :class:`PodStatus` for pods selected for this step.

    Returns:
        Platform status and a detail dict for the step.

    Raises:
        ValueError: If ``pods`` is empty (callers should handle an empty list before aggregating).
    """
    if not pods:
        raise ValueError("aggregate_pod_statuses_for_job_step requires a non-empty pod list")

    per_pod = [map_pod_status_to_platform_status(p) for p in pods]
    if HelixJobStatus.ERROR in per_pod:
        return HelixJobStatus.ERROR, {"message": "Job has pods in error state, check tasks for error details"}
    if HelixJobStatus.ACTIVE in per_pod:
        n_active = sum(1 for s in per_pod if s == HelixJobStatus.ACTIVE)
        return HelixJobStatus.ACTIVE, {
            "message": f"Job has active containers on {n_active}/{len(pods)} pod(s) (phase not Running)"
        }
    if all(s == HelixJobStatus.COMPLETED for s in per_pod):
        return HelixJobStatus.COMPLETED, {
            "message": "Job pods report success; batch Job completion_time not yet observed (transient)",
        }
    return HelixJobStatus.PENDING, {
        "message": "Job status unclear from pod phases; reconciling on next sync",
    }


def list_pods_by_labels(core_v1: client.CoreV1Api, namespace: str, labels: dict[str, str]) -> list[V1Pod]:
    label_selector = ",".join([f"{k}={v}" for k, v in labels.items()])
    result = core_v1.list_namespaced_pod(namespace=namespace, label_selector=label_selector)
    return result.items


def list_pod_status(core_v1: client.CoreV1Api, namespace: str, labels: dict[str, str]) -> list[PodStatus]:
    return [map_pod_to_pod_status(pod) for pod in list_pods_by_labels(core_v1, namespace, labels)]


def classify_task_containers(pods: list[V1Pod]) -> tuple[bool, int | None]:
    """Classify task containers while a step is pausing.

    Returns ``(still_running, exit_code)``:

    - ``(True, None)`` while any task container has not exited.
    - ``(False, 0)`` when every task exited 0.
    - ``(False, 75)`` when every task exited 0 or 75, and at least one exited 75.
    - ``(False, code)`` for the first other exit code, which wins over 0 and 75.
    - ``(False, None)`` when there are no pods, so no exit code is readable.

    Only the task container is read, by name. Injected sidecars can keep running
    after the task exits, and their exit codes say nothing about the pause. A
    finished pod with no readable task status counts by its phase: a succeeded pod
    as exit 0, and a failed pod as exit 1, because nothing confirms that its task
    saved a checkpoint.
    """
    if not pods:
        return False, None
    saw_pause = False
    other: int | None = None
    for pod in pods:
        statuses: list[client.V1ContainerStatus] = []
        if pod.status is not None and pod.status.container_statuses:
            statuses = [
                status for status in pod.status.container_statuses if status.name == NEMO_JOB_TASK_CONTAINER_NAME
            ]
        codes: list[int] = []
        if not statuses:
            phase = pod.status.phase if pod.status is not None else None
            if phase == "Succeeded":
                codes.append(0)
            elif phase == "Failed":
                codes.append(1)
            else:
                return True, None
        for container in statuses:
            terminated = container.state.terminated if container.state is not None else None
            if terminated is None:
                return True, None
            codes.append(terminated.exit_code if isinstance(terminated.exit_code, int) else 1)
        for code in codes:
            if code == PAUSE_EXIT_CODE:
                saw_pause = True
            elif code != 0 and other is None:
                other = code
    if other is not None:
        return False, other
    if saw_pause:
        return False, PAUSE_EXIT_CODE
    return False, 0


UNSTARTED_PAUSE_MESSAGE = "Job paused before its task started"


def task_never_started(pods: list[V1Pod], *, workload_has_live_pods: bool) -> bool:
    """Return whether no task container of a step has started, so it has no progress to save.

    A pod waiting to be scheduled, pulling its image, or running init containers has
    not started its task. When no pod is listed but the workload still reports a live
    one, the list may have missed it, so the task counts as started until the next read.
    """
    if not pods:
        return not workload_has_live_pods
    for pod in pods:
        statuses = pod.status.container_statuses if pod.status is not None else None
        for status in statuses or []:
            if status.name != NEMO_JOB_TASK_CONTAINER_NAME:
                continue
            state = status.state
            if state is not None and (state.running is not None or state.terminated is not None):
                return False
            if status.last_state is not None and status.last_state.terminated is not None:
                return False
            if isinstance(status.restart_count, int) and status.restart_count > 0:
                return False
    return True


def last_task_exit_time(pods: list[V1Pod]) -> datetime.datetime | None:
    """Return when the last task container exited.

    ``None`` when there are no pods, or when any pod has no readable exit time for
    its task container, so the caller cannot tell when the task finished.
    """
    exit_times: list[datetime.datetime] = []
    for pod in pods:
        container_statuses = pod.status.container_statuses if pod.status is not None else None
        statuses = [status for status in container_statuses or [] if status.name == NEMO_JOB_TASK_CONTAINER_NAME]
        if not statuses:
            return None
        for status in statuses:
            terminated = status.state.terminated if status.state is not None else None
            finished_at = terminated.finished_at if terminated is not None else None
            if not isinstance(finished_at, datetime.datetime):
                return None
            exit_times.append(finished_at)
    return max(exit_times, default=None)


def first_task_image_id(pods: list[V1Pod]) -> str | None:
    """Return the image id of the first started task container.

    The task container is matched by name. ``container_statuses`` excludes init
    containers, but it can still hold injected sidecars, and its order is not
    guaranteed to follow the pod spec.
    """
    for pod in pods:
        statuses = pod.status.container_statuses if pod.status is not None else None
        for container in statuses or []:
            if container.name == NEMO_JOB_TASK_CONTAINER_NAME and container.image_id:
                return container.image_id
    return None


def get_pod_details(core_v1: client.CoreV1Api, namespace: str, name: str) -> tuple[dict[str, Any], dict[str, str], str]:
    """Get details for pods associated with the step's k8s job."""
    try:
        # Get pods for this job
        pod: V1Pod = core_v1.read_namespaced_pod(
            namespace=namespace,  # type: ignore
            name=name,  # type: ignore
        )
        pod_info = {
            "name": pod.metadata.name,  # type: ignore
            "phase": pod.status.phase,  # type: ignore
            "conditions": [],
            "containers": [],
            "events": None,
        }
        error_details: dict[str, str] = {}
        error_stack = ""

        # Capture container statuses and conditions from status
        if pod.status:
            if pod.status.conditions:
                for condition in pod.status.conditions:
                    pod_info["conditions"].append(
                        {
                            "type": condition.type,
                            "status": condition.status,
                            "reason": condition.reason,
                            "message": condition.message,
                        }
                    )
            if pod.status.container_statuses:
                for container_status in pod.status.container_statuses:
                    container_info = {
                        "name": container_status.name,
                        "ready": container_status.ready,
                        "restart_count": container_status.restart_count,
                        "image_id": container_status.image_id,
                    }
                    if container_status.name == NEMO_JOB_TASK_CONTAINER_NAME and container_status.image_id:
                        pod_info["image_digest"] = container_status.image_id
                    if container_status.state and container_status.state.terminated:
                        container_info["terminated"] = {
                            "exit_code": container_status.state.terminated.exit_code,
                            "reason": container_status.state.terminated.reason,
                            "message": container_status.state.terminated.message,
                        }
                        if container_info["terminated"]["exit_code"] != 0:
                            error_stack += f"Container {container_status.name} terminated with exit code {container_info['terminated']['exit_code']}: {container_info['terminated']['message']}\n"
                    pod_info["containers"].append(container_info)

        # Get pod events
        pod_info["events"] = get_pod_events(core_v1, pod)

        # Check events for Warning:InspectFailed and Failed conditions
        for event in pod_info["events"]:
            if event["type"] == "Warning":
                if event["reason"] == "InspectFailed":
                    error_details["inspect_failed"] = event["message"]
                elif event["reason"] == "Failed":
                    error_details["failed"] = event["message"]

        return pod_info, error_details, error_stack

    except ApiException as e:
        logger.exception(f"Failed to get details for pod {name}")
        return {"error": f"Failed to retrieve details: {str(e)}"}, {}, ""


def get_pod_events(core_v1: client.CoreV1Api, pod: V1Pod) -> list[dict[str, Any]]:
    """Get events related to a Kubernetes Pod."""
    pod_name = pod.metadata.name  # type: ignore
    pod_namespace = pod.metadata.namespace  # type: ignore
    try:
        events_list = core_v1.list_namespaced_event(
            namespace=pod_namespace,
            field_selector=f"involvedObject.kind=Pod,involvedObject.name={pod_name}",
        )
        events = []
        for event in events_list.items:
            events.append(
                {
                    "type": event.type,
                    "reason": event.reason,
                    "message": event.message,
                    "first_timestamp": str(event.first_timestamp),
                    "last_timestamp": str(event.last_timestamp),
                    "count": event.count,
                }
            )
        return events
    except ApiException:
        logger.exception(f"Failed to get events for pod {pod_name}")
        return []


def name_for_step(step: HelixJobStepWithContext) -> str:
    """Generate a valid Kubernetes acceptable job name from the platform job step."""
    if not step.id:
        raise ValueError("Step is missing required ID field")

    # Kubernetes job names must be lowercase and contain only alphanumeric characters and dashes
    # They cannot start or end with a dash and must be 63 characters or less
    job_name = step.id.lower().replace("_", "-")

    # Ensure it doesn't start/end with a dash
    job_name = job_name.strip("-")

    # Truncate if too long
    if len(job_name) > 63:
        job_name = job_name[:63].rstrip("-")

    return job_name


def common_labels_for_step(step: HelixJobStepWithContext) -> dict[str, str]:
    """Generate common labels for a job step."""
    labels = copy.deepcopy(KUBE_JOB_SELECTOR_LABELS)
    labels.update(
        {
            JOB_TYPE_LABEL: JOB_TYPE_JOB,
            JOB_WORKSPACE_ID_LABEL: step.workspace,
            JOB_ID_LABEL: step.job,
            JOB_ATTEMPT_ID_LABEL: step.attempt_id,
            JOB_STEP_NAME_LABEL: step.name,
            JOB_STEP_ID_LABEL: step.id,
            JOB_USES_PERSISTENT_STORAGE_LABEL: "false",
            JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        }
    )

    # Check if this step uses persistent storage
    if step.step_spec.environment:
        for envvar in step.step_spec.environment:
            if envvar.name == PERSISTENT_JOB_STORAGE_PATH_ENVVAR and envvar.value:
                labels[JOB_USES_PERSISTENT_STORAGE_LABEL] = "true"
                break

    return labels


def create_configmap(core_v1: client.CoreV1Api, namespace: str, step: HelixJobStepWithContext) -> str:
    """Create a ConfigMap to hold the job step config file."""
    configmap_name = name_for_step(step)
    config_data = {
        NEMO_JOB_STEP_CONFIG_FILE_NAME: json.dumps(step.step_spec.config),
    }
    configmap = client.V1ConfigMap(
        metadata=client.V1ObjectMeta(
            name=configmap_name,
            labels=common_labels_for_step(step),
        ),
        data=config_data,
    )
    try:
        core_v1.create_namespaced_config_map(namespace=namespace, body=configmap)
        logger.debug(
            "Created Kubernetes ConfigMap for job step",
            extra=dict(configmap_name=configmap_name, job=step.job, step=step.name),
        )
    except ApiException as e:
        if e.status == 409:
            logger.debug(
                "Kubernetes ConfigMap already exists for job step",
                extra=dict(configmap_name=configmap_name, job=step.job, step=step.name),
            )
        else:
            raise FailedToScheduleError(
                f"Failed to create Kubernetes ConfigMap {configmap_name} for job step {step.job}/{step.name}: {e}"
            ) from e

    return configmap_name


def delete_configmap(core_v1: client.CoreV1Api, namespace: str, name: str) -> None:
    """Delete the ConfigMap associated with the job step.

    Only deletes the ConfigMap if it is managed by the jobs controller
    (has label JOB_MANAGED_BY_LABEL=JOB_MANAGED_BY_JOBS_CONTROLLER). This avoids
    deleting ConfigMaps created by other controllers or users.
    """
    try:
        cm = core_v1.read_namespaced_config_map(name=name, namespace=namespace)
    except ApiException as e:
        if e.status == 404:
            logger.warning(
                "ConfigMap not found when attempting deletion (may already be deleted)",
                extra=dict(configmap_name=name, namespace=namespace),
            )
            return
        raise e

    metadata = getattr(cm, "metadata", None)
    labels = getattr(metadata, "labels", None)
    labels = labels or {}
    if labels.get(JOB_MANAGED_BY_LABEL) != JOB_MANAGED_BY_JOBS_CONTROLLER:
        logger.warning(
            "Skipping ConfigMap deletion: not managed by jobs-controller",
            extra=dict(configmap_name=name, namespace=namespace),
        )
        return

    try:
        core_v1.delete_namespaced_config_map(name=name, namespace=namespace)
        logger.info("Deleted Kubernetes ConfigMap", extra=dict(configmap_name=name, namespace=namespace))
    except ApiException as e:
        if e.status == 404:
            logger.warning("ConfigMap already deleted", extra=dict(configmap_name=name, namespace=namespace))
            return
        raise e


def _network_policy_ports(rule: StepIngressRule) -> list[client.V1NetworkPolicyPort]:
    """Expand a rule into one TCP port entry, with no ``endPort``.

    Cilium 1.15 ignores ``endPort`` and admits only ``port``. Overlaps between the discrete
    list and a span are emitted once.
    """
    seen: set[int] = set()
    ports: list[client.V1NetworkPolicyPort] = []
    for port in rule.tcp_ports:
        if port not in seen:
            seen.add(port)
            ports.append(client.V1NetworkPolicyPort(protocol="TCP", port=port))
    for span in rule.tcp_port_ranges:
        for port in range(span.low, span.high + 1):
            if port not in seen:
                seen.add(port)
                ports.append(client.V1NetworkPolicyPort(protocol="TCP", port=port))
    return ports


def build_step_network_policy(step: HelixJobStepWithContext) -> client.V1NetworkPolicy | None:
    """Build the ingress NetworkPolicy for a step that declares ``network``, else ``None``.

    The step's pods accept ingress from pods of the same job on any port, and from pods matching each
    declared rule on that rule's TCP ports. Declared ranges are written as one port each: Cilium 1.15
    ignores NetworkPolicy ``endPort`` and would admit only the first port of the span. NetworkPolicy
    allows are additive across policies, so this only isolates the step when no other policy in the
    namespace selects its pods with a broader allow.

    Peers are matched by the job's entity UUID (``JOB_UID_LABEL``, and each rule's ``job_id_label``), never its
    name: names are unique only within a workspace, so a same-named job's pods in another workspace sharing the
    namespace would otherwise be admitted, on every port in the case of the same-job rule.

    The Helm chart's ValidatingAdmissionPolicy (``job-step-networkpolicy-vap.yaml``) only admits this exact
    shape from the controller; keep the two in sync.
    """
    network = step.step_spec.network if step.step_spec else None
    if network is None:
        return None
    job_uid = step.job_id
    if not job_uid:
        # Without the job's UUID there is nothing safe to match peers by: fail closed rather than admit by name.
        raise FailedToScheduleError(
            f"Cannot create a NetworkPolicy for job step {step.job}/{step.name}: the step has no job ID"
        )
    managed = {JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER}
    ingress = [
        client.V1NetworkPolicyIngressRule(
            _from=[
                client.V1NetworkPolicyPeer(
                    pod_selector=client.V1LabelSelector(match_labels={**managed, JOB_UID_LABEL: job_uid})
                )
            ]
        )
    ]
    for rule in network.ingress:
        ingress.append(
            client.V1NetworkPolicyIngressRule(
                _from=[
                    client.V1NetworkPolicyPeer(
                        pod_selector=client.V1LabelSelector(match_labels={rule.job_id_label: job_uid})
                    )
                ],
                ports=_network_policy_ports(rule),
            )
        )
    return client.V1NetworkPolicy(
        api_version="networking.k8s.io/v1",
        kind="NetworkPolicy",
        metadata=client.V1ObjectMeta(name=name_for_step(step), labels=common_labels_for_step(step)),
        spec=client.V1NetworkPolicySpec(
            pod_selector=client.V1LabelSelector(
                match_labels={**managed, JOB_ID_LABEL: step.job, JOB_UID_LABEL: job_uid, JOB_STEP_ID_LABEL: step.id}
            ),
            policy_types=["Ingress"],
            ingress=ingress,
        ),
    )


def create_step_network_policy(
    networking_v1: client.NetworkingV1Api, namespace: str, step: HelixJobStepWithContext
) -> str | None:
    """Create the step's ingress NetworkPolicy before its pods exist. Returns its name, or ``None`` if not needed."""
    policy = build_step_network_policy(step)
    if policy is None:
        return None
    name = policy.metadata.name
    try:
        try:
            networking_v1.create_namespaced_network_policy(namespace=namespace, body=policy)
        except ApiException as e:
            if e.status != 409:
                raise
            # Recreate rather than replace so the controller needs no `update` permission.
            networking_v1.delete_namespaced_network_policy(name=name, namespace=namespace)
            networking_v1.create_namespaced_network_policy(namespace=namespace, body=policy)
    except ApiException as e:
        raise FailedToScheduleError(
            f"Failed to create NetworkPolicy {name} for job step {step.job}/{step.name}: {e}"
        ) from e
    logger.info("Created step NetworkPolicy", extra=dict(network_policy=name, job=step.job, step=step.name))
    return name


def adopt_step_network_policy(
    networking_v1: client.NetworkingV1Api, namespace: str, name: str, owner: client.V1OwnerReference
) -> None:
    """Make the workload own the policy so garbage collection removes it with the workload."""
    owner.controller = True
    owner.block_owner_deletion = True
    try:
        networking_v1.patch_namespaced_network_policy(
            name=name,
            namespace=namespace,
            body={"metadata": {"ownerReferences": [client.ApiClient().sanitize_for_serialization(owner)]}},
        )
    except ApiException:
        logger.warning(
            "Failed to set owner on step NetworkPolicy; it will be deleted on termination",
            extra=dict(network_policy=name, namespace=namespace),
            exc_info=True,
        )


def delete_step_network_policy(networking_v1: client.NetworkingV1Api, namespace: str, name: str) -> None:
    """Delete the step's NetworkPolicy.

    Admission rejects deleting a policy the jobs controller does not manage, so there is no read-before-delete.
    """
    try:
        networking_v1.delete_namespaced_network_policy(name=name, namespace=namespace)
        logger.info("Deleted step NetworkPolicy", extra=dict(network_policy=name, namespace=namespace))
    except ApiException as e:
        if e.status == 404:
            return
        if e.status == 403:
            logger.warning(
                "Skipping NetworkPolicy deletion: not managed by jobs-controller or not permitted",
                extra=dict(network_policy=name, namespace=namespace),
            )
            return
        raise


def load_from_dict(data: dict, klass: str):
    """
    Convert a dictionary containing kubernetes config to a deserialized object

    Input:
    data: a dictionary holding a valid kubernetes object
    klass: class literal for deserialized object, or string of class name.
    """

    class RespMock:
        """
        A dummy class to mock RESTResponse object
        """

        data: str | None

        def __init__(self, *args):
            self.data = None

    # Mock api response from dict
    resp_mock = RespMock()
    resp_mock.data = json.dumps(data)

    # Infer response_type from json data when not provided
    api_client = client.api_client.ApiClient()  # type: ignore
    obj = api_client.deserialize(response=resp_mock, response_type=klass)

    return obj


def _key_to_path(item: PluginKubernetesKeyToPath) -> client.V1KeyToPath:
    return client.V1KeyToPath(key=item.key, path=item.path, mode=item.mode)


def _secret_volume_to_k8s(secret: KubernetesSecretVolume) -> client.V1SecretVolumeSource:
    return client.V1SecretVolumeSource(
        secret_name=secret.secret_name,
        default_mode=secret.default_mode,
        optional=secret.optional,
        items=[_key_to_path(item) for item in secret.items] or None,
    )


def _config_map_volume_to_k8s(config_map: KubernetesConfigMapVolume) -> client.V1ConfigMapVolumeSource:
    return client.V1ConfigMapVolumeSource(
        name=config_map.name,
        default_mode=config_map.default_mode,
        optional=config_map.optional,
        items=[_key_to_path(item) for item in config_map.items] or None,
    )


def volume_to_k8s(volume: KubernetesVolume) -> client.V1Volume:
    k8s_volume = client.V1Volume(name=volume.name)
    if volume.persistent_volume_claim:
        k8s_volume.persistent_volume_claim = client.V1PersistentVolumeClaimVolumeSource(
            claim_name=volume.persistent_volume_claim.claim_name,
            read_only=volume.persistent_volume_claim.read_only,
        )
    if volume.empty_dir:
        k8s_volume.empty_dir = client.V1EmptyDirVolumeSource(
            medium=volume.empty_dir.medium,
            size_limit=volume.empty_dir.size_limit,
        )
    if volume.secret:
        k8s_volume.secret = _secret_volume_to_k8s(volume.secret)
    if volume.config_map:
        k8s_volume.config_map = _config_map_volume_to_k8s(volume.config_map)
    return k8s_volume


def volume_mount_to_k8s(mount: KubernetesVolumeMount) -> client.V1VolumeMount:
    return client.V1VolumeMount(
        name=mount.name,
        mount_path=mount.mount_path,
        sub_path=mount.sub_path,
        read_only=mount.read_only,
    )


# This is the name of the shared volume used to inject the launcher binary into the main job container
LAUNCHER_VOLUME_NAME = "launcher"

# Memory-backed emptyDir mounted at /dev/shm for GPU jobs (larger than the default 64Mi tmpfs)
JOB_DSHM_VOLUME_NAME = "dshm"

# This is the path where the launcher volume is mounted inside the init and job containers
LAUNCHER_MOUNT_PATH = "/launcher"

# This is the path to where we want the launcher to be mounted inside the job container
MOUNTED_LAUNCHER_BINARY_PATH = f"{LAUNCHER_MOUNT_PATH}/jobs-launcher"

# This is the command used to run the launcher within the job container
MOUNTED_LAUNCHER_RUN_COMMAND = [MOUNTED_LAUNCHER_BINARY_PATH, "run"]


def build_launcher_init_container(launcher_image: str, launcher_tool_path: str) -> client.V1Container:
    """
    Creates an init container that injects the launcher script into a shared volume.
    """
    return client.V1Container(
        name="launcher-injector",
        image=launcher_image,
        # This is the command used to run the launcher in the init container to copy the launcher binary
        # to the shared volume
        command=[launcher_tool_path, "init"],
        args=["-s", launcher_tool_path, "-d", MOUNTED_LAUNCHER_BINARY_PATH],
        volume_mounts=[client.V1VolumeMount(name=LAUNCHER_VOLUME_NAME, mount_path=LAUNCHER_MOUNT_PATH)],
    )


#: Creates the job directory given as ``$1`` and opens it up. Something still running for the job,
#: such as a sandbox from an earlier attempt, can delete entries while ``chmod -R`` walks the tree;
#: one that vanished has nothing left to change, so those errors pass. Any other error fails the
#: container. Both busybox and GNU chmod end such a line with the ENOENT message. Only grep's
#: "no line selected" (1) passes: a line that isn't ENOENT (0) or grep failing to run fails closed.
PERMISSIONS_INIT_SCRIPT = """\
mkdir -p "$1" || exit 1
out=$(chmod -R 777 "$1" 2>&1) && exit 0
printf '%s\\n' "$out" >&2
printf '%s\\n' "$out" | grep -qv ': No such file or directory$'
[ $? -eq 1 ] || exit 1
exit 0
"""


def build_permissions_init_container(
    volume_name: str, workspace: str, job_id: str, permissions_image: str
) -> client.V1Container:
    """
    Creates an init container that creates the job's subpath on the PVC and sets
    permissions so a non-root user can read/write files.

    Kubernetes does not create subPath directories automatically; the path must exist
    before the main container's volumeMount with subPath can be used. This container
    mounts the full volume, creates the directory, and chmods it in one shot.
    """
    volume_subpath = f"jobs/{workspace}/{job_id}"
    return client.V1Container(
        name="fix-permissions",
        image=permissions_image,
        command=["sh", "-c", PERMISSIONS_INIT_SCRIPT, "fix-permissions", f"/vol/{volume_subpath}"],
        volume_mounts=[client.V1VolumeMount(name=volume_name, mount_path="/vol")],
    )


def ensure_job_storage(namespace: str, core_v1: client.CoreV1Api, pvc_name: str, workspace: str, job_id: str):
    """Ensure the persistent volume claim exists for a given job"""
    try:
        core_v1.read_namespaced_persistent_volume_claim(name=pvc_name, namespace=namespace)
        logger.debug(
            "Persistent volume claim created for job.", extra=dict(pvc_name=pvc_name, job=f"{workspace}/{job_id}")
        )
    except ApiException as e:
        raise JobStorageError(
            f"Failed to assert the validity of the persistent volume claim {pvc_name}. This may be caused by an issue talking to the Kubernetes API; see the stack trace for more details."
        ) from e


def cleanup_job_persistent_storage(
    namespace: str,
    batch_v1: client.BatchV1Api,
    pvc_name: str,
    workspace: str,
    storage_key: str,
    step_name: str,
    permissions_image: str,
    execution_backend: str,
    execution_profile: str,
    job_metadata: KubernetesObjectMetadata,
    pod_metadata: KubernetesObjectMetadata,
    pod_security_context: dict[str, Any] | None = None,
    *,
    job_id: str,
) -> None:
    """Start storage cleanup for a workload with a known Helix Job ID."""
    _cleanup_job_persistent_storage(
        namespace=namespace,
        batch_v1=batch_v1,
        pvc_name=pvc_name,
        workspace=workspace,
        storage_key=storage_key,
        step_name=step_name,
        permissions_image=permissions_image,
        execution_backend=execution_backend,
        execution_profile=execution_profile,
        job_metadata=job_metadata,
        pod_metadata=pod_metadata,
        pod_security_context=pod_security_context,
        job_id=job_id,
    )


def cleanup_workload_persistent_storage(
    namespace: str,
    batch_v1: client.BatchV1Api,
    pvc_name: str,
    workspace: str,
    storage_key: str,
    step_name: str,
    permissions_image: str,
    execution_backend: str,
    execution_profile: str,
    job_metadata: KubernetesObjectMetadata,
    pod_metadata: KubernetesObjectMetadata,
    pod_security_context: dict[str, Any] | None = None,
    *,
    workload_labels: dict[str, str],
) -> None:
    """Start cleanup for a finished workload, including workloads with legacy labels."""
    job_id = workload_labels.get(OWNER_ID_LABEL)
    cleanup = (
        partial(_cleanup_job_persistent_storage, job_id=None)
        if job_id is None
        else partial(cleanup_job_persistent_storage, job_id=job_id)
    )
    cleanup(
        namespace=namespace,
        batch_v1=batch_v1,
        pvc_name=pvc_name,
        workspace=workspace,
        storage_key=storage_key,
        step_name=step_name,
        permissions_image=permissions_image,
        execution_backend=execution_backend,
        execution_profile=execution_profile,
        job_metadata=job_metadata,
        pod_metadata=pod_metadata,
        pod_security_context=pod_security_context,
    )


def _cleanup_job_persistent_storage(
    namespace: str,
    batch_v1: client.BatchV1Api,
    pvc_name: str,
    workspace: str,
    storage_key: str,
    step_name: str,
    permissions_image: str,
    execution_backend: str,
    execution_profile: str,
    job_metadata: KubernetesObjectMetadata,
    pod_metadata: KubernetesObjectMetadata,
    pod_security_context: dict[str, Any] | None = None,
    *,
    job_id: str | None,
) -> None:
    # Workload cleanup and retention share this directory.
    if any(
        _finished_condition(item) is None
        or (
            _finished_condition(item) == "Complete"
            and (item.metadata.labels or {}).get(OWNER_ID_LABEL) in (None, job_id)
        )
        for item in _storage_cleanup_jobs(batch_v1, namespace, pvc_name, workspace, storage_key)
    ):
        return
    cleanup_job_name, cleanup_job = _storage_cleanup_job(
        namespace=namespace,
        pvc_name=pvc_name,
        workspace=workspace,
        storage_key=storage_key,
        job_id=job_id,
        step_name=step_name,
        permissions_image=permissions_image,
        execution_backend=execution_backend,
        execution_profile=execution_profile,
        job_metadata=job_metadata,
        pod_metadata=pod_metadata,
        pod_security_context=pod_security_context,
    )
    try:
        batch_v1.create_namespaced_job(namespace=namespace, body=cleanup_job)
        logger.info(
            "Created persistent storage cleanup job",
            extra=dict(cleanup_job_name=cleanup_job_name, job=f"{workspace}/{storage_key}"),
        )
    except ApiException as e:
        # The name is the directory. The other creator won the race.
        if e.status == 409:
            return
        logger.error(
            "Failed to create persistent storage cleanup job",
            extra=dict(job=f"{workspace}/{storage_key}", error=e),
            exc_info=True,
        )


def _storage_cleanup_labels(
    workspace: str, step_name: str, execution_backend: str, execution_profile: str
) -> dict[str, str]:
    # Use same common labels as regular jobs (app, managed-by, backend, profile) plus cleanup-specific labels
    cleanup_common_labels = copy.deepcopy(KUBE_JOB_SELECTOR_LABELS)
    cleanup_common_labels.update(
        {
            JOB_TYPE_LABEL: JOB_TYPE_STORAGE_CLEANUP,
            JOB_WORKSPACE_ID_LABEL: workspace,
            JOB_STEP_NAME_LABEL: step_name,
            JOB_EXECUTION_BACKEND_LABEL: execution_backend,
            JOB_EXECUTION_PROFILE_LABEL: execution_profile,
        }
    )
    return cleanup_common_labels


def _storage_cleanup_jobs(
    batch_v1: client.BatchV1Api,
    namespace: str,
    pvc_name: str,
    workspace: str,
    storage_key: str,
) -> list[client.V1Job]:
    labels = {
        **KUBE_JOB_SELECTOR_LABELS,
        JOB_TYPE_LABEL: JOB_TYPE_STORAGE_CLEANUP,
        JOB_WORKSPACE_ID_LABEL: workspace,
    }
    # Older cleanup Jobs labeled the directory with JOB_ID_LABEL.
    selector = ",".join(f"{key}={value}" for key, value in {**labels, JOB_ID_LABEL: storage_key}.items())
    response = batch_v1.list_namespaced_job(namespace=namespace, label_selector=selector)
    jobs = {job.metadata.name: job for job in response.items or []}

    name = _storage_cleanup_job_name(pvc_name, workspace, storage_key)
    if name not in jobs:
        try:
            job = batch_v1.read_namespaced_job(name=name, namespace=namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise
        else:
            if all((job.metadata.labels or {}).get(key) == value for key, value in labels.items()):
                jobs[name] = job

    return [
        job
        for job in jobs.values()
        if any(
            volume.name == JOB_STORAGE_VOLUME_NAME
            and volume.persistent_volume_claim is not None
            and volume.persistent_volume_claim.claim_name == pvc_name
            for volume in job.spec.template.spec.volumes or []
        )
    ]


# Without these the namespace's LimitRange default (often several CPUs and GiB) applies, and many finished jobs'
# cleanups then exhaust the ResourceQuota the workloads need. ponytail: fixed; make configurable if `rm -rf`
# ever needs more on some storage backend.
STORAGE_CLEANUP_RESOURCES = client.V1ResourceRequirements(
    requests={"cpu": "50m", "memory": "64Mi"},
    limits={"cpu": "500m", "memory": "256Mi"},
)


def _storage_cleanup_job_name(pvc_name: str, workspace: str, storage_key: str) -> str:
    """DNS-1123 name for ``jobs/{workspace}/{storage_key}`` on one PVC.

    Hash the claim and the full folder. Truncating ``cleanup-{workspace}-{storage_key}``
    collides across claims and long names, and a 409 then leaves the second directory.
    """
    folder = f"{pvc_name}/{build_job_storage_subpath(workspace, storage_key)}"
    return f"cleanup-{hashlib.sha256(folder.encode()).hexdigest()[:16]}"


def _storage_cleanup_job(
    namespace: str,
    pvc_name: str,
    workspace: str,
    storage_key: str,
    job_id: str | None,
    step_name: str,
    permissions_image: str,
    execution_backend: str,
    execution_profile: str,
    job_metadata: KubernetesObjectMetadata,
    pod_metadata: KubernetesObjectMetadata,
    pod_security_context: dict[str, Any] | None,
) -> tuple[str, client.V1Job]:
    """Build the Job that removes a job's storage directory, and return its name and body."""
    job_storage_subpath = build_job_storage_subpath(workspace, storage_key)
    # Stable name: a second creator for this directory gets 409 instead of a second rm.
    cleanup_job_name = _storage_cleanup_job_name(pvc_name, workspace, storage_key)
    cleanup_common_labels = _storage_cleanup_labels(workspace, step_name, execution_backend, execution_profile)

    if job_id is not None:
        cleanup_common_labels[OWNER_ID_LABEL] = job_id

    job_meta = build_metadata(cleanup_common_labels, job_metadata)
    job_meta.name = cleanup_job_name  # type: ignore[assignment]
    job_meta.namespace = namespace  # type: ignore[assignment]

    pod_meta = build_metadata(cleanup_common_labels, pod_metadata)
    for metadata in (job_meta, pod_meta):
        for label in (JOB_ID_LABEL, OWNER_ID_LABEL):
            metadata.labels.pop(label, None)
        metadata.labels.update(cleanup_common_labels)

    # Create a Job that removes the job's storage directory
    cleanup_job = client.V1Job(
        metadata=job_meta,
        spec=client.V1JobSpec(
            ttl_seconds_after_finished=300,  # Auto-delete cleanup job after 5 minutes
            backoff_limit=3,
            template=client.V1PodTemplateSpec(
                metadata=pod_meta,
                spec=client.V1PodSpec(
                    restart_policy="OnFailure",
                    security_context=build_pod_security_context(pod_security_context),
                    containers=[
                        client.V1Container(
                            name="cleanup",
                            image=permissions_image,
                            resources=STORAGE_CLEANUP_RESOURCES,
                            command=["sh", "-c"],
                            args=[
                                f"""
set -ex
# Remove the job's storage directory
if [ -d "/vol/{job_storage_subpath}" ]; then
    rm -rf "/vol/{job_storage_subpath}"
    echo "Removed persistent storage for job {workspace}/{storage_key}"
else
    echo "Storage directory not found, may have been already cleaned up"
fi
"""
                            ],
                            volume_mounts=[
                                client.V1VolumeMount(
                                    name=JOB_STORAGE_VOLUME_NAME,
                                    mount_path="/vol",
                                )
                            ],
                        )
                    ],
                    volumes=[
                        client.V1Volume(
                            name=JOB_STORAGE_VOLUME_NAME,
                            persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                                claim_name=pvc_name,
                                read_only=False,
                            ),
                        )
                    ],
                ),
            ),
        ),
    )
    return cleanup_job_name, cleanup_job


# Step name label of the cleanup Jobs that reclaim a stopped or deleted job's storage.
STORAGE_RECLAIM_STEP_NAME = "retention"
OWNER_ID_LABEL = "nhx.nvidia.com/owner-id"


def reclaim_job_persistent_storage(
    namespace: str,
    batch_v1: client.BatchV1Api,
    pvc_name: str,
    workspace: str,
    storage_key: str,
    permissions_image: str,
    execution_backend: str,
    execution_profile: str,
    job_metadata: KubernetesObjectMetadata,
    pod_metadata: KubernetesObjectMetadata,
    pod_security_context: dict[str, Any] | None = None,
    *,
    job_id: str,
) -> bool:
    """Remove a job's persistent storage with a cleanup Job. Return True once the storage is gone.

    Consume finished cleanup Jobs so the next storage target can use the quota.
    The reconciler persists completion before moving on from a successful target.
    """
    cleanup_jobs = []
    for cleanup_job in _storage_cleanup_jobs(batch_v1, namespace, pvc_name, workspace, storage_key):
        owner = (cleanup_job.metadata.labels or {}).get(OWNER_ID_LABEL)
        if owner in (None, job_id):
            cleanup_jobs.append(cleanup_job)
        elif _finished_condition(cleanup_job) is None:
            # Cleanup for another owner can target the same directory.
            return False
        elif cleanup_job.metadata.name == _storage_cleanup_job_name(pvc_name, workspace, storage_key):
            # The finished Job still occupies the name this owner needs.
            if cleanup_job.metadata.deletion_timestamp is None and cleanup_job.metadata.uid:
                try:
                    batch_v1.delete_namespaced_job(
                        name=cleanup_job.metadata.name,
                        namespace=namespace,
                        body=client.V1DeleteOptions(
                            propagation_policy="Foreground",
                            preconditions=client.V1Preconditions(uid=cleanup_job.metadata.uid),
                        ),
                    )
                except ApiException as exc:
                    if exc.status not in (404, 409):
                        raise
            return False
    if not cleanup_jobs:
        cleanup_job_name, cleanup_job = _storage_cleanup_job(
            namespace=namespace,
            pvc_name=pvc_name,
            workspace=workspace,
            storage_key=storage_key,
            job_id=job_id,
            step_name=STORAGE_RECLAIM_STEP_NAME,
            permissions_image=permissions_image,
            execution_backend=execution_backend,
            execution_profile=execution_profile,
            job_metadata=job_metadata,
            pod_metadata=pod_metadata,
            pod_security_context=pod_security_context,
        )
        # The controller must observe completion before Kubernetes can remove this Job.
        cleanup_job.spec.ttl_seconds_after_finished = None
        try:
            batch_v1.create_namespaced_job(namespace=namespace, body=cleanup_job)
        except ApiException as e:
            if e.status != 409:
                raise
        else:
            logger.info(
                "Created storage reclaim job",
                extra=dict(cleanup_job_name=cleanup_job_name, job=f"{workspace}/{storage_key}"),
            )
        return False

    outcomes = [_finished_condition(cleanup_job) for cleanup_job in cleanup_jobs]
    for cleanup_job, outcome in zip(cleanup_jobs, outcomes, strict=True):
        if outcome is None:
            continue
        try:
            batch_v1.delete_namespaced_job(
                name=cleanup_job.metadata.name,
                namespace=namespace,
                body=client.V1DeleteOptions(propagation_policy="Background"),
            )
        except ApiException as e:
            if e.status != 404:
                raise
    # Another cleanup Job still running could remove storage a new job with the same name wrote.
    if None in outcomes:
        return False
    if "Complete" in outcomes:
        return True
    raise JobStorageError(f"Storage reclaim job for {workspace}/{storage_key} failed")


def _finished_condition(job: client.V1Job) -> str | None:
    """Return ``Complete`` or ``Failed`` once Kubernetes has finished the Job, else None."""
    conditions = job.status.conditions if job.status is not None else None
    for condition in conditions or []:
        if condition.type in ("Complete", "Failed") and condition.status == "True":
            return condition.type
    return None


def build_event_field_selector(kind: str, api_version: str, name: str = "") -> str:
    """Build a field selector string for Kubernetes events."""
    selector = f"involvedObject.kind={kind},involvedObject.apiVersion={api_version}"
    if name:
        selector += f",involvedObject.name={name}"
    return selector


def _opensandbox_job_env(platform_config: Any) -> list[client.V1EnvVar]:
    """Inject OpenSandbox client env when the cluster has a server installed.

    Domain is a plaintext Service DNS. The API key is a Kubernetes Secret in the
    job namespace (secretKeyRef cannot read opensandbox-system).
    """
    if not getattr(platform_config, "sandbox_cluster_capable", False):
        return []
    env: list[client.V1EnvVar] = []
    domain = getattr(platform_config, "sandbox_server_domain", None)
    if domain:
        env.append(client.V1EnvVar(name="OPEN_SANDBOX_DOMAIN", value=domain))
    secret_name = getattr(platform_config, "sandbox_api_key_secret", None)
    secret_key = getattr(platform_config, "sandbox_api_key_secret_key", None) or "api-key"
    if secret_name:
        env.append(
            client.V1EnvVar(
                name="OPEN_SANDBOX_API_KEY",
                value_from=client.V1EnvVarSource(
                    secret_key_ref=client.V1SecretKeySelector(name=secret_name, key=secret_key)
                ),
            )
        )
    return env


def create_pod_template_spec(
    step: HelixJobStepWithContext,
    namespace: str,
    container: ContainerSpec,
    common_labels: dict[str, str],
    secret_env_var_str: str,
    configmap_name: str,
    config: BaseKubernetesExecutionProfileConfig,
    core_v1: client.CoreV1Api,
    num_gpus: int | None = None,
    executor_resources: ComputeResources | None = None,
) -> client.V1PodTemplateSpec:
    """
    Create a V1PodTemplateSpec for the given job step and container.

    Args:
        step: The job step context.
        namespace: The Kubernetes namespace to create the pod in.
        container: The container specification for the main job container.
        common_labels: Common labels to apply to the pod.
        config: Execution provider config
        secret_env_var_str: Serialized secret environment variable mappings.
        core_v1: CoreV1Api instance for Kubernetes API interactions.
        num_gpus: Number of GPUs required by the job.
        executor_resources: Step-level resource block (e.g. GPU executor); used with profile resources for shm_size.
    Returns:
        A configured V1PodTemplateSpec object.
    """

    assert step.step_spec is not None
    step_environment = step.step_spec.environment or ()
    platform_config = get_platform_config()
    workload_identity_enabled = step.auth_context is not None and is_workload_identity_token_exchange_enabled()

    # Profile-level env vars first (e.g. HOME=/tmp); system, step, and shared env override these
    env = [
        client.V1EnvVar(name=name, value=value)
        for name, value in config.env.items()
        if name != NHX_JOB_LOG_SOURCE_ENVVAR
    ]
    if not num_gpus and NVIDIA_VISIBLE_DEVICES_ENVVAR not in config.env:
        # NGC-derived images bake in NVIDIA_VISIBLE_DEVICES=all, so on nodes where the
        # nvidia runtime is the default (e.g. `minikube start --gpus all`) every device
        # on the host is mounted into steps that never asked for a GPU.
        env.append(
            client.V1EnvVar(
                name=NVIDIA_VISIBLE_DEVICES_ENVVAR,
                value=NVIDIA_VISIBLE_DEVICES_DISABLED,
            ),
        )
    env.extend(_opensandbox_job_env(platform_config))
    validate_step_environment(step_environment, source="Job step environment keys")
    env.extend(
        [
            client.V1EnvVar(name=NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR, value=DEFAULT_NEMO_JOB_STEP_CONFIG_FILE_PATH),
            client.V1EnvVar(name=NEMO_JOB_ID_ENVVAR, value=step.job),
            client.V1EnvVar(name=NEMO_JOB_ATTEMPT_ID_ENVVAR, value=step.attempt_id),
            client.V1EnvVar(name=NEMO_JOB_STEP_ENVVAR, value=step.name),
            client.V1EnvVar(name=NEMO_JOB_WORKSPACE_ENVVAR, value=step.workspace),
            client.V1EnvVar(name=NEMO_JOB_FILESET_ENVVAR, value=step.fileset),
            client.V1EnvVar(name=NEMO_JOB_ARTIFACT_BASE_PATH_ENVVAR, value=step.artifact_base_path or ""),
            client.V1EnvVar(
                name=NEMO_JOB_TASK_ENVVAR,
                value_from=client.V1EnvVarSource(field_ref=client.V1ObjectFieldSelector(field_path="metadata.uid")),
            ),
            client.V1EnvVar(name=EPHEMERAL_TASK_STORAGE_PATH_ENVVAR, value=DEFAULT_TASK_STORAGE_PATH),
            *([client.V1EnvVar(name=NEMO_JOB_UID_ENVVAR, value=step.job_id)] if step.job_id else []),
            client.V1EnvVar(
                name=NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR,
                value=get_logs_endpoint_from_fileset(
                    platform_config,
                    step.workspace,
                    step.fileset,
                ),
            ),
            # Always set the key to override any value baked into a user-provided image.
            client.V1EnvVar(
                name=NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT_ENVVAR,
                value=str(config.task_io_otlp_logs_endpoint) if config.task_io_otlp_logs_endpoint else "",
            ),
            client.V1EnvVar(name=NEMO_JOB_SECRETS_ENVVAR, value=secret_env_var_str),
        ]
    )
    if workload_identity_enabled:
        env.append(client.V1EnvVar(name=WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR, value=WORKLOAD_IDENTITY_TOKEN_FILE_PATH))

    # Set auth context env var for job containers to make authenticated API calls
    if step.auth_context and not workload_identity_enabled:
        step_auth_context = step.auth_context
        auth_context = AuthContext.model_validate(step_auth_context.model_dump(mode="python", exclude_none=True))
        principal = auth_context.to_principal()
        env_var_dict = principal.get_env_var()
        for name, value in env_var_dict.items():
            env.append(client.V1EnvVar(name=name, value=value))

    # Thread through shared platform envvars to the job
    shared_envvars = get_job_runtime_shared_envvars(platform_config)
    env.extend([client.V1EnvVar(name=name, value=value) for name, value in shared_envvars.items()])

    job_storage_mount = ""
    task_storage_mount = DEFAULT_TASK_STORAGE_PATH
    for envvar in step_environment:
        if envvar.value is not None:
            # Allow step to override the default persistent storage mount path.
            if envvar.name == PERSISTENT_JOB_STORAGE_PATH_ENVVAR:
                job_storage_mount = envvar.value

            # The job has explicitly overridden the mount path for task storage.
            # Since this fields has already been set via environment variables, we should update the appropriate variable instead.
            elif envvar.name == EPHEMERAL_TASK_STORAGE_PATH_ENVVAR:
                task_storage_mount = envvar.value

            env.append(client.V1EnvVar(name=envvar.name, value=str(envvar.value)))

    env_names = {variable.name for variable in env}
    log_export_env = get_launcher_job_log_export_envvars(config.env, env_names, step_environment)
    if log_export_env[NHX_JOB_LAUNCHER_CONSOLE_LOGS_ENDPOINT_ENVVAR]:
        del log_export_env[NHX_JOB_LAUNCHER_CONSOLE_LOGS_POD_UID_ENVVAR]
        env.append(
            client.V1EnvVar(
                name=NHX_JOB_LAUNCHER_CONSOLE_LOGS_POD_UID_ENVVAR,
                value_from=client.V1EnvVarSource(field_ref=client.V1ObjectFieldSelector(field_path="metadata.uid")),
            )
        )
    env.extend(client.V1EnvVar(name=name, value=value) for name, value in log_export_env.items())
    if log_export_env[NHX_JOB_LAUNCHER_APPLICATION_LOG_ENVVAR] and "NHX_K8S_POD_UID" not in env_names:
        env.append(
            client.V1EnvVar(
                name="NHX_K8S_POD_UID",
                value_from=client.V1EnvVarSource(field_ref=client.V1ObjectFieldSelector(field_path="metadata.uid")),
            )
        )

    # Prepare volume mounts
    volume_mounts = [
        client.V1VolumeMount(name=TASK_STORAGE_VOLUME_NAME, mount_path=task_storage_mount),
        client.V1VolumeMount(name=LAUNCHER_VOLUME_NAME, mount_path=LAUNCHER_MOUNT_PATH),
        client.V1VolumeMount(
            name=STEP_CONFIG_VOLUME_NAME,
            mount_path=DEFAULT_CONFIG_STORAGE_PATH,
        ),
    ]
    if workload_identity_enabled:
        volume_mounts.append(
            client.V1VolumeMount(
                name=WORKLOAD_IDENTITY_VOLUME_NAME,
                mount_path=WORKLOAD_IDENTITY_VOLUME_PATH,
                read_only=True,
            )
        )
    storage_config = config.storage

    # Persistent job storage (PVC mount) is only provisioned when the step
    # explicitly declares NEMO_JOB_PERSISTENT_JOB_STORAGE_PATH in its
    # compile() environment. Jobs that don't declare it won't get a PVC
    # mount — if they try to access ctx.storage.persistent at runtime,
    # StoragePaths raises a clear RuntimeError guiding them to add it.
    #
    # TODO: Job authors should be able to declare whether they need
    # persistent storage via a first-class field on the job spec (e.g.
    # `requires_persistent_storage: bool` on NemoJob or HelixJobStep),
    # rather than the current mechanism of passing a magic env var in the
    # step's environment list. This would make the contract between
    # compile() and the runtime explicit.

    if storage_config.additional_volume_mounts:
        volume_mounts.extend(volume_mount_to_k8s(mount) for mount in storage_config.additional_volume_mounts)

    # Prepare volumes
    volumes = [
        client.V1Volume(name=TASK_STORAGE_VOLUME_NAME, empty_dir=client.V1EmptyDirVolumeSource()),
        client.V1Volume(name=LAUNCHER_VOLUME_NAME, empty_dir=client.V1EmptyDirVolumeSource()),
        client.V1Volume(name=STEP_CONFIG_VOLUME_NAME, config_map=client.V1ConfigMapVolumeSource(name=configmap_name)),
    ]
    if workload_identity_enabled:
        workload_identity_token_audience = (
            config.workload_identity.token_audience or get_workload_identity_token_audience()
        )
        volumes.append(
            client.V1Volume(
                name=WORKLOAD_IDENTITY_VOLUME_NAME,
                projected=client.V1ProjectedVolumeSource(
                    sources=[
                        client.V1VolumeProjection(
                            service_account_token=client.V1ServiceAccountTokenProjection(
                                path="token",
                                expiration_seconds=config.workload_identity.token_expiration_seconds,
                                audience=workload_identity_token_audience,
                            )
                        )
                    ]
                ),
            )
        )
    if storage_config.additional_volumes:
        volumes.extend(volume_to_k8s(vol) for vol in storage_config.additional_volumes)

    if num_gpus is not None and num_gpus > 0:
        step_shm = executor_resources.shm_size if executor_resources is not None else None
        profile_shm = config.resources.shm_size if config.resources is not None else None
        shm_size = resolve_gpu_job_shm_size(executor_resources, config.resources, num_gpus)
        volume_mounts.append(
            client.V1VolumeMount(name=JOB_DSHM_VOLUME_NAME, mount_path="/dev/shm"),
        )
        volumes.append(
            client.V1Volume(
                name=JOB_DSHM_VOLUME_NAME,
                empty_dir=client.V1EmptyDirVolumeSource(medium="Memory", size_limit=shm_size),
            ),
        )
        logger.info(
            f"GPU job /dev/shm sizeLimit={shm_size} (step={step_shm}, profile={profile_shm}, num_gpus={num_gpus}). ",
            extra={"shm_size": shm_size, "num_gpus": num_gpus, "job": step.job, "step": step.name},
        )

    # Prepare init containers
    init_containers = [
        build_launcher_init_container(resolve_launcher_image(config.launcher_image), config.launcher_tool_path)
    ]

    # If job storage is requested, add the volume, volume mount and the permissions init container for job storage.
    if job_storage_mount != "":
        if storage_config is None:
            raise JobStorageError(
                "Job step requests persistent job storage path, but no storage configuration was provided."
            )

        if storage_config.pvc_name == "":
            raise JobStorageError(
                "Job step requests persistent job storage path, but storage configuration is missing pvc_name configuration."
            )

        ensure_job_storage(
            namespace=namespace,
            core_v1=core_v1,
            pvc_name=storage_config.pvc_name,
            workspace=step.workspace,
            job_id=step.job,
        )
        job_storage_subpath = build_job_storage_subpath(step.workspace, step.job)
        volume_mounts.append(
            client.V1VolumeMount(
                name=JOB_STORAGE_VOLUME_NAME, mount_path=job_storage_mount, sub_path=job_storage_subpath
            )
        )
        volumes.append(
            client.V1Volume(
                name=JOB_STORAGE_VOLUME_NAME,
                persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                    claim_name=storage_config.pvc_name,
                    read_only=False,
                ),
            )
        )
        init_containers.append(
            build_permissions_init_container(
                volume_name=JOB_STORAGE_VOLUME_NAME,
                workspace=step.workspace,
                job_id=step.job,
                permissions_image=storage_config.volume_permissions_image,
            ),
        )

    # Construct the container entrypoint and args
    # to be fed to the launcher script
    command = copy.deepcopy(MOUNTED_LAUNCHER_RUN_COMMAND)

    # Add the "--" separator between launcher args and container entrypoint
    # to indicate that all subsequent args are for the container and are considered positional args
    # when computed by the launcher.
    # See also: https://unix.stackexchange.com/questions/11376/what-does-double-dash-double-hyphen-mean
    # The launcher will pass these args directly to the container as-is, which may interpret them as either
    # positional or flags depending on the container design.
    command.append("--")

    # Now insert the container entrypoint commands.
    # Any container arguments will be passed as args to the container below.
    for cmd in container.entrypoint or []:
        command.append(cmd)

    # Resolve the task image: explicit container.image takes precedence,
    # then the profile's default_task_image, then platform CPU tasks image fallback.
    task_image = resolve_task_image(container.image, config.default_task_image)

    # Main job container
    job_container = client.V1Container(
        name=NEMO_JOB_TASK_CONTAINER_NAME,
        image=task_image,
        command=command,
        args=container.command,
        env=env,
        resources=build_resource_requirements(config.resources, num_gpus=num_gpus),
        volume_mounts=volume_mounts,
        # This ensures that when a container fails, we get the last few lines of logs in the pod status.
        # See https://kubernetes.io/docs/tasks/debug/debug-application/determine-reason-pod-failure/#customizing-the-termination-message
        termination_message_policy="FallbackToLogsOnError",
    )

    # Build pod spec kwargs; service_account_name is always set (defaults to "default")
    pod_spec_kwargs: dict[str, Any] = {
        "init_containers": init_containers,
        "containers": [job_container],
        "volumes": volumes,
        "restart_policy": "Never",
        "active_deadline_seconds": step_ttl_seconds_active(step, config.ttl_seconds_active),
        "tolerations": build_tolerations(config.tolerations, num_gpus=num_gpus),
        "node_selector": config.node_selector or {},
        "affinity": build_affinity(config.affinity),
        "image_pull_secrets": [
            client.V1LocalObjectReference(name=secret.name)
            for secret in (build_image_pull_secrets(config.image_pull_secrets) or [])
        ],
        "security_context": build_pod_security_context(config.pod_security_context),
        "service_account_name": config.service_account_name,
    }
    if config.scheduler_name:
        pod_spec_kwargs["scheduler_name"] = config.scheduler_name

    # Create pod template spec with native sidecar container
    pod_template = client.V1PodTemplateSpec(
        metadata=build_metadata(
            labels=common_labels,
            metadata=config.pod_metadata,
        ),
        spec=client.V1PodSpec(**pod_spec_kwargs),
    )

    return pod_template


def update_all_tasks(
    nemo_client: NemoClient,
    core_v1: client.CoreV1Api,
    namespace: str,
    step: HelixJobStepWithContext,
) -> bool:
    pod_statuses = list_pod_status(core_v1, namespace, common_labels_for_step(step))

    has_errors = False

    for pod_status in pod_statuses:
        pod_details, error_details, error_stack = get_pod_details(core_v1, namespace, pod_status.name)

        # ERROR is terminal, so only let a Warning set it when the pod is neither live nor retrying:
        # events outlive the failure by an hour and a backing-off pull re-emits one per attempt.
        live_status = map_pod_status_to_platform_status(pod_status)
        pod_is_failing = not is_retrying_image_pull(pod_status) and live_status not in (
            HelixJobStatus.ACTIVE,
            HelixJobStatus.COMPLETED,
        )
        if error_details and pod_is_failing:
            status = HelixJobStatus.ERROR
        else:
            if error_details:
                logger.info(
                    "Ignoring pod warning events for a pod that is running, finished, or retrying",
                    extra={"pod": pod_status.name, "status": live_status, "events": error_details},
                )
                error_details = {}
            status = live_status

        if status == HelixJobStatus.ERROR:
            if not has_errors:
                has_errors = True
            error_details["message"] = f"Pod {pod_status.name} is in error state"

        # Upsert the task against the Jobs API.
        JobsClient.from_client(nemo_client).update_attempt_step_task(
            name=pod_status.task_id,
            workspace=step.workspace,
            job=step.job,
            attempt=step.attempt_id,
            step=step.name,
            body=HelixJobTaskUpdate(
                status=status,
                status_details={"pod": pod_details},
                error_details=error_details,
                error_stack=error_stack,
            ),
        )
        logger.info(f"updated task '{pod_status.task_id}'")

    return has_errors


def update_tasks_with_pause_outcome(
    nemo_client: NemoClient,
    core_v1: client.CoreV1Api,
    namespace: str,
    step: HelixJobStepWithContext,
    pods: list[V1Pod],
    status: HelixJobStatus,
    error_details: dict[str, str],
) -> None:
    """Give every task of a pausing step the step's outcome.

    ``update_all_tasks`` maps a pod by its phase, and a pod that exits 75 for a pause ends
    Failed, which reads as an error. Each pod's details keep its own exit code: in a
    multi-node pause the leader exits 75 and a worker can exit 0.
    """
    for pod in pods:
        pod_status = map_pod_to_pod_status(pod)
        pod_details, _, error_stack = get_pod_details(core_v1, namespace, pod_status.name)
        JobsClient.from_client(nemo_client).update_attempt_step_task(
            name=pod_status.task_id,
            workspace=step.workspace,
            job=step.job,
            attempt=step.attempt_id,
            step=step.name,
            body=HelixJobTaskUpdate(
                status=status,
                status_details={"pod": pod_details},
                error_details=error_details,
                error_stack=error_stack if status == HelixJobStatus.ERROR else "",
            ),
        )
        logger.info(f"updated task '{pod_status.task_id}'")
