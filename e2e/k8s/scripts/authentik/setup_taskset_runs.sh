#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# The Authentik demo on kind, with taskset runs: real OIDC users and workload token exchange, so Jobs run as the
# nemo-helix-jobs ServiceAccount for their submitter. For e2e/test_taskset_runs.py in the nightly's
# auth-on-exchange-true row, and locally. Idempotent: rerun it to reapply the values after a code or image change.
# How to run it locally, and what trips it up: e2e/k8s/authentik-taskset-runs.md.
#
#   1. contrib/auth/authentik/run.sh up k8s: the cluster (created, or reused), Authentik and the platform
#   2. with NHX_E2E_LOAD_IMAGES=1, load the step, builder and kaniko images from the local Docker into kind
#   3. OpenSandbox, with sandboxes pulling task images from the builder's registry
#   4. helm upgrade --reuse-values -f e2e/k8s/values/authentik-taskset-runs.yaml: evals, builder, controllers
#   4b. the gateway's CA Secret in the build namespace, for the build steps' builder.stepConfig mount
#   5. the node pulls from the in-cluster builder registry
#   6. the gateway on https://127.0.0.1:18082, kept up
#   7. nemo-setup creates the builder's secrets in `system` using the overlay's admin binding; tokens last 3 h
#
# Inputs:
#   NHX_E2E_IMAGE_REGISTRY, NHX_E2E_IMAGE_TAG   the platform images (nhx-api, -tasks, -builder-tasks, -kaniko)
#   KIND_CLUSTER_NAME, NHX_E2E_STATE_DIR        see lib.sh
#   NHX_E2E_LOAD_IMAGES=1                       load the images from the local Docker (local builds). CI instead
#                                               pre-creates the cluster with its ghcr-pull secret and sets
#                                               NHX_AUTHENTIK_K8S_REUSE_CLUSTER, _IMAGE_PULL_SECRET, _SKIP_IMAGE_LOAD
#   BUILDER_REGISTRY_PASSWORD_FILE              the builder registry's password (default: generated in the state dir)
#
# Exports for the steps after it, to GITHUB_ENV in Actions and to ${NHX_E2E_STATE_DIR}/env:
#   KUBECONFIG, KUBE_CONTEXT, NHX_E2E_KUBE_CONTEXT, NHX_E2E_KUBE_NAMESPACE, NHX_E2E_CLUSTER_URL,
#   NHX_CLIENT_SSL_CERT_FILE

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "${SCRIPT_DIR}/lib.sh"

: "${NHX_E2E_IMAGE_REGISTRY:?}" "${NHX_E2E_IMAGE_TAG:?}"
image() { printf '%s/%s:%s' "${NHX_E2E_IMAGE_REGISTRY}" "$1" "${NHX_E2E_IMAGE_TAG}"; }
mkdir -p "${STATE_DIR}" && chmod 700 "${STATE_DIR}"
password_file="${BUILDER_REGISTRY_PASSWORD_FILE:-${STATE_DIR}/builder-registry-password}"
[[ -s "${password_file}" ]] || (umask 077; openssl rand -hex 16 | tr -d '\n' >"${password_file}")
cd "${REPO_ROOT}"

# 1. Cluster, Authentik and the platform. run.sh's helm upgrade drops step 4's values, so step 4 always reapplies them.
log "run.sh up k8s on ${CLUSTER} with $(image nhx-api)"
helm repo add authentik https://charts.goauthentik.io --force-update >/dev/null
helm dependency build k8s/helm >/dev/null
helm dependency build contrib/auth/authentik/helm >/dev/null
gateway_stop  # a previous setup's gateway holds the port run.sh checks
NHX_AUTHENTIK_K8S_CLUSTER_NAME="${CLUSTER}" contrib/auth/authentik/run.sh up k8s --runtime kind --image "$(image nhx-api)"
[[ -f "${KUBECONFIG}" ]] || die "run.sh wrote no kubeconfig at ${KUBECONFIG}"

# 2. Local builds: the Job images by the tag the platform config names. CI pre-pulls them onto the node instead.
if [[ "${NHX_E2E_LOAD_IMAGES:-0}" == "1" ]]; then
    for name in nhx-tasks nhx-builder-tasks nhx-kaniko; do
        log "loading $(image "${name}")"
        kind load docker-image "$(image "${name}")" --name "${CLUSTER}" >/dev/null
    done
fi

# 3. OpenSandbox.
# The pull secret goes to kubectl on stdin: `create secret docker-registry --docker-password` would put the password
# on a command line, which `ps` shows to every local user.
REGISTRY="nemo-helix-builder-registry.${NAMESPACE}.svc.cluster.local:5000" PASSWORD_FILE="${password_file}" python3 -c '
import base64, json, os
with open(os.environ["PASSWORD_FILE"]) as f:
    password = f.read().rstrip("\n")
auth = base64.b64encode(f"builder:{password}".encode()).decode()
config = {"auths": {os.environ["REGISTRY"]: {"username": "builder", "password": password, "auth": auth}}}
print(json.dumps({
    "apiVersion": "v1",
    "kind": "Secret",
    "metadata": {"name": "builder-registry-pull"},
    "type": "kubernetes.io/dockerconfigjson",
    "data": {".dockerconfigjson": base64.b64encode(json.dumps(config).encode()).decode()},
}))
' | kubectl -n "${NAMESPACE}" apply -f - >/dev/null
# Always: the installer is idempotent, and a server another setup left may point at another namespace or lack the
# pull secret and API key this one needs.
log "installing OpenSandbox"
KUBE_NAMESPACE="${NAMESPACE}" BATCHSANDBOX_TEMPLATE=e2e/k8s/values/batchsandbox-kind-template.yaml \
    SANDBOX_PULL_SECRET=builder-registry-pull e2e/k8s/scripts/install_opensandbox_minikube.sh

# 4. Evals, builder and taskset runs. No --wait: a hook can hold it for its whole timeout with every pod ready.
configured_builds_namespace="$(NAMESPACE="${NAMESPACE}" uv run --frozen python -c '
import os, yaml
with open("e2e/k8s/values/authentik-taskset-runs.yaml", encoding="utf-8") as f:
    values = yaml.safe_load(f) or {}
configured = ((values.get("nemo-helix") or {}).get("builder") or {}).get("namespace")
ns = configured or (os.environ["NAMESPACE"] + "-builds")
print(ns[:63].rstrip("-"))
')"
tls_peers_json="$(NAMESPACE="${NAMESPACE}" python3 -c '
import json, os
print(json.dumps([{
    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": os.environ["NAMESPACE"]}},
    "podSelector": {"matchLabels": {"app.kubernetes.io/component": "nhx-envoy", "app.kubernetes.io/name": "nemo-helix"}},
}]))
')"
builder_ingress_peer_json="$(BUILDS_NAMESPACE="${configured_builds_namespace}" python3 -c '
import json, os
print(json.dumps({
    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": os.environ["BUILDS_NAMESPACE"]}},
    "podSelector": {"matchLabels": {"app": "nemo-job", "nhx.nvidia.com/managed_by": "jobs-controller"}},
}))
')"
log "helm upgrade with e2e/k8s/values/authentik-taskset-runs.yaml"
helm -n "${NAMESPACE}" upgrade "${RELEASE}" contrib/auth/authentik/helm --reuse-values \
    -f e2e/k8s/values/authentik-taskset-runs.yaml \
    --set-json "nemo-helix.networkPolicies.tlsEndpoint.peers=${tls_peers_json}" \
    --set-json "nemo-helix.networkPolicies.envoyProxy.extraIngress[0].from[1]=${builder_ingress_peer_json}" \
    --set-file nemo-helix.builder.devRegistry.password="${password_file}" >/dev/null

# 4b. The build steps trust the gateway's self-signed CA: step 4's values mount it (builder.stepConfig) from a copy of
# the CA Secret in the build namespace, which this step makes. Then wait for the rollout the values started.
log "copying the gateway CA into the build namespace"
config="$(kubectl -n "${NAMESPACE}" get configmap nemo-helix-config -o jsonpath='{.data.config\.yaml}')"
builds_namespace="$(uv run --frozen python -c '
import sys, yaml
profiles = [e for e in yaml.safe_load(sys.stdin)["jobs"]["executors"] if str(e.get("profile", "")).startswith("build-")]
print(profiles[0]["config"]["namespace"] if profiles else "")
' <<<"${config}")"
[[ -n "${builds_namespace}" ]] || die "no build-* profiles in the platform config; is the builder enabled?"
kubectl -n "${NAMESPACE}" get secret nemo-helix-envoy-tls -o json | python3 -c '
import json, sys
secret = json.load(sys.stdin)
print(json.dumps({
    "apiVersion": "v1",
    "kind": "Secret",
    "metadata": {"name": "nemo-helix-envoy-tls"},
    "data": {key: secret["data"][key] for key in ("ca.crt", "ca-bundle.crt")},
}))
' | kubectl -n "${builds_namespace}" apply --server-side --force-conflicts --field-manager=authentik-e2e -f - >/dev/null
# Server-side: client-side apply keeps a copy in an annotation, and the bundle's public roots overflow its 256 KiB.
kubectl -n "${NAMESPACE}" rollout status deploy/nemo-helix-api --timeout=10m
kubectl -n "${NAMESPACE}" rollout status deploy/nemo-helix-core-controller --timeout=5m

# 5. The node pulls task images from the in-cluster registry by its service name.
KIND_CLUSTER_NAME="${CLUSTER}" KUBE_NAMESPACE="${NAMESPACE}" e2e/k8s/scripts/kind_dev_registry_mirror.sh

# 6. Gateway.
gateway_keepalive
status="$(curl -sS --cacert "${CLUSTER_DIR}/ca.crt" "${GATEWAY_URL}/status")"
for service in evals builder; do
    [[ "${status}" == *"\"${service}\""* ]] || die "${service} is not running: ${status}"
done

# 7. Create the builder's push secrets as the admin seeded by the taskset overlay.
# One token outlasts both tests (up to 84 min within their budgets), not Authentik's 1 h default. Set here, after both
# blueprint applies (run.sh's and the helm upgrade's), not in the shared demo blueprint, whose reapply keeps it.
authentik_admin token-validity nemo-helix hours=3
key="${STATE_DIR}/builder-signing-key.pem"
[[ -s "${key}" ]] || (umask 077; openssl ecparam -name prime256v1 -genkey -noout | openssl pkcs8 -topk8 -nocrypt -out "${key}")
"${SCRIPT_DIR}/user_token.sh" nemo-setup "${STATE_DIR}/nemo-setup.token"
(
    export NHX_BASE_URL="${GATEWAY_URL}" NHX_CLIENT_SSL_CERT_FILE="${CLUSTER_DIR}/ca.crt" _TYPER_FORCE_DISABLE_TERMINAL=1
    NHX_ACCESS_TOKEN="$(cat "${STATE_DIR}/nemo-setup.token")"
    export NHX_ACCESS_TOKEN
    # Create, or update one a rerun left, so it always matches the password Helm gave the registry.
    put() {
        local name="$1" out
        shift
        if out="$(uv run --frozen nemo secrets create "${name}" --workspace system "$@" 2>&1)"; then
            log "created system/${name}"
        elif [[ "${out}" == *409* || "${out}" == *"already exists"* ]]; then
            out="$(uv run --frozen nemo secrets update "${name}" --workspace system "$@" 2>&1)" \
                || die "updating system/${name} failed: $(tail -3 <<<"${out}")"
            log "updated system/${name}"
        else
            die "creating system/${name} failed: $(tail -3 <<<"${out}")"
        fi
    }
    put builder-registry-username --value builder
    put builder-registry-password --from-file "${password_file}"
    put builder-signing-key --from-file "${key}"
)

exports=(
    # The token script and other helpers find this cluster's CA and state by it.
    "KIND_CLUSTER_NAME=${CLUSTER}"
    "KUBECONFIG=${KUBECONFIG}"
    "KUBE_CONTEXT=${KUBE_CONTEXT}"
    "NHX_E2E_KUBE_CONTEXT=${KUBE_CONTEXT}"
    "NHX_E2E_KUBE_NAMESPACE=${NAMESPACE}"
    "NHX_E2E_CLUSTER_URL=${GATEWAY_URL}"
    "NHX_CLIENT_SSL_CERT_FILE=${CLUSTER_DIR}/ca.crt"
)
# Shell-quoted for `source`: a checkout path may hold spaces. GITHUB_ENV takes the values as they are.
for export in "${exports[@]}"; do printf '%s=%q\n' "${export%%=*}" "${export#*=}"; done >"${STATE_DIR}/env"
[[ -n "${GITHUB_ENV:-}" ]] && printf '%s\n' "${exports[@]}" >>"${GITHUB_ENV}"
log "ready on ${GATEWAY_URL}; for a shell: set -a; source ${STATE_DIR}/env; set +a"
