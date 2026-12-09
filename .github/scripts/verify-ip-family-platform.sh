#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Check Service connectivity, job execution, and egress policy after the kind platform install.
# No stand-ins, cluster deletion, host networking changes, or image publishing.
set -euo pipefail
: "${KUBE_CONTEXT:?}"
: "${KIND_IP_FAMILY:?}"
: "${NHX_E2E_REGISTRY:?}"
: "${NHX_E2E_TAG:?}"
export NAMESPACE="${NAMESPACE:-nemo-helix}"
export HELM_RELEASE_NAME="${HELM_RELEASE_NAME:-nemo-helix}"
evidence="${IP_FAMILY_EVIDENCE_DIR:-ip-family-evidence}"
mkdir -p "${evidence}"
git rev-parse HEAD > "${evidence}/revision.txt"
git diff > "${evidence}/worktree.diff"
k=(kubectl --context "${KUBE_CONTEXT}" -n "${NAMESPACE}")
probe="source-api-client-${RANDOM}"
forward_pid=""
watch_pid=""
cleanup() {
    local status=$?
    if [ -n "${forward_pid}" ]; then kill "${forward_pid}" || true; fi
    if [ -n "${watch_pid}" ]; then kill "${watch_pid}" || true; fi
    # Keep cluster resources on failure; diagnostic collection runs in CI always().
    echo "Platform gate exit ${status}; evidence: ${evidence}; probe: ${probe}"
}
trap cleanup EXIT
"${k[@]}" rollout status deployment/nemo-helix-api --timeout=5m
"${k[@]}" rollout status deployment/nemo-helix-core-controller --timeout=5m
"${k[@]}" get pods,svc,endpointslices -o yaml > "${evidence}/initial-resources.yaml"
"${k[@]}" run "${probe}" --image=python:3.12-slim \
    --labels="app.kubernetes.io/instance=${HELM_RELEASE_NAME},app.kubernetes.io/name=nemo-helix" \
    --restart=Never --command -- sleep 3600
"${k[@]}" wait --for=condition=Ready "pod/${probe}" --timeout=3m
check_api_families() {
    local targets
    targets="$("${k[@]}" get svc "$@" -o json | jq -c \
        '(if .kind == "List" then .items else [.] end) | map({name:.metadata.name, ips:.spec.clusterIPs, port:.spec.ports[0].port})')"
    "${k[@]}" exec -i "${probe}" -- python - "${KIND_IP_FAMILY}" "${targets}" <<'PY'
import http.client, ipaddress, json, sys
expected = {"ipv4": {4}, "ipv6": {6}, "dual": {4, 6}}[sys.argv[1]]
for service in json.loads(sys.argv[2]):
    assert {ipaddress.ip_address(ip).version for ip in service["ips"]} == expected
    for ip in service["ips"]:
        conn = http.client.HTTPConnection(ip, service["port"], timeout=10)
        conn.request("GET", "/health/ready")
        response = conn.getresponse()
        body = response.read()
        assert response.status == 200 and json.loads(body)["status"] == "ready", (ip, response.status, body)
        print("PASS real API readiness", service["name"], ip, body)
        conn.close()
PY
}
check_api_families nemo-helix-api
"${k[@]}" port-forward --address 127.0.0.1 service/nemo-helix-api :8080 > "${evidence}/port-forward.log" 2>&1 &
forward_pid=$!
# Use the port allocated by this kubectl process, not a possibly unrelated local API.
for _ in {1..60}; do
    kill -0 "$forward_pid" || { echo 'API port-forward exited' >&2; exit 1; }
    local_port=$(awk '/^Forwarding from 127\.0\.0\.1:[0-9]+ -> / {sub(/.*:/, "", $3); print $3; exit}' "${evidence}/port-forward.log")
    if [[ "$local_port" =~ ^[0-9]+$ ]] && curl --noproxy '*' -fsS "http://127.0.0.1:${local_port}/health/ready"; then break; fi
    sleep 2
done
: "${local_port:?API port-forward did not report a local port}"
kill -0 "$forward_pid"
export NHX_BASE_URL="http://127.0.0.1:${local_port}"
curl --noproxy '*' -fsS "${NHX_BASE_URL}/health/ready"
"${k[@]}" get pods -l nhx.nvidia.com/managed_by=jobs-controller --watch -o json \
    > "${evidence}/job-pods-watch.json" &
watch_pid=$!
uv run --frozen pytest e2e/test_jobs.py::test_basic_platform_job_lifecycle \
    -v --run-e2e --kubernetes --cluster-url "${NHX_BASE_URL}" \
    --registry "${NHX_E2E_REGISTRY}" --tag "${NHX_E2E_TAG}" \
    --internal-host "nemo-helix-api.${NAMESPACE}.svc.cluster.local:8080" \
    --junitxml="${evidence}/job.xml"
uv run --frozen python .github/scripts/check_junit_no_skips.py "${evidence}/job.xml" --expect-tests 1
bash e2e/k8s/scripts/smoke_ip_families.sh

# Hosted runners do not guarantee public IPv6 routing. The in-cluster checks
# above still require IPv6 connectivity and isolation on every IPv6 lane.
for phase in unmanaged managed; do
    if [ "${phase}" = managed ]; then
        "${k[@]}" label pod "${probe}" app=nemo-job nhx.nvidia.com/managed_by=jobs-controller
        sleep 10
    fi
    if [[ "${KIND_IP_FAMILY}" != ipv6 ]]; then
        "${k[@]}" exec "${probe}" -- python -c 'import socket; socket.create_connection(("1.1.1.1", 443), timeout=5).close()'
        echo "PASS public IPv4 egress (${phase})"
    fi
done
check_api_families nemo-helix-api
"${k[@]}" label pod "${probe}" app- nhx.nvidia.com/managed_by-

helm --kube-context "${KUBE_CONTEXT}" upgrade "${HELM_RELEASE_NAME}" k8s/helm -n "${NAMESPACE}" --reuse-values \
    --set platformConfig.auth.enabled=true \
    --set platformConfig.auth.policy_decision_point_provider=embedded \
    --set platformConfig.auth.admin_email=admin@example.com \
    --set envoyProxy.enabled=true --set envoyProxy.service.exposeAdminPort=true --wait --timeout 5m
"${k[@]}" rollout status deployment/nemo-helix-api --timeout=5m
"${k[@]}" rollout status deployment/nemo-helix-core-controller --timeout=5m
"${k[@]}" rollout status deployment/nemo-helix-envoy --timeout=5m
check_api_families nemo-helix-api nemo-helix-envoy
admin_host="$("${k[@]}" get pod -l app.kubernetes.io/component=nhx-envoy -o jsonpath='{.items[0].status.podIP}')"
admin_port="$("${k[@]}" get deployment nemo-helix-envoy -o jsonpath='{.spec.template.spec.containers[0].ports[?(@.name=="admin")].containerPort}')"
"${k[@]}" exec -i "${probe}" -- python - "${admin_host}" "${admin_port}" "${KIND_IP_FAMILY}" <<'PY'
import http.client, ipaddress, json, sys
host, port, family = sys.argv[1:]
for path in ("/listeners?format=json", "/clusters?format=json"):
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    conn.request("GET", path)
    response = conn.getresponse()
    assert response.status == 200, response.status
    data = json.loads(response.read())
    print(path, json.dumps(data))
    if path.startswith("/clusters"):
        backend = next(c for c in data["cluster_statuses"] if c["name"] == "backend_cluster")
        versions = {ipaddress.ip_address(h["address"]["socket_address"]["address"]).version for h in backend["host_statuses"]}
        assert versions == {"ipv4": {4}, "ipv6": {6}, "dual": {4, 6}}[family], versions
    conn.close()
PY
"${k[@]}" get pods,svc,endpointslices,networkpolicies -o yaml > "${evidence}/final-resources.yaml"
echo "PASS real platform ${KIND_IP_FAMILY} gates"
