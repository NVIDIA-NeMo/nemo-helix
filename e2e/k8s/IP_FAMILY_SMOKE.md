<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Disposable kind IP-family smoke

For the worktree-source build, real API/controller/job, and real Envoy follow-up,
use [IP_FAMILY_E2E.md](IP_FAMILY_E2E.md). The stand-in smoke below is not that
full end-to-end test.

This smoke uses the **real chart**, PostgreSQL, ClickHouse, Envoy, and Calico.
It needs Docker, kind, kubectl, Helm, curl, and outbound public image access; no
NGC credentials are needed. It is a **dependency/networking smoke, not a full
Helix API/core/auth test**. The Envoy check uses ClickHouse `/ping` as an explicitly
labelled API stand-in; it does not replace the Helix image with a fake API image.

Read root `AGENTS.md` and `SETUP.md` first. Run from the repository root. Use one
unique cluster at a time, an isolated kubeconfig, and never change host sysctls or
reuse someone else's cluster. A low host inotify limit can prevent additional
kind nodes from booting; remove only your own completed test cluster and retry,
or report that host prerequisite separately.

Choose `ipv6` first, then repeat with `ipv4` and `dual`:

```bash
export KIND_IP_FAMILY=ipv6
export KIND_CLUSTER_NAME="nhx-ip-smoke-${KIND_IP_FAMILY}-$(date +%s)-${RANDOM}"
run_dir="$(mktemp -d)"
export KUBECONFIG="${run_dir}/kubeconfig"
export KUBE_CONTEXT="kind-${KIND_CLUSTER_NAME}"
export KIND_ENABLE_NETWORK_POLICIES=true
export KIND_ENABLE_GATEWAY=false
export KIND_CREATE_PLATFORM_SECRETS=false
bash e2e/k8s/scripts/setup_local_kind_cpu.sh

case "${KIND_IP_FAMILY}" in
  ipv4) family_args=(--set global.ipFamilyPolicy=SingleStack --set 'global.ipFamilies[0]=IPv4') ;;
  ipv6) family_args=(--set global.ipFamilyPolicy=SingleStack --set 'global.ipFamilies[0]=IPv6') ;;
  dual) family_args=(--set global.ipFamilyPolicy=RequireDualStack --set 'global.ipFamilies[0]=IPv4' --set 'global.ipFamilies[1]=IPv6') ;;
esac
helm upgrade --install ip-smoke k8s/helm --kube-context "${KUBE_CONTEXT}" \
  --namespace ip-smoke --create-namespace \
  -f e2e/k8s/values/ip-family-smoke.yaml "${family_args[@]}" \
  --set platformConfig.auth.enabled=true --set api.service.port=8123 \
  --wait --timeout 5m
bash e2e/k8s/scripts/smoke_ip_families.sh
bash e2e/k8s/scripts/smoke_envoy_ip_families.sh

# Collect evidence before deleting only the cluster created above.
kubectl --context "${KUBE_CONTEXT}" -n ip-smoke get pods,svc,endpointslices -o wide
kind delete cluster --name "${KIND_CLUSTER_NAME}"
```

The dependency smoke requires the real chart jobs-egress policy and a ready
Calico daemonset. It asserts exactly the requested Service IP families; probes
**every** PostgreSQL and ClickHouse Service address (including both dual-stack
addresses); resolves their DNS names; executes SQL; and prints actual kernel
TCP listeners plus PostgreSQL `SHOW listen_addresses`. It then labels the same
previously successful probe pod as a managed job, requires three consecutive
TCP rejection/timeout checks against every previously reachable dependency
address, verifies DNS still works under isolation, then removes the managed-job
labels and proves those same TCP targets are reachable again. Thus a missing client,
broken image, wrong address, or absent NetworkPolicy cannot count as a passing
egress-negative test.

The Envoy smoke creates a temporary API-named Service selecting ClickHouse,
using `create` so it refuses to overwrite an existing API Service. It checks
`/ping` through **every Envoy Service address**, exercising the chart-generated
listener and `STRICT_DNS` upstream (`V6_ONLY` for IPv6-only; `ALL` for dual). It
prints the chart-generated configuration, live admin listener/cluster evidence
(including the upstream address families), and removes its stand-in Service and
probe pod. The dependency script also removes its probe pod; failed releases
and clusters remain for diagnosis until explicitly deleted.

`KIND_NETWORK_POLICY_POD_SUBNET` and `KIND_SERVICE_SUBNET` override the default
CIDRs. Dual CIDRs must be IPv4 first, IPv6 second. Calico IPAM assignment and
Felix IPv6 support follow `KIND_IP_FAMILY`; IPv6-only BGP receives a hashed
32-bit router ID without requiring an IPv4 pod network. Existing clusters with
a different pod IP family are rejected rather than silently reused.

The legacy `networkPolicies.jobs.externalEgress.ipBlocks` remains IPv4-only by
default. The separate `ipv6IPBlocks` defaults are appended only when the chart
explicitly selects IPv6/dual global family settings; omitted global settings do
not silently broaden existing releases' IPv6 egress. IPv6 exceptions cover the
listed special/private ranges, not arbitrary globally routable internal CNI/VPC
ranges. Operators must add those internal prefixes to the IPv6 exceptions; the
chart cannot infer them from the cluster network. Custom globally routable
internal-prefix exceptions were **not runtime-tested** by this smoke (render
coverage only).

## Full platform follow-up and separate blockers

For a full API/core smoke, use a real available Helix image/tag (or the supported
source image build) and the normal E2E values instead of this dependency-only
profile. Verify API readiness, real API requests, core-controller operation,
and application connectivity separately. Missing private-image access, NGC
credentials, or an unpublished source-checkout default tag is an **image/auth
blocker**, not evidence of an IP-family defect or a passing platform test.

Gateway/cloud-provider-kind is deliberately off here: it uses host networking
and exercises a different host prerequisite. A Gateway failure must be reported
separately. No OpenShift or disabled-ClickHouse configuration is changed by these
smokes. Persistence is disabled and the encryption key in the smoke profile is
public/test-only: never use it for real data.

## Verification record — 2026-11-30

Tested in the shared IPv6 worktree with kind v0.32.0, Kubernetes v1.33.7,
Calico v3.32.1, PostgreSQL 18, ClickHouse 26.3.76.2 (image tag `26.3`), and the
chart's Envoy v1.37.0. All changes remained uncommitted. No existing clusters,
host sysctls, OpenShift configuration, or disabled-ClickHouse behavior were
modified.

| Family | Unique kind cluster | Real dependency install / TCP / policy | Real Envoy listener + DNS upstream |
| --- | --- | --- | --- |
| IPv6-only | `aircore-ipv6-1796068941` | PASS | PASS, `V6_ONLY` |
| IPv4-only | `aircore-ipv4-1796069095` | PASS | PASS, `V4_ONLY` |
| Dual-stack | `aircore-dual-1796069454` | PASS, both families separately | PASS, both Service IPs, `ALL` |

The IPv4 cluster was deleted after collecting evidence to stay below host
resource limits. The IPv6 and dual clusters remain for the parent session's
inspection/cleanup; neither hosts a full Helix API/core installation. Their
isolated kubeconfigs are `${EVIDENCE_DIR}/ipv6.kubeconfig` and
`${EVIDENCE_DIR}/dual.kubeconfig`. `EVIDENCE_DIR` denotes the session-local evidence
directory; substitute its actual location, or use the directory you recorded for
your own run. It is not a directory created automatically by these scripts.
Delete only the exact test clusters you own when finished.

IPv6 PostgreSQL/ClickHouse Services used `fd00:10:96::36dc` and
`fd00:10:96::20f3`; dual PostgreSQL used `10.96.144.108` and
`fd00:10:96::c2d5`, and dual ClickHouse used `10.96.40.33` and
`fd00:10:96::fa67`. Every address passed its TCP ports before isolation; every
address timed out under the real chart jobs-egress policy in three consecutive
passes. DNS remained available. This proves private IPv4/ULA destinations were
blocked; it does **not** prove every link-local/loopback/other excluded CIDR.

Actual PostgreSQL SQL reported `listen_addresses = '*'`; kernel tables showed
its wildcard listeners. ClickHouse SQL ran against the real server. Its
preprocessed configuration was read with:

```bash
kubectl --context kind-aircore-ipv6-1796068941 -n ip-smoke \
  exec ip-smoke-nemo-helix-clickhouse-0 -- clickhouse extract-from-config \
  --config-file=/var/lib/clickhouse/preprocessed_configs/config.xml --key=listen_host
# ::
# Repeat with --key='listen_host[1]' -> 0.0.0.0
```

IPv6/dual ClickHouse had actual wildcard TCP6 sockets; IPv4 had wildcard TCP4
sockets. A TCP6 wildcard can accept IPv4-mapped connections, so do not mistake
absence of a separate TCP4 listener for lack of dual-stack connectivity. The
two-family Service connection tests are the acceptance check. Envoy live admin
`/listeners?format=json` showed `::` for dual; `/clusters?format=json` included
both IPv4 and IPv6 `backend_cluster` hosts. The upstream was the explicitly
labelled ClickHouse stand-in, not Helix API/auth.

### API-server and upgrade evidence

All **six** rendered Services from each of `ci/29-ipv6.yaml` and
`ci/30-dual-stack.yaml` passed the real Kubernetes API server's validation,
including the controller headless and optional builder Services. Exact pattern
(unique release names, namespace `ip-smoke`, no Service mutation):

```bash
helm template "all-six-${family}-${RANDOM}" k8s/helm -n ip-smoke \
  -f "k8s/helm/ci/${profile}.yaml" |
  awk 'BEGIN {RS="---"} /\nkind: Service\n/ {print "---"$0}' > "$rendered"
kubectl --kubeconfig "${EVIDENCE_DIR}/${family}.kubeconfig" \
  -n ip-smoke create --dry-run=server -f "$rendered"
```

A separate real `upgrade-smoke` Helm release on the dual-capable cluster started
with omitted global family settings. PostgreSQL received IPv4 `10.96.216.87`,
ClickHouse `10.96.223.186`, both `SingleStack`. A default-to-default chart upgrade
preserved their complete Service address/policy outputs byte-for-byte. Upgrading
with `RequireDualStack [IPv4, IPv6]` retained those exact IPv4 primaries and added
PostgreSQL `fd00:10:96::2221` and ClickHouse `fd00:10:96::fab1`. The temporary
upgrade release was then uninstalled.

### Remaining limitations / separate blockers

- **External IPv6 egress is not accepted on this host.** In the dual cluster an
  unmanaged control pod connected to `1.1.1.1:443`, but
  `2606:4700:4700::1111:443` timed out after four seconds. After applying managed
  job labels and waiting ten seconds, IPv4 still connected and the same IPv6
  destination still timed out. Direct host `curl -6 --noproxy '*'` to that IPv6
  address failed immediately with exit 7. Since the IPv6 positive control fails
  before policy, this is a host/external-network limitation, not proof of a
  policy regression or of working external IPv6 egress.
- A third simultaneously running kind node failed its systemd boot-log wait.
  Host `fs.inotify.max_user_instances` was read-only observed as 128. After
  deleting only the completed IPv4 test cluster, a new uniquely named dual
  cluster started successfully. No host tuning was attempted; the exact cause
  of the first boot failure was not established.
- The first IPv6 Calico rollout exposed missing BGP router-ID configuration on
  an IPv6-only node. `CALICO_ROUTER_ID=hash` fixed that test cluster and is now
  applied before rollout by `setup_local_kind_cpu.sh`; the final dual setup ran
  the corrected script from scratch.
- **No full source-image platform acceptance.** Published image probes for
  `nvcr.io/nvidia/nemo-helix/nhx-api:{0.0.0,latest}` found no manifests. The parent
  session additionally attempted the supported local CPU `nhx-api-docker` bake;
  it stopped in the policy-WASM Alpine stage when `apk` HTTPS to
  `dl-cdn.alpinelinux.org` reset connections (also reproduced directly on the
  host). The source-build log was retained locally. No successfully built worktree-source
  API/core image was available, so API readiness/auth/controller behavior remain
  unverified. Dependency/Envoy success must not be presented as full-platform
  acceptance.
- Gateway/cloud-provider-kind and its host-network prerequisites were not part
  of this smoke.

### Local evidence files and checks

Logs are local ephemeral artifacts under `${EVIDENCE_DIR}/`, not checked-in
fixtures: `{ipv6,ipv4,dual}-install.log` (IPv6 final changes also in
`ipv6-upgrade.log`), `{ipv6,ipv4,dual}-smoke.log`,
`{ipv6,ipv4,dual}-envoy-smoke.log`, `{ipv6,dual}-ch-preprocessed.log`,
`{ipv6,dual}-all-services{,-dry-run.log}` (rendered files use `.yaml`),
`upgrade-{1-initial,2-default,3-dual}.txt`, `upgrade-smoke.log`,
`external-egress.log`, and `host-external-ipv6.log`. Final script reruns on the
retained clusters use `{ipv6,dual}-{smoke,envoy-smoke}-final.log`; all four final
reruns passed, including post-isolation restored connectivity and live Envoy
admin upstream-family assertions. After the IPv6 external-egress defaults were
security-gated into `ipv6IPBlocks`, the latest clean-default upgrades and reruns
use `{ipv6,dual}-gated-reset-upgrade.log`,
`{ipv6,dual}-gated-reset-values.yaml`, and
`{ipv6,dual}-{smoke,envoy-smoke}-gated-final.log`. All four gated-default reruns
passed. These upgrades use
`--reset-values -f e2e/k8s/values/ip-family-smoke.yaml` plus the same explicit
family/auth/8123 settings shown above: `--reuse-values` retains the previous
chart's default `ipBlocks` list and would not verify the new default split.

Script syntax, whitespace, and ShellCheck were checked with:

```bash
bash -n e2e/k8s/scripts/{setup_local_kind_cpu,smoke_ip_families,smoke_envoy_ip_families}.sh
git diff --check -- e2e
docker run --rm -v "$PWD:/mnt:ro" -w /mnt koalaman/shellcheck:stable \
  -x -P e2e/k8s/scripts e2e/k8s/scripts/setup_local_kind_cpu.sh \
  e2e/k8s/scripts/smoke_ip_families.sh e2e/k8s/scripts/smoke_envoy_ip_families.sh
```
