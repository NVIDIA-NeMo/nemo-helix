# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import base64
import runpy
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from kubernetes.client import CoreV1Api
from kubernetes.client.exceptions import ApiException

HELM_DIR = Path(__file__).resolve().parents[2] / "k8s" / "helm"
ensure_key = runpy.run_path(str(HELM_DIR / "files/auth_key.py"))["ensure_key"]


@pytest.mark.parametrize("kind", ["signing", "session"])
def test_install_then_upgrade_preserves_key(kind: str) -> None:
    api = Mock(spec=CoreV1Api)
    api.read_namespaced_secret.side_effect = ApiException(status=404)
    ensure_key(api, "ns", kind, True, kind)
    namespace, body = api.create_namespaced_secret.call_args.args
    assert namespace == "ns" and body["metadata"]["name"] == kind and body["immutable"]
    if kind == "signing":
        key = serialization.load_pem_private_key(base64.b64decode(body["data"]["private-key.pem"]), password=None)
        assert isinstance(key, rsa.RSAPrivateKey) and key.key_size >= 2048
    else:
        text = base64.b64decode(body["data"]["session-encryption-key"], validate=True)
        assert len(base64.b64decode(text, validate=True)) == 32
    api.read_namespaced_secret.side_effect = None
    api.read_namespaced_secret.return_value = SimpleNamespace(data=body["data"])
    ensure_key(api, "ns", kind, False, kind)
    ensure_key(api, "ns", kind, True, kind)  # retry/reinstall
    assert api.create_namespaced_secret.call_count == 1
    api.replace_namespaced_secret.assert_not_called()
    api.patch_namespaced_secret.assert_not_called()


@pytest.mark.parametrize("kind", ["signing", "session"])
def test_upgrade_refuses_to_regenerate_missing_key(kind: str) -> None:
    api = Mock(spec=CoreV1Api)
    api.read_namespaced_secret.side_effect = ApiException(status=404)
    with pytest.raises(ValueError, match="restore"):
        ensure_key(api, "ns", kind, False, kind)
    api.create_namespaced_secret.assert_not_called()


@pytest.mark.parametrize("install", [False, True])
@pytest.mark.parametrize(("kind", "key_name"), [("signing", "private-key.pem"), ("session", "session-encryption-key")])
def test_existing_invalid_secret_is_not_replaced(install: bool, kind: str, key_name: str) -> None:
    api = Mock(spec=CoreV1Api)
    api.read_namespaced_secret.return_value = SimpleNamespace(data={key_name: "!"})
    with pytest.raises(ValueError):
        ensure_key(api, "ns", kind, install, kind)
    api.create_namespaced_secret.assert_not_called()
    api.replace_namespaced_secret.assert_not_called()
    api.patch_namespaced_secret.assert_not_called()


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is required to render the chart")
@pytest.mark.parametrize("install", [False, True])
def test_hook_permissions_and_api_mount(install: bool) -> None:
    result = subprocess.run(
        [
            "helm",
            "template",
            "sample",
            str(HELM_DIR),
            "-n",
            "helix",
            "--set",
            "secrets.tokenSigningKey.generate=true,envFromSecret=external,postgresql.auth.existingSecret=db-password",
            "-s",
            "templates/api/auth-key-hooks.yaml",
            "-s",
            "templates/api/api-deployment.yaml",
            *([] if install else ["--is-upgrade"]),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    resources = {r["kind"]: r for r in yaml.safe_load_all(result.stdout) if r}
    spec = resources["Job"]["spec"]["template"]["spec"]
    script, namespace, name, mode, kind = spec["containers"][0]["args"]
    assert kind == "signing"
    assert script.strip() == (HELM_DIR / "files/auth_key.py").read_text().strip()
    assert (namespace, name, mode) == ("helix", "sample-auth-key", "install" if install else "verify")
    assert (
        spec["serviceAccountName"]
        == resources["RoleBinding"]["subjects"][0]["name"]
        == resources["ServiceAccount"]["metadata"]["name"]
    )
    rules = [{"apiGroups": [""], "resources": ["secrets"], "resourceNames": [name], "verbs": ["get"]}]
    if install:
        rules.append({"apiGroups": [""], "resources": ["secrets"], "verbs": ["create"]})
    assert resources["Role"]["rules"] == rules
    volumes = resources["Deployment"]["spec"]["template"]["spec"]["volumes"]
    volume = next(v for v in volumes if v["name"] == "token-signing-key")
    assert volume["secret"]["secretName"] == name
    assert volume["secret"]["items"] == [{"key": "private-key.pem", "path": "private-key.pem"}]
