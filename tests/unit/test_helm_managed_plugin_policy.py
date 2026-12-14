# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

HELM_DIR = Path(__file__).resolve().parents[2] / "k8s/helm"
pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm required")


def render(*values: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "helm",
            "template",
            "demo",
            str(HELM_DIR),
            "-n",
            "helix",
            "--no-hooks",
            *(arg for value in values for arg in ("--set", value)),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_plugin_namespace_policy_allows_only_gateway_pods_on_tls_port() -> None:
    result = render("networkPolicies.enabled=true,platformConfig.platform.managed_plugin_namespace=plugins")
    result.check_returncode()
    docs = [doc for doc in yaml.safe_load_all(result.stdout) if doc]
    [policy] = [doc for doc in docs if doc["kind"] == "NetworkPolicy" and doc["metadata"].get("namespace") == "plugins"]
    api = next(doc for doc in docs if doc["kind"] == "Deployment" and doc["metadata"]["name"] == "demo-nemo-helix-api")
    assert policy["spec"] == {
        "podSelector": {},
        "policyTypes": ["Ingress"],
        "ingress": [
            {
                "from": [
                    {
                        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "helix"}},
                        "podSelector": api["spec"]["selector"],
                    }
                ],
                "ports": [{"protocol": "TCP", "port": "https"}],
            }
        ],
    }


@pytest.mark.parametrize(
    ("values", "error"),
    [
        ("platformConfig.platform.managed_plugin_namespace=plugins", "networkPolicies.enabled"),
        (
            "networkPolicies.enabled=true,platformConfig.platform.managed_plugin_namespace=helix",
            "dedicated workload namespace",
        ),
    ],
)
def test_refuse_unisolated_or_shared_namespace(values: str, error: str) -> None:
    result = render(values)
    assert result.returncode and error in result.stderr
