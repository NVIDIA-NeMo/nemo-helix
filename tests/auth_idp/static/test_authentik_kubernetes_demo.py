# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import ast
import importlib.util
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml
from nemo_helix_plugin.client.constants import WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR

pytestmark = [pytest.mark.auth_idp]

AUTHENTIK_DIR = Path("contrib/auth/authentik")
HELM_DIR = AUTHENTIK_DIR / "helm"
AUTHENTIK_SCRIPT_TIMEOUT_SECONDS = 30
HELM_TEMPLATE_TIMEOUT_SECONDS = 60
ENVOY_SERVICE_URL_TEMPLATE = (
    '{{ include "nemo-helix-authentik.serviceUrl" '
    '(dict "root" . "serviceName" "nemo-helix-envoy" '
    '"namespace" .Values.envoyProxy.serviceNamespace "scheme" "https" "port" 8080) }}'
)
AUTHENTIK_SERVICE_URL_TEMPLATE = (
    '{{ include "nemo-helix-authentik.serviceUrl" (dict "root" . "serviceName" "authentik-server" "scheme" "http") }}'
)
PUBLIC_GATEWAY_URL_TEMPLATE = '{{ include "nemo-helix-authentik.publicGatewayUrl" . }}'
AUTH_CALLOUT_RESPONSE_PRINCIPAL_HEADERS = {
    "x-nhx-principal-id",
    "x-nhx-actor-account-id",
    "x-nhx-principal-email",
    "x-nhx-principal-groups",
    "x-nhx-actor-aliases",
    "x-nhx-principal-on-behalf-of",
    "x-nhx-subject-account-id",
    "x-nhx-subject-aliases",
    "x-nhx-principal-on-behalf-of-email",
    "x-nhx-principal-on-behalf-of-groups",
    "x-nhx-scopes",
}
SEALED_EXTERNAL_PRINCIPAL_HEADERS = AUTH_CALLOUT_RESPONSE_PRINCIPAL_HEADERS


def _load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _exact_header_patterns(patterns: list[dict]) -> set[str]:
    return {pattern["exact"] for pattern in patterns if "exact" in pattern}


def _literal_run_commands(path: Path) -> set[tuple[str, ...]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    commands: set[tuple[str, ...]] = set()

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Name) or node.func.id != "_run":
            continue
        if not node.args:
            continue

        try:
            command = ast.literal_eval(node.args[0])
        except (SyntaxError, ValueError):
            continue

        if isinstance(command, list) and all(isinstance(part, str) for part in command):
            commands.add(tuple(command))

    return commands


def _workflow_job_block(workflow: str, job_name: str) -> str:
    lines = workflow.splitlines()
    start = next(index for index, line in enumerate(lines) if line == f"  {job_name}:")
    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line.startswith("  ") and not line.startswith("    ") and line.endswith(":"):
            end = index
            break
    return "\n".join(lines[start:end])


def _load_authentik_k8s_live_module() -> ModuleType:
    module_path = Path("tests/auth_idp/runtime_kubernetes.py")
    spec = importlib.util.spec_from_file_location("authentik_k8s_live_for_unit", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _run_authentik_script(*args: str, env: dict[str, str] | None = None) -> str:
    process_env = os.environ.copy()
    if env:
        process_env.update(env)
    completed = subprocess.run(
        [str(AUTHENTIK_DIR / "run.sh"), *args],
        text=True,
        capture_output=True,
        check=False,
        env=process_env,
        timeout=AUTHENTIK_SCRIPT_TIMEOUT_SECONDS,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return completed.stdout


def _gateway_port_from_script_output(output: str) -> str:
    match = re.search(
        r"\b(?:NHX_AUTHENTIK_K8S_GATEWAY_PORT|nemo-helix\.authentikPublicGateway\.port)=(\d+)\b",
        output,
    )
    assert match is not None, output
    return match.group(1)


def test_authentik_prepare_local_creates_shared_generated_inputs() -> None:
    output = _run_authentik_script("prepare-local", "--dry-run")

    assert "helm/files/blueprints/nemo.yaml" in output
    assert "contrib/auth/authentik/.generated/workload-token-private-key.pem" in output
    assert "contrib/auth/authentik/.generated/gateway-tls" in output
    assert "contrib/auth/authentik/.generated/authentik.env" in output
    assert "contrib/auth/authentik/.generated/user-oidc.env" in output
    assert "contrib/auth/authentik/.generated/auth-idp-e2e.env" in output
    assert "docker compose up" not in output


def test_authentik_user_startup_docs_use_harness_runtime_steps() -> None:
    top_level_readme = (AUTHENTIK_DIR / "README.md").read_text(encoding="utf-8")
    tutorial = (AUTHENTIK_DIR / "tutorial.md").read_text(encoding="utf-8")
    compose_readme = (AUTHENTIK_DIR / "compose" / "README.md").read_text(encoding="utf-8")
    compose_details = (AUTHENTIK_DIR / "compose" / "implementation-details.md").read_text(encoding="utf-8")
    kubernetes_readme = (AUTHENTIK_DIR / "kubernetes" / "README.md").read_text(encoding="utf-8")
    kubernetes_details = (AUTHENTIK_DIR / "kubernetes" / "implementation-details.md").read_text(encoding="utf-8")

    assert "run.sh --help" in top_level_readme
    assert "(tutorial.md)" in top_level_readme
    assert "(compose/implementation-details.md)" in top_level_readme
    assert "(kubernetes/implementation-details.md)" in top_level_readme
    assert "### Docker Compose" in tutorial
    assert "### Kubernetes" in tutorial
    assert "## Check The Gateway" in tutorial
    assert "${AUTHENTIK_BASE_URL}/health/gateway/ready" in tutorial
    assert "NeMo Helix and Authentik Ready" in tutorial
    assert "uv run nemo auth login \\" in tutorial
    assert '--context "$AUTHENTIK_CONTEXT"' in tutorial
    assert '--base-url "$AUTHENTIK_BASE_URL"' in tutorial
    assert '--principal "$AUTHENTIK_WORKLOAD_GROUP"' in tutorial
    assert "contrib/auth/authentik/run.sh up compose" in tutorial
    assert "contrib/auth/authentik/run.sh up k8s" in tutorial
    assert "contrib/auth/authentik/run.sh down compose" in tutorial
    assert "contrib/auth/authentik/run.sh down k8s" in tutorial
    assert "contrib/auth/authentik/run.sh prepare-local" not in tutorial
    assert "--env-file contrib/auth/authentik/.generated/authentik.env" not in tutorial
    assert "create secret generic nemo-workload-token-signing-key" not in tutorial
    assert "helm --kube-context" not in tutorial
    assert "--set-file workloadTokenSigningKey.privateKeyPem" not in tutorial
    assert "contrib/auth/authentik/run.sh up compose" in compose_readme
    assert "contrib/auth/authentik/run.sh down compose" in compose_readme
    assert "run.sh" not in kubernetes_readme
    assert "--env-file ../.generated/authentik.env" not in compose_readme
    assert "authentik-compose" in compose_readme
    assert "helm --kube-context" in kubernetes_readme
    assert "(implementation-details.md)" in compose_readme
    assert "(implementation-details.md)" in kubernetes_readme
    assert "For the step-by-step test flow, see the" in compose_details
    assert "[shared tutorial](../tutorial.md)" in compose_details
    assert "COMPOSE_PROJECT_NAME" in compose_details
    assert "For the step-by-step test flow, see the [shared tutorial](../tutorial.md)." in kubernetes_details


def test_authentik_tutorial_grants_workloads_job_log_permissions() -> None:
    tutorial = (AUTHENTIK_DIR / "tutorial.md").read_text(encoding="utf-8")

    editor_group_block = """
uv run nemo --context "$AUTHENTIK_CONTEXT" workspaces members create \\
  --workspace "$WORKSPACE" \\
  --principal nemo-editors \\
  --roles Viewer \\
  --wait-role-propagation
"""
    service_account_group_block = """
uv run nemo --context "$AUTHENTIK_CONTEXT" workspaces members create \\
  --workspace "$WORKSPACE" \\
  --principal "$AUTHENTIK_WORKLOAD_GROUP" \\
  --roles Viewer \\
  --roles JobRunner \\
  --wait-role-propagation
"""

    assert editor_group_block in tutorial
    assert service_account_group_block in tutorial
    assert "dedicated `nemo-workloads` Authentik group" in tutorial
    assert "permission to upload workload" in tutorial


def test_authentik_tutorial_tests_scoped_access_keys() -> None:
    tutorial = (AUTHENTIK_DIR / "tutorial.md").read_text(encoding="utf-8")

    assert "NeMo Scoped Access Keys through the Authentik gateway." in tutorial
    assert 'ACCESS_KEY="$(uv run nemo --context "$AUTHENTIK_CONTEXT" auth access-keys create \\' in tutorial
    assert '--name "authentik-reference-${AUTHENTIK_RUNTIME}" \\' in tutorial
    assert "--expires-in 600" in tutorial
    assert '"${AUTHENTIK_BASE_URL}/apis/auth/authenticate"' in tutorial
    assert '"${AUTHENTIK_BASE_URL}/apis/entities/v2/workspaces/${WORKSPACE}"' in tutorial
    assert 'ACCESS_KEY_CONTEXT="${AUTHENTIK_CONTEXT}-access-key"' in tutorial
    assert "uv run nemo config set \\" in tutorial
    assert '--context "$ACCESS_KEY_CONTEXT" \\' in tutorial
    assert '--base-url "$AUTHENTIK_BASE_URL" \\' in tutorial
    assert '--access-token "$ACCESS_KEY" \\' in tutorial
    assert '--workspace "$WORKSPACE"' in tutorial
    assert 'uv run nemo --context "$ACCESS_KEY_CONTEXT" workspaces get "$WORKSPACE"' in tutorial
    assert 'uv run nemo config use-context "$AUTHENTIK_CONTEXT"' in tutorial
    assert 'test "$INVALID_STATUS" = "401"' in tutorial
    assert "unset ACCESS_KEY ACCESS_KEY_CONTEXT INVALID_ACCESS_KEY INVALID_STATUS" in tutorial


def test_authentik_static_ci_prepares_envoy_validation_inputs() -> None:
    ci_workflow = Path(".github/workflows/ci.yaml").read_text(encoding="utf-8")
    job = _workflow_job_block(ci_workflow, "python-auth-idp-static-test")

    assert "needs.changes.outputs.helm == 'true'" in job
    assert "docker pull docker.io/envoyproxy/envoy:v1.37.0" in job
    assert "docker pull envoyproxy/envoy:v1.36.2" in job
    assert "helm dependency build k8s/helm" in job
    assert "helm dependency build contrib/auth/authentik/helm" in job


def test_cpu_smoke_image_build_is_required_in_ci_without_e2e_opt_in() -> None:
    ci = _load_yaml(Path(".github/workflows/ci.yaml"))
    e2e = _load_yaml(Path(".github/workflows/e2e.yaml"))
    families = {
        "build-api-images": ("api", "cpu-api"),
        "build-task-images": ("tasks", "cpu-tasks"),
        "build-tooling-images": ("build-tools", "cpu-build-tools"),
        "build-gym-host-image": ("gym-host", "cpu-gym-host"),
        "build-gym-0-7-1-images": ("gym-0-7-1", "gym-0-7-1"),
    }
    for job_id, (family, filter_name) in families.items():
        job = ci["jobs"][job_id]
        e2e_job = e2e["jobs"][job_id]
        assert job["needs"] == ["changes"]
        assert f"needs.changes.outputs.{filter_name} == 'true'" in job["if"]
        assert job_id in ci["jobs"]["ci-status"]["needs"]
        assert job_id in ci["jobs"]["post-merge-image-status"]["needs"]
        assert job_id in e2e["jobs"]["post-merge-e2e-status"]["needs"]
        assert job["uses"] == e2e_job["uses"] == "./.github/workflows/build-cpu-smoke-images.yaml"
        # The Gym 0.7.1 images start from the default images' caches and keep none of their own.
        cache = {} if family == "gym-0-7-1" else {"write_cache": True}
        assert job["with"] == {**e2e_job["with"], **cache}
        assert job["with"]["family"] == family
        assert job["permissions"] == e2e_job["permissions"]


def test_builder_e2e_moves_to_opt_in_workflow_with_both_auth_modes() -> None:
    ci = _load_yaml(Path(".github/workflows/ci.yaml"))
    e2e_path = Path(".github/workflows/e2e.yaml")
    e2e = _load_yaml(e2e_path)
    job = e2e["jobs"]["kind-builder-e2e"]
    block = _workflow_job_block(e2e_path.read_text(encoding="utf-8"), "kind-builder-e2e")

    assert "kind-builder-e2e" not in ci["jobs"]
    assert "kind-builder-e2e" not in ci["jobs"]["ci-status"]["needs"]
    assert "kind-builder-e2e" not in ci["jobs"]["post-merge-image-status"]["needs"]
    assert "kind-builder-e2e" in e2e["jobs"]["post-merge-e2e-status"]["needs"]
    assert job["needs"] == ["eligibility", "build-api-images", "build-task-images", "build-tooling-images"]
    assert job["if"] == "needs.build-api-images.outputs.publish_images == 'true'"
    assert job["strategy"]["matrix"]["auth"] == ["off", "on"]
    assert "needs.changes.outputs" not in block
    steps = {step["name"]: step for step in job["steps"]}
    run = steps["Run builder e2e tests"]["run"]
    assert "e2e/test_builder.py" in run
    assert "features+=(--feature auth --config e2e/quickstart/auth.yaml)" in run
    assert (
        "uv run --no-cache .github/scripts/check_junit_no_skips.py \\\n"
        '  report-kubernetes-builder-e2e.xml --label "builder e2e"\n'
    ) in run
    assert steps["Finalize Kind builder e2e"]["if"] == "always()"


def test_authentik_e2e_ci_requires_published_nhx_api_image() -> None:
    workflow_path = Path(".github/workflows/e2e.yaml")
    workflow = _load_yaml(workflow_path)
    runtime_job = workflow["jobs"]["python-auth-idp-e2e-test"]
    job = _workflow_job_block(workflow_path.read_text(encoding="utf-8"), "python-auth-idp-e2e-test")

    assert set(runtime_job["needs"]) == {
        "eligibility",
        "policy-wasm",
        "build-api-images",
        "build-task-images",
        "python-auth-idp-static-test",
    }
    assert runtime_job["if"] == "needs.build-api-images.outputs.publish_images == 'true'"
    assert '--image "${IMAGE_REGISTRY}/nhx-api:${BAKE_TAG}"' in job


def _helm_template_authentik_demo(template: str) -> str:
    if shutil.which("helm") is None:
        pytest.skip("helm is required to render the Authentik Kubernetes demo chart")

    completed = subprocess.run(
        [
            "helm",
            "template",
            "authentik-demo",
            str(AUTHENTIK_DIR / "helm"),
            "-n",
            "nemo-authentik",
            "--show-only",
            template,
        ],
        text=True,
        capture_output=True,
        check=False,
        timeout=HELM_TEMPLATE_TIMEOUT_SECONDS,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


def _load_rendered_authentik_envoy_config() -> dict:
    rendered = _helm_template_authentik_demo("charts/nemo-helix/templates/proxy/envoy-configmap.yaml")
    config_map = next(
        document
        for document in yaml.safe_load_all(rendered)
        if document and document["kind"] == "ConfigMap" and "envoy.yaml" in document.get("data", {})
    )
    return yaml.safe_load(config_map["data"]["envoy.yaml"])


def test_authentik_umbrella_chart_declares_expected_dependencies() -> None:
    chart = _load_yaml(HELM_DIR / "Chart.yaml")
    dependencies = {dependency["name"]: dependency for dependency in chart["dependencies"]}

    assert chart["name"] == "nemo-helix-authentik"
    assert "cert-manager" not in dependencies
    assert dependencies["authentik"] == {
        "name": "authentik",
        "version": "2026.5.4",
        "repository": "https://charts.goauthentik.io",
    }
    assert "postgresql" not in dependencies
    assert dependencies["nemo-helix"] == {
        "name": "nemo-helix",
        "version": "0.0.0",
        "repository": "file://../../../../k8s/helm",
    }


def test_authentik_umbrella_values_use_latest_authentik_chart_without_image_tag_override() -> None:
    values = _load_yaml(HELM_DIR / "values.yaml")
    authentik_values = values["authentik"]

    assert authentik_values["fullnameOverride"] == "authentik"
    assert authentik_values["postgresql"]["enabled"] is False
    assert authentik_values["blueprints"]["configMaps"] == ["authentik-nemo-blueprint"]
    assert authentik_values["global"]["env"] == [
        {"name": "AUTHENTIK_POSTGRESQL__HOST", "value": "shared-postgresql"},
        {"name": "AUTHENTIK_POSTGRESQL__NAME", "value": "authentik"},
        {"name": "AUTHENTIK_POSTGRESQL__USER", "value": "authentik"},
        {"name": "AUTHENTIK_POSTGRESQL__PORT", "value": "5432"},
        {
            "name": "AUTHENTIK_POSTGRESQL__PASSWORD",
            "valueFrom": {
                "secretKeyRef": {
                    "name": "shared-postgresql",
                    "key": "AUTHENTIK_POSTGRES_PASSWORD",
                }
            },
        },
    ]
    assert authentik_values["global"]["envFrom"] == [{"secretRef": {"name": "nemo-auth-idp-e2e"}}]
    assert authentik_values["authentik"]["existingSecret"] == {"secretName": "nemo-authentik-secret-key"}
    assert "postgresql" not in authentik_values["authentik"]
    assert authentik_values.get("global", {}).get("image", {}).get("tag", "") == ""


def test_authentik_umbrella_values_extend_local_startup_probe_budget() -> None:
    values = _load_yaml(HELM_DIR / "values.yaml")
    nemo_values = values["nemo-helix"]

    assert nemo_values["api"]["startupProbe"] == {"failureThreshold": 80}
    assert nemo_values["core"]["controller"]["startupProbe"] == {"failureThreshold": 80}


def test_authentik_umbrella_values_define_one_shared_postgresql_instance() -> None:
    values = _load_yaml(HELM_DIR / "values.yaml")
    initdb_template = (HELM_DIR / "templates" / "shared-postgres-initdb-configmap.yaml").read_text(encoding="utf-8")
    statefulset_template = (HELM_DIR / "templates" / "shared-postgres-statefulset.yaml").read_text(encoding="utf-8")
    helpers_template = (HELM_DIR / "templates" / "_helpers.tpl").read_text(encoding="utf-8")

    assert values["sharedPostgresql"]["enabled"] is True
    assert values["sharedPostgresql"]["serviceName"] == "shared-postgresql"
    assert "password" not in values["sharedPostgresql"]["authentik"]
    assert values["sharedPostgresql"]["existingSecret"] == "shared-postgresql"
    assert "cert-manager" not in values
    assert "shared-postgresql" not in values
    assert 'define "nemo-helix-authentik.sharedPostgresql.password"' not in helpers_template
    assert 'define "nemo-helix-authentik.existingSecretData"' not in helpers_template
    assert not (HELM_DIR / "templates" / "shared-postgres-secret.yaml").exists()
    assert not (HELM_DIR / "templates" / "shared-postgres-nemo-secret.yaml").exists()
    assert "randAlphaNum" not in helpers_template
    assert "AUTHENTIK_POSTGRES_PASSWORD" in statefulset_template
    assert "NEMO_POSTGRES_PASSWORD" in statefulset_template
    assert "--set=" not in initdb_template
    assert "<<'EOSQL'" in initdb_template
    assert "\\set authentik_password `printf '%s' \"$AUTHENTIK_PASSWORD\"`" in initdb_template
    assert "\\set nemo_password `printf '%s' \"$NEMO_PASSWORD\"`" in initdb_template
    assert "CREATE USER :\"authentik_username\" WITH PASSWORD :'authentik_password';" in initdb_template
    assert "CREATE USER :\"nemo_username\" WITH PASSWORD :'nemo_password';" in initdb_template

    nemo_database = values["nemo-helix"]["externalDatabase"]
    assert values["nemo-helix"]["postgresql"]["enabled"] is False
    assert values["nemo-helix"]["clickhouse"]["enabled"] is False
    assert values["nemo-helix"]["externalClickhouse"] == {
        "host": "unused-clickhouse",
        "existingSecret": "shared-postgresql",
        "existingSecretPasswordKey": "NEMO_POSTGRES_PASSWORD",
    }
    assert values["nemo-helix"]["api"]["services"] == [
        "auth",
        "models",
        "files",
        "inference-gateway",
        "jobs",
        "secrets",
        "entities",
        "deployments",
        "studio",
    ]
    assert values["nemo-helix"]["core"]["controller"]["controllers"] == [
        "jobs",
        "models",
        "entities",
        "deployments",
    ]
    assert "extraArgs" not in values["nemo-helix"]["api"]
    assert nemo_database == {
        "host": "shared-postgresql",
        "port": 5432,
        "user": "nemo",
        "database": "nemohelix",
        "existingSecret": "shared-postgresql",
        "existingSecretPasswordKey": "NEMO_POSTGRES_PASSWORD",
    }


def test_authentik_kubernetes_helm_args_can_reuse_precreated_ngc_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NHX_AUTHENTIK_K8S_NGC_EXISTING_SECRET", "ngc-api")

    live_test = _load_authentik_k8s_live_module()

    args = live_test._helm_upgrade_args("kind-ci")
    assert "nemo-helix.existingSecret=ngc-api" in args


def test_authentik_kubernetes_helm_args_can_override_public_gateway_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NHX_AUTHENTIK_K8S_GATEWAY_PORT", "18082")

    live_test = _load_authentik_k8s_live_module()

    args = live_test._helm_upgrade_args("kind-ci")
    assert "nemo-helix.authentikPublicGateway.port=18082" in args


def test_authentik_kubernetes_live_timeouts_are_named_constants() -> None:
    live_test = _load_authentik_k8s_live_module()

    args = live_test._helm_upgrade_args("kind-ci")
    assert args[args.index("--timeout") + 1] == live_test.HELM_WAIT_TIMEOUT
    assert live_test.PYTEST_TIMEOUT_SECONDS == 2400
    assert live_test.HELM_WAIT_TIMEOUT == "20m"
    assert live_test.HELM_UPGRADE_COMMAND_TIMEOUT_SECONDS == (
        live_test._duration_seconds(live_test.HELM_WAIT_TIMEOUT) + live_test.HELM_UPGRADE_COMMAND_GRACE_SECONDS
    )
    assert live_test.PORT_FORWARD_READY_TIMEOUT_SECONDS == 30
    assert live_test.PLATFORM_API_REQUEST_TIMEOUT_SECONDS == 60.0


def test_authentik_kubernetes_platform_client_uses_runtime_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    live_test = _load_authentik_k8s_live_module()

    class FakeHttpClient:
        def __init__(self, *, verify: str) -> None:
            self.verify = verify

    class FakeNemoClient:
        def __init__(
            self,
            *,
            base_url: str,
            auth: str,
            timeout: float,
            http_client: FakeHttpClient,
            owns_http_client: bool,
        ) -> None:
            self.base_url = base_url
            self.auth = auth
            self.timeout = timeout
            self.http_client = http_client
            self.owns_http_client = owns_http_client

    monkeypatch.setattr(live_test, "HttpClient", FakeHttpClient)
    monkeypatch.setattr(live_test, "NemoClient", FakeNemoClient)

    runtime = object.__new__(live_test.KubernetesAuthIdpRuntime)
    runtime.gateway_base_url = "https://gateway.example"
    runtime.ca_bundle = Path("/tmp/nhx-ca.crt")

    client = runtime._client_for_token("access-token")

    assert isinstance(client, FakeNemoClient)
    assert client.base_url == "https://gateway.example"
    assert client.auth == "access-token"
    assert client.timeout == live_test.PLATFORM_API_REQUEST_TIMEOUT_SECONDS
    assert client.http_client.verify == "/tmp/nhx-ca.crt"
    assert client.owns_http_client is True


def test_authentik_kubernetes_helm_command_timeout_tracks_wait_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NHX_AUTHENTIK_K8S_HELM_WAIT_TIMEOUT", "1h5m30s")

    live_test = _load_authentik_k8s_live_module()

    assert live_test.HELM_WAIT_TIMEOUT == "1h5m30s"
    assert live_test.HELM_UPGRADE_COMMAND_TIMEOUT_SECONDS == 4230


@pytest.mark.parametrize(
    ("value", "expected_seconds"),
    [
        ("20m", 1200),
        ("1h30m", 5400),
        ("900", 900),
    ],
)
def test_authentik_kubernetes_duration_seconds_accepts_helm_durations(
    value: str,
    expected_seconds: int,
) -> None:
    live_test = _load_authentik_k8s_live_module()

    assert live_test._duration_seconds(value) == expected_seconds


def test_authentik_kubernetes_duration_seconds_rejects_invalid_duration() -> None:
    live_test = _load_authentik_k8s_live_module()

    with pytest.raises(ValueError, match="invalid duration: 20min"):
        live_test._duration_seconds("20min")


def test_authentik_kubernetes_invalid_wait_timeout_names_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NHX_AUTHENTIK_K8S_HELM_WAIT_TIMEOUT", "20min")

    with pytest.raises(RuntimeError, match="NHX_AUTHENTIK_K8S_HELM_WAIT_TIMEOUT"):
        _load_authentik_k8s_live_module()


def test_authentik_kubernetes_contract_tests_get_runtime_timeout() -> None:
    auth_idp_conftest = Path("tests/auth_idp/conftest.py").read_text(encoding="utf-8")

    assert 'case.backend == "kubernetes"' in auth_idp_conftest
    assert "pytest.mark.timeout(PYTEST_TIMEOUT_SECONDS)" in auth_idp_conftest


def test_authentik_kubernetes_reuse_context_validates_runtime() -> None:
    live_test = _load_authentik_k8s_live_module()

    assert live_test._reuse_context("kind", "ci") == "kind-ci"
    assert live_test._reuse_context("k3d", "ci") == "k3d-ci"
    with pytest.raises(ValueError, match="unsupported NHX_AUTHENTIK_K8S_RUNTIME='minikube'; expected kind or k3d"):
        live_test._reuse_context("minikube", "ci")


def test_authentik_kubernetes_reuse_or_create_uses_existing_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    live_test = _load_authentik_k8s_live_module()
    existing = live_test.Cluster(name="ci", runtime="kind", context="kind-ci")

    monkeypatch.setattr(live_test, "_existing_cluster", lambda runtime, name: existing)
    monkeypatch.setattr(
        live_test,
        "_create_cluster",
        lambda runtime, name: pytest.fail("reuse should not create an existing cluster"),
    )

    assert live_test._reuse_or_create_cluster("kind", "ci") == existing


def test_authentik_kubernetes_reuse_or_create_creates_missing_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    live_test = _load_authentik_k8s_live_module()
    created = live_test.Cluster(name="ci", runtime="kind", context="kind-ci")

    monkeypatch.setattr(live_test, "_existing_cluster", lambda runtime, name: None)
    monkeypatch.setattr(live_test, "_create_cluster", lambda runtime, name: created)

    assert live_test._reuse_or_create_cluster("kind", "ci") == created


def test_authentik_kubernetes_kind_create_uses_isolated_kubeconfig(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    live_test = _load_authentik_k8s_live_module()
    kubeconfig = tmp_path / "kind-kubeconfig.yaml"
    commands: list[list[str]] = []

    monkeypatch.setattr(live_test, "_temporary_kubeconfig_path", lambda cluster_name: kubeconfig)
    monkeypatch.setattr(live_test, "_require_tool", lambda name: None)

    def record_command(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(live_test, "_run", record_command)

    cluster = live_test._create_cluster("kind", "ci")

    assert cluster == live_test.Cluster(
        name="ci",
        runtime="kind",
        context="kind-ci",
        kubeconfig=kubeconfig,
        cleanup_kubeconfig=True,
    )
    assert commands == [
        [
            "kind",
            "create",
            "cluster",
            "--name",
            "ci",
            "--kubeconfig",
            str(kubeconfig),
            "--wait",
            live_test.KIND_CREATE_WAIT_TIMEOUT,
        ]
    ]


def test_authentik_kubernetes_k3d_create_does_not_update_default_kubeconfig(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    live_test = _load_authentik_k8s_live_module()
    kubeconfig = tmp_path / "k3d-kubeconfig.yaml"
    commands: list[list[str]] = []

    monkeypatch.setattr(live_test, "_temporary_kubeconfig_path", lambda cluster_name: kubeconfig)
    monkeypatch.setattr(live_test, "_require_tool", lambda name: None)

    def record_command(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(args)
        if args == ["k3d", "kubeconfig", "get", "ci"]:
            return subprocess.CompletedProcess(args, 0, stdout="apiVersion: v1\n", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(live_test, "_run", record_command)

    cluster = live_test._create_cluster("k3d", "ci")

    assert cluster == live_test.Cluster(
        name="ci",
        runtime="k3d",
        context="k3d-ci",
        kubeconfig=kubeconfig,
        cleanup_kubeconfig=True,
    )
    assert commands[0] == [
        "k3d",
        "cluster",
        "create",
        "ci",
        "--wait",
        "--agents",
        "0",
        "--k3s-arg",
        "--disable=traefik@server:0",
        "--kubeconfig-update-default=false",
    ]
    assert commands[1] == ["k3d", "kubeconfig", "get", "ci"]
    assert kubeconfig.read_text(encoding="utf-8") == "apiVersion: v1\n"


def test_authentik_kubernetes_commands_accept_isolated_kubeconfig() -> None:
    live_test = _load_authentik_k8s_live_module()
    kubeconfig = Path("/tmp/nhx-authentik-kubeconfig.yaml")

    assert live_test._kubectl_command("kind-ci", ["get", "pods"], kubeconfig) == [
        "kubectl",
        "--kubeconfig",
        str(kubeconfig),
        "--context",
        "kind-ci",
        "get",
        "pods",
    ]
    assert live_test._helm_upgrade_args("kind-ci", kubeconfig)[:5] == [
        "helm",
        "--kubeconfig",
        str(kubeconfig),
        "--kube-context",
        "kind-ci",
    ]


def test_authentik_kubernetes_port_forward_times_out_without_readiness(monkeypatch: pytest.MonkeyPatch) -> None:
    live_test = _load_authentik_k8s_live_module()

    class FakeProcess:
        returncode = None

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            return None

        def wait(self, timeout: int | None = None) -> None:
            return None

        def kill(self) -> None:
            return None

    monotonic_values = iter([0.0, 0.0, 31.0])
    monkeypatch.setattr(live_test, "_free_port", lambda: 19001)
    monkeypatch.setattr(live_test, "Popen", lambda *args, **kwargs: FakeProcess())
    monkeypatch.setattr(live_test, "monotonic", lambda: next(monotonic_values))
    monkeypatch.setattr(live_test, "pause", lambda seconds: None)
    requested_urls = []

    def fake_get(url: str, **_kwargs: object):
        requested_urls.append(url)
        raise live_test.httpx.ConnectError("not ready")

    monkeypatch.setattr(live_test, "http_get", fake_get)

    with pytest.raises(TimeoutError, match="timed out waiting for port-forward readiness"):
        live_test._start_port_forward_service("kind-ci", "nemo-helix-envoy", Path("ca.crt"))

    assert requested_urls == ["https://127.0.0.1:19001/health/gateway/ready"]


def test_authentik_kubernetes_port_forward_reports_process_log(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    live_test = _load_authentik_k8s_live_module()
    monkeypatch.setenv("NHX_AUTHENTIK_K8S_LOG_DIR", str(tmp_path))
    monkeypatch.setattr(live_test, "_free_port", lambda: 19001)

    class FakeProcess:
        returncode = 1

        def poll(self) -> int:
            return self.returncode

        def terminate(self) -> None:
            return None

        def wait(self, timeout: int | None = None) -> int:
            return self.returncode

        def kill(self) -> None:
            return None

    def fake_popen(*_args: object, **kwargs: object) -> FakeProcess:
        stdout = kwargs["stdout"]
        getattr(stdout, "write")("error: unable to listen on any of the requested ports: address already in use\n")
        getattr(stdout, "flush")()
        return FakeProcess()

    monkeypatch.setattr(live_test, "Popen", fake_popen)

    with pytest.raises(AssertionError, match="address already in use"):
        live_test._start_port_forward_service("kind-ci", "nemo-helix-envoy", Path("ca.crt"))

    log_file = tmp_path / "port-forward-nemo-helix-envoy.log"
    assert "kubectl --context kind-ci -n nemo-authentik port-forward" in log_file.read_text(encoding="utf-8")


def test_authentik_kubernetes_port_forward_waits_after_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    live_test = _load_authentik_k8s_live_module()
    events: list[object] = []

    class FakeProcess:
        returncode = None

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            events.append("terminate")

        def wait(self, timeout: int | None = None) -> int:
            events.append(("wait", timeout))
            if timeout is not None:
                raise live_test.subprocess.TimeoutExpired(cmd="kubectl", timeout=timeout)
            self.returncode = -9
            return self.returncode

        def kill(self) -> None:
            events.append("kill")

    monotonic_values = iter([0.0, 0.0, 31.0])
    monkeypatch.setattr(live_test, "_free_port", lambda: 19001)
    monkeypatch.setattr(live_test, "Popen", lambda *args, **kwargs: FakeProcess())
    monkeypatch.setattr(live_test, "monotonic", lambda: next(monotonic_values))
    monkeypatch.setattr(live_test, "pause", lambda seconds: None)
    monkeypatch.setattr(
        live_test,
        "http_get",
        lambda *args, **kwargs: (_ for _ in ()).throw(live_test.httpx.ConnectError("not ready")),
    )

    with pytest.raises(TimeoutError, match="timed out waiting for port-forward readiness"):
        live_test._start_port_forward_service("kind-ci", "nemo-helix-envoy", Path("ca.crt"))

    assert events == [
        "terminate",
        ("wait", live_test.PORT_FORWARD_TERMINATE_TIMEOUT_SECONDS),
        "kill",
        ("wait", None),
    ]


def test_authentik_kubernetes_diagnostics_records_pod_discovery_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    live_test = _load_authentik_k8s_live_module()
    monkeypatch.setenv("NHX_AUTHENTIK_K8S_LOG_DIR", str(tmp_path))
    monkeypatch.setattr(live_test, "_write_diagnostic_process", lambda *args, **kwargs: None)

    def raise_timeout(args: list[str], **kwargs: object) -> None:
        raise live_test.subprocess.TimeoutExpired(
            cmd=args,
            timeout=kwargs["timeout"],
            output="partial pod list\n",
            stderr="kubectl timed out\n",
        )

    monkeypatch.setattr(live_test, "run_process", raise_timeout)

    log_dir = live_test._collect_kubernetes_diagnostics("kind-ci", "ci")

    assert log_dir == tmp_path / "k8s-authentik-ci"
    pod_discovery = log_dir / "get-pods-for-logs.txt"
    assert pod_discovery.read_text(encoding="utf-8") == "\n".join(
        (
            "command: kubectl --context kind-ci -n nemo-authentik get pods -o "
            "jsonpath={range .items[*]}{.metadata.name}{'\\n'}{end}",
            "timeout: 60",
            "stdout:",
            "partial pod list\n",
            "stderr:",
            "kubectl timed out\n",
        )
    )
    assert not list(log_dir.glob("logs-*.txt"))


def test_authentik_kubernetes_cleanup_deletes_cluster_when_diagnostics_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_test = _load_authentik_k8s_live_module()
    runtime = live_test.KubernetesAuthIdpRuntime.__new__(live_test.KubernetesAuthIdpRuntime)
    runtime.cluster = live_test.Cluster(name="ci", runtime="kind", context="kind-ci")
    runtime._port_forward_process = None
    runtime._ca_temp_file = None
    runtime._previous_client_ssl_cert_file = os.environ.get(live_test.NHX_CLIENT_SSL_CERT_FILE_ENVVAR)
    runtime._diagnostics_collected = False
    runtime._reuse_cluster = False
    runtime._keep_cluster = False
    deleted: list[tuple[str, str]] = []

    def raise_diagnostics(context: str, cluster_name: str, kubeconfig: Path | None = None) -> Path:
        raise RuntimeError(f"diagnostics failed for {context}/{cluster_name}")

    def delete_cluster(runtime_name: str, cluster_name: str, kubeconfig: Path | None = None) -> None:
        deleted.append((runtime_name, cluster_name))

    monkeypatch.setattr(live_test, "_collect_kubernetes_diagnostics", raise_diagnostics)
    monkeypatch.setattr(live_test, "_delete_cluster", delete_cluster)

    runtime.cleanup()

    assert deleted == [("kind", "ci")]
    assert runtime.cluster is None
    assert runtime._diagnostics_collected is True


def test_authentik_kubernetes_startup_preserves_original_error_when_diagnostics_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_test = _load_authentik_k8s_live_module()
    runtime = live_test.KubernetesAuthIdpRuntime.__new__(live_test.KubernetesAuthIdpRuntime)
    runtime.cluster = None
    runtime.ca_bundle = None
    runtime._port_forward_process = None
    runtime._ca_temp_file = None
    runtime._previous_client_ssl_cert_file = os.environ.get(live_test.NHX_CLIENT_SSL_CERT_FILE_ENVVAR)
    runtime._diagnostics_collected = False
    runtime._reuse_cluster = False
    runtime._keep_cluster = False
    diagnostics_calls: list[tuple[str, str]] = []
    deleted: list[tuple[str, str]] = []

    def raise_startup_error(runtime_name: str, cluster_name: str, image: str) -> None:
        raise RuntimeError(f"startup failed for {runtime_name}/{cluster_name}/{image}")

    def raise_diagnostics(context: str, cluster_name: str, kubeconfig: Path | None = None) -> Path:
        diagnostics_calls.append((context, cluster_name))
        raise RuntimeError(f"diagnostics failed for {context}/{cluster_name}")

    def delete_cluster(runtime_name: str, cluster_name: str, kubeconfig: Path | None = None) -> None:
        deleted.append((runtime_name, cluster_name))

    monkeypatch.setenv("NHX_AUTHENTIK_K8S_RUNTIME", "kind")
    monkeypatch.setenv("NHX_AUTHENTIK_K8S_CLUSTER_NAME", "ci")
    monkeypatch.delenv("NHX_AUTHENTIK_K8S_REUSE_CLUSTER", raising=False)
    monkeypatch.delenv("NHX_AUTHENTIK_K8S_KEEP_CLUSTER", raising=False)
    monkeypatch.setattr(
        live_test,
        "_create_cluster",
        lambda runtime_name, cluster_name: live_test.Cluster(
            name=cluster_name,
            runtime=runtime_name,
            context="kind-ci",
            kubeconfig=Path("isolated-kubeconfig.yaml"),
            cleanup_kubeconfig=True,
        ),
    )
    monkeypatch.setattr(live_test, "_platform_image", lambda: "nhx:test")
    monkeypatch.setattr(live_test, "_load_platform_image", raise_startup_error)
    monkeypatch.setattr(live_test, "_collect_kubernetes_diagnostics", raise_diagnostics)
    monkeypatch.setattr(live_test, "_delete_cluster", delete_cluster)

    with pytest.raises(RuntimeError, match="startup failed"):
        runtime._start()

    assert diagnostics_calls == [("kind-ci", "ci")]
    assert deleted == [("kind", "ci")]
    assert runtime.cluster is None
    assert runtime._diagnostics_collected is True


@pytest.mark.auth_idp_k8s
def test_authentik_umbrella_values_configure_nemo_envoy_as_the_only_edge_proxy() -> None:
    values = _load_yaml(HELM_DIR / "values.yaml")
    helpers_template = (HELM_DIR / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
    nemo_values = values["nemo-helix"]
    envoy = nemo_values["envoyProxy"]
    envoy_config = _load_rendered_authentik_envoy_config()
    http_manager = envoy_config["static_resources"]["listeners"][0]["filter_chains"][0]["filters"][0]["typed_config"]
    routes = http_manager["route_config"]["virtual_hosts"][0]["routes"]
    clusters = envoy_config["static_resources"]["clusters"]
    forwarded_proto_header = [
        {
            "header": {"key": "x-forwarded-proto", "value": "https"},
            "append_action": "OVERWRITE_IF_EXISTS_OR_ADD",
        }
    ]
    assert envoy["configOverride"] == '{{ include "nemo-helix-authentik.envoyConfig" . }}'
    assert envoy["timeouts"]["upstreamIdle"] == "4s"
    nemo_cluster = next(cluster for cluster in clusters if cluster["name"] == "nemo")
    http_options = nemo_cluster["typed_extension_protocol_options"][
        "envoy.extensions.upstreams.http.v3.HttpProtocolOptions"
    ]
    assert http_options["common_http_protocol_options"] == {"idle_timeout": "4s"}
    assert http_options["explicit_http_config"] == {"http_protocol_options": {}}
    gateway_ready_route = next(route for route in routes if route["match"] == {"path": "/health/gateway/ready"})
    health_route = next(route for route in routes if route["match"] == {"prefix": "/health/"})
    assert routes.index(gateway_ready_route) < routes.index(health_route)
    assert gateway_ready_route["direct_response"] == {
        "status": 503,
        "body": {"inline_string": '{"status":"not_ready"}'},
    }
    for match in (
        {"prefix": "/.well-known/nemo-helix/"},
        {"prefix": "/apis/"},
        {"prefix": "/health/"},
        {"path": "/status"},
        {"prefix": "/studio/"},
    ):
        route = next(
            route for route in routes if route.get("route", {}).get("cluster") == "nemo" and route["match"] == match
        )
        assert route["request_headers_to_add"] == forwarded_proto_header
    lua_filter = next(
        filter_config
        for filter_config in http_manager["http_filters"]
        if filter_config["name"] == "envoy.filters.http.lua"
    )
    lua_code = lua_filter["typed_config"]["inline_code"]
    assert 'headers:get(":path") ~= "/health/gateway/ready"' in lua_code
    assert 'gateway_ready_http_call(request_handle, "nemo", "nemo-helix-api", "/health/ready")' in lua_code
    assert (
        'gateway_ready_http_call(request_handle, "authentik", "authentik-server", '
        '"/application/o/nemo/.well-known/openid-configuration")'
    ) in lua_code
    assert 'headers:remove("x-nhx-authorized")' in lua_code
    assert 'headers:remove("x-nhx-scopes")' in lua_code
    for header in SEALED_EXTERNAL_PRINCIPAL_HEADERS:
        assert f'headers:remove("{header}")' in lua_code

    assert "claim_to_headers" not in yaml.safe_dump(http_manager)
    assert all(
        filter_config["name"] != "envoy.filters.http.jwt_authn" for filter_config in http_manager["http_filters"]
    )

    ext_authz_filter = next(
        filter_config
        for filter_config in http_manager["http_filters"]
        if filter_config["name"] == "envoy.filters.http.ext_authz"
    )
    ext_authz = ext_authz_filter["typed_config"]
    assert ext_authz["transport_api_version"] == "V3"
    assert ext_authz["failure_mode_allow"] is False
    assert ext_authz["http_service"]["path_prefix"] == "/apis/auth/ext-authz"
    assert ext_authz["http_service"]["server_uri"] == {
        "uri": "http://nemo-helix-api:8080",
        "cluster": "nemo",
        "timeout": "5s",
    }
    allowed_headers = ext_authz["http_service"]["authorization_response"]["allowed_upstream_headers"]["patterns"]
    assert AUTH_CALLOUT_RESPONSE_PRINCIPAL_HEADERS.issubset(_exact_header_patterns(allowed_headers))
    assert "authorization" in _exact_header_patterns(allowed_headers)
    authorization_request = ext_authz["http_service"]["authorization_request"]
    assert {"cookie", "x-source"}.issubset(_exact_header_patterns(authorization_request["allowed_headers"]["patterns"]))
    assert "headers_to_add" not in authorization_request

    protected_api_route = next(route for route in routes if route["match"] == {"prefix": "/apis/"})
    assert "typed_per_filter_config" not in protected_api_route
    # The chart's route timeout, not Envoy's 15 s default, which would cut long and streamed API requests.
    assert protected_api_route["route"]["timeout"] == "0s"

    public_broker_route = next(route for route in routes if "safe_regex" in route["match"])
    assert public_broker_route["match"]["safe_regex"]["regex"] == (
        "^/apis/auth/v2/(login(/callback)?|authorize(/[^/]+)?|token|logout|session)$"
    )
    assert public_broker_route["typed_per_filter_config"]["envoy.filters.http.ext_authz"] == {
        "@type": "type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute",
        "disabled": True,
    }
    public_authenticate_route = next(route for route in routes if route["match"] == {"path": "/apis/auth/authenticate"})
    assert public_authenticate_route["typed_per_filter_config"]["envoy.filters.http.ext_authz"] == {
        "@type": "type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute",
        "disabled": True,
    }
    public_ext_authz_route = next(route for route in routes if route["match"] == {"prefix": "/apis/auth/ext-authz"})
    assert public_ext_authz_route["direct_response"] == {"status": 404}
    assert "route" not in public_ext_authz_route
    assert public_ext_authz_route["typed_per_filter_config"]["envoy.filters.http.ext_authz"] == {
        "@type": "type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute",
        "disabled": True,
    }
    assert routes.index(public_broker_route) < routes.index(protected_api_route)
    assert routes.index(public_ext_authz_route) < routes.index(protected_api_route)

    platform_config = nemo_values["platformConfig"].get("platform", {})
    assert platform_config["base_url"] == ENVOY_SERVICE_URL_TEMPLATE
    assert "auth" not in platform_config.get("service_discovery", {})
    token_signing = nemo_values["platformConfig"]["auth"]["token_signing"]
    assert token_signing == {
        "issuer": f"{ENVOY_SERVICE_URL_TEMPLATE}/apis/auth",
        "key_id": "nemo-helix-signing",
        "private_key_file": "/etc/nhx/workload-token/private-key.pem",
    }
    assert nemo_values["platformConfig"]["auth"]["access_keys"] == {"enabled": False}
    oidc = nemo_values["platformConfig"]["auth"]["oidc"]
    public_client = oidc["public_client"]
    confidential_client = oidc["confidential_client"]
    workload = oidc["workload"]
    assert oidc["issuer"] == f"{AUTHENTIK_SERVICE_URL_TEMPLATE}/application/o/nemo-user/"
    assert oidc["additional_issuers"][0] == f"{AUTHENTIK_SERVICE_URL_TEMPLATE}/application/o/nemo/"
    assert oidc["additional_issuers"][1] == f"{AUTHENTIK_SERVICE_URL_TEMPLATE}/application/o/nemo-cli/"
    assert oidc["additional_issuers"][2] == f"{PUBLIC_GATEWAY_URL_TEMPLATE}/application/o/nemo-user/"
    assert oidc["additional_issuers"][3] == f"{PUBLIC_GATEWAY_URL_TEMPLATE}/application/o/nemo-cli/"
    assert oidc["additional_issuers"][4] == f"{PUBLIC_GATEWAY_URL_TEMPLATE}/application/o/nemo/"
    assert oidc["additional_issuers"][5] == f"{ENVOY_SERVICE_URL_TEMPLATE}/application/o/nemo-user/"
    assert public_client["client_id"] == "nemo-helix-cli"
    assert public_client["server_side_sessions"] is False
    assert public_client["authorization_endpoint"] == f"{PUBLIC_GATEWAY_URL_TEMPLATE}/application/o/authorize/"
    assert public_client["token_endpoint"] == f"{PUBLIC_GATEWAY_URL_TEMPLATE}/application/o/token/"
    assert public_client["device_authorization_endpoint"] == f"{PUBLIC_GATEWAY_URL_TEMPLATE}/application/o/device/"
    assert confidential_client["client_id"] == "nemo-helix-user"
    assert confidential_client["authorization_endpoint"] == f"{PUBLIC_GATEWAY_URL_TEMPLATE}/application/o/authorize/"
    assert confidential_client["token_endpoint"] == f"{ENVOY_SERVICE_URL_TEMPLATE}/application/o/token/"
    assert confidential_client["client_secret_env_var"] == "NHX_OIDC_CLIENT_SECRET"
    assert oidc["server_sessions"] == {"encryption_key_env_var": "NHX_AUTH_SESSION_ENCRYPTION_KEY"}
    assert workload["subject_jwks_uri"] == f"{AUTHENTIK_SERVICE_URL_TEMPLATE}/application/o/nemo-workload/jwks/"
    assert workload["subject_issuers"] == [
        f"{AUTHENTIK_SERVICE_URL_TEMPLATE}/application/o/nemo-workload/",
        f"{ENVOY_SERVICE_URL_TEMPLATE}/application/o/nemo-workload/",
        f"{PUBLIC_GATEWAY_URL_TEMPLATE}/application/o/nemo-workload/",
    ]
    assert "workload_token_issuer" not in oidc
    assert "workload_token_key_id" not in oidc
    assert "workload_token_private_key_file" not in oidc
    assert nemo_values["authentikPublicGateway"] == {
        "scheme": "https",
        "host": "127.0.0.1",
        "port": 18081,
    }
    assert "nemo-helix.authentikPublicGateway.host is required" in helpers_template
    assert "nemo-helix.authentikPublicGateway.port is required" in helpers_template
    assert 'default "127.0.0.1"' not in helpers_template
    assert "default 18081" not in helpers_template
    assert nemo_values["authentikEnvoy"] == {"serviceName": "authentik-server", "servicePort": 80}
    assert nemo_values["envoyProxy"]["serviceNamespace"] == ""
    assert values["integration"]["nemoHelix"]["envoyServiceName"] == "nemo-helix-envoy"
    assert nemo_values["rbac"]["volcanoEnabled"] is False
    assert nemo_values["api"]["startupProbe"] == {"failureThreshold": 80}
    assert nemo_values["core"]["controller"]["startupProbe"] == {"failureThreshold": 80}
    assert nemo_values["platformConfig"]["models"]["controller"]["backends"] == {
        "deployments_plugin": {"enabled": True},
    }


_PEM = "-----BEGIN CERTIFICATE-----\n{}\n-----END CERTIFICATE-----\n"


def test_kubernetes_job_trust_bundle_uses_the_one_run_sh_prepared(tmp_path) -> None:
    from tests.auth_idp import runtime_kubernetes as live_test

    (tmp_path / "ca.crt").write_text(_PEM.format("gateway"), encoding="utf-8")
    (tmp_path / "ca-bundle.crt").write_text(_PEM.format("prepared"), encoding="utf-8")

    assert live_test._job_trust_bundle(tmp_path) == tmp_path / "ca-bundle.crt"


def test_kubernetes_job_trust_bundle_is_built_when_the_tls_dir_has_none(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A TLS directory prepared without run.sh has no bundle; the secret still needs one.
    from tests.auth_idp import runtime_kubernetes as live_test

    tls_dir = tmp_path / "tls"
    tls_dir.mkdir()
    (tls_dir / "ca.crt").write_text(_PEM.format("gateway"), encoding="utf-8")
    public = tmp_path / "public.pem"
    public.write_text(_PEM.format("public"), encoding="utf-8")
    monkeypatch.setenv(live_test.PUBLIC_CA_BUNDLE_ENV, str(public))

    bundle = live_test._job_trust_bundle(tls_dir).read_text(encoding="utf-8")

    assert bundle == _PEM.format("public") + _PEM.format("gateway")
    assert not (tls_dir / "ca-bundle.crt").exists()


def test_kubernetes_job_trust_bundle_refuses_a_public_bundle_without_certificates(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.auth_idp import runtime_kubernetes as live_test

    (tmp_path / "ca.crt").write_text(_PEM.format("gateway"), encoding="utf-8")
    not_pem = tmp_path / "hosts"
    not_pem.write_text("127.0.0.1 localhost\n", encoding="utf-8")
    monkeypatch.setenv(live_test.PUBLIC_CA_BUNDLE_ENV, str(not_pem))

    with pytest.raises(RuntimeError, match="no PEM certificates"):
        live_test._job_trust_bundle(tmp_path)


def test_kubernetes_job_trust_bundle_names_the_override_when_no_public_bundle_exists(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.auth_idp import runtime_kubernetes as live_test

    (tmp_path / "ca.crt").write_text(_PEM.format("gateway"), encoding="utf-8")
    monkeypatch.delenv(live_test.PUBLIC_CA_BUNDLE_ENV, raising=False)
    monkeypatch.setattr(live_test, "_PUBLIC_CA_BUNDLE_CANDIDATES", ())
    monkeypatch.setattr(live_test, "certifi_bundle_path", lambda: str(tmp_path / "missing.pem"))

    with pytest.raises(RuntimeError, match=live_test.PUBLIC_CA_BUNDLE_ENV):
        live_test._job_trust_bundle(tmp_path)


def test_kubernetes_deployment_workload_runtime_config_targets_in_cluster_envoy(tmp_path) -> None:
    from tests.auth_idp import runtime_kubernetes as live_test

    ca_bundle = tmp_path / "ca.crt"
    ca_bundle.write_text("test-ca-bundle\n", encoding="utf-8")
    runtime = live_test.KubernetesAuthIdpRuntime.__new__(live_test.KubernetesAuthIdpRuntime)
    runtime.ca_bundle = ca_bundle

    config = runtime.deployment_workload_runtime_config()

    assert config.env == (
        {
            "name": "NHX_BASE_URL",
            "value": f"https://nemo-helix-envoy.{live_test.NAMESPACE}.svc.cluster.local:8080",
        },
        {"name": "NHX_CLIENT_SSL_CERT_FILE", "value": "/etc/nhx/workload-token-ca/ca.crt"},
        {"name": "SSL_CERT_FILE", "value": "/etc/nhx/workload-token-ca/ca.crt"},
        {"name": "REQUESTS_CA_BUNDLE", "value": "/etc/nhx/workload-token-ca/ca.crt"},
    )
    assert config.config_files == (
        {
            "path": "/etc/nhx/workload-token-ca/ca.crt",
            "content": "test-ca-bundle\n",
            "mode": 0o644,
        },
    )


def test_nemo_helix_chart_does_not_use_volcano_disable_config() -> None:
    values_template = Path("k8s/helm/values.yaml").read_text(encoding="utf-8")

    assert "enable_default_volcano_executor" not in values_template


def test_authentik_umbrella_values_mount_workload_token_signing_key_as_file() -> None:
    values = _load_yaml(HELM_DIR / "values.yaml")
    signing_key = values["workloadTokenSigningKey"]
    nemo_values = values["nemo-helix"]
    token_signing = nemo_values["platformConfig"]["auth"]["token_signing"]

    assert signing_key["secretName"] == "nemo-workload-token-signing-key"
    assert signing_key["key"] == "private-key.pem"
    assert signing_key["mountPath"] == "/etc/nhx/workload-token"
    assert "privateKeyPem" not in signing_key
    assert token_signing["private_key_file"] == "/etc/nhx/workload-token/private-key.pem"
    assert nemo_values["api"]["env"]["NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE"] == (
        "/etc/nhx/workload-token/private-key.pem"
    )

    assert nemo_values["api"]["env"]["SSL_CERT_FILE"] == "/etc/nhx/workload-token-ca/ca-bundle.crt"
    assert nemo_values["api"]["extraVolumes"] == [
        {
            "name": "workload-token-signing-key",
            "secret": {"secretName": "nemo-workload-token-signing-key"},
        },
        {
            "name": "workload-token-tls-ca",
            "secret": {
                "secretName": "nemo-helix-envoy-tls",
                "items": [{"key": "ca-bundle.crt", "path": "ca-bundle.crt"}],
            },
        },
    ]
    assert nemo_values["api"]["extraVolumeMounts"] == [
        {
            "name": "workload-token-signing-key",
            "mountPath": "/etc/nhx/workload-token",
            "readOnly": True,
        },
        {
            "name": "workload-token-tls-ca",
            "mountPath": "/etc/nhx/workload-token-ca",
            "readOnly": True,
        },
    ]


def test_authentik_umbrella_chart_does_not_locally_template_subchart_workloads() -> None:
    template_names = {path.name for path in (HELM_DIR / "templates").glob("*.yaml")}

    forbidden = {
        "authentik-deployment.yaml",
        "authentik-server-deployment.yaml",
        "authentik-worker-deployment.yaml",
        "postgres-deployment.yaml",
        "postgres-statefulset.yaml",
        "redis-deployment.yaml",
        "nemo-deployment.yaml",
        "nemo-service.yaml",
        "gateway-configmap.yaml",
        "gateway-deployment.yaml",
        "gateway-service.yaml",
    }
    assert template_names.isdisjoint(forbidden)


def test_authentik_umbrella_chart_uses_single_canonical_authentik_blueprint() -> None:
    packaged = (HELM_DIR / "files" / "blueprints" / "nemo.yaml").read_text(encoding="utf-8")
    configmap_template = (HELM_DIR / "templates" / "blueprint-configmap.yaml").read_text(encoding="utf-8")

    assert not (AUTHENTIK_DIR / "blueprints" / "nemo.yaml").exists()
    assert "grant_types:" in packaged
    assert "- password" in packaged
    assert "- urn:ietf:params:oauth:grant-type:device_code" in packaged
    assert 'blueprints.goauthentik.io/instantiate: "true"' in packaged
    assert "url: !Env NHX_OIDC_LOGIN_REDIRECT_URI" in packaged
    assert "https://127.0.0.1:18080/apis/auth/v2/login/callback" not in packaged
    assert "https://nemo-helix-envoy:8080/apis/auth/v2/login/callback" not in packaged
    assert '.Files.Get "files/blueprints/nemo.yaml"' in configmap_template

    values = _load_yaml(HELM_DIR / "values.yaml")
    assert values["blueprintApplyJob"]["enabled"] is True
    assert values["blueprintApplyJob"]["image"]["tag"] == "2026.5.4"


def test_authentik_umbrella_chart_applies_blueprint_with_waitable_helm_hook() -> None:
    template = (HELM_DIR / "templates" / "blueprint-apply-job.yaml").read_text(encoding="utf-8")

    assert "kind: Job" in template
    assert '"helm.sh/hook": post-install,post-upgrade' in template
    assert '"helm.sh/hook-delete-policy": before-hook-creation,hook-succeeded' in template
    assert "- ak" in template
    assert "- apply_blueprint" in template
    assert "- /blueprints/mounted/cm-authentik-nemo-blueprint/nemo.yaml" in template
    assert "- name: NHX_OIDC_LOGIN_REDIRECT_URI" in template
    assert 'include "nemo-helix-authentik.publicGatewayUrl"' in template
    assert "authentik-nemo-blueprint" in template
    assert "automountServiceAccountToken: false" in template
    assert "nhx.nvidia.com/blueprint-checksum" not in template


@pytest.mark.auth_idp_k8s
def test_authentik_chart_leaves_workload_rbac_to_helix() -> None:
    assert not (HELM_DIR / "templates" / "tokenreview-rbac.yaml").exists()


def test_authentik_kubernetes_runner_uses_helm_not_kustomize() -> None:
    run_sh = (AUTHENTIK_DIR / "run.sh").read_text(encoding="utf-8")
    live_test_path = Path("tests/auth_idp/k8s/test_authentik_kubernetes_live.py")
    live_test = live_test_path.read_text(encoding="utf-8")
    ci_workflow = Path(".github/workflows/e2e.yaml").read_text(encoding="utf-8")

    assert "NHX_AUTHENTIK_K8S_HELM_RELEASE" in run_sh
    assert 'K8S_RUNTIME="${NHX_AUTHENTIK_K8S_RUNTIME:-kind}"' in run_sh
    assert "tests/auth_idp/contracts" in run_sh
    assert "--auth-idp-context" in run_sh
    assert "deployment_context.py" in run_sh
    assert "--run-e2e" in run_sh
    assert "uv run --frozen --group auth-idp-e2e pytest tests/auth_idp/static -v" in ci_workflow
    assert 'uv run --frozen pytest tests/auth_idp -v -m "auth_idp and not auth_idp_runtime"' not in ci_workflow
    assert "--runtime RUNTIME" in run_sh
    assert "validate_k8s_runtime" in run_sh
    assert "--reuse" in run_sh
    assert "--cluster-name" not in run_sh
    assert "--reuse-cluster" not in run_sh
    assert "--keep-cluster" not in run_sh
    assert "--skip-image-load" in run_sh
    expected_skip_image_load_line = (
        "NHX_AUTHENTIK_K8S_SKIP_IMAGE_LOAD: "
        "${{ needs.build-api-images.outputs.publish_images == 'true' && '1' || '0' }}"
    )
    assert expected_skip_image_load_line in ci_workflow
    assert "namespace: nemo-authentik" in ci_workflow
    assert "NHX_AUTHENTIK_K8S_NAMESPACE: ${{ matrix.namespace }}" in ci_workflow
    assert "kube-namespace: ${{ env.AUTH_IDP_K8S_NAMESPACE }}" in ci_workflow
    assert "NHX_AUTHENTIK_K8S_IMAGE_PULL_SECRET: ghcr-pull" in ci_workflow
    assert "NHX_AUTHENTIK_K8S_NGC_EXISTING_SECRET: ngc-api" in ci_workflow
    assert 'K8S_IMAGE_PULL_SECRET="${NHX_AUTHENTIK_K8S_IMAGE_PULL_SECRET:-}"' in run_sh
    assert 'args+=(--set-string "nemo-helix.imagePullSecrets[0].name=${K8S_IMAGE_PULL_SECRET}")' in run_sh
    assert 'DEFAULT_K8S_GATEWAY_PORT="18082"' in run_sh
    assert 'K8S_GATEWAY_PORT="${NHX_AUTHENTIK_K8S_GATEWAY_PORT:-}"' in run_sh
    assert "choose_free_tcp_port" not in run_sh
    assert 'port-forward svc/nemo-helix-envoy "${K8S_GATEWAY_PORT}:8080"' in run_sh
    assert '"nemo-helix.authentikPublicGateway.port=${K8S_GATEWAY_PORT}"' in run_sh
    assert '"nemo-helix.platformConfig.auth.access_keys.enabled=true"' in run_sh
    assert "helm repo add nvidia https://helm.ngc.nvidia.com/nvidia --force-update" in run_sh
    assert "helm repo add authentik https://charts.goauthentik.io --force-update" in run_sh
    assert 'args+=(--set-string "nemo-helix.existingSecret=${K8S_NGC_EXISTING_SECRET}")' in run_sh
    assert "authentik-server authentik-worker nemo-helix-api nemo-helix-core-controller nemo-helix-envoy" in run_sh
    assert "--timeout" in run_sh
    assert "NHX_AUTHENTIK_K8S_KUSTOMIZATION" not in run_sh
    assert "auth_idp_k8s" in live_test
    assert "nhx.nvidia.com/blueprint-checksum" not in (HELM_DIR / "values.yaml").read_text(encoding="utf-8")


def test_authentik_kubernetes_runner_builds_when_only_image_tag_env_is_set() -> None:
    output = _run_authentik_script(
        "test",
        "k8s",
        "--dry-run",
        env={
            "IMAGE_REGISTRY": "registry.example.test/nemo",
            "BAKE_TAG": "tag-from-env",
            "NHX_AUTHENTIK_K8S_REUSE_CLUSTER": "0",
            "NHX_AUTHENTIK_K8S_SKIP_IMAGE_LOAD": "0",
        },
    )

    assert "Building auth-idp test image for" in output
    assert "make docker-load DOCKER_TARGET=nhx-api-docker" in output
    assert "Using prebuilt auth-idp Kubernetes test image" not in output


def test_authentik_compose_runner_reuse_uses_stable_project_and_port() -> None:
    output = _run_authentik_script("test", "compose", "--dry-run", "--reuse")

    assert "workload-token-private-key.pem" in output
    assert "COMPOSE_PROJECT_NAME=authentik-e2e-reuse" in output
    assert "AUTHENTIK_GATEWAY_PORT=18080" in output
    assert "--auth-idp-context" in output
    assert "report-auth-idp-authentik-compose.xml" in output


def test_authentik_compose_up_starts_reusable_stack_without_pytest() -> None:
    output = _run_authentik_script("up", "compose", "--dry-run")

    assert "COMPOSE_PROJECT_NAME=authentik-e2e-reuse" in output
    assert "AUTHENTIK_GATEWAY_PORT=18080" in output
    assert "docker compose up -d" in output
    assert "https://127.0.0.1:18080/health/gateway/ready" in output
    assert "uv run --frozen nemo config set --context authentik-compose" in output
    assert "--certificate-authority" in output
    assert "write lifecycle state" in output
    assert "uv run --frozen pytest" not in output
    assert "--auth-idp-runtime authentik-compose" not in output


def test_authentik_compose_up_key_derives_managed_instance_names() -> None:
    output = _run_authentik_script(
        "up",
        "compose",
        "--key",
        "dev",
        "--dry-run",
        env={"NHX_AUTHENTIK_COMPOSE_GATEWAY_PORT": "19083"},
    )

    assert "COMPOSE_PROJECT_NAME=authentik-e2e-dev" in output
    assert "AUTHENTIK_GATEWAY_PORT=19083" in output
    assert "AUTHENTIK_GATEWAY_TLS_VOLUME=authentik-e2e-dev-gateway-tls" in output
    assert "AUTHENTIK_WORKLOAD_NETWORK_NAME=authentik-e2e-dev-workload" in output
    assert "uv run --frozen nemo config set --context authentik-compose-dev" in output
    assert "write lifecycle state" in output
    assert "run.sh down compose --key dev" in output


def test_authentik_compose_test_action_runs_host_contracts() -> None:
    output = _run_authentik_script("test", "compose", "--dry-run")

    assert "playwright install chromium" in output
    assert "NHX_AUTH_IDP_BROWSER_ARTIFACTS_DIR=" in output
    assert "--group auth-idp-e2e pytest" in output
    assert "tests/auth_idp/contracts" in output
    assert "--auth-idp-context" in output
    assert "deployment_context.py" in output
    assert "report-auth-idp-authentik-compose.xml" in output


def test_authentik_runner_rejects_removed_bare_compose_and_k8s_aliases() -> None:
    for target in ("compose", "k8s"):
        completed = subprocess.run(
            [str(AUTHENTIK_DIR / "run.sh"), target, "--dry-run"],
            text=True,
            capture_output=True,
            check=False,
            timeout=AUTHENTIK_SCRIPT_TIMEOUT_SECONDS,
        )

        assert completed.returncode == 2
        assert f"unknown argument: {target}" in completed.stderr


def test_authentik_ci_workflow_uses_explicit_test_actions() -> None:
    workflow = _load_yaml(Path(".github/workflows/e2e.yaml"))
    matrix_include = workflow["jobs"]["python-auth-idp-e2e-test"]["strategy"]["matrix"]["include"]

    commands_by_runtime = {
        entry["runtime"]: entry["command"] for entry in matrix_include if entry.get("provider") == "authentik"
    }

    assert commands_by_runtime == {
        "authentik-compose": "test compose --gateway-port 18080",
        "authentik-kubernetes": "test k8s --runtime kind --gateway-port 18082",
    }


def test_authentik_ci_workflow_does_not_carry_separate_k3d_runner() -> None:
    workflow = _load_yaml(Path(".github/workflows/e2e.yaml"))

    assert "python-auth-idp-k3d-e2e-test" not in workflow["jobs"]


def test_authentik_compose_rejects_an_occupied_port_with_mismatched_state(tmp_path: Path) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        state_file = tmp_path / "compose-authentik-e2e-reuse.json"
        state_file.write_text(
            '{"compose_gateway_port": "' + str(port) + '", "gateway_url": "https://127.0.0.1:1"}\n',
            encoding="utf-8",
        )
        completed = subprocess.run(
            [
                str(AUTHENTIK_DIR / "run.sh"),
                "up",
                "compose",
                "--gateway-port",
                str(port),
                "--image",
                "example.invalid/nhx-api:test",
            ],
            text=True,
            capture_output=True,
            check=False,
            env={**os.environ, "NEMO_AUTHENTIK_STATE_DIR": str(tmp_path)},
            timeout=AUTHENTIK_SCRIPT_TIMEOUT_SECONDS,
        )

    output = completed.stdout + completed.stderr
    assert completed.returncode != 0
    assert f"Gateway port {port} is already occupied" in output
    assert "choose another --gateway-port or stop the owning process" in output


def test_authentik_prepare_rotates_gateway_certificate_with_wrong_identity(tmp_path: Path) -> None:
    if shutil.which("openssl") is None:
        pytest.skip("openssl is required to exercise gateway TLS identity rotation")
    tls_dir = tmp_path / "gateway-tls"
    tls_dir.mkdir()
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(tls_dir / "tls.key"),
            "-out",
            str(tls_dir / "tls.crt"),
            "-days",
            "1",
            "-subj",
            "/CN=wrong-host",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=AUTHENTIK_SCRIPT_TIMEOUT_SECONDS,
    )

    output = _run_authentik_script(
        "prepare-local",
        env={"AUTHENTIK_GATEWAY_TLS_DIR": str(tls_dir)},
    )
    certificate = subprocess.run(
        ["openssl", "x509", "-in", str(tls_dir / "tls.crt"), "-noout", "-text"],
        check=True,
        capture_output=True,
        text=True,
        timeout=AUTHENTIK_SCRIPT_TIMEOUT_SECONDS,
    ).stdout

    assert "Generated gateway TLS certificate" in output
    assert "DNS:localhost" in certificate
    assert "DNS:nemo-gateway" in certificate
    assert "IP Address:127.0.0.1" in certificate


def test_authentik_kubernetes_runner_reuse_uses_stable_cluster() -> None:
    output = _run_authentik_script("test", "k8s", "--dry-run", "--reuse")

    assert "kind create cluster --name nhx-authentik-reuse" in output
    assert _gateway_port_from_script_output(output) == "18082"
    assert "--auth-idp-context" in output
    assert "kind load docker-image my-registry/nhx-api:local" in output


def test_authentik_kubernetes_test_action_uses_stable_gateway_port_by_default() -> None:
    env = os.environ.copy()
    env.pop("NHX_AUTHENTIK_K8S_GATEWAY_PORT", None)
    completed = subprocess.run(
        [str(AUTHENTIK_DIR / "run.sh"), "test", "k8s", "--dry-run"],
        text=True,
        capture_output=True,
        check=False,
        env=env,
        timeout=AUTHENTIK_SCRIPT_TIMEOUT_SECONDS,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert _gateway_port_from_script_output(completed.stdout) == "18082"


def test_authentik_kubernetes_test_action_uses_k3d_compatible_fresh_cluster_name() -> None:
    output = _run_authentik_script("test", "k8s", "--dry-run", "--runtime", "k3d")
    match = re.search(r"\bk3d cluster create ([a-z0-9-]+)\b", output)

    assert match is not None, output
    assert match.group(1).startswith("nhx-ak-e2e-")
    assert len(match.group(1)) <= 32


def test_authentik_kubernetes_test_action_honors_explicit_gateway_port() -> None:
    output = _run_authentik_script(
        "test",
        "k8s",
        "--dry-run",
        env={"NHX_AUTHENTIK_K8S_GATEWAY_PORT": "19082"},
    )

    assert "port-forward svc/nemo-helix-envoy 19082:8080" in output
    assert "uv run --frozen nemo config set" in output
    assert "nemo-helix.authentikPublicGateway.port=19082" in output


def test_authentik_kubernetes_up_starts_reusable_stack_without_pytest() -> None:
    output = _run_authentik_script("up", "k8s", "--dry-run", "--skip-image-load")
    gateway_port = _gateway_port_from_script_output(output)

    assert "kind create cluster --name nhx-authentik-reuse" in output
    assert "kind export kubeconfig --name nhx-authentik-reuse" not in output
    assert "kubectl config use-context kind-nhx-authentik-reuse" not in output
    assert "helm --kubeconfig" in output
    assert "upgrade --install authentik-demo" in output
    assert "--timeout 20m" in output
    assert f"nemo-helix.authentikPublicGateway.port={gateway_port}" in output
    assert f"port-forward svc/nemo-helix-envoy {gateway_port}:8080" in output
    assert f"https://127.0.0.1:{gateway_port}/health/gateway/ready" in output
    assert "Kubeconfig: " in output
    assert "Use it with: KUBECONFIG=" in output
    assert "kubectl -n nemo-authentik get pods" in output
    assert "uv run --frozen nemo config set --context authentik-k8s" in output
    assert "--certificate-authority" in output
    assert "write lifecycle state" in output
    assert "uv run --frozen pytest" not in output
    assert "--auth-idp-runtime authentik-kubernetes" not in output


def test_authentik_kubernetes_up_key_derives_managed_instance_names() -> None:
    output = _run_authentik_script(
        "up",
        "k8s",
        "--key",
        "dev",
        "--dry-run",
        "--skip-image-load",
        env={"NHX_AUTHENTIK_K8S_GATEWAY_PORT": "19084"},
    )

    assert "kind create cluster --name nhx-authentik-dev" in output
    assert "kubectl config use-context kind-nhx-authentik-dev" not in output
    assert "nemo-helix.authentikPublicGateway.port=19084" in output
    assert "port-forward svc/nemo-helix-envoy 19084:8080" in output
    assert "uv run --frozen nemo config set --context authentik-k8s-dev" in output
    assert "write lifecycle state" in output
    assert "run.sh down k8s --key dev" in output


def test_authentik_kubernetes_up_does_not_update_default_k3d_kubeconfig_by_default() -> None:
    output = _run_authentik_script("up", "k8s", "--dry-run", "--runtime", "k3d", "--skip-image-load")

    default_kubeconfig_merge = (
        "k3d kubeconfig merge nhx-authentik-reuse --kubeconfig-merge-default --kubeconfig-switch-context"
    )
    assert default_kubeconfig_merge not in output
    assert "kubectl config use-context k3d-nhx-authentik-reuse" not in output


def test_authentik_kubernetes_up_export_kubeconfig_updates_default_kind_kubeconfig() -> None:
    output = _run_authentik_script(
        "up",
        "k8s",
        "--dry-run",
        "--skip-image-load",
        "--export-kubeconfig",
    )

    assert "kind export kubeconfig --name nhx-authentik-reuse" in output
    assert "kubectl config use-context kind-nhx-authentik-reuse" in output


def test_authentik_kubernetes_up_export_kubeconfig_updates_default_k3d_kubeconfig() -> None:
    output = _run_authentik_script(
        "up",
        "k8s",
        "--dry-run",
        "--runtime",
        "k3d",
        "--skip-image-load",
        "--export-kubeconfig",
    )

    assert "k3d kubeconfig merge nhx-authentik-reuse --kubeconfig-merge-default --kubeconfig-switch-context" in output
    assert "kubectl config use-context k3d-nhx-authentik-reuse" in output


def test_authentik_kubernetes_test_action_runs_host_contracts() -> None:
    output = _run_authentik_script("test", "k8s", "--dry-run")

    assert "--timeout 20m" in output
    assert "playwright install chromium" in output
    assert "NHX_AUTH_IDP_BROWSER_ARTIFACTS_DIR=" in output
    assert "--group auth-idp-e2e pytest" in output
    assert "tests/auth_idp/contracts" in output
    assert "--auth-idp-context" in output


def test_authentik_kubernetes_test_action_collects_pod_logs_before_deleting_the_cluster() -> None:
    output = _run_authentik_script(
        "test",
        "k8s",
        "--dry-run",
        env={"NHX_AUTHENTIK_K8S_RUNTIME": "kind", "NHX_AUTHENTIK_K8S_KEEP_CLUSTER": "0"},
    )

    collect = output.find("logs --all-containers --prefix --timestamps")
    delete = output.find("kind delete cluster")
    assert collect != -1, output
    assert delete != -1, output
    assert collect < delete


def test_authentik_down_cleans_reused_compose_and_kubernetes_resources(tmp_path: Path) -> None:
    output = _run_authentik_script("down", "--dry-run", env={"NEMO_AUTHENTIK_STATE_DIR": str(tmp_path)})

    assert "docker compose down -v --remove-orphans" in output
    assert "COMPOSE_PROJECT_NAME=authentik-e2e-reuse" in output
    assert "AUTHENTIK_GATEWAY_PORT=18080" in output
    assert "AUTHENTIK_GATEWAY_TLS_VOLUME=authentik-e2e-18080-gateway-tls" in output
    assert "AUTHENTIK_WORKLOAD_NETWORK_NAME=authentik-e2e-18080-workload" in output
    assert "port-forward.pid" in output
    assert "kind delete cluster --name nhx-authentik-reuse" in output
    assert "nemo config delete-context authentik-compose --prune-orphans" in output
    assert "nemo config delete-context authentik-k8s --prune-orphans" in output


def test_authentik_down_compose_only_cleans_compose_resources(tmp_path: Path) -> None:
    output = _run_authentik_script("down", "compose", "--dry-run", env={"NEMO_AUTHENTIK_STATE_DIR": str(tmp_path)})

    assert "docker compose down -v --remove-orphans" in output
    assert "nemo config delete-context authentik-compose --prune-orphans" in output
    assert "kind delete cluster" not in output
    assert "port-forward.pid" not in output
    assert "authentik-k8s" not in output


def test_authentik_down_k8s_only_cleans_kubernetes_resources(tmp_path: Path) -> None:
    output = _run_authentik_script("down", "k8s", "--dry-run", env={"NEMO_AUTHENTIK_STATE_DIR": str(tmp_path)})

    assert "kind delete cluster --name nhx-authentik-reuse" in output
    assert "port-forward.pid" in output
    assert "nemo config delete-context authentik-k8s --prune-orphans" in output
    assert "docker compose down" not in output
    assert "authentik-compose" not in output


def test_authentik_kubernetes_port_forward_pid_reuse_checks_process_command() -> None:
    run_sh = (AUTHENTIK_DIR / "run.sh").read_text(encoding="utf-8")

    assert "k8s_port_forward_pid_is_running" in run_sh
    assert 'local expected_port="${2:-}"' in run_sh
    assert 'ps -p "${pid}" -o args=' in run_sh
    assert '[[ "${args}" == *"kubectl"* ]]' in run_sh
    assert '[[ "${args}" == *"port-forward"* ]]' in run_sh
    assert '[[ "${args}" == *"svc/nemo-helix-envoy"* ]]' in run_sh
    assert '[[ " ${args} " == *" ${expected_port}:8080 "* ]]' in run_sh
    assert 'k8s_port_forward_pid_is_running "${pid}" "${K8S_GATEWAY_PORT}"' in run_sh
    assert "k8s_port_forward_namespace_file_for_cluster" in run_sh
    assert 'expected_namespace="$(<"${namespace_file}")"' in run_sh
    assert 'rm -f "${pid_file}" "${namespace_file}"' in run_sh


def test_authentik_runner_runtime_failures_use_fail_without_usage() -> None:
    run_sh = (AUTHENTIK_DIR / "run.sh").read_text(encoding="utf-8")

    assert "fail() {" in run_sh
    assert 'fail "openssl is required to generate the gateway TLS certificate"' in run_sh
    assert 'fail "openssl is required to generate the workload token signing key"' in run_sh
    assert 'fail "missing Authentik blueprint: ${source}"' in run_sh
    assert 'fail "curl is required to wait for ${url}"' in run_sh
    assert 'fail "secret nemo-helix-envoy-tls in ${HELM_NAMESPACE} has no ca.crt entry"' in run_sh
    assert 'fail "failed to decode Kubernetes gateway CA bundle"' in run_sh
    assert 'fail "existing Kubernetes gateway port-forward did not become ready"' in run_sh
    assert 'fail "new Kubernetes gateway port-forward did not become ready"' in run_sh
    assert 'die "curl is required to wait for ${url}"' not in run_sh
    assert 'die "new Kubernetes gateway port-forward did not become ready"' not in run_sh


def test_authentik_kubernetes_ca_bundle_requires_secret_entry() -> None:
    run_sh = (AUTHENTIK_DIR / "run.sh").read_text(encoding="utf-8")

    assert "has no ca.crt entry" in run_sh


def test_authentik_kubernetes_port_forward_reports_log_on_readiness_failure() -> None:
    run_sh = (AUTHENTIK_DIR / "run.sh").read_text(encoding="utf-8")

    assert "show_k8s_port_forward_log_tail" in run_sh
    assert 'tail -n 40 "${log_file}"' in run_sh
    assert 'stop_k8s_port_forward_for_cluster "${cluster_name}"' in run_sh
    assert "new Kubernetes gateway port-forward did not become ready" in run_sh


def test_authentik_down_key_cleans_derived_compose_and_kubernetes_contexts(tmp_path: Path) -> None:
    output = _run_authentik_script("down", "--key", "dev", "--dry-run", env={"NEMO_AUTHENTIK_STATE_DIR": str(tmp_path)})

    assert "COMPOSE_PROJECT_NAME=authentik-e2e-dev" in output
    assert "AUTHENTIK_GATEWAY_TLS_VOLUME=authentik-e2e-dev-gateway-tls" in output
    assert "AUTHENTIK_WORKLOAD_NETWORK_NAME=authentik-e2e-dev-workload" in output
    assert "AUTHENTIK_WORKLOAD_IDENTITY_PASSWORD=<redacted> docker compose down" not in output
    assert "kind delete cluster --name nhx-authentik-dev" in output
    assert "nemo config delete-context authentik-compose-dev --prune-orphans" in output
    assert "nemo config delete-context authentik-k8s-dev --prune-orphans" in output


def test_authentik_key_rejects_names_that_are_not_kubernetes_safe() -> None:
    completed = subprocess.run(
        [str(AUTHENTIK_DIR / "run.sh"), "up", "compose", "--key", "Dev_1", "--dry-run"],
        text=True,
        capture_output=True,
        check=False,
        timeout=AUTHENTIK_SCRIPT_TIMEOUT_SECONDS,
    )

    assert completed.returncode == 2
    assert "--key must use 1-32 lowercase letters" in completed.stderr


def test_authentik_down_accepts_kubernetes_runtime_for_reuse_cleanup(tmp_path: Path) -> None:
    output = _run_authentik_script(
        "down", "--dry-run", "--runtime", "k3d", env={"NEMO_AUTHENTIK_STATE_DIR": str(tmp_path)}
    )

    assert "k3d cluster delete nhx-authentik-reuse" in output


def test_authentik_kubernetes_runner_skips_build_only_for_explicit_image() -> None:
    output = _run_authentik_script("test", "k8s", "--dry-run", "--image", "registry.example.test/nhx-api:prebuilt")

    assert "Using prebuilt auth-idp Kubernetes image: registry.example.test/nhx-api:prebuilt" in output
    assert "make docker-load DOCKER_TARGET=nhx-api-docker" not in output


def test_authentik_kubernetes_runtime_uses_provisioned_signing_key_file() -> None:
    run_sh = (AUTHENTIK_DIR / "run.sh").read_text(encoding="utf-8")
    runtime_impl = Path("tests/auth_idp/runtime_kubernetes.py").read_text(encoding="utf-8")

    assert "ensure_workload_token_private_key" in run_sh
    assert "k8s_prepare_secrets" in run_sh
    assert 'k8s_reconcile_secret "${context}" "${kubeconfig}" nemo-workload-token-signing-key' in run_sh
    assert "WORKLOAD_TOKEN_PRIVATE_KEY_FILE_ENV" in runtime_impl
    assert "_prepare_precreated_secrets" in runtime_impl
    assert '"--set-file"' not in runtime_impl
    assert "workloadTokenSigningKey.privateKeyPem=" not in runtime_impl
    assert not (HELM_DIR / "templates" / "workload-token-signing-key-secret.yaml").exists()


def test_authentik_kubernetes_live_test_uses_workload_client_audience_for_subject_token() -> None:
    runtime_impl = Path("tests/auth_idp/runtime_kubernetes.py").read_text(encoding="utf-8")
    runtime_tree = ast.parse(runtime_impl)

    assert any(
        isinstance(node, ast.List)
        and any(
            isinstance(argument_node, ast.Constant)
            and argument_node.value == "--audience"
            and isinstance(value_node, ast.Name)
            and value_node.id == "WORKLOAD_CLIENT_ID"
            for argument_node, value_node in zip(node.elts, node.elts[1:])
        )
        for node in ast.walk(runtime_tree)
    )
    assert '"audience": WORKLOAD_AUDIENCE,' in runtime_impl


def test_authentik_runners_capture_ci_and_local_diagnostics() -> None:
    run_sh = (AUTHENTIK_DIR / "run.sh").read_text(encoding="utf-8")

    assert "diagnostics_dir()" in run_sh
    assert "prepare_diagnostics_dir()" in run_sh
    assert "write_diagnostics_metadata()" in run_sh
    assert '>"${output}/run-metadata.txt"' in run_sh
    assert 'tee "${diagnostics}/pytest.log"' in run_sh
    assert '--junitxml="${junit_xml}"' in run_sh
    assert "logs --no-color" in run_sh
    assert '>"${diagnostics}/compose.log"' in run_sh
    assert "Auth-idp Compose diagnostics:" in run_sh
    assert "Auth-idp Kubernetes diagnostics:" in run_sh

    assert 'cp "$(k8s_port_forward_log_file_for_cluster' in run_sh
    assert "Kubernetes diagnostics:" in run_sh


def test_authentik_compose_mounts_gateway_ca_without_test_runner_overlay() -> None:
    compose_path = AUTHENTIK_DIR / "compose" / "docker-compose.yml"
    compose = compose_path.read_text(encoding="utf-8")
    compose_config = yaml.safe_load(compose)
    services = compose_config["services"]
    nemo_environment = services["nemo"]["environment"]

    assert nemo_environment["SSL_CERT_FILE"] == "/etc/nhx/gateway-tls/ca-bundle.crt"
    assert nemo_environment["REQUESTS_CA_BUNDLE"] == "/etc/nhx/gateway-tls/ca-bundle.crt"
    assert "gateway-tls:/etc/nhx/gateway-tls:ro" in services["nemo"]["volumes"]
    assert "auth-idp-e2e" not in services


def test_authentik_compose_e2e_config_uses_global_docker_workload_identity_switch_only() -> None:
    from tests.auth_idp.authentik_live import AUTHENTIK_DOCKER_E2E_CONFIG

    config_overlay = AUTHENTIK_DOCKER_E2E_CONFIG.mark.args[2]
    workload_executor = next(
        executor
        for executor in config_overlay["jobs"]["executors"]
        if executor["backend"] == "docker" and executor["provider"] == "cpu" and executor["profile"] == "workload"
    )

    assert "workload_identity" not in workload_executor["config"]
    # The volume holds the gateway key and the platform's CA files; job code must not change them.
    assert workload_executor["config"]["storage"]["additional_volume_mounts"][0]["read_only"] is True


def test_authentik_compose_e2e_config_sets_deployments_workload_network() -> None:
    from tests.auth_idp.authentik_live import AUTHENTIK_DOCKER_E2E_CONFIG

    config_overlay = AUTHENTIK_DOCKER_E2E_CONFIG.mark.args[3]
    deployment_executor = config_overlay["deployments"]["executors"][0]

    assert config_overlay["deployments"]["default_executor"] == "auth-idp-docker"
    assert deployment_executor == {
        "name": "auth-idp-docker",
        "backend": "docker",
        "config": {
            "pull_images": False,
            "network": "authentik-e2e-${gateway_port}-workload",
            "endpoint_mode": "network",
            "docker_timeout": 600,
            "oneshot_observe_timeout_seconds": 30,
            "additional_volume_mounts": [
                {
                    "volume_name": "authentik-e2e-${gateway_port}-gateway-tls",
                    "mount_path": "/etc/nhx/gateway-tls",
                    "read_only": True,
                }
            ],
        },
    }


def test_authentik_umbrella_values_configure_workload_token_tls() -> None:
    values = _load_yaml(HELM_DIR / "values.yaml")
    tls_values = values["workloadTokenTls"]
    nemo_values = values["nemo-helix"]

    assert tls_values["secretName"] == "nemo-helix-envoy-tls"
    assert tls_values["mountPath"] == "/etc/nhx/workload-token-tls"
    assert tls_values["caBundleFile"] == "/etc/nhx/workload-token-ca/ca.crt"
    assert tls_values["trustBundleFile"] == "/etc/nhx/workload-token-ca/ca-bundle.crt"
    assert "create" not in tls_values
    assert "durationDays" not in tls_values
    assert "dnsNames" not in tls_values
    assert "ipAddresses" not in tls_values
    assert not (HELM_DIR / "templates" / "workload-token-tls.yaml").exists()
    assert nemo_values["envoyProxy"]["extraVolumes"] == [
        {"name": "tmp", "emptyDir": {}},
        {"name": "workload-token-tls", "secret": {"secretName": "nemo-helix-envoy-tls"}},
    ]
    assert nemo_values["envoyProxy"]["extraVolumeMounts"] == [
        {"name": "tmp", "mountPath": "/tmp"},
        {"name": "workload-token-tls", "mountPath": "/etc/nhx/workload-token-tls", "readOnly": True},
    ]
    controller = nemo_values["core"]["controller"]
    assert controller["env"] == {"NHX_CLIENT_SSL_CERT_FILE": "/etc/nhx/workload-token-ca/ca.crt"}
    assert "NHX_PLATFORM_URL" not in controller["env"]
    assert "NHX_AUTH_URL" not in controller["env"]
    assert controller["extraVolumes"] == [
        {
            "name": "workload-token-signing-key",
            "secret": {"secretName": "nemo-workload-token-signing-key"},
        },
        {
            "name": "workload-token-tls-ca",
            "secret": {
                "secretName": "nemo-helix-envoy-tls",
                "items": [{"key": "ca.crt", "path": "ca.crt"}],
            },
        },
    ]
    assert controller["extraVolumeMounts"] == [
        {
            "name": "workload-token-signing-key",
            "mountPath": "/etc/nhx/workload-token",
            "readOnly": True,
        },
        {
            "name": "workload-token-tls-ca",
            "mountPath": "/etc/nhx/workload-token-ca",
            "readOnly": True,
        },
    ]

    seed_job = nemo_values["platformSeedJob"]
    assert seed_job["extraEnv"] == [{"name": "NHX_CLIENT_SSL_CERT_FILE", "value": "/etc/nhx/workload-token-ca/ca.crt"}]
    assert seed_job["extraVolumes"] == controller["extraVolumes"]
    assert seed_job["extraVolumeMounts"] == controller["extraVolumeMounts"]
    assert nemo_values["platformConfig"]["jobs"]["executor_defaults"]["kubernetes_job"]["env"] == {
        "NHX_CLIENT_SSL_CERT_FILE": "/etc/nhx/workload-token-ca/ca.crt",
        "SSL_CERT_FILE": "/etc/nhx/workload-token-ca/ca-bundle.crt",
        "REQUESTS_CA_BUNDLE": "/etc/nhx/workload-token-ca/ca-bundle.crt",
    }
    assert "service_discovery" not in nemo_values["platformConfig"]["jobs"]["executor_defaults"]["kubernetes_job"]
    assert nemo_values["platformConfig"]["jobs"]["executor_defaults"]["kubernetes_job"]["storage"] == {
        "additional_volumes": [
            {
                "name": "workload-token-tls-ca",
                "secret": {
                    "secret_name": "nemo-helix-envoy-tls",
                    "items": [
                        {"key": "ca.crt", "path": "ca.crt"},
                        {"key": "ca-bundle.crt", "path": "ca-bundle.crt"},
                    ],
                },
            }
        ],
        "additional_volume_mounts": [
            {
                "name": "workload-token-tls-ca",
                "mount_path": "/etc/nhx/workload-token-ca",
                "read_only": True,
            }
        ],
    }
    workload_executor = next(
        executor
        for executor in nemo_values["platformConfig"]["jobs"]["executors"]
        if executor["provider"] == "cpu" and executor["profile"] == "workload"
    )
    workload_config = workload_executor["config"]
    assert workload_config["launcher_image"] == '{{ include "nhx-core.image" . }}'
    assert "default_task_image" not in workload_config
    assert "service_discovery" not in workload_config
    assert workload_config["env"] == {
        "NHX_CLIENT_SSL_CERT_FILE": "/etc/nhx/workload-token-ca/ca.crt",
        "SSL_CERT_FILE": "/etc/nhx/workload-token-ca/ca-bundle.crt",
        "REQUESTS_CA_BUNDLE": "/etc/nhx/workload-token-ca/ca-bundle.crt",
    }
    # executor_defaults don't apply to cpu/workload, so its storage sets the core PVC beside the CA volume.
    expected_storage = {
        "pvc_name": '{{ include "nhx-core.persistentVolumeClaim" . }}',
        "volume_permissions_image": "{{ .Values.core.storage.volumePermissionsImage }}",
        **nemo_values["platformConfig"]["jobs"]["executor_defaults"]["kubernetes_job"]["storage"],
    }
    assert workload_config["storage"] == expected_storage
    assert not any(
        executor["provider"] == "gpu_distributed" and executor["profile"] == "default"
        for executor in nemo_values["platformConfig"]["jobs"]["executors"]
    )


def test_nemo_helix_seed_hook_uses_platform_base_url() -> None:
    template = Path("k8s/helm/templates/platform-seed-job.yaml").read_text(encoding="utf-8")

    assert "- name: NHX_BASE_URL" in template
    assert 'include "nemo-helix.platformBaseUrl"' in template


def test_nemo_helix_controller_uses_platform_base_url_for_embedded_pdp() -> None:
    template = Path("k8s/helm/templates/core/controller-deployment.yaml").read_text(encoding="utf-8")

    assert "- name: NHX_BASE_URL" in template
    assert "- name: NHX_AUTH_POLICY_DECISION_POINT_BASE_URL" in template
    assert (
        "name: NHX_AUTH_POLICY_DECISION_POINT_BASE_URL\n"
        '              value: {{ include "nemo-helix.platformBaseUrl" . | quote }}'
    ) in template


def test_authentik_helm_demo_does_not_inject_legacy_workload_token_envs() -> None:
    template_files = sorted(path for path in (HELM_DIR / "templates").rglob("*") if path.is_file())
    text_files = [
        HELM_DIR / "values.yaml",
        *template_files,
        AUTHENTIK_DIR / "run.sh",
    ]
    combined = "\n".join(path.read_text(encoding="utf-8") for path in text_files)

    assert "NEMO_WORKLOAD_TOKEN" not in combined
    assert "NEMO_WORKLOAD_TOKEN_FILE" not in combined
    assert WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR not in combined


def _deep_contains(outer: object, inner: object) -> bool:
    if isinstance(inner, dict):
        return isinstance(outer, dict) and all(k in outer and _deep_contains(outer[k], v) for k, v in inner.items())
    return outer == inner


def test_authentik_taskset_runs_overlay_extends_the_demo_and_the_kind_values() -> None:
    """The nightly's auth-on-exchange-true overlay repeats the demo's lists (Helm replaces lists) and the kind row's values."""
    overlay = yaml.safe_load(Path("e2e/k8s/values/authentik-taskset-runs.yaml").read_text())["nemo-helix"]
    demo = yaml.safe_load((HELM_DIR / "values.yaml").read_text())["nemo-helix"]

    # Only the nightly fixture grants its secret-provisioning identity platform admin.
    assert overlay["platformConfig"]["auth"]["admin_email"] == "nemo-setup"
    assert demo["platformConfig"]["auth"]["admin_email"] != "nemo-setup"
    assert overlay["api"]["services"] == [*demo["api"]["services"], "evals", "builder"]
    assert overlay["core"]["controller"]["controllers"] == [
        *demo["core"]["controller"]["controllers"],
        "evals-taskset-runs",
        "builder-settle",
    ]
    for kind_values in ("e2e/k8s/values/builder.yaml", "e2e/k8s/values/taskset-runs.yaml"):
        assert _deep_contains(overlay, yaml.safe_load(Path(kind_values).read_text())), kind_values


def test_taskset_user_token_requests_the_demo_api_scopes() -> None:
    manifest = _load_yaml(AUTHENTIK_DIR / "manifest.yaml")
    grant = manifest["token_acquisition"]["e2e_setup_password_grant"]
    helper = Path("e2e/k8s/scripts/authentik/user_token.sh").read_text()
    assert f'"scope": "{grant["scope"]}"' in helper


def test_nightly_taskset_run_matrix_covers_only_supported_auth_modes() -> None:
    workflow = _load_yaml(Path(".github/workflows/nightly-taskset-runs-e2e.yaml"))
    matrix = workflow["jobs"]["kind-taskset-runs-e2e"]["strategy"]["matrix"]
    # Plan picks the auth axis: both when the revision has the auth-row harness, as this one does.
    assert matrix["auth"] == "${{ fromJSON(needs.plan.outputs.auths) }}"
    (select_rows,) = [step for step in workflow["jobs"]["plan"]["steps"] if step.get("id") == "rows"]
    assert """auths='["off", "on"]'""" in select_rows["run"]
    rows = {
        (auth, exchange)
        for auth in ("off", "on")
        for exchange in matrix["workload_token_exchange"]
        if not any(
            {"auth": auth, "workload_token_exchange": exchange}.items() >= exclusion.items()
            for exclusion in matrix.get("exclude", [])
        )
    }

    assert rows == {("off", False), ("on", False), ("on", True)}


def test_authentik_kubernetes_runner_enables_network_policies_when_requested() -> None:
    output = _run_authentik_script(
        "test",
        "k8s",
        "--runtime",
        "kind",
        "--image",
        "ghcr.io/example/nhx-api:test",
        "--dry-run",
        env={
            "NHX_AUTHENTIK_K8S_ENABLE_NETWORK_POLICIES": "1",
            "NHX_AUTHENTIK_K8S_NAMESPACE": "custom-auth-ns",
        },
    )

    assert "e2e/k8s/values/authentik-network-policies.yaml" in output
    assert "nemo-helix.networkPolicies.tlsEndpoint.peers=" in output
    assert "custom-auth-ns" in output
    assert "--extra-capability network_policies" in output


def test_e2e_workflows_wire_calico_network_policies_for_authentik_kubernetes_flows() -> None:
    e2e_workflow = _load_yaml(Path(".github/workflows/e2e.yaml"))
    auth_idp_steps = e2e_workflow["jobs"]["python-auth-idp-e2e-test"]["steps"]
    (setup_kind_step,) = [step for step in auth_idp_steps if step.get("name") == "Setup Kind cluster"]
    assert (
        setup_kind_step["with"]["kind-enable-network-policies"]
        == "${{ matrix.provider == 'authentik' && 'true' || 'false' }}"
    )
    (run_auth_idp_step,) = [step for step in auth_idp_steps if str(step.get("name", "")).startswith("Run auth-idp ")]
    assert (
        run_auth_idp_step["env"]["NHX_AUTHENTIK_K8S_ENABLE_NETWORK_POLICIES"]
        == "${{ matrix.provider == 'authentik' && matrix.backend == 'kubernetes' && '1' || '0' }}"
    )

    nightly_workflow = _load_yaml(Path(".github/workflows/nightly-taskset-runs-e2e.yaml"))
    nightly_steps = nightly_workflow["jobs"]["kind-taskset-runs-e2e"]["steps"]
    (nightly_kind_step,) = [step for step in nightly_steps if step.get("name") == "Set up kind"]
    assert (
        nightly_kind_step["with"]["kind-enable-network-policies"]
        == "${{ matrix.workload_token_exchange && 'true' || 'false' }}"
    )

    overlay = yaml.safe_load(Path("e2e/k8s/values/authentik-taskset-runs.yaml").read_text())["nemo-helix"]
    assert overlay["sandboxClusterCapable"] is True
    assert overlay["networkPolicies"]["enabled"] is True
    assert overlay["networkPolicies"]["tlsEndpoint"]["peers"] == []
    assert "jobs" not in overlay["networkPolicies"]
    envoy_from = [
        peer for rule in overlay["networkPolicies"]["envoyProxy"]["extraIngress"] for peer in rule.get("from", [])
    ]
    assert not any("namespaceSelector" in peer for peer in envoy_from)
    setup_script = Path("e2e/k8s/scripts/authentik/setup_taskset_runs.sh").read_text()
    assert "nemo-helix.networkPolicies.tlsEndpoint.peers=${tls_peers_json}" in setup_script
    assert "nemo-helix.networkPolicies.envoyProxy.extraIngress[0].from[1]=${builder_ingress_peer_json}" in setup_script
