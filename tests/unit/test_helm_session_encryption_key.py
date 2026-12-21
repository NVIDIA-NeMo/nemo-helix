# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

HELM_DIR = Path(__file__).resolve().parents[2] / "k8s" / "helm"
SESSION_ENV = "NHX_AUTH_SESSION_ENCRYPTION_KEY"
pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm is required to render the chart")


def render(*args: str, chart: Path = HELM_DIR) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "helm",
            "template",
            "sample",
            str(chart),
            "--set",
            "envFromSecret=external,postgresql.auth.existingSecret=db-password",
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_upgrade_reusing_legacy_defaults_leaves_session_key_unmanaged(tmp_path: Path) -> None:
    chart = tmp_path / "chart"
    shutil.copytree(HELM_DIR, chart)
    values_file = chart / "values.yaml"
    values = yaml.safe_load(values_file.read_text())
    del values["secrets"]["sessionEncryptionKey"]
    values_file.write_text(yaml.safe_dump(values))
    result = render("--is-upgrade", chart=chart)
    assert result.returncode == 0, result.stderr
    assert "sample-web-key" not in result.stdout and SESSION_ENV not in result.stdout
    external = render(
        "--is-upgrade", "--set", "secrets.sessionEncryptionKey.existingSecret.name=vault-sync", chart=chart
    )
    assert external.returncode == 0, external.stderr
    api = next(
        obj
        for obj in yaml.safe_load_all(external.stdout)
        if obj and obj["metadata"]["name"] == "sample-nemo-helix-api" and obj["kind"] == "Deployment"
    )
    env = api["spec"]["template"]["spec"]["containers"][0]["env"]
    assert next(v for v in env if v["name"] == SESSION_ENV)["valueFrom"]["secretKeyRef"] == {
        "name": "vault-sync",
        "key": "session-encryption-key",
    }
    invalid = render("--is-upgrade", "--set-string", "secrets.sessionEncryptionKey.generate=false", chart=chart)
    assert invalid.returncode != 0 and "must be a boolean" in invalid.stderr


@pytest.mark.parametrize("source", ["manual", "external", "install", "upgrade"])
def test_session_key_wiring(source: str) -> None:
    args = {
        "manual": [],
        "external": [
            "--set",
            "secrets.sessionEncryptionKey.existingSecret.name=vault-sync,secrets.sessionEncryptionKey.existingSecret.key=oidc",
        ],
        "install": ["--set", "secrets.sessionEncryptionKey.generate=true"],
        "upgrade": [
            "--is-upgrade",
            "--set",
            "secrets.sessionEncryptionKey.generate=true",
        ],
    }[source]
    toleration = {"key": "dedicated", "operator": "Equal", "value": "helix", "effect": "NoSchedule"}
    rendered = render(*args, "--set-json", f"api.tolerations={json.dumps([toleration])}")
    assert rendered.returncode == 0, rendered.stderr
    objects = [o for o in yaml.safe_load_all(rendered.stdout) if o]
    session_hook = [o for o in objects if o["metadata"]["name"] == "sample-web-key"]
    config = next(yaml.safe_load(o["data"]["config.yaml"]) for o in objects if "config.yaml" in o.get("data", {}))
    refs = [
        (container["name"], var)
        for obj in objects
        if obj["kind"] in {"Job", "Deployment", "StatefulSet"}
        for container in obj["spec"]["template"]["spec"]["containers"]
        for var in container.get("env", [])
        if var["name"] == SESSION_ENV
    ]
    if source == "manual":
        assert not refs and not session_hook
        return
    assert config["auth"]["oidc"]["server_sessions"]["encryption_key_env_var"] == SESSION_ENV
    [(container, env)] = refs
    assert container == "nhx-api"
    if source == "external":
        assert not session_hook
        assert env["valueFrom"]["secretKeyRef"] == {"name": "vault-sync", "key": "oidc"}
    else:
        assert env["valueFrom"]["secretKeyRef"] == {"name": "sample-web-key", "key": "session-encryption-key"}
        role = next(o for o in session_hook if o["kind"] == "Role")
        assert role["rules"][0]["resourceNames"] == ["sample-web-key"]
        assert any("create" in rule["verbs"] for rule in role["rules"]) == (source == "install")
        job = next(o for o in session_hook if o["kind"] == "Job")
        assert job["spec"]["template"]["spec"]["tolerations"] == [toleration]
        assert job["spec"]["template"]["spec"]["containers"][0]["args"][2:] == [
            "sample-web-key",
            "install" if source == "install" else "verify",
        ]


@pytest.mark.parametrize(
    ("setting", "error"),
    [
        ("secrets.sessionEncryptionKey.generate=true", "set only one"),
        ("secrets.sessionEncryptionKey.existingSecret.key=", "existingSecret.key is required"),
        ("platformConfig.auth.oidc.server_sessions.encryption_key_env_var=MANUAL", "encryption_key_env_var conflicts"),
        (f"api.env.{SESSION_ENV}=manual", "remove the manual"),
        (f"env[0].name={SESSION_ENV}", "remove the manual"),
    ],
)
def test_session_key_conflicts_fail_render(setting: str, error: str) -> None:
    result = render("--set", "secrets.sessionEncryptionKey.existingSecret.name=external", "--set", setting)
    assert result.returncode != 0 and error in result.stderr
