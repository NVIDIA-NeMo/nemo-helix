# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for Helm-managed auth token signing key Secret provisioning and mounting."""

import base64
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from nhx.common.auth.signing_keys import RSASigningKeyCache
from nhx.common.config import AuthConfig

HELM_DIR = Path(__file__).resolve().parents[2] / "k8s" / "helm"
HELM_TIMEOUT_SECONDS = 60


def _require_helm() -> None:
    if shutil.which("helm") is None:
        pytest.skip("helm is required to render the NeMo Helix chart")


def _render_chart(*args: str, release: str = "customer") -> list[dict[str, Any]]:
    _require_helm()
    result = subprocess.run(
        ["helm", "template", release, str(HELM_DIR), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=HELM_TIMEOUT_SECONDS,
    )
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _render_chart_failure(*args: str, release: str = "customer") -> str:
    _require_helm()
    result = subprocess.run(
        ["helm", "template", release, str(HELM_DIR), *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=HELM_TIMEOUT_SECONDS,
    )
    assert result.returncode != 0, result.stdout
    return result.stderr


def _render_values(tmp_path: Path, values: dict[str, Any], *extra_args: str) -> list[dict[str, Any]]:
    values_file = tmp_path / "values.yaml"
    values_file.write_text(yaml.safe_dump(values))
    return _render_chart("-f", str(values_file), *extra_args)


def _render_values_failure(tmp_path: Path, values: dict[str, Any], *extra_args: str) -> str:
    values_file = tmp_path / "values.yaml"
    values_file.write_text(yaml.safe_dump(values))
    return _render_chart_failure("-f", str(values_file), *extra_args)


def _workload_values(**extra: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "platformConfig": {
            "platform": {"base_url": "https://helix.example.com"},
            "auth": {
                "enabled": True,
                "oidc": {
                    "workload": {"client_id": "helix-workload"},
                },
            },
        }
    }
    values.update(extra)
    return values


def _pod_spec(documents: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    resource = next(doc for doc in documents if doc["kind"] == kind and doc["metadata"]["name"] == name)
    return resource["spec"]["template"]["spec"]


def _platform_config(documents: list[dict[str, Any]]) -> dict[str, Any]:
    config_map = next(doc for doc in documents if doc["kind"] == "ConfigMap" and "config.yaml" in doc.get("data", {}))
    return yaml.safe_load(config_map["data"]["config.yaml"])


def _token_signing_secrets(documents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        doc
        for doc in documents
        if doc["kind"] == "Secret"
        and doc.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/component") == "token-signing"
    ]


def _token_signing_volume(pod_spec: dict[str, Any]) -> dict[str, Any] | None:
    return next((v for v in pod_spec.get("volumes", []) if v["name"] == "token-signing-key"), None)


def _token_signing_mount(pod_spec: dict[str, Any]) -> dict[str, Any] | None:
    mounts = pod_spec["containers"][0].get("volumeMounts", [])
    return next((m for m in mounts if m["name"] == "token-signing-key"), None)


@pytest.mark.parametrize(
    ("args", "expected_group"),
    [
        ([], 1000),
        (["--set", "podSecurityContext.runAsGroup=2001"], 2001),
        (["--set", "podSecurityContext.fsGroup=3001"], 3001),
        (["--set", "podSecurityContext.fsGroup=3001,platformSeedJob.podSecurityContext.fsGroup=4001"], 4001),
        (["-f", str(HELM_DIR / "ci" / "13-openshift.yaml")], None),
    ],
)
def test_seed_volume_group(args: list[str], expected_group: int | None) -> None:
    (job,) = _render_chart("--show-only", "templates/platform-seed-job.yaml", *args)
    context = job["spec"]["template"]["spec"]["securityContext"] or {}
    assert context.get("fsGroup") == expected_group


def test_workload_auth_auto_provisions_valid_rsa_key_and_mounts_all_signing_pods(tmp_path: Path) -> None:
    documents = _render_chart("-f", str(HELM_DIR / "ci" / "35-workload-pod-reader.yaml"))

    secrets = _token_signing_secrets(documents)
    assert len(secrets) == 1
    secret = secrets[0]
    assert secret["metadata"]["name"] == "customer-nemo-helix-token-signing"
    key_b64 = secret["data"]["private-key.pem"]
    pem_bytes = base64.b64decode(key_b64)

    # Confirm Python's RSASigningKeyCache accepts the Helm-generated PEM key and produces a valid RS256 JWK.
    key_path = tmp_path / "private-key.pem"
    key_path.write_bytes(pem_bytes)
    signing_key = RSASigningKeyCache().get_from_file(
        kid="nemo-helix-signing",
        private_key_file=str(key_path),
        missing_private_key_message="missing",
        invalid_private_key_message="invalid",
    )
    assert signing_key.private_key.key_size == 4096
    assert signing_key.public_jwk["kty"] == "RSA"
    assert signing_key.public_jwk["alg"] == "RS256"
    assert signing_key.public_jwk["use"] == "sig"

    # Confirm calculated platform config wires auth.token_signing.private_key_file and passes AuthConfig validation.
    platform_config = _platform_config(documents)
    assert platform_config["auth"]["token_signing"]["private_key_file"] == "/etc/nhx/token-signing/private-key.pem"
    validated = AuthConfig(**platform_config["auth"])
    assert validated.token_signing.private_key_file == "/etc/nhx/token-signing/private-key.pem"

    # Confirm API, core controller, and platform-seed Job all mount the generated Secret read-only.
    expected_volume = {
        "name": "token-signing-key",
        "secret": {
            "secretName": "customer-nemo-helix-token-signing",
            "items": [{"key": "private-key.pem", "path": "private-key.pem"}],
        },
    }
    expected_mount = {
        "name": "token-signing-key",
        "mountPath": "/etc/nhx/token-signing",
        "readOnly": True,
    }
    for kind, name in (
        ("Deployment", "customer-nemo-helix-api"),
        ("Deployment", "customer-nemo-helix-core-controller"),
        ("Job", "customer-nemo-helix-platform-seed"),
    ):
        pod_spec = _pod_spec(documents, kind, name)
        assert _token_signing_volume(pod_spec) == expected_volume
        assert _token_signing_mount(pod_spec) == expected_mount

    # Two independent fresh installs generate distinct keys.
    second_documents = _render_chart(
        "-f",
        str(HELM_DIR / "ci" / "35-workload-pod-reader.yaml"),
        "--show-only",
        "templates/token-signing-secret.yaml",
    )
    assert second_documents[0]["data"]["private-key.pem"] != key_b64


def test_existing_secret_mounts_without_generating_secret_and_survives_upgrade() -> None:
    documents = _render_chart(
        "-f",
        str(HELM_DIR / "ci" / "38-token-signing-existing-secret.yaml"),
        "--is-upgrade",
        "--set",
        "envFromSecret=test-api-env",
        "--set",
        "postgresql.auth.existingSecret=test-pg",
    )

    assert _token_signing_secrets(documents) == []
    assert (
        _platform_config(documents)["auth"]["token_signing"]["private_key_file"]
        == "/etc/nhx/token-signing/private-key.pem"
    )
    expected_volume = {
        "name": "token-signing-key",
        "secret": {
            "secretName": "pre-existing-token-signing",
            "items": [{"key": "signing.pem", "path": "private-key.pem"}],
        },
    }
    for kind, name in (
        ("Deployment", "customer-nemo-helix-api"),
        ("Deployment", "customer-nemo-helix-core-controller"),
        ("Job", "customer-nemo-helix-platform-seed"),
    ):
        pod_spec = _pod_spec(documents, kind, name)
        assert _token_signing_volume(pod_spec) == expected_volume
        assert _token_signing_mount(pod_spec) == {
            "name": "token-signing-key",
            "mountPath": "/etc/nhx/token-signing",
            "readOnly": True,
        }


def test_custom_mount_path_is_wired_into_config_and_mounts(tmp_path: Path) -> None:
    values = _workload_values(
        secrets={
            "tokenSigning": {
                "existingSecret": {"name": "custom-secret"},
                "mountPath": "/var/run/secrets/helix-signing/",
            }
        }
    )
    documents = _render_values(tmp_path, values)

    assert (
        _platform_config(documents)["auth"]["token_signing"]["private_key_file"]
        == "/var/run/secrets/helix-signing/private-key.pem"
    )
    api_spec = _pod_spec(documents, "Deployment", "customer-nemo-helix-api")
    assert _token_signing_mount(api_spec) == {
        "name": "token-signing-key",
        "mountPath": "/var/run/secrets/helix-signing",
        "readOnly": True,
    }


def test_existing_secret_rejects_conflicting_private_key_file(tmp_path: Path) -> None:
    values = _workload_values(
        secrets={"tokenSigning": {"existingSecret": {"name": "custom-secret"}}},
    )
    values["platformConfig"]["auth"]["token_signing"] = {"private_key_file": "/other/path/key.pem"}

    stderr = _render_values_failure(tmp_path, values)
    assert "conflicts with secrets.tokenSigning.existingSecret.name" in stderr


def test_existing_secret_accepts_matching_private_key_file(tmp_path: Path) -> None:
    values = _workload_values(
        secrets={"tokenSigning": {"existingSecret": {"name": "custom-secret"}}},
    )
    values["platformConfig"]["auth"]["token_signing"] = {
        "private_key_file": "/etc/nhx/token-signing/private-key.pem",
    }

    documents = _render_values(tmp_path, values)
    assert _token_signing_secrets(documents) == []
    assert (
        _platform_config(documents)["auth"]["token_signing"]["private_key_file"]
        == "/etc/nhx/token-signing/private-key.pem"
    )


@pytest.mark.parametrize(
    ("secret_values", "expected_error"),
    [
        ({"mountPath": "/"}, "secrets.tokenSigning.mountPath must be a non-root absolute path"),
        ({"mountPath": "relative/path"}, "secrets.tokenSigning.mountPath must be a non-root absolute path"),
        (
            {"existingSecret": {"name": "my-secret", "key": "nested/key.pem"}},
            "secrets.tokenSigning.existingSecret.key must be a non-empty Secret key name without '/'",
        ),
    ],
)
def test_token_signing_validation_rejects_invalid_paths(
    tmp_path: Path, secret_values: dict[str, Any], expected_error: str
) -> None:
    values = _workload_values(secrets={"tokenSigning": secret_values})
    stderr = _render_values_failure(tmp_path, values)
    assert expected_error in stderr


def test_manual_workload_private_key_file_stays_hands_off() -> None:
    documents = _render_chart("-f", str(HELM_DIR / "ci" / "21-api-extra-volumes.yaml"))

    assert _token_signing_secrets(documents) == []
    assert "token_signing" not in _platform_config(documents)["auth"]
    for kind, name in (
        ("Deployment", "customer-nemo-helix-api"),
        ("Deployment", "customer-nemo-helix-core-controller"),
        ("Job", "customer-nemo-helix-platform-seed"),
    ):
        pod_spec = _pod_spec(documents, kind, name)
        assert _token_signing_volume(pod_spec) is None
        assert _token_signing_mount(pod_spec) is None


def _container_env(pod_spec: dict[str, Any]) -> list[dict[str, Any]]:
    return pod_spec["containers"][0].get("env", [])


def test_manual_platform_private_key_file_and_shared_env_override_stay_hands_off(tmp_path: Path) -> None:
    by_config = _workload_values()
    by_config["platformConfig"]["auth"]["token_signing"] = {
        "private_key_file": "/etc/nhx/workload-token/private-key.pem"
    }
    by_config_and_api_env = _workload_values(
        api={"env": {"NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE": "/etc/nhx/workload-token/private-key.pem"}}
    )
    by_config_and_api_env["platformConfig"]["auth"]["token_signing"] = {
        "private_key_file": "/etc/nhx/workload-token/private-key.pem"
    }
    by_shared_env = _workload_values(
        env={"NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE": "/etc/nhx/workload-token/private-key.pem"}
    )

    for values, expect_env_var in (
        (by_config, False),
        (by_config_and_api_env, False),
        (by_shared_env, True),
    ):
        documents = _render_values(tmp_path, values)
        assert _token_signing_secrets(documents) == []
        for kind, name in (
            ("Deployment", "customer-nemo-helix-api"),
            ("Deployment", "customer-nemo-helix-core-controller"),
            ("Job", "customer-nemo-helix-platform-seed"),
        ):
            pod_spec = _pod_spec(documents, kind, name)
            assert _token_signing_volume(pod_spec) is None
            assert _token_signing_mount(pod_spec) is None
            if expect_env_var:
                assert {
                    "name": "NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE",
                    "value": "/etc/nhx/workload-token/private-key.pem",
                } in _container_env(pod_spec)


@pytest.mark.parametrize(
    "api_env",
    [
        {"NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE": "/etc/nhx/workload-token/private-key.pem"},
        {"NHX_AUTH_OIDC__WORKLOAD__TOKEN_PRIVATE_KEY_FILE": "/etc/nhx/workload-token/private-key.pem"},
        [
            {
                "name": "NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE",
                "valueFrom": {"configMapKeyRef": {"name": "custom", "key": "path"}},
            }
        ],
    ],
)
@pytest.mark.parametrize(
    "secrets_override",
    [
        {},
        {"tokenSigning": {"existingSecret": {"name": "corp-signing-key"}}},
    ],
)
def test_api_only_env_override_rejected_when_chart_manages_workload_signing(
    tmp_path: Path, api_env: Any, secrets_override: dict[str, Any]
) -> None:
    extra: dict[str, Any] = {"api": {"env": api_env}}
    if secrets_override:
        extra["secrets"] = secrets_override
    values = _workload_values(**extra)
    stderr = _render_values_failure(tmp_path, values)
    assert "api.env cannot set NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE" in stderr
    assert "secrets.tokenSigning.existingSecret" in stderr


def test_api_only_env_override_stays_hands_off_for_api_only_signing_features(tmp_path: Path) -> None:
    values = {
        "platformConfig": {
            "auth": {
                "enabled": True,
                "access_keys": {"enabled": True},
            }
        },
        "api": {
            "env": {
                "NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE": "/etc/nhx/custom/private-key.pem",
            }
        },
    }
    documents = _render_values(tmp_path, values)
    assert _token_signing_secrets(documents) == []
    assert "token_signing" not in _platform_config(documents)["auth"]
    assert _token_signing_volume(_pod_spec(documents, "Deployment", "customer-nemo-helix-api")) is None


def test_existing_secret_rejects_conflicting_env_override_for_api_only_signing(tmp_path: Path) -> None:
    values = {
        "platformConfig": {
            "auth": {
                "enabled": True,
                "access_keys": {"enabled": True},
            }
        },
        "secrets": {"tokenSigning": {"existingSecret": {"name": "corp-signing-key"}}},
        "api": {
            "env": {
                "NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE": "/etc/nhx/custom/private-key.pem",
            }
        },
    }
    stderr = _render_values_failure(tmp_path, values)
    assert "NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE in env or api.env conflicts" in stderr


def test_generated_disabled_renders_no_secret_or_mount(tmp_path: Path) -> None:
    values = _workload_values(secrets={"tokenSigning": {"generated": {"enabled": False}}})
    documents = _render_values(tmp_path, values)

    assert _token_signing_secrets(documents) == []
    assert "token_signing" not in _platform_config(documents)["auth"]
    assert _token_signing_volume(_pod_spec(documents, "Deployment", "customer-nemo-helix-api")) is None


def test_default_and_plain_auth_render_no_token_signing_secret(tmp_path: Path) -> None:
    for values in (
        {},
        {"platformConfig": {"auth": {"enabled": True}}},
    ):
        documents = _render_values(tmp_path, values)
        assert _token_signing_secrets(documents) == []
        assert _token_signing_volume(_pod_spec(documents, "Deployment", "customer-nemo-helix-api")) is None


@pytest.mark.parametrize(
    "auth_override",
    [
        {"access_keys": {"enabled": True}},
        {"oidc": {"confidential_client": {"client_id": "web"}}},
        {"oidc": {"public_client": {"client_id": "cli", "server_side_sessions": True}}},
        {"oidc": {"public_client": {"client_id": "cli", "token_exchange": True}}},
    ],
)
def test_non_workload_token_signing_mounts_only_on_api(tmp_path: Path, auth_override: dict[str, Any]) -> None:
    values = {
        "platformConfig": {
            "auth": {
                "enabled": True,
                **auth_override,
            }
        }
    }
    documents = _render_values(tmp_path, values)

    assert len(_token_signing_secrets(documents)) == 1
    assert (
        _platform_config(documents)["auth"]["token_signing"]["private_key_file"]
        == "/etc/nhx/token-signing/private-key.pem"
    )
    assert _token_signing_volume(_pod_spec(documents, "Deployment", "customer-nemo-helix-api")) is not None
    assert _token_signing_volume(_pod_spec(documents, "Deployment", "customer-nemo-helix-core-controller")) is None
    assert _token_signing_volume(_pod_spec(documents, "Job", "customer-nemo-helix-platform-seed")) is None


def _run_token_signing_secret_with_mock_lookup(
    tmp_path: Path,
    *,
    is_upgrade: bool,
    secret_lookup: dict[str, Any],
    configmap_lookup: dict[str, Any],
    generate_secret: bool = True,
    workload_mount_enabled: bool = True,
    existing_secret_name: str = "",
) -> subprocess.CompletedProcess[str]:
    _require_helm()
    templates = tmp_path / "templates"
    templates.mkdir()
    (tmp_path / "Chart.yaml").write_text("apiVersion: v2\nname: token-signing-test\nversion: 0.0.0\n")
    values = {
        "secretLookup": secret_lookup,
        "configMapLookup": configmap_lookup,
    }
    (tmp_path / "values.yaml").write_text(yaml.safe_dump(values))

    source = (HELM_DIR / "templates/token-signing-secret.yaml").read_text()
    secret_lookup_expr = 'lookup "v1" "Secret" .Release.Namespace $secretName'
    cm_lookup_expr = 'lookup "v1" "ConfigMap" .Release.Namespace (include "nemo-helix.platform-configmap" .)'
    assert source.count(secret_lookup_expr) == 1
    assert source.count(cm_lookup_expr) == 1
    patched = source.replace(secret_lookup_expr, ".Values.secretLookup").replace(
        cm_lookup_expr, ".Values.configMapLookup"
    )
    (templates / "secret.yaml").write_text(patched)
    shutil.copyfile(HELM_DIR / "templates/_oidc.tpl", templates / "_oidc.tpl")
    generate_flag = "true" if generate_secret else ""
    workload_mount_flag = "true" if workload_mount_enabled else ""
    (templates / "_helpers.tpl").write_text(
        f'{{{{- define "nemo-helix.tokenSigningGenerateSecret" -}}}}{generate_flag}{{{{- end -}}}}\n'
        f'{{{{- define "nemo-helix.tokenSigningWorkloadMountEnabled" -}}}}{workload_mount_flag}{{{{- end -}}}}\n'
        f'{{{{- define "nemo-helix.tokenSigningExistingSecretName" -}}}}{existing_secret_name}{{{{- end -}}}}\n'
        '{{- define "nemo-helix.tokenSigningGeneratedSecretName" -}}test-token-signing{{- end -}}\n'
        f'{{{{- define "nemo-helix.tokenSigningSecretName" -}}}}{existing_secret_name or "test-token-signing"}{{{{- end -}}}}\n'
        '{{- define "nemo-helix.tokenSigningSecretKey" -}}private-key.pem{{- end -}}\n'
        '{{- define "nemo-helix.tokenSigningPrivateKeyFile" -}}/etc/nhx/token-signing/private-key.pem{{- end -}}\n'
        '{{- define "nemo-helix.platform-configmap" -}}test-config{{- end -}}\n'
        '{{- define "nemo-helix.labels" -}}app.kubernetes.io/instance: {{ .Release.Name }}\n'
        "app.kubernetes.io/managed-by: {{ .Release.Service }}{{- end -}}\n"
    )
    args = ["helm", "template", "token-signing-test", str(tmp_path)]
    if is_upgrade:
        args.append("--is-upgrade")
    return subprocess.run(args, capture_output=True, text=True, timeout=HELM_TIMEOUT_SECONDS, check=False)


def test_upgrade_reuses_existing_secret_without_reprovisioning(tmp_path: Path) -> None:
    stored_b64 = base64.b64encode(b"-----BEGIN RSA PRIVATE KEY-----\nstored\n-----END RSA PRIVATE KEY-----\n").decode()
    result = _run_token_signing_secret_with_mock_lookup(
        tmp_path,
        is_upgrade=True,
        secret_lookup={"metadata": {"name": "test-token-signing"}, "data": {"private-key.pem": stored_b64}},
        configmap_lookup={},
    )
    assert result.returncode == 0, result.stderr
    rendered = yaml.safe_load(result.stdout)
    assert rendered["data"]["private-key.pem"] == stored_b64


@pytest.mark.parametrize("secret_data", [None, {}, {"private-key.pem": ""}])
def test_upgrade_rejects_existing_secret_missing_key_data(tmp_path: Path, secret_data: dict[str, str] | None) -> None:
    result = _run_token_signing_secret_with_mock_lookup(
        tmp_path,
        is_upgrade=True,
        secret_lookup={"metadata": {"name": "test-token-signing"}, "data": secret_data},
        configmap_lookup={},
    )
    assert result.returncode != 0
    assert "existing token signing Secret" in result.stderr
    assert "must contain data.private-key.pem" in result.stderr


def test_upgrade_enabling_workload_auth_first_time_generates_key(tmp_path: Path) -> None:
    for idx, prior_auth in enumerate(
        (
            {"enabled": False},
            {"enabled": True},
            {"enabled": False, "oidc": {"workload": {"client_id": "nemo-helix-workload"}}},
        )
    ):
        case_dir = tmp_path / f"case-{idx}"
        case_dir.mkdir()
        prior_config = yaml.safe_dump({"auth": prior_auth})
        result = _run_token_signing_secret_with_mock_lookup(
            case_dir,
            is_upgrade=True,
            secret_lookup={},
            configmap_lookup={"metadata": {"name": "test-config"}, "data": {"config.yaml": prior_config}},
        )
        assert result.returncode == 0, result.stderr
        rendered = yaml.safe_load(result.stdout)
        pem = base64.b64decode(rendered["data"]["private-key.pem"]).decode()
        assert pem.startswith("-----BEGIN RSA PRIVATE KEY-----")


@pytest.mark.parametrize(
    ("prior_auth", "workload_mount_enabled"),
    [
        (
            {"enabled": True, "oidc": {"workload": {"client_id": "nemo-helix-workload"}}},
            True,
        ),
        (
            {"enabled": True, "access_keys": {"enabled": True}},
            False,
        ),
        (
            {"enabled": True, "oidc": {"clients": [{"type": "public", "client_id": "cli", "token_exchange": True}]}},
            False,
        ),
    ],
)
def test_upgrade_fails_closed_when_prior_signing_was_active_via_env_without_config_path(
    tmp_path: Path, prior_auth: dict[str, Any], workload_mount_enabled: bool
) -> None:
    prior_config = yaml.safe_dump({"auth": prior_auth})
    result = _run_token_signing_secret_with_mock_lookup(
        tmp_path,
        is_upgrade=True,
        workload_mount_enabled=workload_mount_enabled,
        secret_lookup={},
        configmap_lookup={"metadata": {"name": "test-config"}, "data": {"config.yaml": prior_config}},
    )
    assert result.returncode != 0
    assert "token signing Secret" in result.stderr
    assert "not found on upgrade" in result.stderr


@pytest.mark.parametrize(
    "prior_key_file",
    [
        "/etc/nhx/token-signing/private-key.pem",
        "/etc/nhx/previous-mount-path/private-key.pem",
    ],
)
def test_upgrade_fails_when_previously_managed_secret_was_deleted(tmp_path: Path, prior_key_file: str) -> None:
    prior_config = yaml.safe_dump(
        {
            "auth": {
                "enabled": True,
                "token_signing": {"private_key_file": prior_key_file},
            }
        }
    )
    result = _run_token_signing_secret_with_mock_lookup(
        tmp_path,
        is_upgrade=True,
        secret_lookup={},
        configmap_lookup={"metadata": {"name": "test-config"}, "data": {"config.yaml": prior_config}},
    )
    assert result.returncode != 0
    assert "token signing Secret" in result.stderr
    assert "not found on upgrade" in result.stderr


def test_offline_upgrade_without_existing_secret_fails_safely(tmp_path: Path) -> None:
    result = _run_token_signing_secret_with_mock_lookup(
        tmp_path,
        is_upgrade=True,
        secret_lookup={},
        configmap_lookup={},
    )
    assert result.returncode != 0
    assert "not found on upgrade" in result.stderr


@pytest.mark.parametrize(
    "configmap_lookup",
    [
        {"metadata": {"name": "test-config"}},
        {"metadata": {"name": "test-config"}, "data": {}},
        {"metadata": {"name": "test-config"}, "data": {"config.yaml": ""}},
        {"metadata": {"name": "test-config"}, "data": {"config.yaml": "   \n"}},
        {"metadata": {"name": "test-config"}, "data": {"config.yaml": "{}"}},
        {"metadata": {"name": "test-config"}, "data": {"config.yaml": "# comment only\n"}},
        {"metadata": {"name": "test-config"}, "data": {"config.yaml": "null"}},
        {"metadata": {"name": "test-config"}, "data": {"config.yaml": "auth: [unclosed"}},
        {"metadata": {"name": "test-config"}, "data": {"config.yaml": "- item1\n- item2\n"}},
    ],
)
def test_upgrade_fails_closed_when_prior_config_is_missing_blank_or_unparseable(
    tmp_path: Path, configmap_lookup: dict[str, Any]
) -> None:
    result = _run_token_signing_secret_with_mock_lookup(
        tmp_path,
        is_upgrade=True,
        secret_lookup={},
        configmap_lookup=configmap_lookup,
    )
    assert result.returncode != 0
    assert "token signing Secret" in result.stderr
    assert "not found on upgrade" in result.stderr


def test_set_string_boolean_flags_do_not_fail_template_rendering(tmp_path: Path) -> None:
    documents = _render_values(
        tmp_path,
        {
            "platformConfig": {
                "auth": {
                    "enabled": True,
                }
            }
        },
        "--set-string",
        "platformConfig.auth.access_keys.enabled=true",
        "--set-string",
        "platformConfig.auth.oidc.public_client.server_side_sessions=false",
    )

    assert len(_token_signing_secrets(documents)) == 1
    assert _platform_config(documents)["auth"]["token_signing"]["private_key_file"] == (
        "/etc/nhx/token-signing/private-key.pem"
    )


def test_set_string_generated_enabled_false_disables_generation(tmp_path: Path) -> None:
    documents = _render_values(
        tmp_path,
        _workload_values(),
        "--set-string",
        "secrets.tokenSigning.generated.enabled=false",
    )

    assert _token_signing_secrets(documents) == []
    assert "private_key_file" not in _platform_config(documents)["auth"].get("token_signing", {})


def test_empty_list_env_entry_does_not_suppress_generated_secret(tmp_path: Path) -> None:
    values = _workload_values(
        api={
            "env": [
                {"name": "NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE", "value": ""},
            ]
        }
    )
    documents = _render_values(tmp_path, values)

    assert len(_token_signing_secrets(documents)) == 1
    assert _platform_config(documents)["auth"]["token_signing"]["private_key_file"] == (
        "/etc/nhx/token-signing/private-key.pem"
    )


def test_list_env_entry_with_value_from_suppresses_generated_secret(tmp_path: Path) -> None:
    workload_shared_env = _workload_values(
        env=[
            {
                "name": "NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE",
                "valueFrom": {"configMapKeyRef": {"name": "custom", "key": "path"}},
            }
        ]
    )
    access_keys_api_env = {
        "platformConfig": {"auth": {"enabled": True, "access_keys": {"enabled": True}}},
        "api": {
            "env": [
                {
                    "name": "NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE",
                    "valueFrom": {"configMapKeyRef": {"name": "custom", "key": "path"}},
                }
            ]
        },
    }

    for values in (workload_shared_env, access_keys_api_env):
        documents = _render_values(tmp_path, values)
        assert _token_signing_secrets(documents) == []
        assert "private_key_file" not in _platform_config(documents)["auth"].get("token_signing", {})


def test_access_keys_toggle_off_and_on_preserves_signing_key_byte_for_byte(tmp_path: Path) -> None:
    _require_helm()
    chart_copy = tmp_path / "chart"
    shutil.copytree(HELM_DIR, chart_copy)
    secret_template = chart_copy / "templates/token-signing-secret.yaml"
    source = secret_template.read_text()
    secret_lookup_expr = 'lookup "v1" "Secret" .Release.Namespace $secretName'
    cm_lookup_expr = 'lookup "v1" "ConfigMap" .Release.Namespace (include "nemo-helix.platform-configmap" .)'
    secret_template.write_text(
        source.replace(secret_lookup_expr, ".Values._testSecretLookup").replace(
            cm_lookup_expr, ".Values._testConfigMapLookup"
        )
    )

    def render_revision(
        step: str,
        *,
        access_keys_enabled: bool,
        is_upgrade: bool,
        secret_lookup: dict[str, Any],
        configmap_lookup: dict[str, Any],
    ) -> list[dict[str, Any]]:
        values_file = tmp_path / f"{step}-values.yaml"
        values_file.write_text(
            yaml.safe_dump(
                {
                    "postgresql": {"auth": {"existingSecret": "test-pg"}},
                    "secrets": {
                        "defaultEncryptionKey": {
                            "existingSecret": {"name": "test-kek"},
                        }
                    },
                    "platformConfig": {
                        "auth": {
                            "enabled": True,
                            "access_keys": {"enabled": access_keys_enabled},
                        }
                    },
                    "_testSecretLookup": secret_lookup,
                    "_testConfigMapLookup": configmap_lookup,
                }
            )
        )
        args = [
            "helm",
            "template",
            "customer",
            str(chart_copy),
            "-f",
            str(values_file),
            "--show-only",
            "templates/token-signing-secret.yaml",
            "--show-only",
            "templates/platform-configmap.yaml",
            "--show-only",
            "templates/api/api-deployment.yaml",
        ]
        if is_upgrade:
            args.append("--is-upgrade")
        result = subprocess.run(args, check=False, capture_output=True, text=True, timeout=HELM_TIMEOUT_SECONDS)
        assert result.returncode == 0, result.stderr
        return [doc for doc in yaml.safe_load_all(result.stdout) if doc]

    rev1_docs = render_revision(
        "rev1-enabled",
        access_keys_enabled=True,
        is_upgrade=False,
        secret_lookup={},
        configmap_lookup={},
    )
    rev1_secret = _token_signing_secrets(rev1_docs)[0]
    rev1_configmap = next(doc for doc in rev1_docs if doc["kind"] == "ConfigMap")
    original_key_b64 = rev1_secret["data"]["private-key.pem"]
    assert _platform_config(rev1_docs)["auth"]["token_signing"]["private_key_file"] == (
        "/etc/nhx/token-signing/private-key.pem"
    )
    assert _token_signing_volume(_pod_spec(rev1_docs, "Deployment", "customer-nemo-helix-api")) is not None

    rev2_docs = render_revision(
        "rev2-disabled",
        access_keys_enabled=False,
        is_upgrade=True,
        secret_lookup=rev1_secret,
        configmap_lookup=rev1_configmap,
    )
    rev2_secret = _token_signing_secrets(rev2_docs)[0]
    rev2_configmap = next(doc for doc in rev2_docs if doc["kind"] == "ConfigMap")
    assert rev2_secret["data"]["private-key.pem"] == original_key_b64
    assert "private_key_file" not in _platform_config(rev2_docs)["auth"].get("token_signing", {})
    assert _token_signing_volume(_pod_spec(rev2_docs, "Deployment", "customer-nemo-helix-api")) is None

    rev3_docs = render_revision(
        "rev3-reenabled",
        access_keys_enabled=True,
        is_upgrade=True,
        secret_lookup=rev2_secret,
        configmap_lookup=rev2_configmap,
    )
    rev3_secret = _token_signing_secrets(rev3_docs)[0]
    assert rev3_secret["data"]["private-key.pem"] == original_key_b64
    assert _platform_config(rev3_docs)["auth"]["token_signing"]["private_key_file"] == (
        "/etc/nhx/token-signing/private-key.pem"
    )
    assert _token_signing_volume(_pod_spec(rev3_docs, "Deployment", "customer-nemo-helix-api")) is not None


def test_disabled_upgrade_does_not_adopt_unowned_secret(tmp_path: Path) -> None:
    stored_b64 = base64.b64encode(b"-----BEGIN RSA PRIVATE KEY-----\nstored\n-----END RSA PRIVATE KEY-----\n").decode()
    result = _run_token_signing_secret_with_mock_lookup(
        tmp_path,
        is_upgrade=True,
        generate_secret=False,
        secret_lookup={
            "metadata": {
                "name": "test-token-signing",
                "labels": {
                    "app.kubernetes.io/component": "token-signing",
                    "app.kubernetes.io/instance": "other-release",
                    "app.kubernetes.io/managed-by": "Helm",
                },
            },
            "data": {"private-key.pem": stored_b64},
        },
        configmap_lookup={},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_upgrade_switching_to_existing_secret_drops_generated_secret(tmp_path: Path) -> None:
    stored_b64 = base64.b64encode(b"-----BEGIN RSA PRIVATE KEY-----\nstored\n-----END RSA PRIVATE KEY-----\n").decode()
    result = _run_token_signing_secret_with_mock_lookup(
        tmp_path,
        is_upgrade=True,
        generate_secret=False,
        existing_secret_name="external-signing-key",
        secret_lookup={
            "metadata": {
                "name": "test-token-signing",
                "labels": {
                    "app.kubernetes.io/component": "token-signing",
                    "app.kubernetes.io/instance": "token-signing-test",
                    "app.kubernetes.io/managed-by": "Helm",
                },
            },
            "data": {"private-key.pem": stored_b64},
        },
        configmap_lookup={},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_upgrade_switching_to_existing_secret_with_generated_name_fails_when_owned(tmp_path: Path) -> None:
    stored_b64 = base64.b64encode(b"-----BEGIN RSA PRIVATE KEY-----\nstored\n-----END RSA PRIVATE KEY-----\n").decode()
    result = _run_token_signing_secret_with_mock_lookup(
        tmp_path,
        is_upgrade=True,
        generate_secret=False,
        existing_secret_name="test-token-signing",
        secret_lookup={
            "metadata": {
                "name": "test-token-signing",
                "labels": {
                    "app.kubernetes.io/component": "token-signing",
                    "app.kubernetes.io/instance": "token-signing-test",
                    "app.kubernetes.io/managed-by": "Helm",
                },
            },
            "data": {"private-key.pem": stored_b64},
        },
        configmap_lookup={},
    )
    assert result.returncode != 0
    assert "matches the chart-managed Secret owned by this release" in result.stderr
    assert "Copy the key into a Secret with a different name" in result.stderr


def test_upgrade_with_external_secret_matching_generated_name_succeeds_when_unowned(tmp_path: Path) -> None:
    stored_b64 = base64.b64encode(b"-----BEGIN RSA PRIVATE KEY-----\nstored\n-----END RSA PRIVATE KEY-----\n").decode()
    result = _run_token_signing_secret_with_mock_lookup(
        tmp_path,
        is_upgrade=True,
        generate_secret=False,
        existing_secret_name="test-token-signing",
        secret_lookup={
            "metadata": {"name": "test-token-signing"},
            "data": {"private-key.pem": stored_b64},
        },
        configmap_lookup={},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_upgrade_fails_when_workload_removes_manual_token_private_key_file(tmp_path: Path) -> None:
    manual_docs = _render_chart("-f", str(HELM_DIR / "ci/21-api-extra-volumes.yaml"))
    prior_configmap = next(
        doc for doc in manual_docs if doc["kind"] == "ConfigMap" and "config.yaml" in doc.get("data", {})
    )

    result = _run_token_signing_secret_with_mock_lookup(
        tmp_path,
        is_upgrade=True,
        workload_mount_enabled=True,
        secret_lookup={},
        configmap_lookup=prior_configmap,
    )
    assert result.returncode != 0
    assert "not found on upgrade" in result.stderr
    assert "secrets.tokenSigning.existingSecret.name" in result.stderr


def test_upgrade_generates_platform_key_when_workload_keeps_separate_key(tmp_path: Path) -> None:
    manual_docs = _render_chart("-f", str(HELM_DIR / "ci/21-api-extra-volumes.yaml"))
    prior_configmap = next(
        doc for doc in manual_docs if doc["kind"] == "ConfigMap" and "config.yaml" in doc.get("data", {})
    )

    result = _run_token_signing_secret_with_mock_lookup(
        tmp_path,
        is_upgrade=True,
        workload_mount_enabled=False,
        secret_lookup={},
        configmap_lookup=prior_configmap,
    )
    assert result.returncode == 0, result.stderr
    rendered = yaml.safe_load(result.stdout)
    pem = base64.b64decode(rendered["data"]["private-key.pem"]).decode()
    assert pem.startswith("-----BEGIN RSA PRIVATE KEY-----")


def test_disabling_auth_with_workload_profile_renders_valid_auth_config_without_key(tmp_path: Path) -> None:
    values = _workload_values()
    values["platformConfig"]["auth"]["enabled"] = False
    documents = _render_values(tmp_path, values)

    assert _token_signing_secrets(documents) == []
    assert _token_signing_volume(_pod_spec(documents, "Deployment", "customer-nemo-helix-api")) is None
    assert _token_signing_volume(_pod_spec(documents, "Deployment", "customer-nemo-helix-core-controller")) is None
    assert _token_signing_volume(_pod_spec(documents, "Job", "customer-nemo-helix-platform-seed")) is None

    rendered_auth = _platform_config(documents)["auth"]
    assert "private_key_file" not in rendered_auth.get("token_signing", {})
    validated = AuthConfig.model_validate(rendered_auth)
    assert validated.enabled is False
    assert validated.oidc.workload is not None
