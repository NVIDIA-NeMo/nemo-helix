# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from typing import Any

import nemo_deployments_plugin.entities as ent
import pytest
from backends.runai.runai_helpers import SECRET_ENV, compile_dict, make_config


def test_compile_vllm_spec() -> None:
    config = make_config()
    config.containers[0].env.append(SECRET_ENV)
    config.containers[0].readiness_probe = ent.Probe(httpGet=ent.HTTPGetAction(path="/health", port="http"))
    k8s = ent.K8sDeploymentConfig(securityContext=ent.PodSecurityContext(runAsUser=2000, runAsGroup=0))
    gpu = {"key": "gpu", "operator": "Exists", "effect": "NoSchedule"}
    k8s.pod_annotations = {"team": "mine", "shared": "entity"}
    spec = compile_dict(
        config,
        k8s,
        access="external",
        preemptibility="preemptible",
        priority_class="low",
        default_pod_annotations={"shared": "executor", "mesh": "on"},
    )
    assert spec["annotations"] == [  # the deployment's override the executor's
        {"name": "mesh", "value": "on"},
        {"name": "serving.knative.dev/progress-deadline", "value": "1200s"},  # the executor's default
        {"name": "shared", "value": "entity"},
        {"name": "team", "value": "mine"},
    ]
    overridden = compile_dict(
        config,
        k8s,
        default_pod_annotations={"serving.knative.dev/progress-deadline": "30m"},
        progress_deadline_seconds=900,
    )
    assert {"name": "serving.knative.dev/progress-deadline", "value": "30m"} in overridden["annotations"]
    shorter = compile_dict(config, k8s, progress_deadline_seconds=900)
    assert {"name": "serving.knative.dev/progress-deadline", "value": "900s"} in shorter["annotations"]

    assert (spec["command"], spec["args"]) == ("vllm serve", "/models/qwen --served-model-name 'my model'")
    assert spec["environmentVariables"] == [{"name": "NGC", "secret": {"name": "sec", "key": "NGC"}}]
    assert spec["servingPort"] == {
        "protocol": "http",
        "container": 8000,
        "clusterLocalAccessOnly": False,
        "authorizationType": "public",
    }
    assert (spec["preemptibility"], spec["priorityClass"]) == ("preemptible", "low")
    assert [(p["path"], p["existingPvc"], p["readOnly"]) for p in spec["storage"]["pvc"]] == [("/models", True, True)]
    assert spec["security"] == {"uidGidSource": "custom", "runAsUid": 2000, "runAsGid": 0}
    assert spec["probes"]["readiness"]["handler"]["httpGet"]["port"] == 8000  # named port resolved
    assert [t["key"] for t in compile_dict(config, default_tolerations=[gpu])["tolerations"]] == ["gpu"]
    own = ent.K8sDeploymentConfig(tolerations=[ent.Toleration(key="mine", operator="Exists")])
    assert [t["key"] for t in compile_dict(config, own, default_tolerations=[gpu])["tolerations"]] == ["mine"]


def _no_port(c: ent.DeploymentConfig) -> None:
    c.containers[0].ports = []


def _liveness(c: ent.DeploymentConfig) -> None:
    c.containers[0].liveness_probe = ent.Probe(httpGet=ent.HTTPGetAction(path="/health", port=8000))


def _extra_resource(c: ent.DeploymentConfig) -> None:
    c.containers[0].resources.limits["ephemeral-storage"] = "10Gi"


def _bad_probe(c: ent.DeploymentConfig) -> None:
    c.containers[0].readiness_probe = ent.Probe(httpGet=ent.HTTPGetAction(port="metrics"))


FS_GROUP = ent.K8sDeploymentConfig(securityContext=ent.PodSecurityContext(runAsUser=1, fsGroup=1))
GROUP_ONLY = ent.K8sDeploymentConfig(securityContext=ent.PodSecurityContext(runAsGroup=1))
ROOT_GROUP_ONLY = ent.K8sDeploymentConfig(securityContext=ent.PodSecurityContext(runAsGroup=0))


@pytest.mark.parametrize(
    ("change", "k8s", "executor", "message"),
    [
        (lambda c: setattr(c, "init_containers", [ent.Container(name="i", image="x")]), None, {}, "init containers"),
        (lambda c: c.containers.append(ent.Container(name="s", image="x")), None, {}, "exactly one container"),
        (_no_port, None, {}, "expose a port"),
        (lambda c: c.containers[0].env.append(ent.EnvVar(name="X", secretRef=SECRET_ENV.secret_ref)), None, {}, "'X'"),
        (lambda c: setattr(c.containers[0].volume_mounts[0], "sub_path", "x"), None, {}, "subPath"),
        (_bad_probe, None, {}, "'metrics'"),
        (_liveness, None, {}, "liveness probe"),
        (_extra_resource, None, {}, "resources ephemeral-storage"),
        (
            lambda c: c.containers[0].ports.append(ent.ContainerPort(name="m", containerPort=9000)),
            None,
            {},
            "more than one container port",
        ),
        (lambda c: setattr(c.containers[0].ports[0], "protocol", "UDP"), None, {}, "non-TCP"),
        (None, None, {"default_node_selector": {"gpu": "l4"}}, "executor default nodeSelector"),
        (None, None, {"base_url": "http://runai.test"}, "https"),
        (lambda c: c.containers[0].resources.limits.update({"nvidia.com/gpu": "0.5"}), None, {}, "whole number"),
        (None, FS_GROUP, {}, "fsGroup"),
        (None, GROUP_ONLY, {}, "runAsGroup without runAsUser"),
        (None, ROOT_GROUP_ONLY, {}, "runAsGroup without runAsUser"),  # 0 is a group too
    ],
)
def test_compile_rejects_what_it_cannot_honor(change: Any, k8s: Any, executor: dict, message: str) -> None:
    config = make_config()
    if change:
        change(config)
    with pytest.raises(ValueError, match=message):  # RunaiConfigError and pydantic's ValidationError
        compile_dict(config, k8s, **executor)
