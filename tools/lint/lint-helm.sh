#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


set -xeo pipefail

HELM_FOLDER=${HELM_FOLDER:-k8s/helm}
HELM_RELEASE_NAME=${HELM_RELEASE_NAME:-nemo-helix}
OPENSHIFT_VERSION=${OPENSHIFT_VERSION:-4.1.0}

# Cache dir for kubeconform so schemas are downloaded once per run instead of per file
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="${CI_PROJECT_DIR:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
KUBECONFORM_CACHE="${KUBECONFORM_CACHE:-${PROJECT_ROOT}/.kubeconform-cache}"
mkdir -p "${KUBECONFORM_CACHE}"
lint_tmp=$(mktemp -d)
trap 'rm -rf "${lint_tmp}"' EXIT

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

# An explicit global runAsUser / runAsGroup wins over the chart's component defaults (1000, or 101 for Envoy).
for template in \
  api/api-deployment.yaml \
  core/controller-deployment.yaml \
  proxy/envoy-deployment.yaml \
  platform-seed-job.yaml \
  api-env-secret-generator.yaml; do
  global_ids_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
    -f "${HELM_FOLDER}/ci/38-global-run-as-ids.yaml" \
    --set platformConfig.auth.enabled=true \
    --show-only "templates/${template}")
  grep -Fq 'runAsUser: 2000' <<<"${global_ids_output}"
  grep -Fq 'runAsGroup: 2000' <<<"${global_ids_output}"
  if grep -Eq 'run(AsUser|AsGroup): (1000|101)$' <<<"${global_ids_output}"; then
    echo "${template} ignores the global runAsUser / runAsGroup" >&2
    exit 1
  fi
done

# Components that default to RuntimeDefault resolve seccompProfile as a unit, never by recursive merge:
# with no global profile they get RuntimeDefault, and a global Localhost profile applies with no
# RuntimeDefault next to its localhostProfile.
for template in \
  api/api-deployment.yaml \
  core/controller-deployment.yaml \
  proxy/envoy-deployment.yaml \
  platform-seed-job.yaml \
  api-env-secret-generator.yaml; do
  seccomp_default_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
    --set platformConfig.auth.enabled=true \
    --show-only "templates/${template}")
  if ! grep -Fq 'type: RuntimeDefault' <<<"${seccomp_default_output}"; then
    echo "${template} does not default to the RuntimeDefault seccomp profile" >&2
    exit 1
  fi
  seccomp_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
    -f "${HELM_FOLDER}/ci/39-global-localhost-seccomp.yaml" \
    --set platformConfig.auth.enabled=true \
    --show-only "templates/${template}")
  if ! grep -Fq 'type: Localhost' <<<"${seccomp_output}" ||
    ! grep -Fq 'localhostProfile: profiles/audit.json' <<<"${seccomp_output}" ||
    grep -Fq 'RuntimeDefault' <<<"${seccomp_output}"; then
    echo "${template} does not apply the global Localhost seccomp profile as a unit" >&2
    exit 1
  fi
done

# A component seccompProfile with a type overrides the global profile, and one without a type (only
# localhostProfile) merges onto the global type.
for component in api postgresql; do
  case "${component}" in
    api) component_template=templates/api/api-deployment.yaml ;;
    postgresql) component_template=templates/postgres/postgres-statefulset.yaml ;;
  esac
  seccomp_override_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
    -f "${HELM_FOLDER}/ci/39-global-localhost-seccomp.yaml" \
    --set "${component}.securityContext.seccompProfile.type=RuntimeDefault" \
    --show-only "${component_template}")
  if ! grep -Fq 'type: RuntimeDefault' <<<"${seccomp_override_output}" ||
    grep -Fq 'localhostProfile:' <<<"${seccomp_override_output}"; then
    echo "a ${component} seccompProfile type does not override the global seccomp profile" >&2
    exit 1
  fi
  seccomp_partial_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
    -f "${HELM_FOLDER}/ci/39-global-localhost-seccomp.yaml" \
    --set "${component}.securityContext.seccompProfile.localhostProfile=profiles/component.json" \
    --show-only "${component_template}")
  if ! grep -Fq 'type: Localhost' <<<"${seccomp_partial_output}" ||
    ! grep -Fq 'localhostProfile: profiles/component.json' <<<"${seccomp_partial_output}"; then
    echo "a ${component} localhostProfile override drops the global seccomp type" >&2
    exit 1
  fi
done

HELM_FOLDER="$HELM_FOLDER" HELM_RELEASE_NAME="$HELM_RELEASE_NAME" bash "$SCRIPT_DIR/helm/test-envoy.sh"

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

# Even explicit null retains the removed key; migration requires omitting it.
for puller in legacy-image null; do
  if output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
    --set "platformConfig.models.huggingface_model_puller=${puller}" 2>&1); then
    echo "Helm accepted the removed models.huggingface_model_puller key" >&2
    exit 1
  fi
  grep -Fq "models.huggingface_model_puller was removed. Delete it to use the platform's nhx-api image." <<<"${output}"
done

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

# Workload exchange grants pod reads in the release namespace.
for workload_values in 35-workload-pod-reader.yaml 36-workload-pod-reader-existing-account.yaml; do
  for token_review_compat in omitted true false; do
    legacy_settings=()
    if [ "${token_review_compat}" != omitted ]; then
      legacy_settings=(--set "platformConfig.auth.oidc.workload.kubernetes_token_review_enabled=${token_review_compat}")
    fi
    workload_rbac=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
      -f "${HELM_FOLDER}/ci/${workload_values}" "${legacy_settings[@]}" \
      --namespace workload-ci --show-only templates/api/workload-pod-reader-rbac.yaml)
    grep -Fxq 'kind: Role' <<<"${workload_rbac}"
    grep -Fxq 'kind: RoleBinding' <<<"${workload_rbac}"
    grep -Fxq '    resources: ["pods"]' <<<"${workload_rbac}"
    grep -Fxq '    verbs: ["get"]' <<<"${workload_rbac}"
    test "$(grep -c '^  namespace: "workload-ci"$' <<<"${workload_rbac}")" = 2
    if [ "${workload_values}" = 36-workload-pod-reader-existing-account.yaml ]; then
      grep -Fq 'name: "existing-helix-api"' <<<"${workload_rbac}"
    fi
  done
done

for disabled_setting in platformConfig.auth.enabled=false api.enabled=false platformConfig.auth.oidc.workload=null; do
  workload_output=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
    -f "${HELM_FOLDER}/ci/35-workload-pod-reader.yaml" --set "${disabled_setting}")
  if grep -Fq '# Source: nemo-helix/templates/api/workload-pod-reader-rbac.yaml' <<<"${workload_output}"; then
    echo "Unexpected workload pod-reader RBAC with ${disabled_setting}" >&2
    exit 1
  fi
done

# Workload identity auth auto-generates an RSA signing key Secret, protects upgrades,
# and supports mounting a pre-existing Secret without generating one.
token_signing_secret=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  -f "${HELM_FOLDER}/ci/35-workload-pod-reader.yaml" \
  --show-only templates/token-signing-secret.yaml)
grep -Fq 'name: nemo-helix-token-signing' <<<"${token_signing_secret}"
grep -Eq '^  private-key\.pem: "[A-Za-z0-9+/=]+"$' <<<"${token_signing_secret}"

token_signing_upgrade_error=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  -f "${HELM_FOLDER}/ci/35-workload-pod-reader.yaml" \
  --is-upgrade --set envFromSecret=test-api-env \
  --set postgresql.auth.existingSecret=test-pg 2>&1) && {
  echo "Token signing accepted missing Secret on upgrade" >&2
  exit 1
}
grep -Fq "token signing Secret" <<<"${token_signing_upgrade_error}"

token_signing_existing=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  -f "${HELM_FOLDER}/ci/38-token-signing-existing-secret.yaml" \
  --is-upgrade --set envFromSecret=test-api-env \
  --set postgresql.auth.existingSecret=test-pg)
if grep -Fq '# Source: nemo-helix/templates/token-signing-secret.yaml' <<<"${token_signing_existing}"; then
  echo "Unexpected generated token signing Secret with secrets.tokenSigning.existingSecret.name" >&2
  exit 1
fi
test "$(grep -c 'secretName: "pre-existing-token-signing"' <<<"${token_signing_existing}")" = 3
test "$(grep -c 'key: "signing.pem"' <<<"${token_signing_existing}")" = 3

token_signing_manual=$(helm template "${HELM_RELEASE_NAME}" "${HELM_FOLDER}" \
  -f "${HELM_FOLDER}/ci/21-api-extra-volumes.yaml")
if grep -Fq '# Source: nemo-helix/templates/token-signing-secret.yaml' <<<"${token_signing_manual}"; then
  echo "Unexpected generated token signing Secret when workload.token_private_key_file is manually configured" >&2
  exit 1
fi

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
