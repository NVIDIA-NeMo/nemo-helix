# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

HELM_DIR = Path(__file__).resolve().parents[2] / "k8s" / "helm"
pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm is required to render the chart")


def render(*settings: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "helm",
            "template",
            "customer",
            str(HELM_DIR),
            "--no-hooks",
            "-s",
            "templates/api/api-deployment.yaml",
            "-s",
            "templates/platform-configmap.yaml",
            *(arg for setting in settings for arg in ("--set-string", setting)),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("managed_mount", [False, True])
def test_signing_key_file_matches_api_mount(managed_mount: bool) -> None:
    settings = ["platformConfig.auth.token_signing.key_id=stable-id"]
    if managed_mount:
        settings.extend(
            ["secrets.tokenSigningKey.existingSecret.name=vault-sync", "secrets.tokenSigningKey.existingSecret.key=rsa"]
        )
    else:
        settings.append("platformConfig.auth.token_signing.private_key_file=/manual/key.pem")
    result = render(*settings)
    result.check_returncode()
    resources = {resource["kind"]: resource for resource in yaml.safe_load_all(result.stdout) if resource}
    pod = resources["Deployment"]["spec"]["template"]["spec"]
    signing = yaml.safe_load(resources["ConfigMap"]["data"]["config.yaml"])["auth"]["token_signing"]
    assert signing["key_id"] == "stable-id"
    volumes = [v for v in pod["volumes"] if v["name"] == "token-signing-key"]
    mounts = [
        (c["name"], m)
        for c in pod.get("initContainers", []) + pod["containers"]
        for m in c.get("volumeMounts", [])
        if m["name"] == "token-signing-key"
    ]
    if not managed_mount:
        assert not volumes and not mounts
        assert signing["private_key_file"] == "/manual/key.pem"
        return
    [volume] = volumes
    [(container, mount)] = mounts
    assert container == "nhx-api" and mount["readOnly"] is True
    [item] = volume["secret"]["items"]
    assert volume["secret"]["secretName"] == "vault-sync"
    assert volume["secret"]["defaultMode"] == 0o440
    assert item["key"] == "rsa"
    assert Path(mount["mountPath"]) / item["path"] == Path(signing["private_key_file"])


@pytest.mark.parametrize(
    ("setting", "error"),
    [
        ("platformConfig.auth.token_signing.private_key_file=/other/key", "private_key_file conflicts"),
        ("secrets.tokenSigningKey.existingSecret.key=", "existingSecret.key is required"),
        ("secrets.tokenSigningKey.generate=true", "set only one"),
    ],
)
def test_invalid_signing_key_reference_fails_render(setting: str, error: str) -> None:
    result = render("secrets.tokenSigningKey.existingSecret.name=vault-sync", setting)
    assert result.returncode != 0
    assert error in result.stderr
