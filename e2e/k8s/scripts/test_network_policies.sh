#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

#
# Smoke-test Helm NetworkPolicy enforcement with Chainsaw.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd -P)"
source "${SCRIPT_DIR}/lib.sh"

usage() {
    cat <<EOF
Usage: ${0##*/}

Runs the Helm NetworkPolicy Chainsaw smoke test against the current Kubernetes context.

Environment:
  NAMESPACE | KUBE_NAMESPACE                    Target namespace. Defaults to the current kube context namespace or default.
  CHAINSAW_IMAGE                                Docker image used when local chainsaw is unavailable.
  CHAINSAW_REPORT_FORMAT                        Report format. Defaults to nil. CI sets XML.
  CHAINSAW_REPORT_NAME                          Report file base name. Defaults to report-network-policy-smoke.
  CHAINSAW_REPORT_PATH                          Report output directory. Defaults to the repo root.
  NETWORK_POLICY_TEST_WORKLOAD_IDENTITY_TLS     Run workload-identity + multi-ns + builder TLS phase. Defaults to true.
  NETWORK_POLICY_TEST_DIRECT_BEARER_TLS         Run direct_bearer_ingress TLS phase. Defaults to true.
EOF
}

case "${1:-}" in
    "")
        ;;
    -h | --help)
        usage
        exit 0
        ;;
    *)
        log_error "Unexpected argument: $1"
        usage
        exit 2
        ;;
esac

KUBE_CONTEXT_NAMESPACE="$(kubectl config view --minify -o 'jsonpath={..namespace}' 2>/dev/null || true)"
NAMESPACE="${NAMESPACE:-${KUBE_NAMESPACE:-${KUBE_CONTEXT_NAMESPACE:-default}}}"
HELM_RELEASE_NAME="${HELM_RELEASE_NAME:-nemo-helix}"

CHAINSAW_IMAGE="${CHAINSAW_IMAGE:-ghcr.io/kyverno/chainsaw:v0.2.3}"
CHAINSAW_TEST_DIR="${CHAINSAW_TEST_DIR:-${REPO_ROOT}/e2e/k8s/chainsaw/network-policies}"
CHAINSAW_TLS_TEST_DIR="${CHAINSAW_TLS_TEST_DIR:-${REPO_ROOT}/e2e/k8s/chainsaw/network-policies-tls}"
CHAINSAW_DIRECT_BEARER_TEST_DIR="${CHAINSAW_DIRECT_BEARER_TEST_DIR:-${REPO_ROOT}/e2e/k8s/chainsaw/network-policies-direct-bearer}"
NETWORK_POLICY_TEST_WORKLOAD_IDENTITY_TLS="${NETWORK_POLICY_TEST_WORKLOAD_IDENTITY_TLS:-true}"
NETWORK_POLICY_TEST_DIRECT_BEARER_TLS="${NETWORK_POLICY_TEST_DIRECT_BEARER_TLS:-true}"
CHAINSAW_REPORT_FORMAT="${CHAINSAW_REPORT_FORMAT:-nil}"
CHAINSAW_REPORT_NAME="${CHAINSAW_REPORT_NAME:-report-network-policy-smoke}"
CHAINSAW_REPORT_PATH="${CHAINSAW_REPORT_PATH:-${REPO_ROOT}}"

if [ "${HELM_RELEASE_NAME}" != "nemo-helix" ]; then
    log_error "NetworkPolicy Chainsaw smoke test expects HELM_RELEASE_NAME=nemo-helix"
    exit 1
fi

if [ ! -d "${CHAINSAW_TEST_DIR}" ]; then
    log_error "Chainsaw test directory not found: ${CHAINSAW_TEST_DIR}"
    exit 1
fi

mkdir -p "${CHAINSAW_REPORT_PATH}"
CHAINSAW_REPORT_PATH="$(cd "${CHAINSAW_REPORT_PATH}" && pwd -P)"

flattened_kubeconfig=""
tls_tmp_dir=""

cleanup() {
    if [ -n "${flattened_kubeconfig}" ]; then
        rm -f "${flattened_kubeconfig}"
    fi
    if [ -n "${tls_tmp_dir}" ]; then
        rm -rf "${tls_tmp_dir}"
    fi
}
trap cleanup EXIT

ensure_tls_gateway_cert() {
    if [ -n "${tls_tmp_dir}" ]; then
        return 0
    fi
    tls_tmp_dir="$(mktemp -d)"
    openssl req -x509 -newkey rsa:2048 -nodes \
        -keyout "${tls_tmp_dir}/tls.key" \
        -out "${tls_tmp_dir}/tls.crt" \
        -days 1 \
        -subj "/CN=nhx-np-tls-gateway" \
        -addext "subjectAltName=DNS:nhx-np-tls-gateway,DNS:nhx-np-tls-gateway.${NAMESPACE},DNS:nhx-np-tls-gateway.${NAMESPACE}.svc,DNS:nhx-np-tls-gateway.${NAMESPACE}.svc.cluster.local,DNS:nhx-np-tls-gateway.nhx-np-gateway,DNS:nhx-np-tls-gateway.nhx-np-gateway.svc,DNS:nhx-np-tls-gateway.nhx-np-gateway.svc.cluster.local" \
        >/dev/null 2>&1
}

apply_tls_secret_in_namespace() {
    local target_ns="$1"
    kubectl -n "${target_ns}" create secret tls nhx-np-tls-gateway-cert \
        --cert="${tls_tmp_dir}/tls.crt" \
        --key="${tls_tmp_dir}/tls.key" \
        --dry-run=client -o yaml | kubectl apply -f -
}

run_chainsaw_suite() {
    local test_dir="$1"
    local report_name="$2"

    if command -v chainsaw >/dev/null 2>&1; then
        log_info "Running Chainsaw suite ${test_dir} with local chainsaw"
        chainsaw test "${test_dir}" \
            --namespace "${NAMESPACE}" \
            --report-format "${CHAINSAW_REPORT_FORMAT}" \
            --report-name "${report_name}" \
            --report-path "${CHAINSAW_REPORT_PATH}" \
            --fail-fast \
            --no-color
        return 0
    fi

    if ! command -v docker >/dev/null 2>&1; then
        log_error "chainsaw is not installed and docker is unavailable"
        exit 1
    fi

    if [ -z "${flattened_kubeconfig}" ]; then
        flattened_kubeconfig="$(mktemp)"
        if ! kubectl config view --flatten --raw > "${flattened_kubeconfig}"; then
            log_error "Failed to create flattened kubeconfig for Docker-mounted Chainsaw"
            exit 1
        fi
        if [ ! -s "${flattened_kubeconfig}" ]; then
            log_error "Flattened kubeconfig is empty for Docker-mounted Chainsaw"
            exit 1
        fi
    fi

    local test_dir_container
    case "${test_dir}" in
        "${REPO_ROOT}"/*)
            test_dir_container="/repo/${test_dir#"${REPO_ROOT}/"}"
            ;;
        *)
            log_error "Docker-mounted Chainsaw requires test directory to be under ${REPO_ROOT}: ${test_dir}"
            exit 1
            ;;
    esac

    log_info "Running Chainsaw suite ${test_dir} with ${CHAINSAW_IMAGE}"
    docker run --rm \
        --user "$(id -u):$(id -g)" \
        --network="${CHAINSAW_DOCKER_NETWORK:-host}" \
        -v "${REPO_ROOT}:/repo:ro" \
        -v "${CHAINSAW_REPORT_PATH}:/chainsaw-report" \
        -v "${flattened_kubeconfig}:/kubeconfig:ro" \
        -e KUBECONFIG=/kubeconfig \
        "${CHAINSAW_IMAGE}" test "${test_dir_container}" \
            --namespace "${NAMESPACE}" \
            --report-format "${CHAINSAW_REPORT_FORMAT}" \
            --report-name "${report_name}" \
            --report-path /chainsaw-report \
            --fail-fast \
            --no-color
}

run_chainsaw_suite "${CHAINSAW_TEST_DIR}" "${CHAINSAW_REPORT_NAME}"
log_info "Default NetworkPolicy Chainsaw smoke test passed"

tls_peer_json="[{\"namespaceSelector\":{\"matchLabels\":{\"kubernetes.io/metadata.name\":\"${NAMESPACE}\"}},\"podSelector\":{\"matchLabels\":{\"app\":\"nhx-np-tls-gateway\"}}}]"
envoy_tls_peer_json='[{"namespaceSelector":{"matchLabels":{"kubernetes.io/metadata.name":"nhx-np-gateway"}},"podSelector":{"matchLabels":{"app":"nhx-np-tls-gateway"}}}]'

if [ "${NETWORK_POLICY_TEST_WORKLOAD_IDENTITY_TLS}" = "true" ] && [ -d "${CHAINSAW_TLS_TEST_DIR}" ]; then
    log_info "Preparing workload-identity HTTPS NetworkPolicy smoke phase (multi-namespace + builder)"
    ensure_tls_gateway_cert

    for extra_ns in nhx-np-gateway nhx-np-jobs nhx-np-deployments; do
        kubectl create namespace "${extra_ns}" --dry-run=client -o yaml | kubectl apply -f -
    done
    apply_tls_secret_in_namespace "${NAMESPACE}"
    apply_tls_secret_in_namespace "nhx-np-gateway"
    apply_tls_secret_in_namespace "nhx-np-jobs"
    apply_tls_secret_in_namespace "nhx-np-deployments"

    helm upgrade "${HELM_RELEASE_NAME}" "${REPO_ROOT}/k8s/helm" \
        --namespace "${NAMESPACE}" \
        --reuse-values \
        -f "${REPO_ROOT}/e2e/k8s/values/network-policies-workload-identity.yaml" \
        --set-json "networkPolicies.tlsEndpoint.peers=${envoy_tls_peer_json}"

    # Helm creates nhx-np-builds via builder.enabled=true; populate the CA secret after upgrade.
    apply_tls_secret_in_namespace "nhx-np-builds"

    kubectl -n "${NAMESPACE}" rollout status deployment/nemo-helix-api --timeout=3m
    kubectl -n "${NAMESPACE}" rollout status deployment/nemo-helix-envoy --timeout=3m

    run_chainsaw_suite "${CHAINSAW_TLS_TEST_DIR}" "${CHAINSAW_REPORT_NAME}-tls"
    log_info "Workload-identity HTTPS NetworkPolicy Chainsaw smoke test passed"
fi

if [ "${NETWORK_POLICY_TEST_DIRECT_BEARER_TLS}" = "true" ] && [ -d "${CHAINSAW_DIRECT_BEARER_TEST_DIR}" ]; then
    log_info "Preparing direct_bearer_ingress HTTPS NetworkPolicy smoke phase"
    ensure_tls_gateway_cert
    apply_tls_secret_in_namespace "${NAMESPACE}"

    helm upgrade "${HELM_RELEASE_NAME}" "${REPO_ROOT}/k8s/helm" \
        --namespace "${NAMESPACE}" \
        --reuse-values \
        -f "${REPO_ROOT}/e2e/k8s/values/network-policies-direct-bearer.yaml" \
        --set-json "networkPolicies.tlsEndpoint.peers=${tls_peer_json}"

    kubectl -n "${NAMESPACE}" rollout status deployment/nemo-helix-api --timeout=3m

    run_chainsaw_suite "${CHAINSAW_DIRECT_BEARER_TEST_DIR}" "${CHAINSAW_REPORT_NAME}-direct-bearer"
    log_info "Direct bearer ingress HTTPS NetworkPolicy Chainsaw smoke test passed"
fi
