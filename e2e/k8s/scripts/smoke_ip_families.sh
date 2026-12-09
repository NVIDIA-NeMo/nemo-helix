#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Verify a real installed chart's dependency listeners, every Service IP, and
# CNI-enforced managed-job egress. Requires an explicit disposable kind context.
set -euo pipefail
: "${KUBE_CONTEXT:?Set KUBE_CONTEXT to the disposable kind cluster context}"
: "${KIND_IP_FAMILY:?Set KIND_IP_FAMILY to ipv4, ipv6, or dual}"
case "${KUBE_CONTEXT}" in kind-*) ;; *) echo 'Only disposable kind contexts are supported' >&2; exit 1 ;; esac
case "${KIND_IP_FAMILY}" in ipv4|ipv6|dual) ;; *) exit 1 ;; esac
NAMESPACE="${NAMESPACE:-ip-smoke}"
HELM_RELEASE_NAME="${HELM_RELEASE_NAME:-ip-smoke}"
SMOKE_IMAGE="${SMOKE_IMAGE:-docker.io/library/python:3.12-slim}"
POD="ip-family-probe-$(date +%s)-${RANDOM}"
k=(kubectl --context "${KUBE_CONTEXT}" -n "${NAMESPACE}")
selector="app.kubernetes.io/instance=${HELM_RELEASE_NAME}"
cleanup() {
    local status=$?
    if [ "${status}" -eq 0 ]; then
        "${k[@]}" delete pod "${POD}" --ignore-not-found --wait=false >/dev/null
    else
        echo "FAIL: preserving probe ${POD} in ${KUBE_CONTEXT}/${NAMESPACE}" >&2
    fi
}
trap cleanup EXIT

# The test must not accidentally pass on kindnet (which does not enforce policy).
kubectl --context "${KUBE_CONTEXT}" -n kube-system rollout status ds/calico-node --timeout=2m
policy="$("${k[@]}" get networkpolicy -l "${selector},app.kubernetes.io/component=nhx-core-jobs" -o jsonpath='{.items[0].metadata.name}')"
test -n "${policy}"
"${k[@]}" get networkpolicy "${policy}" -o yaml
# Keep this ingress-only identity through jobs-egress isolation and recovery.
# Do not impersonate API pods: that could activate the jobs platformApi exception.
"${k[@]}" run "${POD}" --labels=nhx.nvidia.com/ip-family-probe=true --image="${SMOKE_IMAGE}" --restart=Never --command -- sleep 1800
"${k[@]}" wait --for=condition=Ready "pod/${POD}" --timeout=3m

# A failed negative must mean an actual TCP timeout/rejection, not missing Python,
# broken exec, bad arguments, DNS failure, or an otherwise unreachable target.
probe() {
    "${k[@]}" exec "${POD}" -- python -c '
import ipaddress, socket, sys
host, port, expected = sys.argv[1], int(sys.argv[2]), sys.argv[3]
ipaddress.ip_address(host)
try:
    with socket.create_connection((host, port), timeout=3):
        pass
except (TimeoutError, ConnectionRefusedError) as error:
    if expected != "blocked":
        raise
    print(f"PASS blocked {host}:{port}: {error}")
else:
    if expected == "blocked":
        raise SystemExit(f"FAIL egress unexpectedly allowed to {host}:{port}")
    print(f"PASS connected {host}:{port}")
' "${1}" "${2}" "${3}"
}

# Store exactly the addresses proven reachable before applying the managed-job
# labels. In dual-stack mode both families must exist and be independently used.
targets=()
for component in postgres clickhouse; do
    service="$("${k[@]}" get service -l "${selector},app.kubernetes.io/component=${component}" -o jsonpath='{.items[0].metadata.name}')"
    test -n "${service}"
    read -r -a addresses <<< "$("${k[@]}" get service "${service}" -o jsonpath='{range .spec.clusterIPs[*]}{@}{" "}{end}')"
    "${k[@]}" exec "${POD}" -- python -c '
import ipaddress, sys
expected = {"ipv4": {4}, "ipv6": {6}, "dual": {4, 6}}[sys.argv[1]]
actual = {ipaddress.ip_address(ip).version for ip in sys.argv[2:]}
assert actual == expected, (actual, expected)
print("PASS Service families", sys.argv[2:])
' "${KIND_IP_FAMILY}" "${addresses[@]}"
    "${k[@]}" exec "${POD}" -- python -c 'import socket,sys; print("DNS", sys.argv[1], socket.getaddrinfo(sys.argv[1], None))' "${service}"
    if [ "${component}" = postgres ]; then ports=(5432); else ports=(8123 9000); fi
    for address in "${addresses[@]}"; do
        for port in "${ports[@]}"; do
            probe "${address}" "${port}" allowed
            targets+=("${address}|${port}")
        done
    done
    pod="$("${k[@]}" get pod -l "${selector},app.kubernetes.io/component=${component}" -o jsonpath='{.items[0].metadata.name}')"
    # Exercise direct pod destinations too: custom routable internal IPv6 pod
    # ranges can differ from Service ranges and must be excluded independently.
    read -r -a pod_addresses <<< "$("${k[@]}" get pod "${pod}" -o jsonpath='{range .status.podIPs[*]}{@}{" "}{end}')"
    for address in "${pod_addresses[@]}"; do
        for port in "${ports[@]}"; do
            probe "${address}" "${port}" allowed
            targets+=("${address}|${port}")
        done
    done
    if [ "${component}" = postgres ]; then
        # shellcheck disable=SC2016 # Expand credentials inside the container only.
        "${k[@]}" exec "${pod}" -- sh -ec 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SHOW listen_addresses;"'
    else
        # shellcheck disable=SC2016 # Expand credentials inside the container only.
        "${k[@]}" exec "${pod}" -- sh -ec 'clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" --query "SELECT version()"'
        echo 'ClickHouse effective preprocessed listen_host:'
        "${k[@]}" exec "${pod}" -- clickhouse extract-from-config --config-file=/var/lib/clickhouse/preprocessed_configs/config.xml --key=listen_host
        if [ "${KIND_IP_FAMILY}" != ipv4 ]; then
            "${k[@]}" exec "${pod}" -- clickhouse extract-from-config --config-file=/var/lib/clickhouse/preprocessed_configs/config.xml --key='listen_host[1]'
        fi
    fi
    # Print actual kernel LISTEN sockets, including custom ports (hex encoded).
    # shellcheck disable=SC2016 # Shell and awk execute inside the container.
    "${k[@]}" exec "${pod}" -- sh -ec 'for table in /proc/net/tcp /proc/net/tcp6; do echo "$table"; awk '\''NR == 1 || $4 == "0A"'\'' "$table"; done'
done

# Selecting the real chart jobs policy must block private Service CIDRs in both
# families. A same-pod positive control above prevents false passes from CNI or
# image failures. Wait for asynchronous policy programming, then require three
# consecutive negative passes for all previously reachable addresses.
"${k[@]}" label pod "${POD}" app=nemo-job nhx.nvidia.com/managed_by=jobs-controller
sleep "${POLICY_SETTLE_SECONDS:-10}"
for attempt in 1 2 3; do
    echo "Egress-negative pass ${attempt}/3"
    for target in "${targets[@]}"; do
        probe "${target%|*}" "${target##*|}" blocked
    done
done
# DNS remains allowed by the chart's jobs egress exception after isolation.
"${k[@]}" exec "${POD}" -- python -c 'import socket; print("PASS isolated DNS", socket.getaddrinfo("kubernetes.default.svc", 443))'
# Prove the servers stayed available during the negative checks as well.
"${k[@]}" label pod "${POD}" app- nhx.nvidia.com/managed_by-
sleep "${POLICY_SETTLE_SECONDS:-10}"
for target in "${targets[@]}"; do
    probe "${target%|*}" "${target##*|}" allowed
done
echo "PASS ${KIND_IP_FAMILY}: dependency Service connectivity, listener evidence, and managed-job egress isolation"
