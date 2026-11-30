#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Shared settings for setup_authentik_taskset_runs.sh and authentik_user_token.sh. Sourced, not run.
#
#   KIND_CLUSTER_NAME   the kind cluster (default nhx-authentik-reuse, run.sh's reusable cluster)
#   NHX_E2E_STATE_DIR   secrets that must outlive one step: registry password, signing key, app passwords, tokens
#                       (default ~/.cache/nhx-e2e/<cluster>, 0700; never printed)

# shellcheck disable=SC2034  # used by the scripts that source this
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
CLUSTER="${KIND_CLUSTER_NAME:-nhx-authentik-reuse}"
NAMESPACE="${NHX_AUTHENTIK_K8S_NAMESPACE:-nemo-authentik}"
RELEASE="${NHX_AUTHENTIK_K8S_HELM_RELEASE:-authentik-demo}"
GATEWAY_PORT="${NHX_AUTHENTIK_K8S_GATEWAY_PORT:-18082}"
GATEWAY_URL="https://127.0.0.1:${GATEWAY_PORT}"
STATE_DIR="${NHX_E2E_STATE_DIR:-${HOME}/.cache/nhx-e2e/${CLUSTER}}"
GENERATED_DIR="${REPO_ROOT}/contrib/auth/authentik/.generated"
CLUSTER_DIR="${GENERATED_DIR}/k8s/${CLUSTER}"
# run.sh writes an isolated kubeconfig; every kubectl and helm call here and after uses it.
export KUBECONFIG="${CLUSTER_DIR}/kubeconfig.yaml"
export KUBE_CONTEXT="kind-${CLUSTER}"
# auth.admin_email in contrib/auth/authentik/helm/values.yaml; no demo user has it until the setup gives it.
PLATFORM_ADMIN_EMAIL="admin@example.com"

log() { printf '[authentik-e2e] %s\n' "$*" >&2; }
die() { printf '[authentik-e2e] error: %s\n' "$*" >&2; exit 1; }

# authentik_admin <command> <args...>: authentik_admin.py through a short-lived port-forward to the Authentik
# server. The bootstrap token comes from run.sh's generated authentik.env and never reaches the log. kubectl picks a
# free loopback port and reports it once bound, so the token only ever goes to this forward, never to whatever else
# may listen on a fixed port.
authentik_admin() {
    local out port="" status=0
    out="$(mktemp)"
    kubectl --context "${KUBE_CONTEXT}" -n "${NAMESPACE}" port-forward --address 127.0.0.1 svc/authentik-server :80 \
        >"${out}" 2>&1 &
    local forward=$!
    for _ in $(seq 1 30); do
        port="$(sed -nE 's/^Forwarding from 127\.0\.0\.1:([0-9]+) .*/\1/p' "${out}" | head -1)"
        [[ -n "${port}" ]] && break
        kill -0 "${forward}" 2>/dev/null || break
        sleep 1
    done
    if [[ -z "${port}" ]]; then
        kill "${forward}" 2>/dev/null || true
        local reason
        reason="$(tail -2 "${out}")"
        rm -f "${out}"
        die "Authentik port-forward did not start: ${reason}"
    fi
    (
        set -a
        # shellcheck disable=SC1091
        source "${GENERATED_DIR}/authentik.env"
        set +a
        AUTHENTIK_API="http://127.0.0.1:${port}" python3 "${REPO_ROOT}/e2e/k8s/scripts/authentik_admin.py" "$@"
    ) || status=$?
    kill "${forward}" 2>/dev/null || true
    rm -f "${out}"
    return "${status}"
}

# Whether PID is this cluster's gateway port-forward (kubectl's, or gateway_keepalive's loop around it), as run.sh
# checks its own: pid files outlive a reboot, and by then the PID may belong to something else.
is_gateway_forward() {
    local pid="$1" args
    [[ "${pid}" =~ ^[0-9]+$ ]] || return 1
    args="$(ps -p "${pid}" -o args= 2>/dev/null)" || return 1
    # Whole arguments: the loop's command line quotes them and breaks lines, so drop quotes and fold whitespace.
    # shellcheck disable=SC1003 # a backslash in the set, not an escaped quote
    args=" $(tr -d "'\"" <<<"${args}" | tr -s '\n\t\\' '   ') "
    [[ "${args}" == *" --context ${KUBE_CONTEXT} "* \
        && "${args}" == *" port-forward svc/nemo-helix-envoy ${GATEWAY_PORT}:8080 "* ]]
}

kill_port_forward() {
    if is_gateway_forward "$1"; then kill "$1" 2>/dev/null || true; fi
}

# Free the gateway port: stop gateway_keepalive's loop and the kubectl it runs, and run.sh's own port-forward.
gateway_stop() {
    local pid_file="${STATE_DIR}/port-forward.pid" loop child
    if [[ -f "${pid_file}" ]]; then
        loop="$(cat "${pid_file}")"
        # Its children only when the loop itself is still ours: else they belong to some other process.
        if is_gateway_forward "${loop}"; then
            for child in $(pgrep -P "${loop}" || true); do kill_port_forward "${child}"; done
            kill_port_forward "${loop}"
        fi
        rm -f "${pid_file}"
    fi
    [[ -f "${CLUSTER_DIR}/port-forward.pid" ]] && kill_port_forward "$(cat "${CLUSTER_DIR}/port-forward.pid")"
    rm -f "${CLUSTER_DIR}/port-forward.pid"
    sleep 1
}

# The gateway on GATEWAY_URL, restarted whenever kubectl port-forward drops (it does, under load).
gateway_keepalive() {
    local pid_file="${STATE_DIR}/port-forward.pid"
    gateway_stop
    nohup bash -c "while true; do
        kubectl --kubeconfig '${KUBECONFIG}' --context '${KUBE_CONTEXT}' -n '${NAMESPACE}' \
            port-forward svc/nemo-helix-envoy '${GATEWAY_PORT}:8080'
        sleep 1
    done" >"${STATE_DIR}/port-forward.log" 2>&1 &
    echo $! >"${pid_file}"
    for _ in $(seq 1 60); do
        curl -sf --cacert "${CLUSTER_DIR}/ca.crt" "${GATEWAY_URL}/health/ready" >/dev/null && return
        sleep 2
    done
    die "gateway not ready on ${GATEWAY_URL}; see ${STATE_DIR}/port-forward.log"
}
