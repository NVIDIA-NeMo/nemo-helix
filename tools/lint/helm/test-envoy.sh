#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

if ! command -v docker >/dev/null 2>&1; then
  echo 'Docker is unavailable; skipping Envoy validation' >&2
  exit 0
fi

chart=${HELM_FOLDER:-k8s/helm}
release=${HELM_RELEASE_NAME:-nemo-helix}
image=${HELM_ENVOY_IMAGE:-docker.io/envoyproxy/envoy:v1.37.0}
tmp=$(mktemp -d)
cid=''
cleanup() {
  if [[ -n "$cid" ]]; then
    docker logs --tail 20 "$cid" >&2 || true
    docker rm -f "$cid" >/dev/null || true
  fi
  rm -rf "$tmp"
}
trap cleanup EXIT

render() {
  helm template "$release" "$chart" --set platformConfig.auth.enabled=true "$@"
}

validate_config() {
  render --show-only templates/proxy/envoy-configmap.yaml "$@" | yq -er '.data."envoy.yaml"' > "$tmp/envoy.yaml"
  chmod a+r "$tmp/envoy.yaml"
  docker run --rm -v "$tmp/envoy.yaml:/etc/envoy/envoy.yaml:ro" "$image" --mode validate -c /etc/envoy/envoy.yaml
}

# Use kubelet's rendered arguments and probe, without publishing any host ports.
verify_preferred_listeners() {
  local config ips port ready v6 expected_v6
  local -a args probe
  mkdir "$tmp/config"
  render --set networking.ipFamilyPolicy=PreferDualStack --show-only templates/proxy/envoy-deployment.yaml > "$tmp/pod.yaml"
  render --set networking.ipFamilyPolicy=PreferDualStack --show-only templates/proxy/envoy-configmap.yaml > "$tmp/configmap.yaml"
  for config in envoy.yaml envoy-ipv4.yaml; do
    KEY="$config" yq -er '.data[strenv(KEY)]' "$tmp/configmap.yaml" > "$tmp/config/$config"
  done
  chmod a+rx "$tmp/config"
  chmod a+r "$tmp/config/"*.yaml
  mapfile -d '' -t args < <(yq -0 '.spec.template.spec.containers[0].args[]' "$tmp/pod.yaml")
  mapfile -d '' -t probe < <(yq -0 '.spec.template.spec.containers[0].readinessProbe.exec.command[]' "$tmp/pod.yaml")
  port=$(yq -er '.spec.template.spec.containers[0].ports[] | select(.name == "proxy").containerPort' "$tmp/pod.yaml")
  for ips in '10.0.0.1' '10.0.0.1,fd00::1'; do
    cid=$(docker run -d --network none --cap-drop ALL --user 65534:65534 \
      -v "$tmp/config:/etc/envoy:ro" -e POD_IPS="$ips" "$image" "${args[@]}")
    ready=false
    for _ in {1..20}; do
      if docker exec "$cid" "${probe[@]}"; then ready=true; break; fi
      sleep 0.25
    done
    "$ready" || { echo "Envoy readiness failed for POD_IPS=$ips" >&2; return 1; }
    docker exec "$cid" bash -ec 'exec 3<>/dev/tcp/127.0.0.1/"$1"' -- "$port"
    v6=false
    if docker exec "$cid" bash -ec 'exec 3<>/dev/tcp/::1/"$1"' -- "$port"; then v6=true; fi
    expected_v6=false
    [[ "$ips" != *:* ]] || expected_v6=true
    if [[ "$v6" != "$expected_v6" ]]; then
      echo "Unexpected IPv6 listener ($v6) for POD_IPS=$ips" >&2
      return 1
    fi
    docker rm -f "$cid" >/dev/null
    cid=''
  done
}

docker pull "$image"
validate_config
for profile in 28-ipv4 29-ipv6 30-dual-stack; do
  validate_config -f "$chart/ci/$profile.yaml"
done
verify_preferred_listeners
