# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from typing import Any

import nemo_deployments_plugin.entities as ent
from nemo_deployments_plugin.backends.runai import models as m
from nemo_deployments_plugin.backends.runai.compiler import compile_inference_spec
from nemo_deployments_plugin.backends.runai.config import RunaiExecutorConfig

NS = "runai-helix"
EXECUTOR: dict[str, Any] = {
    "default_namespace": NS,
    "base_url": "https://runai.test",
    "cluster_id": "c1",
    "project": "helix",
}
SECRET_ENV = ent.EnvVar(name="NGC", secretRef=ent.SecretRef(workspace="default", name="ngc"))


def make_config(restart_policy: Any = "Always") -> ent.DeploymentConfig:
    server = ent.Container(
        name="server",
        image="vllm",
        command=["vllm", "serve"],
        args=["/models/qwen", "--served-model-name", "my model"],
        ports=[ent.ContainerPort(name="http", containerPort=8000)],
        resources=ent.ResourceRequirements(limits={"nvidia.com/gpu": "1"}, requests={"cpu": "500m", "memory": "8Gi"}),
        volumeMounts=[ent.VolumeMount(name="weights", mountPath="/models", readOnly=True)],
    )
    return ent.DeploymentConfig(name="cfg", workspace="default", containers=[server], restartPolicy=restart_policy)


def compile_dict(config: ent.DeploymentConfig, k8s: ent.K8sDeploymentConfig | None = None, **executor: Any) -> dict:
    runai = RunaiExecutorConfig.model_validate({**EXECUTOR, **executor})
    return m.dump(compile_inference_spec(config, "default", {"managed-by": "nemo"}, k8s, runai, "sec", {"NGC"}))
