#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


set -xeo pipefail

HELM_FOLDER=${HELM_FOLDER:-k8s/helm}
HELM_RELEASE_NAME=${HELM_RELEASE_NAME:-nemo-helix}
HELM_ENVOY_IMAGE=${HELM_ENVOY_IMAGE:-docker.io/envoyproxy/envoy:v1.37.0}
OPENSHIFT_VERSION=${OPENSHIFT_VERSION:-4.1.0}

# Cache dir for kubeconform so schemas are downloaded once per run instead of per file
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="${CI_PROJECT_DIR:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
KUBECONFORM_CACHE="${KUBECONFORM_CACHE:-${PROJECT_ROOT}/.kubeconform-cache}"
mkdir -p "${KUBECONFORM_CACHE}"
lint_tmp=$(mktemp -d)
trap 'rm -rf "${lint_tmp}"' EXIT

validate_rendered_envoy_config() {
  if ! command -v docker >/dev/null 2>&1; then
    echo "Docker is unavailable; skipping Envoy config validation" >&2
    return
  fi

  docker pull "${HELM_ENVOY_IMAGE}"

  local envoy_config_map="${lint_tmp}/envoy-configmap.yaml"
  local envoy_config="${lint_tmp}/envoy.yaml"

  helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
    --set platformConfig.auth.enabled=true \
    --show-only templates/proxy/envoy-configmap.yaml \
    > "${envoy_config_map}"

  awk '
    $0 == "  envoy.yaml: |" { in_block = 1; next }
    in_block && /^  [^[:space:]][^:]*:/ { exit }
    in_block {
      if ($0 == "") {
        print ""
        next
      }
      if (substr($0, 1, 4) != "    ") {
        print "unexpected indentation while extracting envoy.yaml: " $0 > "/dev/stderr"
        exit 1
      }
      print substr($0, 5)
    }
  ' "${envoy_config_map}" > "${envoy_config}"
  test -s "${envoy_config}"

  docker run --rm \
    -v "${envoy_config}:/etc/envoy/envoy.yaml:ro" \
    "${HELM_ENVOY_IMAGE}" \
    --mode validate \
    -c /etc/envoy/envoy.yaml
}

# Fetch chart dependencies so subchart templates (e.g. postgresql) are available during lint/template
helm dependency update "${HELM_FOLDER}"

# Lint the Helm chart
helm lint --strict "${HELM_FOLDER}"

# PostgreSQL rendering cases use the same CI values files as schema validation.
# Secret lookup reuse is covered separately: offline renders cannot query a cluster.
reject_postgres_output() {
  if grep -Fq "$1" <<<"$2"; then
    echo "Unexpected PostgreSQL render content: $1" >&2
    exit 1
  fi
}
postgres_secret=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --show-only templates/postgres/postgres-secret.yaml)
grep -Eq '^  password: "[[:alnum:]]{32}"$' <<<"${postgres_secret}"
test "${postgres_secret}" != "$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --show-only templates/postgres/postgres-secret.yaml)"
postgres_upgrade_error=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --is-upgrade --set envFromSecret=test-api-env 2>&1) && {
  echo "PostgreSQL accepted missing upgrade credentials" >&2
  exit 1
}
grep -Fq "PostgreSQL Secret not found on upgrade" <<<"${postgres_upgrade_error}"

postgres_explicit=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  -f "${HELM_FOLDER}/ci/33-postgres-explicit-password.yaml" \
  --is-upgrade --set envFromSecret=test-api-env \
  --show-only templates/postgres/postgres-secret.yaml)
grep -Fq 'password: "postgres-render-test-password"' <<<"${postgres_explicit}"
postgres_existing=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  -f "${HELM_FOLDER}/ci/32-postgres-existing-secret.yaml" \
  --is-upgrade --set envFromSecret=test-api-env)
reject_postgres_output '# Source: nemo-helix/templates/postgres/postgres-secret.yaml' "${postgres_existing}"
test "$(grep -c 'name: custom-db' <<<"${postgres_existing}")" = 3
test "$(grep -c 'key: db-password' <<<"${postgres_existing}")" = 3

postgres_policy=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  -f "${HELM_FOLDER}/ci/32-postgres-existing-secret.yaml" \
  --show-only templates/networking/postgres-networkpolicy.yaml)
grep -Fq 'app.kubernetes.io/component: postgres' <<<"${postgres_policy}"
grep -Fq 'app.kubernetes.io/component: "legacy-api"' <<<"${postgres_policy}"
grep -Fq 'app.kubernetes.io/component: "legacy-controller"' <<<"${postgres_policy}"
# Ingress matches the pod port, even when the Service exposes 15432.
grep -Fq 'port: 5432' <<<"${postgres_policy}"
reject_postgres_output 'port: 15432' "${postgres_policy}"
reject_postgres_output 'namespaceSelector:' "${postgres_policy}"
test "$(grep -c "app.kubernetes.io/instance: ${HELM_RELEASE_NAME}" <<<"${postgres_policy}")" = 4
postgres_extra=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  -f "${HELM_FOLDER}/ci/33-postgres-explicit-password.yaml" \
  --show-only templates/networking/postgres-networkpolicy.yaml)
grep -Fq 'app: backup' <<<"${postgres_extra}"
reject_postgres_output 'app.kubernetes.io/component: "nhx-core-controller"' "${postgres_extra}"

for postgres_case in default disabled external; do
  postgres_args=()
  case "${postgres_case}" in
    disabled) postgres_args=(--set networkPolicies.enabled=true --set networkPolicies.postgresql.enabled=false) ;;
    external) postgres_args=(-f "${HELM_FOLDER}/ci/34-postgres-external.yaml") ;;
  esac
  postgres_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" "${postgres_args[@]}")
  reject_postgres_output '# Source: nemo-helix/templates/networking/postgres-networkpolicy.yaml' "${postgres_output}"
done

# LoRA API ingress stays limited to adapter-serving pods in the release namespace.
model_adapters_policy=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  -f "${HELM_FOLDER}/ci/37-api-model-adapters.yaml" \
  --show-only templates/networking/api-networkpolicy.yaml)
grep -Fq 'nhx.nvidia.com/managed-by: models-controller' <<<"${model_adapters_policy}"
grep -Fq 'nhx.nvidia.com/models-role: server' <<<"${model_adapters_policy}"
grep -Fq 'nhx.nvidia.com/lora-adapters: "true"' <<<"${model_adapters_policy}"
grep -Fq 'port: 9443' <<<"${model_adapters_policy}"
if grep -Fq 'namespaceSelector:' <<<"${model_adapters_policy}"; then
  echo "LoRA API ingress unexpectedly allows other namespaces" >&2
  exit 1
fi
model_adapters_disabled=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  -f "${HELM_FOLDER}/ci/37-api-model-adapters.yaml" \
  --set networkPolicies.api.modelAdapters.enabled=false \
  --show-only templates/networking/api-networkpolicy.yaml)
if grep -Fq 'ingress:' <<<"${model_adapters_disabled}"; then
  echo "API ingress remains allowed with every ingress source disabled" >&2
  exit 1
fi

validate_rendered_envoy_config

# StatefulSet volumeClaimTemplates are immutable, so chart metadata must not change them.
postgres_claim_tmp="${lint_tmp}/postgres-claim"
mkdir -p "${postgres_claim_tmp}"

for version in 1 2; do
  helm package "${HELM_FOLDER}" \
    --version "0.0.0-claim-test.${version}" \
    --app-version "claim-test-${version}" \
    --destination "${postgres_claim_tmp}" >/dev/null
  helm template "${HELM_RELEASE_NAME}" \
    "${postgres_claim_tmp}/nemo-helix-0.0.0-claim-test.${version}.tgz" \
    --show-only templates/postgres/postgres-statefulset.yaml \
    | sed -n '/^  volumeClaimTemplates:/,$p' > "${postgres_claim_tmp}/claim-${version}.yaml"
  test -s "${postgres_claim_tmp}/claim-${version}.yaml"

  helm template "${HELM_RELEASE_NAME}" \
    "${postgres_claim_tmp}/nemo-helix-0.0.0-claim-test.${version}.tgz" \
    -f "${HELM_FOLDER}/ci/25-postgres-claim-template-labels.yaml" \
    --show-only templates/postgres/postgres-statefulset.yaml \
    | sed -n '/^  volumeClaimTemplates:/,$p' > "${postgres_claim_tmp}/claim-custom-${version}.yaml"
  test -s "${postgres_claim_tmp}/claim-custom-${version}.yaml"
done

diff -u "${postgres_claim_tmp}/claim-1.yaml" "${postgres_claim_tmp}/claim-2.yaml"
diff -u "${postgres_claim_tmp}/claim-custom-1.yaml" "${postgres_claim_tmp}/claim-custom-2.yaml"

# Utilization-based autoscaling must reject missing CPU requests.
api_autoscaling_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --set api.autoscaling.enabled=true 2>&1) && {
  echo "API autoscaling accepted a missing CPU request" >&2
  exit 1
}
grep -Fq "api.resources.requests.cpu is required when API CPU autoscaling is enabled" \
  <<<"${api_autoscaling_output}"

envoy_autoscaling_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --set platformConfig.auth.enabled=true \
  --set envoyProxy.autoscaling.enabled=true 2>&1) && {
  echo "Envoy autoscaling accepted a missing CPU request" >&2
  exit 1
}
grep -Fq "envoyProxy.resources.requests.cpu is required when Envoy CPU autoscaling is enabled" \
  <<<"${envoy_autoscaling_output}"

# Intake must not render with an incomplete external ClickHouse connection.
external_clickhouse_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --set clickhouse.enabled=false 2>&1) && {
  echo "Intake accepted a missing external ClickHouse host" >&2
  exit 1
}
grep -Fq "externalClickhouse.host is required when clickhouse.enabled=false" \
  <<<"${external_clickhouse_output}"

external_clickhouse_secret_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --set clickhouse.enabled=false \
  --set externalClickhouse.host=clickhouse.example.internal 2>&1) && {
  echo "External ClickHouse accepted a missing credentials Secret" >&2
  exit 1
}
grep -Fq "externalClickhouse.existingSecret is required when clickhouse.enabled=false" \
  <<<"${external_clickhouse_secret_output}"

external_clickhouse_password_key_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --set clickhouse.enabled=false \
  --set externalClickhouse.host=clickhouse.example.internal \
  --set externalClickhouse.existingSecret=clickhouse-credentials 2>&1) && {
  echo "External ClickHouse accepted a missing password key" >&2
  exit 1
}
grep -Fq "externalClickhouse.existingSecretPasswordKey is required when clickhouse.enabled=false" \
  <<<"${external_clickhouse_password_key_output}"

# Generated embedded credentials must never use the shipped username as a known
# password, and all consumers must reference the generated `password` key.
generated_clickhouse_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --set clickhouse.auth.existingSecretPasswordKey=not-the-generated-key)
if grep -Fq "bmVtbw==" <<<"${generated_clickhouse_output}"; then
  echo "Embedded ClickHouse rendered the known 'nemo' password" >&2
  exit 1
fi
if grep -Fq "not-the-generated-key" <<<"${generated_clickhouse_output}"; then
  echo "Embedded ClickHouse referenced a key not created by its generated Secret" >&2
  exit 1
fi

# ClickHouse probe overrides must render, and PVC template labels must remain
# stable across chart and application version upgrades.
clickhouse_statefulset_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --show-only templates/clickhouse/clickhouse-statefulset.yaml \
  --set clickhouse.startupProbe.periodSeconds=17)
api_deployment_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --show-only templates/api/api-deployment.yaml)
grep -A6 -F "startupProbe:" <<<"${clickhouse_statefulset_output}" \
  | grep -Fq "periodSeconds: 17"
if grep -Fq "checksum/clickhouse-credentials:" <<<"${clickhouse_statefulset_output}${api_deployment_output}"; then
  echo "ClickHouse credentials still have a pod checksum that rolls workloads" >&2
  exit 1
fi
clickhouse_pvc_template=$(sed -n '/^  volumeClaimTemplates:/,$p' <<<"${clickhouse_statefulset_output}")
if grep -Eq "helm.sh/chart|app.kubernetes.io/version" <<<"${clickhouse_pvc_template}"; then
  echo "ClickHouse PVC template contains labels that change across chart upgrades" >&2
  exit 1
fi
grep -Fq "app.kubernetes.io/component: clickhouse" <<<"${clickhouse_pvc_template}"
grep -Fq "app.kubernetes.io/instance: ${HELM_RELEASE_NAME}" <<<"${clickhouse_pvc_template}"

# Null telemetry endpoint defaults mean "unset"; they must not render empty env
# vars that override the generic OTLP endpoint. Explicit empty strings remain
# valid user overrides and should render.
otel_default_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --show-only templates/api/api-deployment.yaml)
if grep -Fq "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT" <<<"${otel_default_output}"; then
  echo "Default null OTEL metrics endpoint rendered an empty env var" >&2
  exit 1
fi
if grep -Fq "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT" <<<"${otel_default_output}"; then
  echo "Default null OTEL traces endpoint rendered an empty env var" >&2
  exit 1
fi
otel_explicit_empty_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --show-only templates/api/api-deployment.yaml \
  --set-string telemetry.OTEL_EXPORTER_OTLP_METRICS_ENDPOINT= \
  --set-string telemetry.OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=)
grep -Fq "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT" <<<"${otel_explicit_empty_output}"
grep -Fq "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT" <<<"${otel_explicit_empty_output}"

# The OpenSandbox compose services extension renders nothing by default.
if helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" | grep -Fq "nemo-opensandbox-ext"; then
  echo "The OpenSandbox compose services extension rendered while disabled" >&2
  exit 1
fi

# Enabled, it puts the ConfigMap in the server's namespace and the Role and RoleBinding in the sandbox namespace.
opensandbox_ext_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --namespace release-ns \
  --show-only templates/opensandbox-ext.yaml \
  --set sandboxClusterCapable=true \
  --set opensandbox.namespace=os-ns \
  --set opensandbox.domain=opensandbox-server.os-ns.svc.cluster.local \
  --set opensandbox.composeServices.enabled=true)
test "$(grep -c "namespace: release-ns" <<<"${opensandbox_ext_output}")" = 2   # the Role and the RoleBinding
test "$(grep -c "namespace: os-ns" <<<"${opensandbox_ext_output}")" = 2        # the ConfigMap, and the RoleBinding's subject
if grep -Fq "opensandbox-server-kata" <<<"${opensandbox_ext_output}"; then
  echo "The Kata server was bound without opensandbox.composeServices.kataServerServiceAccount" >&2
  exit 1
fi

# It needs sandboxClusterCapable.
opensandbox_ext_no_capable=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --set opensandbox.composeServices.enabled=true 2>&1) && {
  echo "The compose services extension rendered without sandboxClusterCapable" >&2
  exit 1
}
grep -Fq "opensandbox.composeServices.enabled needs sandboxClusterCapable" <<<"${opensandbox_ext_no_capable}"

# A workload client alone requires TokenReview, including for an existing account.
for workload_values in 35-workload-token-review.yaml 36-workload-token-review-existing-account.yaml; do
  for token_review_compat in omitted true false; do
    legacy_settings=()
    if [ "${token_review_compat}" != omitted ]; then
      legacy_settings=(--set "platformConfig.auth.oidc.workload.kubernetes_token_review_enabled=${token_review_compat}")
    fi
    workload_rbac=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
      -f "${HELM_FOLDER}/ci/${workload_values}" "${legacy_settings[@]}" \
      --show-only templates/api/token-reviewer-rbac.yaml)
    grep -Fxq 'kind: ClusterRole' <<<"${workload_rbac}"
    grep -Fxq 'kind: ClusterRoleBinding' <<<"${workload_rbac}"
    if [ "${workload_values}" = 36-workload-token-review-existing-account.yaml ]; then
      grep -Fq 'name: existing-helix-api' <<<"${workload_rbac}"
    fi
  done
done

for disabled_setting in platformConfig.auth.enabled=false api.enabled=false platformConfig.auth.oidc.workload=null; do
  workload_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
    -f "${HELM_FOLDER}/ci/35-workload-token-review.yaml" --set "${disabled_setting}")
  if grep -Fq '# Source: nemo-helix/templates/api/token-reviewer-rbac.yaml' <<<"${workload_output}"; then
    echo "Unexpected TokenReview RBAC with ${disabled_setting}" >&2
    exit 1
  fi
done

# The controller stages the OpenShell registration key only when its Secret is named.
if helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  --show-only templates/core/controller-deployment.yaml | grep -Fq "openshell-registration-key"; then
  echo "The OpenShell registration key was staged without a Secret name" >&2
  exit 1
fi
registration_key_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  -f "${HELM_FOLDER}/ci/37-controller-openshell-registration-key.yaml" \
  --show-only templates/core/controller-deployment.yaml)
grep -Fq 'name: stage-openshell-registration-key' <<<"${registration_key_output}"
grep -Fq 'readOnlyRootFilesystem: true' <<<"${registration_key_output}"
grep -Fq 'secretName: "openshell-nemo-registration-key"' <<<"${registration_key_output}"
grep -Fq 'key: "REGISTRATION_KEY"' <<<"${registration_key_output}"
grep -Fq 'medium: Memory' <<<"${registration_key_output}"
# The init container writes the staged copy; the controller mounts it read-only.
test "$(grep -c 'mountPath: /run/nhx-openshell-credentials$' <<<"${registration_key_output}")" = 2
test "$(grep -A2 -Fx '            - name: openshell-registration-key' <<<"${registration_key_output}" \
  | grep -c 'readOnly: true')" = 1

# Validate the Helm chart by rendering templates with all values files in ci/ directory
VAP_API_VERSION=admissionregistration.k8s.io/v1/ValidatingAdmissionPolicy
shopt -s nullglob
for value_file in "${HELM_FOLDER}"/ci/*.yaml; do
  echo "Validating Helm chart templating with values file: ${value_file}"
  helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" -f "${value_file}" \
    --api-versions "${VAP_API_VERSION}" > "${value_file}.output"
  echo "Validating Helm chart kubeconform with values file: ${value_file}"
  helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" -f "${value_file}" \
    --api-versions "${VAP_API_VERSION}" \
    | kubeconform -cache "${KUBECONFORM_CACHE}" -schema-location default \
      -schema-location "https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json" \
      -schema-location "https://raw.githubusercontent.com/yannh/kubernetes-json-schema/master/{{.NormalizedKubernetesVersion}}/{{.ResourceKind}}.json" \
      -summary -output json > "${value_file}.kubeconform.json"
done

# If all successful, cleanup the created files
rm -f "${HELM_FOLDER}"/ci/*.output "${HELM_FOLDER}"/ci/*.kubeconform.json "${HELM_FOLDER}"/ci/*.kubeconform-openshift.json
