<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Worktree-source kind CPU end-to-end verification

This is a **recipe to run on a capable host, not a record of a successful full
platform run**. The dependency/stand-in results in [IP_FAMILY_SMOKE.md](IP_FAMILY_SMOKE.md)
do not establish full platform acceptance. On the original verification host,
the source API build stopped at the policy-WASM Alpine `apk` stage because HTTPS
to `dl-cdn.alpinelinux.org` reset connections. Public IPv6 TCP also failed from
an unmanaged control pod. Those two acceptance gates remain blocked until this
recipe succeeds elsewhere. Never substitute a Python/ClickHouse stand-in and
report that as the real API, controller, or job passing.

Run from this checkout's root in Bash. Read root `AGENTS.md` and `SETUP.md` first.
Use a fresh, unique kind cluster and an isolated kubeconfig for each family;
never change existing clusters or host sysctls. Run IPv6 first, IPv4 as a
regression, then dual. Stop and retain diagnostics on any failed command.

## 1. Prerequisites and source images

Required: working Docker/Buildx, kind, kubectl, Helm, jq, curl, OpenSSL, and the
source-development toolchain from `SETUP.md`. Bootstrap the **current checkout**
with `make bootstrap`, then activate Flox (`flox -q activate`) before running uv.
Do not borrow another checkout's environment. On a preinstalled system toolchain,
use the documented `TOOLCHAIN=system` bootstrap alternative instead.

Allow substantial disk, memory, and build time. The source graph downloads OS
packages, Python dependencies, Go/OPA tools, Studio dependencies, and an embedding
model. Registry/package authentication and restricted outbound networking are
separate prerequisites, not reasons to skip image verification. A native Linux
host with working IPv6 forwarding/egress is needed for the IPv6 public-egress
gate; this document does not enable or tune host networking.

`local_build_and_upgrade.sh` targets **minikube** and changes its Docker context;
do not run it for kind. Its source build is `docker buildx bake docker-cpu`.
For kind, use the equivalent single-platform **load** target from `Makefile`, also
used by `.github/workflows/ci.yaml`'s `build-cpu-smoke-images` job:

```bash
set -euo pipefail
export IMAGE_REGISTRY=docker.io/nhx-family-local
export BAKE_TAG="family-$(git rev-parse --short HEAD)-$(date +%s)"
export CI_COMMIT_SHA="$(git rev-parse HEAD)"
export BUILD_ARCH="linux/$(uname -m | sed 's/x86_64/amd64/;s/aarch64/arm64/')"
# Build worktree bases, not published prebuilt bases or registry build caches.
export USE_PREBUILT_BASES="" BAKE_CACHE_SOURCE_BRANCH="" BAKE_CACHE_TARGET_BRANCH=""
export NHX_API_RUNTIME_BASE=nhx-python-base
export NHX_CPU_TASKS_RUNTIME_BASE=nhx-python-base
export NHX_CORE_RUNTIME_BASE=nhx-python-base
make docker-load TARGET=docker-cpu

images=(nhx-api nhx-tasks nhx-tasks-openshell nhx-gym-tasks nhx-builder-tasks nhx-kaniko)
for image in "${images[@]}"; do
  docker image inspect "${IMAGE_REGISTRY}/${image}:${BAKE_TAG}" \
    --format '{{.Id}} {{.Os}}/{{.Architecture}}'
done
```

`docker-cpu` defines those exact six source artifacts in `docker-bake.hcl`.
The chart runs **both API and core-controller from `nhx-api`**; a separate
`nhx-core` image is not required for this path. The representative job below
runs the real `nhx-tasks` artifact. No images are pushed. A unique tag prevents
accidentally testing a stale locally cached release image. Preserve the source
revision, dirty-worktree diff if any, build logs, and the inspected image IDs.

## 2. Unique family-aware, policy-enforcing cluster

```bash
export KIND_IP_FAMILY=ipv6             # repeat later with ipv4, then dual
export KIND_CLUSTER_NAME="nhx-source-${KIND_IP_FAMILY}-$(date +%s)-${RANDOM}"
run_dir="$(mktemp -d)"
export KUBECONFIG="${run_dir}/kubeconfig"
export KUBE_CONTEXT="kind-${KIND_CLUSTER_NAME}"
export NAMESPACE=nhx-family-e2e KUBE_NAMESPACE=nhx-family-e2e
export HELM_RELEASE_NAME=nemo-helix
export KIND_ENABLE_NETWORK_POLICIES=true KIND_ENABLE_GATEWAY=false
export KIND_CREATE_PLATFORM_SECRETS=false
# In this dedicated test shell, do not request pull secrets we are not creating.
# Source builds above must already have finished with any required build auth.
unset NGC_API_KEY GITHUB_TOKEN
bash e2e/k8s/scripts/setup_local_kind_cpu.sh
# No Gateway in this recipe; do not leave a Gateway readiness gate configured.
unset KUBE_GATEWAY_NAME KUBE_HTTPROUTE_NAME NHX_E2E_CLUSTER_URL

for image in "${images[@]}"; do
  kind load docker-image --name "${KIND_CLUSTER_NAME}" \
    "${IMAGE_REGISTRY}/${image}:${BAKE_TAG}"
done
kubectl --context "${KUBE_CONTEXT}" -n kube-system rollout status ds/calico-node --timeout=5m
kubectl --context "${KUBE_CONTEXT}" get nodes -o wide
```

Use one cluster at a time if the host cannot boot more nodes. Preserve failures;
do not fix inotify, forwarding, or other host limits by silently changing sysctls.

## 3. Real platform install with local runtime/task images

Use the existing kind CPU values, **not** `ip-family-smoke.yaml` (which disables
API/core). This small runtime overlay keeps the normal services/controllers,
real PostgreSQL and ClickHouse, and source-image task execution. It disables
only optional Gateway routing, Volcano integration, and provider-dependent
workloads not selected by the representative CPU job.

```bash
case "${KIND_IP_FAMILY}" in
  ipv4) families='[IPv4]'; policy=SingleStack ;;
  ipv6) families='[IPv6]'; policy=SingleStack ;;
  dual) families='[IPv4, IPv6]'; policy=RequireDualStack ;;
  *) exit 1 ;;
esac
cat > "${run_dir}/runtime.yaml" <<EOF
global:
  ipFamilyPolicy: ${policy}
  ipFamilies: ${families}
existingSecret: ""
ngcAPIKey: local-cpu-no-provider
secrets:
  defaultEncryptionKey:
    value: $(openssl rand -base64 32)
httpRoute:
  enabled: false
networkPolicies:
  enabled: true
postgresql:
  persistence:
    storageClass: standard
core:
  storage:
    storageClass: standard
platformConfig:
  auth:
    enabled: false
  jobs:
    executor_defaults:
      kubernetes_job:
        default_task_image: ${IMAGE_REGISTRY}/nhx-tasks:${BAKE_TAG}
        launcher_image: ${IMAGE_REGISTRY}/nhx-api:${BAKE_TAG}
EOF
export HELM_VALUES="$PWD/e2e/k8s/values/kind.yaml"
export HELM_EXTRA_ARGS="-f ${run_dir}/runtime.yaml"
export NHX_E2E_REGISTRY="${IMAGE_REGISTRY}" NHX_E2E_TAG="${BAKE_TAG}"
export NHX_E2E_PULL_POLICY=Never REQUIRE_NHX_E2E_IMAGES=true
export POSTGRES_IMAGE=docker.io/library/postgres
export BUSYBOX_IMAGE=docker.io/library/busybox:stable
bash e2e/k8s/scripts/install_helm_e2e.sh

kubectl -n "${NAMESPACE}" rollout status deployment/nemo-helix-api --timeout=5m
kubectl -n "${NAMESPACE}" rollout status deployment/nemo-helix-core-controller --timeout=5m
kubectl -n "${NAMESPACE}" get pods,svc,endpointslices,pvc -o wide
kubectl -n "${NAMESPACE}" logs deployment/nemo-helix-core-controller --tail=100
helm get values "${HELM_RELEASE_NAME}" -n "${NAMESPACE}" --all > "${run_dir}/installed-values.yaml"
kubectl -n "${NAMESPACE}" get configmap nemo-helix-config -o yaml > "${run_dir}/platform-configmap.yaml"
```

Do not put whitespace in `run_dir`: the install helper splits `HELM_EXTRA_ARGS`
on spaces. Its supported image variables override `api.image`, `core.image`,
`platformConfig.platform.image_registry`, and `platformConfig.platform.image_tag`.
The overlay explicitly overrides the CPU execution profile's `default_task_image`
and launcher too. The pytest command below supplies the same registry/tag for
its **explicit** `ContainerSpec.image`; this is essential because an explicit
step image takes precedence over `default_task_image`. The source task image
includes the launcher dependencies. BusyBox permissions containers and the
PostgreSQL/ClickHouse/Envoy images are public upstream images, not private Helix
task images. Kubelet's normal non-`latest` task-image policy is `IfNotPresent`;
loading the exact task tag into every kind node is required. API/core use `Never`
so a missing local source image fails instead of pulling another build.

This does **not** select GPU training/customizer/safe-synthesizer, DeepAgents,
OpenShell, model-download, or builder workloads. Their unrelated image defaults
are not evidence that those features were tested. The six CPU artifacts are
loaded, but only the artifacts actually exercised by the following test count.
No real NGC/model-provider key is required for this CPU echo job. The setup
commands clear credential variables only in the dedicated test shell so the
install helper does not reference private pull secrets that were never created.
Do not replace
the test-only placeholder key with a fake production credential claim.

## 4. Real API requests through every Service family

Create a public-image **client**, not a replacement API server. Label it as a
same-release client so the chart API ingress policy permits its requests:

```bash
probe="source-api-client-${RANDOM}"
kubectl -n "${NAMESPACE}" run "${probe}" --image=python:3.12-slim \
  --labels="app.kubernetes.io/instance=${HELM_RELEASE_NAME},app.kubernetes.io/name=nemo-helix" \
  --restart=Never --command -- sleep 3600
kubectl -n "${NAMESPACE}" wait --for=condition=Ready "pod/${probe}" --timeout=3m
check_api_families() {
  local targets
  targets="$(kubectl -n "${NAMESPACE}" get svc "$@" -o json | jq -c \
    '(if .kind == "List" then .items else [.] end) | map({name:.metadata.name, ips:.spec.clusterIPs, port:.spec.ports[0].port})')"
  kubectl -n "${NAMESPACE}" exec -i "${probe}" -- python - "${KIND_IP_FAMILY}" "${targets}" <<'PY'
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
```

The Python probe explicitly uses **every literal Service address**. DNS alone
or a host port-forward can select only one family and cannot establish dual
acceptance. Save the Service/EndpointSlice addresses and the probe output.

## 5. Actual controller-launched CPU job, including logs

Port-forward only for the host pytest client; job pods still call the actual
in-cluster API. Keep this shell alive and stop only this recorded forwarder PID:

```bash
kubectl -n "${NAMESPACE}" port-forward service/nemo-helix-api 18080:8080 \
  > "${run_dir}/api-port-forward.log" 2>&1 &
forward_pid=$!
export NHX_BASE_URL=http://127.0.0.1:18080
for attempt in {1..60}; do
  if curl --noproxy '*' -fsS "${NHX_BASE_URL}/health/ready"; then break; fi
  sleep 2
done
curl --noproxy '*' -fsS "${NHX_BASE_URL}/health/ready"
kubectl -n "${NAMESPACE}" get pods -l nhx.nvidia.com/managed_by=jobs-controller \
  --watch -o json > "${run_dir}/job-pods-watch.json" &
pod_watch_pid=$!
uv run --frozen pytest e2e/test_jobs.py::test_basic_platform_job_lifecycle \
  -v --run-e2e --kubernetes --cluster-url "${NHX_BASE_URL}" \
  --registry "${IMAGE_REGISTRY}" --tag "${BAKE_TAG}" \
  --internal-host "nemo-helix-api.${NAMESPACE}.svc.cluster.local:8080"
kill "${forward_pid}" "${pod_watch_pid}"
unset NHX_BASE_URL
```

This exact existing test creates a real container step using
`image("nhx-tasks")`, requires the job to reach `completed`, and checks stored
step logs for `Hello from e2e test!`. It is not the hello-world lifecycle test
whose E2E backend can auto-complete without executing task code. Watch workload
creation in a second terminal with the same kubeconfig:

```bash
kubectl -n "${NAMESPACE}" get pods -l nhx.nvidia.com/managed_by=jobs-controller -w
```

Save job/pod specs and task image IDs while the workload runs (completed jobs can
be cleaned up quickly). Require a source-tagged task container and API-image
launcher/init containers where configured, no private published task fallback,
real completion, and retrieved logs. API/controller pod readiness alone is not
controller-operation acceptance. A skipped or image-pull-failed pytest is not a
pass. Optional provider/GPU tests are outside this CPU gate.

## 6. Real Envoy -> real API, both frontend families

The chart renders Envoy only with auth enabled. After the unauthenticated CPU
job test, enable the **real API's embedded auth**, not an API stand-in, and probe
the public readiness endpoint through Envoy. This is edge/listener/DNS-upstream
acceptance, **not a complete authenticated-user/OIDC acceptance test**.

```bash
helm upgrade "${HELM_RELEASE_NAME}" k8s/helm -n "${NAMESPACE}" --reuse-values \
  --set platformConfig.auth.enabled=true \
  --set platformConfig.auth.policy_decision_point_provider=embedded \
  --set platformConfig.auth.admin_email=admin@example.com \
  --set envoyProxy.enabled=true --wait --timeout 5m
kubectl -n "${NAMESPACE}" rollout status deployment/nemo-helix-api --timeout=5m
kubectl -n "${NAMESPACE}" rollout status deployment/nemo-helix-core-controller --timeout=5m
kubectl -n "${NAMESPACE}" rollout status deployment/nemo-helix-envoy --timeout=5m
check_api_families nemo-helix-api nemo-helix-envoy
kubectl -n "${NAMESPACE}" get configmap nemo-helix-envoy \
  -o jsonpath='{.data.envoy\.yaml}'
# Live admin evidence from a real Envoy pod (no stand-in Service).
admin_host="$(kubectl -n "${NAMESPACE}" get pod -l app.kubernetes.io/component=nhx-envoy -o jsonpath='{.items[0].status.podIP}')"
admin_port="$(kubectl -n "${NAMESPACE}" get deployment nemo-helix-envoy -o jsonpath='{.spec.template.spec.containers[0].ports[?(@.name=="admin")].containerPort}')"
kubectl -n "${NAMESPACE}" exec -i "${probe}" -- python - "${admin_host}" "${admin_port}" "${KIND_IP_FAMILY}" <<'PY'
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
```

`--reuse-values` is intentional **only within the same chart revision** here,
to retain the verified local-image overrides and random encryption key. For a
new chart revision/defaults, use explicit layered values instead; reuse-values
can retain obsolete network-policy defaults. Verify the installed Envoy's
upstream is `nemo-helix-api:8080`, not a stand-in; DNS lookup family is `V6_ONLY`
for IPv6 and `ALL` for dual. Collect live Envoy admin `/listeners?format=json`
and `/clusters?format=json` as in `smoke_envoy_ip_families.sh`, but **do not run
that stand-in script against this installation**: it deliberately refuses to
overwrite the existing real API Service. Readiness must return the real API's
JSON through each Envoy Service address. Host port-forward success is insufficient.

## 7. CNI-enforced private denial and public-egress positive controls

Run the reusable dependency negative test against this **full real release**:

```bash
bash e2e/k8s/scripts/smoke_ip_families.sh
```

It asserts the exact Service families, SQL and actual DB/ClickHouse listeners,
positive TCP controls, three consecutive private-address negatives after
managed-job labels select the actual chart jobs-egress policy, working DNS under
isolation, and TCP recovery after removing the labels. It requires Calico, so
kindnet's non-enforcement cannot silently pass. The API's same-release ingress
policy and the jobs platform-API egress exception are separate from the denied
private database destinations.

Also require public TCP connectivity **before and after** managed-job isolation.
The addresses below are public Cloudflare endpoints; use approved reachable
public endpoints instead if your environment restricts them. Do not count an
unreachable public IPv6 positive control as a policy pass:

```bash
for phase in unmanaged managed; do
  if [ "${phase}" = managed ]; then
    kubectl -n "${NAMESPACE}" label pod "${probe}" app=nemo-job nhx.nvidia.com/managed_by=jobs-controller
    sleep 10
  fi
  kubectl -n "${NAMESPACE}" exec -i "${probe}" -- python - "${KIND_IP_FAMILY}" "${phase}" <<'PY'
import socket, sys
hosts = {"ipv4": ["1.1.1.1"], "ipv6": ["2606:4700:4700::1111"],
         "dual": ["1.1.1.1", "2606:4700:4700::1111"]}[sys.argv[1]]
for host in hosts:
    with socket.create_connection((host, 443), timeout=5):
        print("PASS public egress", sys.argv[2], host)
PY
done
# Managed-job isolation must still permit the actual platform API on each family.
check_api_families nemo-helix-api
kubectl -n "${NAMESPACE}" label pod "${probe}" app- nhx.nvidia.com/managed_by-
```

Acceptance checklist:

- [ ] Source image build/load and exact runtime image IDs recorded.
- [ ] Real API, controller, PostgreSQL, ClickHouse ready; no image-pull failures.
- [ ] Real API Service requests pass on every requested family.
- [ ] Representative controller-launched source task completes and logs arrive.
- [ ] Real Envoy forwards to the real API on every requested frontend family;
      live upstream address-family evidence is recorded.
- [ ] Managed-job private IPv4/ULA egress denied with same-target positive and
      restored-connectivity controls; isolated DNS and platform API work.
- [ ] Public IPv6 (and IPv4 when applicable) connects from both control and
      isolated managed-job pods. A missing host/external IPv6 route blocks this gate.
- [ ] For a CNI/VPC using globally routable *internal* IPv6 ranges, add those
      prefixes to `networkPolicies.jobs.externalEgress.ipv6IPBlocks[].except`,
      then run equivalent real reachable-target positive/isolated-negative tests.
      ULA denial does not prove arbitrary GUA denial; an untested custom exception
      remains unaccepted. These prefixes cannot be inferred safely by the chart.

The separate IPv6 defaults are gated by explicit IPv6/dual global chart settings;
legacy omitted globals do not add a new IPv6 external allow. Exclusions for other
special ranges require their own reachable-target controls; do not claim blanket
loopback/link-local/GUA validation from the private Service test.

## 8. Evidence and cleanup

Keep logs under `run_dir`: build/image inspect output, Helm values/manifests,
API/controller logs, actual job completion/logs/image IDs, per-family HTTP output,
CNI policy YAML, positive/negative/public-egress results, and failures. Capture
`kubectl -n "${NAMESPACE}" get events --sort-by=.lastTimestamp` on failure.
Label optional image/auth/provider/Gateway/host-network blockers separately.
No Gateway, OpenShift, GPU, or disabled-ClickHouse acceptance is implied here.

Only after collecting evidence, delete the client and **only your own cluster**:

```bash
kubectl -n "${NAMESPACE}" delete pod "${probe}" --ignore-not-found
kind delete cluster --name "${KIND_CLUSTER_NAME}"
```

Repeat with a new unique cluster for each remaining family. Do not commit local
kubeconfigs, generated encryption keys, credential files, or logs containing
secrets. This recipe has not itself completed on the original blocked host.
