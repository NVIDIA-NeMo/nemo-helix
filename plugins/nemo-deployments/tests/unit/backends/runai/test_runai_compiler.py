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
    k8s = ent.K8sDeploymentConfig(securityContext=ent.PodSecurityContext(runAsUser=2000, runAsGroup=0, fsGroup=3000))
    gpu = {"key": "gpu", "operator": "Exists", "effect": "NoSchedule"}
    spec = compile_dict(config, k8s, access="external", preemptibility="preemptible", priority_class="low")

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
    assert spec["security"] == {"uidGidSource": "custom", "runAsUid": 2000, "runAsGid": 0, "supplementalGroups": "3000"}
    assert spec["probes"]["readiness"]["handler"]["httpGet"]["port"] == 8000  # named port resolved
    assert [t["key"] for t in compile_dict(config, default_tolerations=[gpu])["tolerations"]] == ["gpu"]
    own = ent.K8sDeploymentConfig(tolerations=[ent.Toleration(key="mine", operator="Exists")])
    assert [t["key"] for t in compile_dict(config, own, default_tolerations=[gpu])["tolerations"]] == ["mine"]


def _no_port(c: ent.DeploymentConfig) -> None:
    c.containers[0].ports = []


def _bad_probe(c: ent.DeploymentConfig) -> None:
    c.containers[0].readiness_probe = ent.Probe(httpGet=ent.HTTPGetAction(port="metrics"))


FS_GROUP_ONLY = ent.K8sDeploymentConfig(securityContext=ent.PodSecurityContext(fsGroup=1))


@pytest.mark.parametrize(
    ("change", "k8s", "executor", "message"),
    [
        (lambda c: setattr(c, "init_containers", [ent.Container(name="i", image="x")]), None, {}, "init containers"),
        (lambda c: c.containers.append(ent.Container(name="s", image="x")), None, {}, "exactly one container"),
        (_no_port, None, {}, "expose a port"),
        (lambda c: c.containers[0].env.append(ent.EnvVar(name="X", secretRef=SECRET_ENV.secret_ref)), None, {}, "'X'"),
        (lambda c: setattr(c.containers[0].volume_mounts[0], "sub_path", "x"), None, {}, "subPath"),
        (_bad_probe, None, {}, "'metrics'"),
        (None, None, {"default_node_selector": {"gpu": "l4"}}, "executor default nodeSelector"),
        (None, None, {"base_url": "http://runai.test"}, "https"),
        (None, FS_GROUP_ONLY, {}, "without runAsUser"),
    ],
)
def test_compile_rejects_what_it_cannot_honor(change: Any, k8s: Any, executor: dict, message: str) -> None:
    config = make_config()
    if change:
        change(config)
    with pytest.raises(ValueError, match=message):  # RunaiConfigError and pydantic's ValidationError
        compile_dict(config, k8s, **executor)
