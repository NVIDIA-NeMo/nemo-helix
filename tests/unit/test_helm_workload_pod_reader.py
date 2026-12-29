# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

HELM_DIR = Path(__file__).resolve().parents[2] / "k8s" / "helm"


@pytest.mark.parametrize("with_mappings", [False, True])
@pytest.mark.parametrize(
    ("values_name", "service_account", "with_builder"),
    [
        ("35-workload-pod-reader.yaml", "customer-nemo-helix-api", False),
        ("36-workload-pod-reader-existing-account.yaml", "existing-helix-api", False),
        ("36-workload-pod-reader-existing-account.yaml", "existing-helix-api", True),
    ],
)
def test_workload_token_exchange_uses_namespaced_rbac(
    values_name: str, service_account: str, with_builder: bool, with_mappings: bool
) -> None:
    if shutil.which("helm") is None:
        pytest.skip("helm is required to render the NeMo Helix chart")

    builder_values = ["-f", str(HELM_DIR / "ci" / "26-builder-named-namespace.yaml")] if with_builder else []
    overrides = {}
    if with_mappings:
        overrides["kubernetes_service_accounts"] = {
            "system:serviceaccount:helix:openshell": "driver",
            "system:serviceaccount:helix:metrics": "metrics",
            "system:serviceaccount:helix-other:external": "external",
        }
    result = subprocess.run(
        [
            "helm",
            "template",
            "customer",
            str(HELM_DIR),
            "-n",
            "helix",
            "--no-hooks",
            "-f",
            str(HELM_DIR / "ci" / values_name),
            *builder_values,
            "-f",
            "-",
        ],
        input=yaml.safe_dump({"platformConfig": {"auth": {"oidc": {"workload": overrides}}}}),
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    resources = [resource for resource in yaml.safe_load_all(result.stdout) if resource]
    assert not any(resource["kind"] in {"ClusterRole", "ClusterRoleBinding"} for resource in resources)
    pod_reader = {
        (resource["metadata"]["namespace"], resource["kind"]): resource
        for resource in resources
        if resource["metadata"].get("name") == "customer-nemo-helix-workload-pod-reader"
    }
    namespaces = {"helix", "builds"} if with_builder else {"helix"}
    assert set(pod_reader) == {(namespace, kind) for namespace in namespaces for kind in ("Role", "RoleBinding")}
    for namespace in namespaces:
        role = pod_reader[namespace, "Role"]
        rules = [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]}]
        if with_mappings and namespace == "helix":
            rules.append(
                {
                    "apiGroups": [""],
                    "resources": ["serviceaccounts"],
                    "resourceNames": ["metrics", "openshell"],
                    "verbs": ["get"],
                }
            )
        assert role["rules"] == rules
        binding = pod_reader[namespace, "RoleBinding"]
        assert binding["roleRef"]["kind"] == "Role"
        assert binding["roleRef"]["name"] == role["metadata"]["name"]
        assert binding["subjects"] == [{"kind": "ServiceAccount", "name": service_account, "namespace": "helix"}]
    config = next(resource for resource in resources if "config.yaml" in resource.get("data", {}))
    workload = yaml.safe_load(config["data"]["config.yaml"])["auth"]["oidc"]["workload"]
    assert workload == {"client_id": "helix-workload", **overrides}
