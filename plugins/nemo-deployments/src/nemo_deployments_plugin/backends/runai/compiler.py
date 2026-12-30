# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compile a DeploymentConfig into a Run:ai inference workload spec."""

import shlex

from nemo_deployments_plugin.backends.k8s.compiler import merged_volume_mounts
from nemo_deployments_plugin.backends.labels import k8s_volume_resource_name
from nemo_deployments_plugin.backends.runai import models as m
from nemo_deployments_plugin.backends.runai.config import RunaiExecutorConfig
from nemo_deployments_plugin.entities import ContainerPort, DeploymentConfig, K8sDeploymentConfig, Probe, Toleration


class RunaiConfigError(ValueError):
    """The DeploymentConfig cannot run as a Run:ai inference workload."""


def _cores(quantity: str) -> float:
    return int(quantity[:-1]) / 1000 if quantity.endswith("m") else float(quantity)


def _gpus(requests: dict[str, str], limits: dict[str, str]) -> int:
    quantity = limits.get("nvidia.com/gpu") or requests.get("nvidia.com/gpu") or "0"
    try:
        return int(quantity)
    except ValueError:
        raise RunaiConfigError(f"nvidia.com/gpu must be a whole number of GPUs, got '{quantity}'") from None


SUPPORTED_RESOURCES = {"cpu", "memory", "nvidia.com/gpu"}
PROGRESS_DEADLINE_ANNOTATION = "serving.knative.dev/progress-deadline"


def _validate(config: DeploymentConfig, k8s: K8sDeploymentConfig | None, executor: RunaiExecutorConfig) -> None:
    sc = k8s.security_context if k8s else None
    unsupported = {
        "exactly one container": len(config.containers) != 1,
        "init containers": bool(config.init_containers),
        "the auth proxy sidecar": config.auth_proxy_sidecar,
        "workload identity": bool(config.workload_identity and config.workload_identity.enabled),
        "more than one container port": any(len(c.ports) > 1 for c in config.containers),
        "non-TCP container ports": any(p.protocol != "TCP" for c in config.containers for p in c.ports),
        "a liveness probe": any(c.liveness_probe for c in config.containers),
        "gateway providers": bool(config.gateway_providers),
        "config files": bool(config.config_files),
        "executor default nodeSelector, affinity or topologySpreadConstraints": bool(
            executor.default_node_selector or executor.default_affinity or executor.default_topology_spread_constraints
        ),
        "securityContext fsGroup (Run:ai cannot change volume ownership)": bool(sc and sc.fs_group is not None),
        "a securityContext runAsGroup without runAsUser": bool(
            sc and sc.run_as_user is None and sc.run_as_group is not None
        ),
        "k8s nodeSelector, affinity, topologySpreadConstraints or serviceAccount": bool(
            k8s and (k8s.node_selector or k8s.affinity or k8s.topology_spread_constraints or k8s.service_account)
        ),
    }
    if extra := sorted(
        {key for c in config.containers for key in (*c.resources.requests, *c.resources.limits)} - SUPPORTED_RESOURCES
    ):
        unsupported[f"resources {', '.join(extra)}"] = True
    if reasons := [reason for reason, present in unsupported.items() if present]:
        raise RunaiConfigError(f"DeploymentConfig '{config.name}' is unsupported on Run:ai: {', '.join(reasons)}")


def compile_inference_spec(
    config: DeploymentConfig,
    workspace: str,
    labels: dict[str, str],
    k8s: K8sDeploymentConfig | None,
    executor: RunaiExecutorConfig,
    secret_name: str | None,
    secret_keys: set[str],
) -> m.InferenceSpec:
    """The `spec` of `POST /api/v1/workloads/inferences`."""
    _validate(config, k8s, executor)
    container = config.containers[0]
    if not container.ports:
        raise RunaiConfigError(f"container '{container.name}' must expose a port to serve inference")
    port = next((p for p in container.ports if p.name == "http"), container.ports[0]).container_port
    requests, limits = container.resources.requests, container.resources.limits
    spec = m.InferenceSpec(
        image=container.image,
        serving_port=m.ServingPort(
            protocol="http",
            container=port,
            cluster_local_access_only=executor.access == "cluster_local",
            authorization_type=executor.authorization_type,
        ),
        autoscaling=m.Autoscaling(min_replicas=executor.min_replicas, max_replicas=executor.max_replicas),
        compute=m.Compute(
            gpu_devices_request=_gpus(requests, limits) or None,
            cpu_core_request=_cores(requests["cpu"]) if "cpu" in requests else None,
            cpu_core_limit=_cores(limits["cpu"]) if "cpu" in limits else None,
            cpu_memory_request=requests.get("memory"),
            cpu_memory_limit=limits.get("memory"),
            large_shm_request=True if config.shm_size else None,
        ),
        preemptibility=executor.preemptibility,
        priority_class=executor.priority_class,
        labels=[m.Label(name=key, value=value) for key, value in sorted(labels.items())],
        annotations=[
            m.Annotation(name=key, value=value)
            for key, value in sorted(
                {
                    PROGRESS_DEADLINE_ANNOTATION: f"{executor.progress_deadline_seconds}s",
                    **executor.default_pod_annotations,
                    **(k8s.pod_annotations if k8s else {}),
                }.items()
            )
        ],
        command=shlex.join(container.command) if container.command else None,
        args=shlex.join(container.args) if container.args else None,
        image_pull_secrets=[m.PullSecret(name=s.name, user_credential=False) for s in executor.image_pull_secrets],
    )
    for var in container.env:
        if var.value_from is not None:
            raise RunaiConfigError(f"env var '{var.name}' uses valueFrom, which is not supported")
        if var.secret_ref is None:
            spec.environment_variables.append(m.EnvVar(name=var.name, value=var.value or ""))
        elif secret_name is None or var.name not in secret_keys:
            raise RunaiConfigError(f"env var '{var.name}' references a secret that was not resolved")
        else:
            spec.environment_variables.append(
                m.EnvVar(name=var.name, secret=m.SecretKey(name=secret_name, key=var.name))
            )
    pvcs = []
    for mount in merged_volume_mounts(config, container):
        if mount.sub_path:
            raise RunaiConfigError(f"volume mount '{mount.name}' uses subPath, which is not supported")
        claim = k8s_volume_resource_name(workspace, mount.name)
        pvcs.append(m.Pvc(claim_name=claim, existing_pvc=True, path=mount.mount_path, read_only=mount.read_only))
    if pvcs:
        spec.storage = m.Storage(pvc=pvcs)
    if probe := container.readiness_probe:
        spec.probes = m.Probes(readiness=_readiness(probe, container.ports))
    tolerations = (k8s.tolerations if k8s else []) or [
        Toleration.model_validate(t) for t in executor.default_tolerations
    ]
    spec.tolerations = [
        m.Toleration(
            name=f"toleration-{i}",
            operator=t.operator,
            key=t.key,
            value=t.value,
            effect=t.effect,
            seconds=t.toleration_seconds,
        )
        for i, t in enumerate(tolerations)
    ]
    security = k8s.security_context if k8s else None
    if security is not None and security.run_as_user is not None:
        spec.security = m.Security(
            uid_gid_source="custom",
            run_as_uid=security.run_as_user,
            run_as_gid=security.run_as_group,
        )
    return spec


def _readiness(probe: Probe, ports: list[ContainerPort]) -> m.Probe:
    if probe.http_get is None:
        raise RunaiConfigError("only HTTP readiness probes are supported")
    port = probe.http_get.port
    if isinstance(port, str):
        resolved = next((p.container_port for p in ports if p.name == port), None)
        if resolved is None:
            raise RunaiConfigError(f"readiness probe port '{port}' is not a container port")
        port = resolved
    return m.Probe(
        initial_delay_seconds=probe.initial_delay_seconds,
        period_seconds=probe.period_seconds,
        timeout_seconds=probe.timeout_seconds,
        failure_threshold=probe.failure_threshold,
        handler=m.ProbeHandler(http_get=m.HttpGet(path=probe.http_get.path, port=port, scheme=probe.http_get.scheme)),
    )
