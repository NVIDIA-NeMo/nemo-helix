#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Public-image Envoy smoke with ClickHouse /ping as an EXPLICIT API STAND-IN.
# Does not exercise Helix API/auth. Install ip-family-smoke.yaml with
# platformConfig.auth.enabled=true and api.service.port=8123 first.
set -euo pipefail
: "${KUBE_CONTEXT:?Set the disposable kind cluster context}"
: "${KIND_IP_FAMILY:?Set ipv4, ipv6, or dual}"
case "${KUBE_CONTEXT}" in kind-*) ;; *) exit 1 ;; esac
case "${KIND_IP_FAMILY}" in
    ipv4) families='[IPv4]'; policy=SingleStack ;;
    ipv6) families='[IPv6]'; policy=SingleStack ;;
    dual) families='[IPv4, IPv6]'; policy=RequireDualStack ;;
    *) exit 1 ;;
esac
NAMESPACE="${NAMESPACE:-ip-smoke}"
HELM_RELEASE_NAME="${HELM_RELEASE_NAME:-ip-smoke}"
k=(kubectl --context "${KUBE_CONTEXT}" -n "${NAMESPACE}")
selector="app.kubernetes.io/instance=${HELM_RELEASE_NAME}"
postgres="$("${k[@]}" get svc -l "${selector},app.kubernetes.io/component=postgres" -o jsonpath='{.items[0].metadata.name}')"
backend="${postgres%-postgres}-api"
proxy="$("${k[@]}" get svc -l "${selector},app.kubernetes.io/component=nhx-envoy" -o jsonpath='{.items[0].metadata.name}')"
POD="envoy-family-probe-$(date +%s)-${RANDOM}"
# create (not apply): never overwrite an actual API Service.
"${k[@]}" create -f - <<EOF
apiVersion: v1
kind: Service
metadata:
  name: ${backend}
  labels:
    e2e.nvidia.com/role: clickhouse-api-stand-in
spec:
  ipFamilyPolicy: ${policy}
  ipFamilies: ${families}
  selector:
    app.kubernetes.io/instance: ${HELM_RELEASE_NAME}
    app.kubernetes.io/component: clickhouse
  ports:
    - name: stand-in-http
      port: 8123
      targetPort: 8123
EOF
cleanup() { "${k[@]}" delete svc "${backend}" --ignore-not-found >/dev/null; "${k[@]}" delete pod "${POD}" --ignore-not-found --wait=false >/dev/null; }
trap cleanup EXIT
"${k[@]}" rollout status "deployment/${proxy}" --timeout=3m
"${k[@]}" run "${POD}" --image="${SMOKE_IMAGE:-docker.io/library/python:3.12-slim}" --restart=Never --command -- sleep 600
"${k[@]}" wait --for=condition=Ready "pod/${POD}" --timeout=3m
read -r -a addresses <<< "$("${k[@]}" get svc "${proxy}" -o jsonpath='{range .spec.clusterIPs[*]}{@}{" "}{end}')"
port="$("${k[@]}" get svc "${proxy}" -o jsonpath='{.spec.ports[0].port}')"
"${k[@]}" exec "${POD}" -- python -c '
import http.client, ipaddress, sys, time
family, port, *addresses = sys.argv[1:]
assert {ipaddress.ip_address(ip).version for ip in addresses} == {"ipv4": {4}, "ipv6": {6}, "dual": {4, 6}}[family]
for address in addresses:
    for attempt in range(30):
        try:
            conn = http.client.HTTPConnection(address, int(port), timeout=3)
            conn.request("GET", "/ping")
            response = conn.getresponse()
            body = response.read()
            assert response.status == 200 and body.strip() == b"Ok.", (response.status, body)
            print(f"PASS Envoy {address}:{port} -> STRICT_DNS ClickHouse API STAND-IN /ping: {body!r}")
            break
        except (OSError, AssertionError):
            if attempt == 29:
                raise
            time.sleep(2)
        finally:
            conn.close()
' "${KIND_IP_FAMILY}" "${port}" "${addresses[@]}"
admin_host="$("${k[@]}" get pod -l "${selector},app.kubernetes.io/component=nhx-envoy" -o jsonpath='{.items[0].status.podIP}')"
admin_port="$("${k[@]}" get deployment "${proxy}" -o jsonpath='{.spec.template.spec.containers[0].ports[?(@.name=="admin")].containerPort}')"
"${k[@]}" exec "${POD}" -- python -c '
import http.client, ipaddress, json, sys
host, port, family = sys.argv[1:]
for path in ("/listeners?format=json", "/clusters?format=json"):
    conn = http.client.HTTPConnection(host, int(port), timeout=5)
    conn.request("GET", path)
    response = conn.getresponse()
    assert response.status == 200, response.status
    data = json.loads(response.read())
    print("Envoy admin evidence", path, json.dumps(data))
    if path.startswith("/clusters"):
        backend = next(c for c in data["cluster_statuses"] if c["name"] == "backend_cluster")
        versions = {ipaddress.ip_address(h["address"]["socket_address"]["address"]).version for h in backend["host_statuses"]}
        assert versions == {"ipv4": {4}, "ipv6": {6}, "dual": {4, 6}}[family], versions
    conn.close()
' "${admin_host}" "${admin_port}" "${KIND_IP_FAMILY}"
"${k[@]}" get configmap "${proxy}" -o jsonpath='{.data.envoy\.yaml}'
echo "PASS Envoy listener and DNS upstream (${KIND_IP_FAMILY}); API/auth NOT exercised"
