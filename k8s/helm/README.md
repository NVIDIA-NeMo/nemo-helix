<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# NeMo Helix Helm Chart

![Type: application](https://img.shields.io/badge/Type-application-informational?style=flat-square)

Documentation can be found at: https://docs.nvidia.com/nemo-helix.
For deployment instructions, see https://docs.nvidia.com/nemo-helix/documentation/kubernetes-deployment/setup.

## Ingress and Gateway API routing

The default `ingress.hosts[0].paths` and `httpRoute.pathRules` route
`/openapi.json`, `/health/ready`, and `/health/live` with exact matches. Studio
probes `/health/live` before it renders, so custom route lists, which replace the
defaults, must include these paths explicitly.

## Upgrading installations from before the rename

Kubernetes Deployment selectors are immutable. If your existing component labels
differ from the chart defaults, set `api.componentLabel` and
`core.controller.componentLabel` to match the deployed selectors. For example,
an installation using the legacy labels would use:

```yaml
api:
  componentLabel: nmp-api
core:
  controller:
    componentLabel: nmp-core-controller
```

Retain these overrides on subsequent upgrades for the lifetime of those
Deployments. Also preserve your existing release name, resource names, storage
configuration, and encryption key and its Secret reference. Fresh installations
use the chart defaults.

### Preserve existing PostgreSQL claim-template labels

For older embedded PostgreSQL installations, copy the labels from the existing
StatefulSet's `data` claim template into `postgresql.persistence.claimTemplateLabels`.
Retain those exact values on future upgrades, including old version labels.
The default `{}` preserves current behavior. This addresses claim labels only;
the other migration requirements above still apply.

## Embedded PostgreSQL credentials and isolation

The evaluation-only database generates a random password on install and reuses
its Secret on upgrades; existing passwords are not rotated. For offline renders
or reinstalls with retained data, supply the original `postgresql.auth.password`
or `postgresql.auth.existingSecret` (and `existingSecretPasswordKey`). Offline
`helm template` generates a new password unless `--is-upgrade` is set to reject
missing credentials. Applying that Secret does not change the database role
password; coordinate rotation with the Secret update and API/controller restarts.
Update any explicit Helm `postgresql.auth.password` value too (or clear it to reuse
the Secret), otherwise a later upgrade can restore the old password in the Secret.

Enable `networkPolicies.enabled` with an enforcing CNI to restrict PostgreSQL
ingress to same-release API/controller pods. Use
`networkPolicies.postgresql.extraIngress` for additional trusted clients;
other policies and untrusted pod-label changes can broaden access.

## Platform Secrets Encryption Key

The platform secrets service reads `NHX_SECRETS_DEFAULT_ENCRYPTION_KEY` from the
API env Secret. The value must be base64-encoded and decode to at least 32 bytes.

Set `secrets.defaultEncryptionKey.value` to provide your own key. When that value
is empty and neither `envFromSecret` nor
`secrets.defaultEncryptionKey.existingSecret.name` is set, the chart runs a
pre-install hook that creates `<fullname>-api-env` with a per-install random key.
The hook is install-only and refuses to patch or rotate an existing Secret.

Set `secrets.defaultEncryptionKey.existingSecret.name` to use an existing Secret
for only the secrets service encryption key. After Kubernetes decodes the Secret
data, the value loaded from `secrets.defaultEncryptionKey.existingSecret.key`
must be a base64-encoded key that decodes to at least 32 bytes.

Set `envFromSecret` to use a fully user-managed API env Secret. In that mode the
chart does not create or generate the API env Secret.

On upgrade, the generated Secret must already exist and contain
`NHX_SECRETS_DEFAULT_ENCRYPTION_KEY`. If it is missing, restore the original
Secret instead of generating a replacement key; existing encrypted platform
secrets will not decrypt with a new key.

## Intake and ClickHouse

Intake is included in the platform API service group. By default, the chart
deploys a single-node ClickHouse 26.3 LTS service, and Intake creates
and migrates its own `intake` database on first use.

The default image is pinned by tag and digest (`clickhouse.image.tag` and
`clickhouse.image.digest`) to ClickHouse 26.3.62.3 or later, which fixes
CVE-2026-116366. If you mirror the image, mirror that digest, or override both
values together. The chart does not patch an external ClickHouse: run a fixed
build of a supported release line (26.3.62.3, 26.8.36.3, 26.9.27.3, or
26.10.3.7 or later).

The embedded ClickHouse is intended for development, evaluation, and
non-critical single-node installations. It does not provide replication or
automatic backups. For a production deployment that requires high availability,
set `clickhouse.enabled` to `false` and provide a separately managed ClickHouse:

First, create the credentials Secret in the Helm release namespace. The Secret
key must match `externalClickhouse.existingSecretPasswordKey`:

```shell
kubectl create secret generic clickhouse-credentials \
  --namespace <release-namespace> \
  --from-literal=password='<clickhouse-password>'
```

Then configure the external connection:

```yaml
clickhouse:
  enabled: false

externalClickhouse:
  host: clickhouse.example.internal
  port: 8443
  secure: true
  user: nemo
  database: intake
  existingSecret: clickhouse-credentials
  existingSecretPasswordKey: password
```

The external user must be allowed to create the configured database, tables,
materialized views, and indexes because Intake owns its ClickHouse migrations.

### ClickHouse sizing

Use retained span count as an initial operational threshold, not as a disk-size
estimate. Span `input`, `output`, and attribute payloads vary substantially.
Measure `bytes_on_disk` from representative traffic before setting production
storage:

```sql
SELECT
    table,
    sum(rows) AS physical_rows,
    formatReadableSize(sum(bytes_on_disk)) AS disk
FROM system.parts
WHERE active AND database = 'intake'
GROUP BY table
ORDER BY table;
```

The following are starting points for the current Intake schema and interactive
query workload:

| Retained Intake spans | Topology | ClickHouse resources | Storage |
| --- | --- | --- | --- |
| Up to 1 million | Embedded single node for non-critical workloads | 2 vCPU, 8 GiB RAM | Fast SSD, at least 20 GiB and 2× measured active data |
| 1–10 million | External preferred; embedded only when downtime and data loss are acceptable | 4–8 vCPU, 16–32 GiB RAM | Provisioned-IOPS SSD, at least 100 GiB and 2× measured active data |
| More than 10 million, or any HA requirement | Managed ClickHouse or an operator-managed replicated cluster | Start at 8 vCPU and 32 GiB RAM per replica, then load-test the actual ingest/read mix | Size from measured compression, retention, replication, and merge headroom |

Intake currently retains spans and its trace index for 90 days. Evaluator
results and annotations do not have a time-based TTL, so include their continuing
growth in capacity planning. ReplacingMergeTree retries also leave physical row
versions until background merges complete.

For large or frequently queried deployments, ClickHouse recommends:

- At least 8 GiB RAM even at low data volumes.
- A general-purpose starting ratio of 4 GiB RAM per CPU core.
- Provisioned-IOPS SSDs for latency-sensitive workloads.
- Roughly 1:30 to 1:50 RAM-to-storage for frequently accessed large datasets.
- Replication for production durability; vertically scale replicas before
  adding shards.

Validate CPU, query peak memory, active parts, merge backlog, disk latency, and
free space under representative batched OTLP ingestion before promoting a tier.
See the upstream
[ClickHouse sizing guide](https://clickhouse.com/docs/guides/oss/best-practices/sizing-and-hardware-recommendations)
and
[OSS operational recommendations](https://clickhouse.com/docs/guides/oss/best-practices/tips).

## Kyverno

The chart does not install Kyverno. Multi-node NCCL device injection renders
ClusterPolicies that Kyverno must apply. Enable exactly one cloud provider
under `multinodeNetworking`.
How-to: https://docs.nvidia.com/nemo-helix/latest/documentation/kubernetes-deployment/setup/helm/multinode-networking

## Multi-node scheduler

A deployment uses one scheduler for multi-node jobs. `scheduling.scheduler` is
the only setting: `volcano` (default), `kai`, or `none` when you run no
multi-node jobs. Install the scheduler before the chart. `rbac.volcanoEnabled`
is deprecated but still honored: `false` means `scheduling.scheduler: none`.
Prefer `scheduling.scheduler`, and do not set both.

### Volcano

The chart does not install Volcano. Multi-node `volcano_job` workloads need it.
The core controller gets Volcano RBAC only when `scheduling.scheduler` is
`volcano`.
How-to: https://docs.nvidia.com/nemo-helix/latest/documentation/kubernetes-deployment/setup/helm/volcano

### KAI Scheduler

The chart does not install KAI Scheduler or create its queues. Set
`scheduling.scheduler: kai` and, if you use another queue,
`scheduling.kai.queue`. Multi-node jobs run as indexed Kubernetes Jobs. KAI
needs Kubernetes 1.28 or later.
How-to: https://docs.nvidia.com/nemo-helix/latest/documentation/kubernetes-deployment/setup/helm/kai-scheduler

## OpenSandbox

The chart does not install OpenSandbox. Sandboxed GRPO / NeMo Gym talks to an
already installed server as an HTTP client (`OPEN_SANDBOX_DOMAIN`,
`OPEN_SANDBOX_API_KEY`). Gym sample YAML uses `OPENSANDBOX_*`; do not mix names.

`[kubernetes] namespace` in the server TOML **must be the Helm release
namespace**. Control plane may stay in `opensandbox-system`. Copy the API-key
Secret into the job namespace.

To run benchmark tasks that ship a Docker Compose file, set
`opensandbox.composeServices.enabled`. The chart then renders the compose
services extension into the OpenSandbox server's namespace (`opensandbox.namespace`),
and the RBAC it needs into the sandbox namespace. The server loads the extension
only at start, so restart it after the upgrade. See
[Compose services](https://github.com/NVIDIA-NeMo/nemo-helix/tree/main/k8s/helm/examples/opensandbox#compose-services).

Example overlays: [k8s/helm/examples/opensandbox](https://github.com/NVIDIA-NeMo/nemo-helix/tree/main/k8s/helm/examples/opensandbox).
Shared-kernel (cluster default OCI runtime): https://docs.nvidia.com/nemo-helix/latest/documentation/kubernetes-deployment/setup/helm/open-sandbox
Kata QEMU: https://docs.nvidia.com/nemo-helix/latest/documentation/kubernetes-deployment/setup/helm/opensandbox-kata

## IP families

For IPv6-only Services, set:

```yaml
networking:
  ipFamilyPolicy: SingleStack
  ipFamilies: [IPv6]
```

For dual stack, use `[IPv4, IPv6]` with `RequireDualStack`, or `PreferDualStack` to allow single-stack fallback.
Omitting both settings preserves existing Service allocations and IPv4 listener defaults. On upgrade, keep the existing primary family first and clear any legacy `platformConfig.service.host` override to use automatic listener selection.

If you use the managed-job egress policy, enable both `networkPolicies.enabled` and `networkPolicies.jobs.enabled` with an enforcing CNI. Allow only the IPv6 destinations jobs need in `networkPolicies.jobs.externalEgress.ipv6IPBlocks` (empty by default). If allowing public IPv6, exclude internal pod, Service, node and VPC ranges.

See the [chart tests](../../tests/unit/test_helm_ip_families.py) for rendered settings and the [kind E2E checks](../../e2e/test_kubernetes_ip_families.py) for live Service connectivity and job isolation.

## NetworkPolicies

The chart can render NetworkPolicy resources for the Platform API, core
controller, embedded PostgreSQL, embedded ClickHouse, Envoy proxy, managed job
pods, managed deployments, and the builder namespace (`builder.namespace`). Set
`networkPolicies.enabled=true` to turn on the default policies, and disable or
override individual subpolicies as needed for cluster-specific requirements.

When workload identity authentication (`auth.oidc.workload`) is enabled, direct
workload-to-API pod rules default to `null` (auto-disabled) so workloads route
through your TLS-terminating endpoint (`networkPolicies.tlsEndpoint`).
In-cluster `networkPolicies.tlsEndpoint.peers` are automatically admitted to
Envoy ingress when Envoy is enabled (`networkPolicies.envoyProxy.tlsEndpoint`,
default `null`), and to Platform API ingress when `auth.direct_bearer_ingress`
is enabled (`networkPolicies.api.tlsEndpoint`, default `null`), without
duplicating them in `extraIngress`. When a chart-managed route (`ingress`,
`httpRoute`, or `openshiftRoute`) routes traffic to Envoy and
`networkPolicies.envoyProxy.enabled` is true, Helm fails fast unless external
gateway peers are configured in `networkPolicies.tlsEndpoint.peers` or
`networkPolicies.envoyProxy.extraIngress` (or Envoy isolation is disabled via
`networkPolicies.envoyProxy.enabled=false`) so upgrades cannot silently break
existing routes. Enabling `envoyProxy.serviceMonitor.enabled` (or
`envoyProxy.metrics.enabled`) exposes a dedicated read-only Envoy metrics
listener (`envoyProxy.metrics.port`, serving only `GET /stats/prometheus` while
keeping the admin interface on loopback) and automatically opens that port in
`networkPolicies.envoyProxy.metrics` (with optional `peers` scoping or
`enabled: false` override). Managed job egress to the OpenSandbox
server (`networkPolicies.jobs.opensandbox`, default `null`) is automatically
enabled when `sandboxClusterCapable` is true. Setting any auto-resolved toggle
to `true` or `false` overrides the automatic behavior.

### Upgrading with `helm upgrade --reuse-values`

If you upgrade an existing release with `helm upgrade --reuse-values`, Helm
retains values from the previous chart version rather than picking up new chart
defaults:

- **Direct workload-to-API toggles changed from `true` to `null` (auto):**
  - `networkPolicies.api.managedJobs.enabled`
  - `networkPolicies.api.modelPullers.enabled`
  - `networkPolicies.api.modelAdapters.enabled`
  - `networkPolicies.jobs.platformApi.enabled`
  Because `--reuse-values` carries forward the old `true` defaults, direct
  workload-to-API access remains allowed even when `auth.oidc.workload` is
  enabled. Use `helm upgrade --reset-then-reuse-values` to pick up the new
  `null` defaults (explicitly clearing any previously user-supplied
  `true`/`false` overrides on these four keys to `null`), or set these four
  keys to `null` when upgrading with `--reuse-values`.
- **New policy sections:** `networkPolicies.envoyProxy`,
  `networkPolicies.clickhouse`, `networkPolicies.deployments`,
  `networkPolicies.builder`, and `networkPolicies.tlsEndpoint` are absent from
  older reused values and will be skipped until you upgrade with
  `--reset-then-reuse-values` or supply them explicitly.

## Values

For the complete default values, see [values.yaml](values.yaml).

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| api | object | [See values.yaml](values.yaml#L1435) | API configuration settings for the api deployment |
| api.affinity | object | `{}` | Affinity configuration for the API service. |
| api.annotations | object | `{}` | Annotations to add to the API service deployment. |
| api.autoscaling | object | [See values.yaml](values.yaml#L1586) | Specifies autoscaling configurations for the deployment. |
| api.autoscaling.annotations | object | `{}` | Annotations for the HorizontalPodAutoscaler. |
| api.autoscaling.enabled | bool | `false` | Whether to enable horizontal pod autoscaler. |
| api.autoscaling.maxReplicas | int | `10` | The maximum number of replicas for the deployment. |
| api.autoscaling.minReplicas | int | `1` | The minimum number of replicas for the deployment. |
| api.autoscaling.targetCPUUtilizationPercentage | int | `80` | The target CPU utilization percentage. Requires api.resources.requests.cpu. |
| api.autoscaling.targetMemoryUtilizationPercentage | string | `nil` | The target memory utilization percentage. Requires api.resources.requests.memory. |
| api.componentLabel | string | `"nhx-api"` | Component label shared by API selectors and matching resources. Keep unchanged for existing Deployments. |
| api.enabled | bool | `true` | Specifies whether to enable the api deployment. |
| api.extraArgs | list | `[]` | Additional arguments to pass to the Platform API service |
| api.extraVolumeMounts | list | `[]` | Additional volume mounts to add to the Platform API container. |
| api.extraVolumes | list | `[]` | Additional volumes to add to the Platform API pod. |
| api.fixVolumeOwnership | bool | `false` | Run a root init container that chowns the local files volume to the API container's `runAsUser:runAsGroup` (the pod's where the container sets none). Enable once when upgrading from a chart version that ran the API as root (before the UID 1000 default), because `fsGroup` does not re-own existing files on local-path or hostPath volumes. Uses `core.storage.volumePermissionsImage`; no effect when files use object storage. |
| api.image | object | [See values.yaml](values.yaml#L1443) | Container image configuration for the api deployment. |
| api.image.pullPolicy | string | `"IfNotPresent"` | The image pull policy determining when to pull new images. |
| api.image.repository | string | `"nvcr.io/nvidia/nemo-helix/nhx-api"` | The registry where the NeMo Helix image is located. |
| api.image.tag | string | `""` | The image tag to use. |
| api.livenessProbe | object | [See values.yaml](values.yaml#L1545) | Liveness probe configuration for the api service. |
| api.livenessProbe.failureThreshold | int | `3` | The failure threshold for the liveness probe. |
| api.livenessProbe.httpGet | object | `{"path":"/health/live","port":"http"}` | The HTTP GET request to use for the liveness probe. |
| api.livenessProbe.periodSeconds | int | `10` | The frequency in seconds to perform the liveness probe. |
| api.livenessProbe.timeoutSeconds | int | `5` | The timeout in seconds for the liveness probe. |
| api.nodeSelector | object | `{}` | Node selector configuration for the API service. |
| api.otelSdkInjection.enabled | bool | `false` | Add the API pod UID to its OpenTelemetry resource attributes using the Kubernetes Downward API. |
| api.podAnnotations | object | `{}` | Annotations to add to the API service pod. |
| api.podDisruptionBudget | object | [See values.yaml](values.yaml#L1573) | PodDisruptionBudget configuration for the API service. |
| api.podDisruptionBudget.annotations | object | `{}` | Annotations for the PodDisruptionBudget. |
| api.podDisruptionBudget.enabled | bool | `false` | Whether to create a PodDisruptionBudget for the API pods. |
| api.podDisruptionBudget.minAvailable | int | `1` | Minimum number of API pods that must remain available during voluntary disruptions. Only one of minAvailable or maxUnavailable may be set. |
| api.podLabels | object | `{}` | Labels for the API service pod. |
| api.podSecurityContext | object | [See values.yaml](values.yaml#L1495) | Pod-level security context settings for the API service. |
| api.podSecurityContext.fsGroup | int | `1000` | The file system group ID to use for all containers. |
| api.podSecurityContext.runAsGroup | int | `1000` | GID of the `nvs` user. |
| api.podSecurityContext.runAsUser | int | `1000` | UID of the `nvs` user the image files are owned by. Set to `null` (and `runAsGroup`) where the platform assigns UIDs, such as OpenShift. An explicit global `podSecurityContext.runAsUser` / `runAsGroup` takes precedence over this default. |
| api.readinessProbe | object | [See values.yaml](values.yaml#L1559) | Readiness probe configuration for the api service. |
| api.readinessProbe.failureThreshold | int | `3` | The failure threshold for the readiness probe. |
| api.readinessProbe.httpGet | object | `{"path":"/health/ready","port":"http"}` | The HTTP GET request to use for the readiness probe. |
| api.readinessProbe.periodSeconds | int | `10` | The frequency in seconds to perform the readiness probe. |
| api.readinessProbe.timeoutSeconds | int | `5` | The timeout in seconds for the readiness probe. |
| api.replicaCount | int | `1` | Number of replicas for the API service. |
| api.resources | object | `{}` | Kubernetes deployment resources configuration for the API service. Utilization-based autoscaling requires a matching resource request. |
| api.securityContext | object | [See values.yaml](values.yaml#L1504) | Container-level security context settings for the API service. seccompProfile falls back to the global `securityContext.seccompProfile`, then RuntimeDefault. |
| api.securityContext.allowPrivilegeEscalation | bool | `false` | Block setuid binaries from gaining privileges. |
| api.securityContext.capabilities | object | `{"drop":["ALL"]}` | Linux capabilities to drop. |
| api.securityContext.runAsNonRoot | bool | `true` | Refuse to start if the image resolves to UID 0. |
| api.server | object | `{"keepAliveTimeoutSeconds":10}` | Platform API server settings. |
| api.server.keepAliveTimeoutSeconds | int | `10` | Seconds Uvicorn keeps idle HTTP connections open. Must be greater than envoyProxy.timeouts.upstreamIdle when Envoy is enabled. |
| api.service | object | [See values.yaml](values.yaml#L1517) | Service configuration for the API service. |
| api.service.annotations | object | `{}` | Annotations for the API service. |
| api.service.port | int | `8080` | The port number to expose for the service. |
| api.service.type | string | `"ClusterIP"` | The Kubernetes service type to create. |
| api.serviceAccount | object | [See values.yaml](values.yaml#L1473) | Service account configuration for the API service. |
| api.serviceAccount.annotations | object | `{}` | Annotations to add to the service account. |
| api.serviceAccount.automount | bool | `true` | Automatically mount a ServiceAccount's API credentials. |
| api.serviceAccount.create | bool | `true` | Specifies whether a service account should be created. |
| api.serviceAccount.name | string | `""` | The name of the service account to use. If not set and create is true, a name is generated using the fullname template. |
| api.serviceGroup | string | `"all"` | Predefined service group passed to `nemo services run` with `--service-group`. Ignored when api.services is non-empty. |
| api.serviceMonitor.annotations | object | `{}` | Additional annotations to add to the ServiceMonitor |
| api.serviceMonitor.enabled | bool | `false` | Enable ServiceMonitor resources for Prometheus Operator |
| api.serviceMonitor.interval | string | `"30s"` | Scrape interval for the ServiceMonitor |
| api.serviceMonitor.labels | object | `{}` | Additional labels to add to the ServiceMonitor |
| api.serviceMonitor.scheme | string | `"http"` | Scheme to use for scraping metrics (http or https) |
| api.services | list | `[]` | Explicit services passed to `nemo services run` with `--services`. When non-empty, overrides api.serviceGroup. Must be a list. |
| api.startupProbe | object | [See values.yaml](values.yaml#L1529) | Startup probe configuration for the api service. |
| api.startupProbe.failureThreshold | int | `24` | The failure threshold for the startup probe. |
| api.startupProbe.httpGet | object | `{"path":"/health/ready","port":"http"}` | The HTTP GET request to use for the startup probe. |
| api.startupProbe.initialDelaySeconds | int | `10` | Number of seconds to wait before the first startup probe. Allows time for DB connection retries (e.g. Postgres pod booting). |
| api.startupProbe.periodSeconds | int | `15` | The frequency in seconds to perform the startup probe. |
| api.startupProbe.timeoutSeconds | int | `5` | The timeout in seconds for the startup probe. |
| api.telemetry | object | `{}` | OpenTelemetry configuration overrides for the api deployment. |
| api.tolerations | list | `[]` | Tolerations configuration for the API service. |
| api.topologySpreadConstraints | list | `[]` | Topology spread constraints for the API service pods. See https://kubernetes.io/docs/concepts/scheduling-eviction/topology-spread-constraints/ |
| baseHelixConfig | string | [See values.yaml](values.yaml#L1042) | Base platform configuration settings |
| builder | object | [See values.yaml](values.yaml#L226) | Container image builds: the builder plugin, which every platform image includes. Builds run in a namespace of their own, which the chart creates with the builder's Jobs execution profiles when this is enabled. Set the builder itself, such as the registry builds publish to, in `platformConfig.builder`. See the builder plugin's README. |
| builder.devRegistry | object | [See values.yaml](values.yaml#L300) | A registry in the release namespace for kind and minikube: plain HTTP, one username and password, and storage that doesn't survive a restart. Never for a shared cluster. |
| builder.devRegistry.enabled | bool | `false` | Deploy the registry, and set `builder.registry` to it. |
| builder.devRegistry.image | string | `"docker.io/library/registry:3.0.0"` | The registry's image. |
| builder.devRegistry.password | string | `nil` | The password the registry takes. Required when enabled. |
| builder.devRegistry.username | string | `"builder"` | The username the registry takes. |
| builder.enabled | bool | `false` | Create the build namespace and the builder's Jobs execution profiles. |
| builder.limitRange | object | [See values.yaml](values.yaml#L271) | Resources for each container in the build namespace that sets none, so that no build goes unbounded. |
| builder.limitRange.default | object | [See values.yaml](values.yaml#L275) | Limits for a container that sets none. |
| builder.limitRange.defaultRequest | object | [See values.yaml](values.yaml#L280) | Requests for a container that sets none. |
| builder.limitRange.enabled | bool | `true` | Create the LimitRange. |
| builder.maxConcurrentBuilds | int | `3` | Most build steps running at once on each build profile, across all workspaces: the profiles' `max_active_jobs`. Jobs starts a build step only while fewer than this many run on its profile, and queues the rest; their images stay `pending` meanwhile. It caps steps, not builds: at most this many sandboxes and this many step pods per profile run, but a build between steps holds no slot, so a burst's contexts pile up on the work volume. Size `resourceQuota` to it, and `workVolume` to the largest burst. Null leaves the profiles at Jobs' own default, and a sandbox the quota then refuses fails its build. |
| builder.namespace | string | `""` | Namespace builds run in, which the chart creates. Empty is `<release namespace>-builds`. Each release needs its own, and it can't be the release namespace. |
| builder.namespaceLabels | object | `{}` | Extra labels for the build namespace, such as one that has a cluster tool copy an image pull secret into it. |
| builder.resourceQuota | object | [See values.yaml](values.yaml#L286) | What all builds together may use in the build namespace. Needs `limitRange`, whose defaults it relies on. |
| builder.resourceQuota.enabled | bool | `true` | Create the ResourceQuota. |
| builder.resourceQuota.hard | object | [See values.yaml](values.yaml#L290) | The quota's hard limits. |
| builder.stepConfig | object | [See values.yaml](values.yaml#L252) | What the chart's build-* profiles give each pod on top of the chart's: they don't inherit `platformConfig.jobs.executor_defaults`. A profile of your own doesn't get it, whether it replaces a chart profile in `platformConfig.jobs.executors` or `platformConfig.builder.*_profile` names it: configure that one yourself. Written as the Jobs profile config spells it (`secret_name`, `mount_path`). Every job on a build-* profile gets these, not only the builder's steps, and Jobs' execution-profile listing shows the env: set only what any job and any profile reader may see. No credentials: those belong in platform secrets. |
| builder.stepConfig.additionalVolumeMounts | list | `[]` | Where each step mounts them: the profiles' `storage.additional_volume_mounts`. |
| builder.stepConfig.additionalVolumes | list | `[]` | Volumes for each step's pod, such as a Secret in the build namespace: the profiles' `storage.additional_volumes`. |
| builder.stepConfig.env | object | `{}` | Env vars for each step, such as a CA bundle the steps trust: the profiles' `env`. |
| builder.ttlSecondsBeforeActive | int | `3600` | How long a build step may stay pending before Jobs fails it, in seconds: the build profiles' `ttl_seconds_before_active`. Longer than the 30-minute profile default: a burst of builds (113 for one DeepSWE run) queues steps behind the Jobs controller, and that queue time counts. |
| builder.workVolume | object | [See values.yaml](values.yaml#L261) | The work volume every build step and sandbox mounts. |
| builder.workVolume.accessModes | list | `["ReadWriteMany"]` | Access modes for the work volume. With ReadWriteOnce, every build pod has to run on the volume's one node. |
| builder.workVolume.size | string | `"100Gi"` | Size of the work volume. |
| builder.workVolume.storageClass | string | `""` | StorageClass for the work volume. Empty uses the cluster's default. |
| clickhouse | object | [See values.yaml](values.yaml#L917) | Embedded ClickHouse configuration for Intake. The embedded deployment is a single-node convenience topology. Use an external, replicated ClickHouse deployment for production environments that require high availability. These values are used only when `clickhouse.enabled` is true. |
| clickhouse.affinity | object | `{}` | Affinity for the ClickHouse pod. |
| clickhouse.annotations | object | `{}` | Annotations to add to the ClickHouse StatefulSet. |
| clickhouse.auth.database | string | `"intake"` | ClickHouse database used by Intake. |
| clickhouse.auth.existingSecret | string | `""` | Name of an existing Secret containing the ClickHouse password. If empty, the chart creates one. |
| clickhouse.auth.existingSecretPasswordKey | string | `"password"` | Key in auth.existingSecret containing the ClickHouse password. |
| clickhouse.auth.password | string | `""` | ClickHouse password used when auth.existingSecret is empty. If unset, the chart generates a random password and keeps it across upgrades. Editing that Secret later does not roll the API or ClickHouse; restart those workloads manually. |
| clickhouse.auth.username | string | `"nemo"` | ClickHouse username used by Intake. |
| clickhouse.enabled | bool | `true` | Whether to deploy the embedded ClickHouse. Set to false to use `externalClickhouse`. |
| clickhouse.image.digest | string | [See values.yaml](values.yaml#L926) | ClickHouse image digest (`sha256:...`) pinned with the tag. Set to an empty string to pull by tag only, for example from a mirror that re-signs images. |
| clickhouse.image.pullPolicy | string | `"IfNotPresent"` | ClickHouse image pull policy. |
| clickhouse.image.repository | string | `"docker.io/clickhouse/clickhouse-server"` | ClickHouse image repository. Intake is tested against the 26.3 LTS release line. |
| clickhouse.image.tag | string | `"26.3.62.3"` | ClickHouse image tag. Keep at or above 26.3.62.3, which fixes CVE-2026-116366. |
| clickhouse.livenessProbe | object | [See values.yaml](values.yaml#L970) | Liveness probe configuration for the ClickHouse container. |
| clickhouse.nodeSelector | object | `{}` | Node selector for the ClickHouse pod. |
| clickhouse.persistence.enabled | bool | `true` | Whether to persist embedded ClickHouse data. |
| clickhouse.persistence.size | string | `"20Gi"` | PersistentVolumeClaim size. See the Intake and ClickHouse sizing guidance in the chart README. |
| clickhouse.persistence.storageClass | string | `""` | Storage class for the ClickHouse PVC. If unset, the cluster default is used. |
| clickhouse.podAnnotations | object | `{}` | Annotations to add to the ClickHouse pod. |
| clickhouse.podLabels | object | `{}` | Additional labels to add to the ClickHouse pod. |
| clickhouse.podSecurityContext | object | `{}` | Optional pod security context for the ClickHouse pod. |
| clickhouse.readinessProbe | object | [See values.yaml](values.yaml#L979) | Readiness probe configuration for the ClickHouse container. |
| clickhouse.resources | object | `{"requests":{"cpu":"2","memory":"8Gi"}}` | Resource requests and limits for the ClickHouse container. The defaults are the supported small-volume starting point. |
| clickhouse.securityContext | object | `{}` | Optional container security context for the ClickHouse container. |
| clickhouse.service.annotations | object | `{}` | Annotations to add to the ClickHouse Service. |
| clickhouse.service.httpPort | int | `8123` | ClickHouse HTTP interface port used by Intake. |
| clickhouse.service.nativePort | int | `9000` | ClickHouse native protocol port exposed inside the cluster for administration. |
| clickhouse.serviceAccount | object | [See values.yaml](values.yaml#L992) | Service account for the ClickHouse pod. |
| clickhouse.serviceAccount.annotations | object | `{}` | Annotations to add to the service account. |
| clickhouse.serviceAccount.automount | bool | `false` | Automatically mount the ServiceAccount's API credentials. |
| clickhouse.serviceAccount.create | bool | `true` | Specifies whether a service account should be created for the ClickHouse pod. |
| clickhouse.serviceAccount.name | string | `""` | The name of the service account to use. If not set and create is true, a name is generated from the release fullname. |
| clickhouse.startupProbe | object | [See values.yaml](values.yaml#L961) | Startup probe configuration for the ClickHouse container. |
| clickhouse.tolerations | list | `[]` | Tolerations for the ClickHouse pod. |
| core | object | [See values.yaml](values.yaml#L1676) | Core deployment configuration settings |
| core.controller.affinity | object | `{}` | Affinity configuration for the controller service. |
| core.controller.annotations | object | `{}` | Annotations to add to the controller service deployment. |
| core.controller.componentLabel | string | `"nhx-core-controller"` | Component label shared by controller selectors and matching resources. Keep unchanged for existing Deployments. |
| core.controller.controllerGroup | string | `"all"` | Predefined controller group passed to `nemo services run` with `--controller-group`. Ignored when core.controller.controllers is non-empty. |
| core.controller.controllers | list | `[]` | Explicit controllers passed to `nemo services run` with `--controllers`. When non-empty, overrides core.controller.controllerGroup. Must be a list. |
| core.controller.env | object | `{}` | Additional environment variables to pass to containers. This is an object formatted like NAME: value or NAME: valueFrom: {object}. |
| core.controller.extraArgs | list | `[]` | Additional arguments to pass to the Core Controller service |
| core.controller.extraVolumeMounts | list | `[]` | Additional volume mounts to add to the controller container. |
| core.controller.extraVolumes | list | `[]` | Additional volumes to add to the controller pod. |
| core.controller.livenessProbe | object | [See values.yaml](values.yaml#L1809) | Liveness probe configuration for the controller service. |
| core.controller.livenessProbe.failureThreshold | int | `3` | The failure threshold for the liveness probe. |
| core.controller.livenessProbe.httpGet | object | `{"path":"/health/live","port":"http"}` | The HTTP GET request to use for the liveness probe. |
| core.controller.livenessProbe.periodSeconds | int | `10` | The frequency in seconds to perform the liveness probe. |
| core.controller.livenessProbe.timeoutSeconds | int | `5` | The timeout in seconds for the liveness probe. |
| core.controller.nodeSelector | object | `{}` | Node selector configuration for the controller service. |
| core.controller.podAnnotations | object | `{}` | Annotations to add to the controller service pod. |
| core.controller.podLabels | object | `{}` | Labels for the controller service pod. |
| core.controller.podSecurityContext | object | [See values.yaml](values.yaml#L1768) | Pod-level security context settings for the controller service. |
| core.controller.podSecurityContext.fsGroup | int | `1000` | The file system group ID to use for all containers. |
| core.controller.podSecurityContext.runAsGroup | int | `1000` | GID of the `nvs` user. |
| core.controller.podSecurityContext.runAsUser | int | `1000` | UID of the `nvs` user the image files are owned by. Set to `null` (and `runAsGroup`) where the platform assigns UIDs, such as OpenShift. An explicit global `podSecurityContext.runAsUser` / `runAsGroup` takes precedence over this default. |
| core.controller.readinessProbe | object | [See values.yaml](values.yaml#L1823) | Readiness probe configuration for the controller service. |
| core.controller.readinessProbe.failureThreshold | int | `3` | The failure threshold for the readiness probe. |
| core.controller.readinessProbe.httpGet | object | `{"path":"/health/ready","port":"http"}` | The HTTP GET request to use for the readiness probe. |
| core.controller.readinessProbe.periodSeconds | int | `10` | The frequency in seconds to perform the readiness probe. |
| core.controller.readinessProbe.timeoutSeconds | int | `5` | The timeout in seconds for the readiness probe. |
| core.controller.resources | object | `{}` | Kubernetes deployment resources configuration for the controller service. |
| core.controller.securityContext | object | [See values.yaml](values.yaml#L1777) | Container-level security context settings for the controller service. seccompProfile falls back to the global `securityContext.seccompProfile`, then RuntimeDefault. |
| core.controller.securityContext.allowPrivilegeEscalation | bool | `false` | Block setuid binaries from gaining privileges. |
| core.controller.securityContext.capabilities | object | `{"drop":["ALL"]}` | Linux capabilities to drop. |
| core.controller.securityContext.runAsNonRoot | bool | `true` | Refuse to start if the image resolves to UID 0. |
| core.controller.service | object | [See values.yaml](values.yaml#L1755) | Service configuration for the controller service. This only configures a headless service for DNS resolution. |
| core.controller.service.annotations | object | `{}` | Annotations for the headless controller service. |
| core.controller.service.port | int | `8080` | The port for the service. |
| core.controller.serviceAccount | object | [See values.yaml](values.yaml#L1736) | Service account configuration for the controller service. |
| core.controller.serviceAccount.annotations | object | `{}` | Annotations to add to the service account. |
| core.controller.serviceAccount.automount | bool | `true` | Automatically mount a ServiceAccount's API credentials. |
| core.controller.serviceAccount.create | bool | `true` | Specifies whether a service account should be created. |
| core.controller.serviceAccount.name | string | `""` | The name of the service account to use. If not set and create is true, a name is generated using the fullname template. |
| core.controller.startupProbe | object | [See values.yaml](values.yaml#L1793) | Startup probe configuration for the core service. |
| core.controller.startupProbe.failureThreshold | int | `24` | The failure threshold for the startup probe. |
| core.controller.startupProbe.httpGet | object | `{"path":"/health/ready","port":"http"}` | The HTTP GET request to use for the startup probe. |
| core.controller.startupProbe.initialDelaySeconds | int | `10` | Number of seconds to wait before the first startup probe. Allows time for DB connection retries (e.g. Postgres pod booting). |
| core.controller.startupProbe.periodSeconds | int | `15` | The frequency in seconds to perform the startup probe. |
| core.controller.startupProbe.timeoutSeconds | int | `5` | The timeout in seconds for the startup probe. |
| core.controller.tolerations | list | `[]` | Tolerations configuration for the controller service. |
| core.controller.topologySpreadConstraints | list | `[]` | Topology spread constraints for the controller service pods. See https://kubernetes.io/docs/concepts/scheduling-eviction/topology-spread-constraints/ |
| core.enabled | bool | `true` | Specifies whether to enable the core deployment. |
| core.image | object | [See values.yaml](values.yaml#L1682) | Container image configuration for the core deployment. |
| core.image.pullPolicy | string | `"IfNotPresent"` | The image pull policy determining when to pull new images. |
| core.image.repository | string | `"nvcr.io/nvidia/nemo-helix/nhx-api"` | The registry where the NeMo Helix image is located. |
| core.image.tag | string | `""` | The image tag to use. |
| core.jobs | object | [See values.yaml](values.yaml#L1713) | Service account configuration for pods created by the jobs controller (Kubernetes/Volcano job pods). |
| core.jobs.maxActiveJobs | int | `500` | Maximum number of jobs admitted to run concurrently on the Kubernetes and Volcano executors. |
| core.jobs.maxActiveJobsPerUser | int | `50` | Default maximum number of jobs a single user may have admitted concurrently. |
| core.jobs.maxActiveJobsPerWorkspace | int | `200` | Default maximum number of jobs a single workspace may have admitted concurrently. |
| core.jobs.serviceAccount.annotations | object | `{}` | Annotations to add to the service account. |
| core.jobs.serviceAccount.automount | bool | `true` | Automatically mount a ServiceAccount's API credentials. |
| core.jobs.serviceAccount.create | bool | `true` | Specifies whether a service account should be created for job pods. |
| core.jobs.serviceAccount.name | string | `""` | The name of the service account to use. If not set and create is true, a name is generated with a '-jobs' suffix. |
| core.serviceMonitor.annotations | object | `{}` | Additional annotations to add to the ServiceMonitor |
| core.serviceMonitor.enabled | bool | `false` | Enable ServiceMonitor resources for Prometheus Operator |
| core.serviceMonitor.interval | string | `"30s"` | Scrape interval for the ServiceMonitor |
| core.serviceMonitor.labels | object | `{}` | Additional labels to add to the ServiceMonitor |
| core.serviceMonitor.scheme | string | `"http"` | Scheme to use for scraping metrics (http or https) |
| core.storage.accessModes | list | `["ReadWriteMany"]` | accessModes for the persistent volume claim. This should include `ReadWriteMany` to ensure multiple job pods can write to the volume concurrently. |
| core.storage.annotations | object | `{}` | Annotations to add to the persistent volume claim |
| core.storage.existingPersistentVolumeName | string | `""` | If set, pods will mount this persistent volume for job-scoped storage and we will not create a new persistent volume claim. |
| core.storage.size | string | `"200Gi"` | size of the persistent volume claim used for persistent storage. Some provisioners enforce a minimum size, for example Google Filestore's `standard` tier needs at least `1Ti`. |
| core.storage.storageClass | string | `""` | Which storageClass to use when creating a new persistent volume claim. Empty string uses the cluster's default StorageClass. |
| core.storage.volumePermissionsImage | string | `"docker.io/library/busybox:stable"` | volumePermissionsImage is the image used to set permissions on the volume |
| core.telemetry | object | `{}` | OpenTelemetry configuration overrides for the platform deployment. |
| env | object | `{}` | Environment variables that will be applied to every deployment pod. Uses a simple key value map structure like MY_ENV_VAR: the-key and works with valueFrom as well. |
| envFromSecret | string | `""` | Optional. Name of an existing Kubernetes Secret to load as env vars (envFrom) for the API pod. When set, the chart does not create or generate the default api-env Secret; use your own Secret (for example, from Vault or sealed-secrets). |
| envoyProxy | object | [See values.yaml](values.yaml#L1865) | Envoy proxy configuration settings. Resources are created only when platform config has auth.enabled: true (see platformConfig.auth.enabled). |
| envoyProxy.adminPort | int | `9901` | Envoy Admin port (loopback-only unless envoyProxy.service.exposeAdminPort is true) |
| envoyProxy.affinity | object | `{}` | Affinity configuration for the Envoy pods. |
| envoyProxy.annotations | object | `{}` | Annotations to add to the Envoy service deployment. |
| envoyProxy.autoscaling | object | [See values.yaml](values.yaml#L2018) | Specifies autoscaling configurations for the deployment. |
| envoyProxy.autoscaling.annotations | object | `{}` | Annotations for the HorizontalPodAutoscaler. |
| envoyProxy.autoscaling.enabled | bool | `false` | Whether to enable horizontal pod autoscaler. |
| envoyProxy.autoscaling.maxReplicas | int | `10` | The maximum number of replicas for the deployment. |
| envoyProxy.autoscaling.minReplicas | int | `1` | The minimum number of replicas for the deployment. |
| envoyProxy.autoscaling.targetCPUUtilizationPercentage | int | `80` | The target CPU utilization percentage. Requires envoyProxy.resources.requests.cpu. |
| envoyProxy.autoscaling.targetMemoryUtilizationPercentage | string | `nil` | The target memory utilization percentage. Requires envoyProxy.resources.requests.memory. |
| envoyProxy.configOverride | string | `""` | Full Envoy config override. Bootstrap ConfigMaps are retained across upgrades, rollbacks and uninstall; remove unused revisions manually when no pods or ReplicaSets need them. If envoyProxy.serviceMonitor.enabled is true with configOverride, either provide a metrics listener on envoyProxy.metrics.port (default 9902) and set envoyProxy.metrics.enabled=true, or set envoyProxy.service.exposeAdminPort=true to scrape the admin port. |
| envoyProxy.enabled | bool | `true` | Specifies whether to enable the Envoy proxy deployment. Rendered only when platform config has auth.enabled: true. |
| envoyProxy.extraArgs | list | `[]` | Extra arguments to append to the envoy container command. Useful for passing server flags such as concurrency. Example: ["--concurrency", "4"] |
| envoyProxy.extraVolumeMounts | list | `[]` | Additional volume mounts to add to the Envoy container. |
| envoyProxy.extraVolumes | list | `[]` | Additional volumes to add to the Envoy pod. |
| envoyProxy.image.digest | string | `""` | Optional image digest. When set, the Envoy image renders as repository@digest. |
| envoyProxy.livenessProbe | object | [See values.yaml](values.yaml#L1979) | Liveness probe for the Envoy container (admin interface /ready). |
| envoyProxy.metrics | object | [See values.yaml](values.yaml#L1953) | Dedicated read-only Envoy metrics listener serving only GET /stats/prometheus. |
| envoyProxy.metrics.enabled | string | `nil` | Enable the read-only Envoy metrics listener and dedicated ClusterIP metrics Service. Null (auto) enables it whenever envoyProxy.serviceMonitor.enabled is true for the stock bootstrap; set true to expose read-only metrics without a ServiceMonitor CRD (or when your custom configOverride provides a listener on envoyProxy.metrics.port), or false to disable. |
| envoyProxy.metrics.port | int | `9902` | Port for the dedicated read-only Envoy metrics listener. |
| envoyProxy.nodeSelector | object | `{}` | Node selector configuration for the Envoy pods. |
| envoyProxy.podAnnotations | object | `{}` | Annotations to add to the Envoy service pod. |
| envoyProxy.podDisruptionBudget | object | [See values.yaml](values.yaml#L2005) | PodDisruptionBudget configuration for the Envoy service. |
| envoyProxy.podDisruptionBudget.annotations | object | `{}` | Annotations for the PodDisruptionBudget. |
| envoyProxy.podDisruptionBudget.enabled | bool | `false` | Whether to create a PodDisruptionBudget for the Envoy pods. |
| envoyProxy.podDisruptionBudget.minAvailable | int | `1` | Minimum number of Envoy pods that must remain available during voluntary disruptions. Only one of minAvailable or maxUnavailable may be set. |
| envoyProxy.podLabels | object | `{}` | Labels for the Envoy service pod. |
| envoyProxy.podSecurityContext | object | [See values.yaml](values.yaml#L1916) | Pod-level security context settings for the Envoy service. |
| envoyProxy.podSecurityContext.fsGroup | int | `1000` | The file system group ID to use for all containers. |
| envoyProxy.podSecurityContext.runAsGroup | int | `101` | GID of the `envoy` user. |
| envoyProxy.podSecurityContext.runAsUser | int | `101` | UID of the `envoy` user in the Envoy image, which starts as root unless told otherwise. Set to `null` (and `runAsGroup`) where the platform assigns UIDs, such as OpenShift. An explicit global `podSecurityContext.runAsUser` / `runAsGroup` takes precedence over this default. |
| envoyProxy.readinessProbe | object | [See values.yaml](values.yaml#L1987) | Readiness probe for the Envoy container (admin interface /ready). |
| envoyProxy.resources | object | `{}` | Kubernetes deployment resources configuration for the Envoy service. Utilization-based autoscaling requires a matching resource request. |
| envoyProxy.securityContext | object | [See values.yaml](values.yaml#L1925) | Container-level security context settings for the Envoy service. seccompProfile falls back to the global `securityContext.seccompProfile`, then RuntimeDefault. |
| envoyProxy.securityContext.allowPrivilegeEscalation | bool | `false` | Block setuid binaries from gaining privileges. |
| envoyProxy.securityContext.capabilities | object | `{"drop":["ALL"]}` | Linux capabilities to drop. |
| envoyProxy.securityContext.runAsNonRoot | bool | `true` | Refuse to start if the image resolves to UID 0. |
| envoyProxy.service | object | [See values.yaml](values.yaml#L1938) | Service configuration for the Envoy service. |
| envoyProxy.service.annotations | object | `{}` | Annotations for the Envoy service. |
| envoyProxy.service.exposeAdminPort | bool | `false` | Bind the stock Envoy admin listener to the pod network and expose it through the Service. By default it listens only on loopback and the stock /ready probes run inside the container. Enable only for controlled in-cluster scraping or debugging. |
| envoyProxy.service.port | int | `8080` | The port number to expose for the service. |
| envoyProxy.service.type | string | `"ClusterIP"` | The Kubernetes service type to create. |
| envoyProxy.serviceAccount | object | [See values.yaml](values.yaml#L1899) | Service account configuration for the Envoy service. |
| envoyProxy.serviceAccount.annotations | object | `{}` | Annotations to add to the service account. |
| envoyProxy.serviceAccount.automount | bool | `true` | Automatically mount a ServiceAccount's API credentials. |
| envoyProxy.serviceAccount.create | bool | `true` | Specifies whether a service account should be created. |
| envoyProxy.serviceAccount.name | string | `""` | The name of the service account to use. If not set and create is true, a name is generated using the fullname template. |
| envoyProxy.serviceMonitor.annotations | object | `{}` | Additional annotations to add to the ServiceMonitor |
| envoyProxy.serviceMonitor.enabled | bool | `false` | Enable ServiceMonitor resources for Prometheus Operator |
| envoyProxy.serviceMonitor.interval | string | `"30s"` | Scrape interval for the ServiceMonitor |
| envoyProxy.serviceMonitor.labels | object | `{}` | Additional labels to add to the ServiceMonitor |
| envoyProxy.serviceMonitor.scheme | string | `"http"` | Scheme to use for scraping metrics (http or https) |
| envoyProxy.startupProbe | object | [See values.yaml](values.yaml#L1995) | Startup probe for the Envoy container (admin interface /ready). |
| envoyProxy.timeouts | object | [See values.yaml](values.yaml#L1961) | Timeouts for proxying to long-lived streams (e.g. inference gateway). Use "0s" to disable a timeout. |
| envoyProxy.timeouts.connect | string | `"30s"` | Cluster connect timeout (time to establish connection to backend). |
| envoyProxy.timeouts.request | string | `"0s"` | Total request timeout. 0 = disabled (required for streaming; not compatible with streaming if set). |
| envoyProxy.timeouts.requestHeaders | string | `"60s"` | Time to receive full request headers. 0 = disabled. |
| envoyProxy.timeouts.route | string | `"0s"` | Per-route timeout for the passthrough to backend. 0 = disabled. |
| envoyProxy.timeouts.streamIdle | string | `"0s"` | Stream idle timeout. Time with no activity before stream is closed. 0 = disabled (required for long-lived streams). |
| envoyProxy.timeouts.upstreamIdle | string | `"4s"` | Positive whole-second upstream connection idle timeout. Must be less than api.server.keepAliveTimeoutSeconds when Envoy is enabled. |
| envoyProxy.tolerations | list | `[]` | Tolerations configuration for the Envoy pods. |
| envoyProxy.topologySpreadConstraints | list | `[]` | Topology spread constraints for the Envoy pods. See https://kubernetes.io/docs/concepts/scheduling-eviction/topology-spread-constraints/ |
| evals.allowInsecureCloudpickleMetrics | bool | `false` | Accept and run cloudpickle metric bundles. A cloudpickle metric is caller-supplied Python that runs with the Evals service's credentials, so enable this only when everyone who can create metrics or submit Evals jobs is trusted to run code as the platform. Sets both the API setting (`evals.allow_insecure_cloudpickle_metrics`) and the Kubernetes and Volcano job environment. |
| evals.gymProfile | object | [See values.yaml](values.yaml#L130) | A `cpu/gym` Jobs profile for colocated Gym evaluations, which install each Gym server's dependencies at startup and need more CPU and disk than other CPU jobs. It copies `platformConfig.jobs.executor_defaults.kubernetes_job` and replaces its resources. A `cpu/gym` entry in `platformConfig.jobs.executors` replaces it. |
| evals.gymProfile.enabled | bool | `true` | Render the profile and set `evals.gym_job_executor_profile` to it. |
| evals.gymProfile.resources | object | [See values.yaml](values.yaml#L134) | The profile's container resources. |
| existingSecret | string | `"ngc-api"` | You can use an existing Kubernetes secret for communicating with the NGC API for downloading models. The chart uses the `ngcAPIKey` value to generate the secret if you set this to an empty string. |
| externalClickhouse | object | [See values.yaml](values.yaml#L1016) | External ClickHouse configuration. These values are used when `clickhouse.enabled` is false. |
| externalClickhouse.database | string | `"intake"` | ClickHouse database used by Intake. |
| externalClickhouse.existingSecret | string | `""` | Name of an existing Secret containing the ClickHouse password. Required when using external ClickHouse. |
| externalClickhouse.existingSecretPasswordKey | string | `""` | Key in existingSecret containing the ClickHouse password. Required when using external ClickHouse. |
| externalClickhouse.host | string | `""` | External ClickHouse host. Required when the embedded ClickHouse is disabled. |
| externalClickhouse.port | int | `8123` | External ClickHouse HTTP interface port. |
| externalClickhouse.secure | bool | `false` | Whether Intake should connect to ClickHouse over HTTPS. |
| externalClickhouse.user | string | `"nemo"` | ClickHouse username used by Intake. |
| externalDatabase | object | [See values.yaml](values.yaml#L891) | External PostgreSQL configuration settings. These values are only used when postgresql.enabled is set to false. |
| externalDatabase.database | string | `"nemohelix"` | Database name. |
| externalDatabase.existingSecret | string | `""` | Name of an existing secret resource containing the database credentials. |
| externalDatabase.existingSecretPasswordKey | string | `""` | Name of an existing secret key containing the database credentials. |
| externalDatabase.host | string | `"localhost"` | External database host address. |
| externalDatabase.port | int | `5432` | External database port number. |
| externalDatabase.uriSecret | object | [See values.yaml](values.yaml#L906) | URI secret configuration for external database. |
| externalDatabase.uriSecret.key | string | `""` | Key in the URI secret containing the database URI. |
| externalDatabase.uriSecret.name | string | `""` | Name of the URI secret. |
| externalDatabase.user | string | `"nemo"` | Database username |
| fullnameOverride | string | `""` |  |
| httpRoute.annotations | object | `{}` | Extra annotations for the HTTP Route object. |
| httpRoute.enabled | bool | `false` | Specifies whether to enable a Gateway API HTTP Route for the service. |
| httpRoute.filters | list | `[]` | This is a list of filters for the objects, such as CORS settings. |
| httpRoute.hostnames | list | `[]` | If this has a specific hostname, add the name or names here in an array. |
| httpRoute.labels | object | `{}` | Extra labels for the HTTP Route object. |
| httpRoute.parentRefs | list | `[]` | A list of Gateways to enable this route on. This is required if httpRoute.enabled is true. |
| httpRoute.pathRules | list | [See values.yaml](values.yaml#L1357) | Path matches to route queries. |
| imagePullSecrets | list | `[]` | Existing Kubernetes image pull secrets to use for pulling container images from private registries or mirrors. |
| ingress.annotations | object | `{}` | Annotations for the ingress resource. |
| ingress.className | string | `""` | The ingress class to use if your cluster has more than one class. |
| ingress.defaultHost | string | `""` | Optional default hostname. When set, one rule is generated with this host and paths from the first entry in ingress.hosts. |
| ingress.enabled | bool | `false` | Specifies whether to enable the ingress. |
| ingress.hosts[0] | object | [See values.yaml](values.yaml#L1306) | Hostname used by ingress. If blank, use path-only routing. |
| ingress.tls | list | `[]` | TLS configurations. |
| multinodeNetworking | object | [See values.yaml](values.yaml#L331) | Multi-node networking configuration for distributed GPU training. These settings control Kyverno policies that inject cloud-specific networking and NCCL configurations.  Requirements: - Kyverno policy engine must be installed in your cluster (required for multi-node networking) - Kyverno is NOT included as a subchart dependency and must be installed separately  To install Kyverno:   helm install kyverno kyverno/kyverno --namespace kyverno --create-namespace --version 3.2.0  Documentation: https://kyverno.io/docs/installation/ Helm chart: https://kyverno.github.io/kyverno/  Note: Only enable ONE cloud provider per cluster deployment. |
| multinodeNetworking.aws | object | `{"efaDevicesPerGPU":1,"enabled":false}` | AWS-specific configuration for EFA device injection |
| multinodeNetworking.aws.efaDevicesPerGPU | int | `1` | Number of EFA devices to request per GPU (typically 1 or 4) |
| multinodeNetworking.aws.enabled | bool | `false` | Enable AWS-specific Kyverno policy for EFA device injection |
| multinodeNetworking.azure | object | [See values.yaml](values.yaml#L340) | Azure-specific configuration for InfiniBand/RDMA |
| multinodeNetworking.azure.enabled | bool | `false` | Enable Azure-specific Kyverno policy for InfiniBand/RDMA configuration |
| multinodeNetworking.azure.rdmaDeviceName | string | `"hca_shared_devices_a"` | RDMA device plugin resource name |
| multinodeNetworking.azure.rdmaDevicesPerGPU | int | `1` | Number of RDMA devices to request per GPU |
| multinodeNetworking.gcp | object | `{"enabled":false}` | GCP-specific configuration for TCP-X/TCP-XO |
| multinodeNetworking.gcp.enabled | bool | `false` | Enable GCP-specific Kyverno policy for TCP-X/TCP-XO configuration |
| multinodeNetworking.oci | object | `{"enabled":false,"rdmaDevicesPerGPU":8}` | OCI-specific configuration for InfiniBand/SR-IOV |
| multinodeNetworking.oci.enabled | bool | `false` | Enable OCI-specific Kyverno policy for InfiniBand/SR-IOV configuration |
| multinodeNetworking.oci.rdmaDevicesPerGPU | int | `8` | Number of RDMA devices (mlnxnics) to request per GPU |
| nameOverride | string | `""` | Overrides for name and fullname templates |
| ncclTest | object | [See values.yaml](values.yaml#L786) | NCCL chart test (`helm test`): multi-node allreduce check. Templates use helm.sh/hook: test — they are not created on install/upgrade, only when you run helm test. Requires nodes labeled with gpuNodeLabelKey/gpuNodeLabelValue (default NFD / GPU operator style). See https://helm.sh/docs/topics/chart_tests/ |
| ncclTest.configMapCleanupJob | object | [See values.yaml](values.yaml#L815) | Post-test hook Job (after orchestrator): deletes the scripts ConfigMap (helm.sh/hook-weight 5). |
| ncclTest.gpuNodeLabelKey | string | `"nvidia.com/gpu.present"` | Node label used to discover GPU workers (must match your cluster). |
| ncclTest.gpuResourceKey | string | `"nvidia.com/gpu"` | Resource name for GPU capacity on worker pods (e.g. nvidia.com/gpu or a MIG device). |
| ncclTest.gpusPerNode | int | `1` | GPUs per worker pod / per node (torch.distributed nproc_per_node). IMPORTANT: Set this value before testing |
| ncclTest.iterations | int | `3` | How many times to run the full multinode NCCL test (orchestrator loop; env NCCL_TEST_ITERATIONS). Increase the test timeout on helm test if increasing this variable |
| ncclTest.validation.minBandwidthMBpsAt1024MB | int | `8000` | Minimum allreduce bandwidth (MB/s) at 1024MB message size; 0 disables the floor check in nccl_test.py. |
| ncclTest.waitTimeoutSeconds | int | `900` | Max seconds to wait for each worker pod to complete. |
| networkPolicies | object | [See values.yaml](values.yaml#L362) | NetworkPolicy configuration. Enable the top-level switch to render all default policies, then disable individual policies only for cluster-specific exceptions. For a Calico-backed smoke test, see https://docs.nvidia.com/nemo-helix/documentation/kubernetes-deployment/setup/helm/network-policy-smoke-test. |
| networkPolicies.api | object | [See values.yaml](values.yaml#L380) | NetworkPolicy configuration for the Platform API pods. |
| networkPolicies.api.builderSteps | object | `{"enabled":null}` | Allow build step pods in builder.namespace to reach the Platform API pods directly when builder.enabled is true. |
| networkPolicies.api.builderSteps.enabled | string | `nil` | Enable direct ingress from builder step pods. Null (auto) allows ingress when workload identity auth is not configured and denies it when workload identity auth is enabled; set true or false to override. |
| networkPolicies.api.deployedAgents | object | `{"enabled":null}` | Allow deployed agent pods (managed-by=nemo-deployments with nemo.agents/deployment) to reach the Platform API directly. Covers the release namespace and any namespaces in networkPolicies.deployments.extraNamespaces. Plain model servers and sandbox pods are not included. |
| networkPolicies.api.deployedAgents.enabled | string | `nil` | Enable direct ingress from deployed agent pods. Null (auto) allows ingress when workload identity auth (auth.oidc.workload) is not configured and denies it when workload identity auth is enabled; set true or false to override. |
| networkPolicies.api.enabled | bool | `true` | Create NetworkPolicy resources that isolate Platform API pod ingress. |
| networkPolicies.api.envoyProxy | object | `{"enabled":true}` | Allow the chart's Envoy proxy pods (`app.kubernetes.io/component: nhx-envoy`) to reach the Platform API pods when auth and Envoy are enabled. Keeps Envoy-to-API traffic allowed even if sameReleasePods is disabled. |
| networkPolicies.api.envoyProxy.enabled | bool | `true` | Enable explicit ingress from the chart's Envoy proxy pods when auth and Envoy are enabled. |
| networkPolicies.api.extraIngress | list | `[]` | Extra NetworkPolicy ingress rules appended to the API policy, for cluster-specific ingress controllers, gateways, monitoring, or debugging pods. |
| networkPolicies.api.managedJobs | object | [See values.yaml](values.yaml#L398) | Allow managed job pods to reach the Platform API pods directly. Covers the release namespace and any namespaces in networkPolicies.jobs.extraNamespaces. |
| networkPolicies.api.managedJobs.enabled | string | `nil` | Enable direct ingress from managed job pods. Null (auto) allows ingress when workload identity auth (auth.oidc.workload) is not configured and denies it when workload identity auth is enabled; set true or false to override. |
| networkPolicies.api.managedJobs.podSelector | object | [See values.yaml](values.yaml#L402) | Pod selector for managed job pods. The default matches Kubernetes/Volcano pods created by the jobs controller. |
| networkPolicies.api.modelAdapters | object | `{"enabled":null}` | Allow Models-controller serving pods with LoRA sidecars to reach the Models and Files APIs directly. Covers the release namespace and any namespaces in networkPolicies.deployments.extraNamespaces. |
| networkPolicies.api.modelAdapters.enabled | string | `nil` | Enable direct ingress from Models-controller serving pods with LoRA sidecars. Null (auto) allows ingress when workload identity auth is not configured and denies it when workload identity auth is enabled; set true or false to override. |
| networkPolicies.api.modelPullers | object | `{"enabled":null}` | Allow Models-controller weight-puller pods to reach the Files API directly. Covers the release namespace and any namespaces in networkPolicies.deployments.extraNamespaces. Model servers and sandbox pods are not included. |
| networkPolicies.api.modelPullers.enabled | string | `nil` | Enable direct ingress from Models-controller weight-puller pods. Null (auto) allows ingress when workload identity auth is not configured and denies it when workload identity auth is enabled; set true or false to override. |
| networkPolicies.api.port | string | `""` | Optional NetworkPolicy port for the Platform API. Empty uses api.service.port. |
| networkPolicies.api.sameReleasePods | object | `{"enabled":true}` | Allow pods from the same Helm release namespace that carry the chart selector labels to reach the Platform API pods. |
| networkPolicies.api.sameReleasePods.enabled | bool | `true` | Enable ingress from same-release pods. |
| networkPolicies.api.tlsEndpoint | object | `{"enabled":null}` | Allow in-cluster TLS-terminating Ingress or Gateway pods configured in networkPolicies.tlsEndpoint.peers to reach the Platform API pods directly. |
| networkPolicies.api.tlsEndpoint.enabled | string | `nil` | Enable ingress from networkPolicies.tlsEndpoint.peers when networkPolicies.tlsEndpoint.enabled is true and peers are configured. Null (auto) allows ingress when auth.direct_bearer_ingress is enabled and denies it otherwise (keeping traffic routed through Envoy in gateway mode); set true or false to override. |
| networkPolicies.builder | object | [See values.yaml](values.yaml#L626) | NetworkPolicy configuration for pods in the container image build namespace (rendered only when builder.enabled is true). |
| networkPolicies.builder.controlStep | object | [See values.yaml](values.yaml#L744) | Optional egress policy for the `build` (control/supervisor) step pod, which needs Kubernetes API access to create and watch Kaniko sandboxes. Enable once kubernetesApi peers or ipBlocks are configured for your cluster. |
| networkPolicies.builder.controlStep.enabled | bool | `false` | Create an egress NetworkPolicy for the `build` supervisor step pod. Automatically enabled if kubernetesApi peers or ipBlocks are configured, or set true explicitly. |
| networkPolicies.builder.controlStep.extraEgress | list | `[]` | Extra NetworkPolicy egress rules appended to the `build` supervisor step egress policy. |
| networkPolicies.builder.controlStep.kubernetesApi | object | [See values.yaml](values.yaml#L754) | Kubernetes API server destinations for the `build` supervisor step pod. |
| networkPolicies.builder.controlStep.kubernetesApi.ipBlocks | list | `[]` | CIDR blocks matching the Kubernetes API server endpoint IPs. |
| networkPolicies.builder.controlStep.kubernetesApi.peers | list | `[]` | NetworkPolicyPeer entries matching the Kubernetes API server pods (for clusters where control-plane pods are selectable). |
| networkPolicies.builder.controlStep.kubernetesApi.ports | list | [See values.yaml](values.yaml#L760) | Kubernetes API server ports. |
| networkPolicies.builder.controlStep.podSelector | object | [See values.yaml](values.yaml#L748) | Pod selector for the `build` supervisor step pod. |
| networkPolicies.builder.enabled | bool | `true` | Create NetworkPolicy resources in builder.namespace when builder.enabled is true. |
| networkPolicies.builder.sandbox | object | [See values.yaml](values.yaml#L630) | Isolation for untrusted Kaniko build sandbox pods (`nhx.nvidia.com/sandbox: "true"`). |
| networkPolicies.builder.sandbox.dns | object | [See values.yaml](values.yaml#L638) | Optional cluster DNS egress for Kaniko sandboxes. Disabled by default because sandboxes use public DNS resolvers (platformConfig.builder.sandbox.dns_nameservers). |
| networkPolicies.builder.sandbox.dns.enabled | bool | `false` | Enable cluster DNS egress for Kaniko sandboxes. |
| networkPolicies.builder.sandbox.dns.namespaceSelector | object | [See values.yaml](values.yaml#L642) | Namespace selector for DNS pods. |
| networkPolicies.builder.sandbox.dns.podSelector | object | `{"matchLabels":{"k8s-app":"kube-dns"}}` | Pod selector for DNS pods. |
| networkPolicies.builder.sandbox.dns.ports | list | [See values.yaml](values.yaml#L650) | DNS ports to allow. |
| networkPolicies.builder.sandbox.enabled | bool | `true` | Create the Kaniko build sandbox NetworkPolicy. |
| networkPolicies.builder.sandbox.externalEgress | object | [See values.yaml](values.yaml#L656) | Allow egress to public external CIDR blocks (covers public DNS and public base image registries). |
| networkPolicies.builder.sandbox.externalEgress.enabled | bool | `true` | Enable egress to external CIDR blocks. |
| networkPolicies.builder.sandbox.externalEgress.ipBlocks | list | [See values.yaml](values.yaml#L660) | External destination CIDR blocks for Kaniko sandbox pods. |
| networkPolicies.builder.sandbox.externalEgress.ipv6IPBlocks | list | `[]` | Opt-in IPv6 destinations for Kaniko sandbox pods. |
| networkPolicies.builder.sandbox.externalEgress.ports | list | `[]` | Optional list of ports for external egress. Empty allows all ports to the configured ipBlocks. |
| networkPolicies.builder.sandbox.extraEgress | list | `[]` | Extra NetworkPolicy egress rules appended to the Kaniko sandbox policy. |
| networkPolicies.builder.sandbox.extraIngress | list | `[]` | Extra NetworkPolicy ingress rules appended to the Kaniko sandbox policy. Empty means default-deny ingress. |
| networkPolicies.builder.sandbox.podSelector | object | [See values.yaml](values.yaml#L634) | Pod selector for Kaniko build sandbox pods. |
| networkPolicies.builder.steps | object | [See values.yaml](values.yaml#L678) | Isolation for builder step pods (`fetch`, `build`, `push`) in builder.namespace. |
| networkPolicies.builder.steps.allStepsPodSelector | object | [See values.yaml](values.yaml#L682) | Pod selector for all builder step pods (used for default-deny ingress). |
| networkPolicies.builder.steps.dns | object | [See values.yaml](values.yaml#L704) | Allow DNS lookup from builder step pods. |
| networkPolicies.builder.steps.dns.enabled | bool | `true` | Enable egress to DNS pods. |
| networkPolicies.builder.steps.dns.namespaceSelector | object | [See values.yaml](values.yaml#L708) | Namespace selector for DNS pods. |
| networkPolicies.builder.steps.dns.podSelector | object | `{"matchLabels":{"k8s-app":"kube-dns"}}` | Pod selector for DNS pods. |
| networkPolicies.builder.steps.dns.ports | list | [See values.yaml](values.yaml#L716) | DNS ports to allow. |
| networkPolicies.builder.steps.egressPodSelector | object | [See values.yaml](values.yaml#L687) | Pod selector for fetch and push step pods (used for egress isolation; excludes the `build` supervisor step by default because it calls the cluster-specific Kubernetes API server). |
| networkPolicies.builder.steps.enabled | bool | `true` | Create default-deny ingress for all builder step pods and egress isolation for fetch/push step pods. |
| networkPolicies.builder.steps.externalEgress | object | [See values.yaml](values.yaml#L722) | Allow egress to external CIDR blocks (for container registries and public TLS endpoints). |
| networkPolicies.builder.steps.externalEgress.enabled | bool | `true` | Enable egress to external CIDR blocks. |
| networkPolicies.builder.steps.externalEgress.ipBlocks | list | [See values.yaml](values.yaml#L726) | External destination CIDR blocks for builder step pods. |
| networkPolicies.builder.steps.externalEgress.ipv6IPBlocks | list | `[]` | Opt-in IPv6 destinations for builder step pods. |
| networkPolicies.builder.steps.externalEgress.ports | list | `[]` | Optional list of ports for external egress. Empty allows all ports to the configured ipBlocks. |
| networkPolicies.builder.steps.extraEgress | list | `[]` | Extra NetworkPolicy egress rules appended to the builder steps egress policy (for example a private in-cluster container registry). |
| networkPolicies.builder.steps.extraIngress | list | `[]` | Extra NetworkPolicy ingress rules appended to the builder steps ingress policy. Empty means default-deny ingress. |
| networkPolicies.builder.steps.platformApi | object | `{"enabled":null,"port":""}` | Allow builder step pods to reach the Platform API pods in the release namespace directly. |
| networkPolicies.builder.steps.platformApi.enabled | string | `nil` | Enable direct egress to the Platform API pods. Null (auto) allows direct egress when workload identity auth (auth.oidc.workload) is not configured and denies it when workload identity auth is enabled; set true or false to override. |
| networkPolicies.builder.steps.platformApi.port | string | `""` | Optional NetworkPolicy port for the platform API. Empty uses api.service.port. |
| networkPolicies.clickhouse | object | `{"enabled":true,"extraIngress":[]}` | Ingress isolation for embedded ClickHouse. Requires a NetworkPolicy-enforcing CNI and the top-level switch. Only same-release API pods are allowed by default. |
| networkPolicies.clickhouse.enabled | bool | `true` | Create the embedded ClickHouse ingress policy. |
| networkPolicies.clickhouse.extraIngress | list | `[]` | Additional ingress rules for cluster-specific ClickHouse clients. Kubernetes NetworkPolicy allowances are additive. |
| networkPolicies.controller | object | [See values.yaml](values.yaml#L467) | NetworkPolicy configuration for the core controller pods. |
| networkPolicies.controller.enabled | bool | `true` | Create NetworkPolicy resources that isolate core controller pod ingress. |
| networkPolicies.controller.extraIngress | list | `[]` | Extra NetworkPolicy ingress rules appended to the core controller policy, for cluster-specific monitoring or debugging pods. |
| networkPolicies.controller.port | string | `""` | Optional NetworkPolicy port for the core controller. Empty uses core.controller.service.port. |
| networkPolicies.controller.sameReleasePods | object | `{"enabled":true}` | Allow pods from the same Helm release namespace that carry the chart selector labels to reach the core controller pods. |
| networkPolicies.controller.sameReleasePods.enabled | bool | `true` | Enable ingress from same-release pods. |
| networkPolicies.deployments | object | [See values.yaml](values.yaml#L550) | NetworkPolicy configuration for workload pods created by the deployments plugin (`managed-by: nemo-deployments`), including agent deployments and model serving/puller pods. |
| networkPolicies.deployments.egress | object | [See values.yaml](values.yaml#L576) | Egress isolation for managed deployment pods. |
| networkPolicies.deployments.egress.dns | object | [See values.yaml](values.yaml#L586) | Allow DNS lookup from managed deployment pods. |
| networkPolicies.deployments.egress.dns.enabled | bool | `true` | Enable egress to DNS pods. |
| networkPolicies.deployments.egress.dns.namespaceSelector | object | [See values.yaml](values.yaml#L590) | Namespace selector for DNS pods. |
| networkPolicies.deployments.egress.dns.podSelector | object | `{"matchLabels":{"k8s-app":"kube-dns"}}` | Pod selector for DNS pods. |
| networkPolicies.deployments.egress.dns.ports | list | [See values.yaml](values.yaml#L598) | DNS ports to allow. |
| networkPolicies.deployments.egress.enabled | bool | `true` | Create the managed deployments egress policy. |
| networkPolicies.deployments.egress.externalEgress | object | [See values.yaml](values.yaml#L604) | Allow egress to external CIDR blocks. Excludes private, loopback, and link-local ranges by default. |
| networkPolicies.deployments.egress.externalEgress.enabled | bool | `true` | Enable egress to external CIDR blocks. |
| networkPolicies.deployments.egress.externalEgress.ipBlocks | list | [See values.yaml](values.yaml#L608) | External destination CIDR blocks for managed deployment pods. |
| networkPolicies.deployments.egress.externalEgress.ipv6IPBlocks | list | `[]` | Opt-in IPv6 destinations for managed deployments. Enabling an IPv6 Service family alone does not expand the external egress allowlist. |
| networkPolicies.deployments.egress.externalEgress.ports | list | `[]` | Optional list of ports for external egress. Empty allows all ports to the configured ipBlocks. |
| networkPolicies.deployments.egress.extraEgress | list | `[]` | Extra NetworkPolicy egress rules appended to the managed deployments egress policy. |
| networkPolicies.deployments.egress.platformApi | object | `{"enabled":null,"port":""}` | Allow managed deployment pods to reach the Platform API pods directly. |
| networkPolicies.deployments.egress.platformApi.enabled | string | `nil` | Enable direct egress to the Platform API pods. Null (auto) allows direct egress when workload identity auth (auth.oidc.workload) is not configured and denies it when workload identity auth is enabled; set true or false to override. |
| networkPolicies.deployments.egress.platformApi.port | string | `""` | Optional NetworkPolicy port for the platform API. Empty uses api.service.port. |
| networkPolicies.deployments.enabled | bool | `true` | Create NetworkPolicy resources that isolate managed deployment pods. |
| networkPolicies.deployments.extraNamespaces | list | `[]` | Additional namespaces where managed deployment pods run (multi-namespace deployment executors). The chart renders the deployment policies into the release namespace and each listed namespace. |
| networkPolicies.deployments.ingress | object | [See values.yaml](values.yaml#L560) | Ingress isolation for managed deployment pods. Admits Platform API pods by default, plus Core Controller pods on the Fabric agent serving port, preventing lateral workload-to-workload traffic. |
| networkPolicies.deployments.ingress.coreController | object | `{"enabled":true,"port":""}` | Allow Core Controller pods in the release namespace to reach Fabric agent pods (`nemo.agents/runtime: fabric`) on the agent serving port for runtime restart health checks (`GET /health`) and session cleanup (`DELETE /v1/sessions/{id}`). |
| networkPolicies.deployments.ingress.coreController.enabled | bool | `true` | Enable ingress from Core Controller pods to Fabric agent pods. |
| networkPolicies.deployments.ingress.coreController.port | string | `""` | Optional NetworkPolicy port for Fabric agent serving. Empty uses platformConfig.agents.deployments.container_port (default 8000). |
| networkPolicies.deployments.ingress.enabled | bool | `true` | Create the managed deployments ingress policy. |
| networkPolicies.deployments.ingress.extraIngress | list | `[]` | Extra NetworkPolicy ingress rules appended to the managed deployments ingress policy (for monitoring, direct gateways, or node-level probe CIDRs on CNIs such as kube-router). |
| networkPolicies.deployments.ingress.platformApi | object | `{"enabled":true}` | Allow Platform API pods in the release namespace to reach managed deployment pods (for inference gateway and agent invoke proxying). |
| networkPolicies.deployments.ingress.platformApi.enabled | bool | `true` | Enable ingress from Platform API pods. |
| networkPolicies.deployments.podSelector | object | [See values.yaml](values.yaml#L556) | Pod selector for managed deployment pods. |
| networkPolicies.enabled | bool | `false` | Create NetworkPolicy resources for enabled subpolicies. |
| networkPolicies.envoyProxy | object | [See values.yaml](values.yaml#L427) | NetworkPolicy configuration for the Envoy proxy pods (rendered only when auth.enabled and envoyProxy.enabled are true). |
| networkPolicies.envoyProxy.enabled | bool | `true` | Create NetworkPolicy resources that isolate Envoy proxy pod ingress. |
| networkPolicies.envoyProxy.extraIngress | list | `[]` | Extra NetworkPolicy ingress rules appended to the Envoy proxy policy, for cluster-specific ingress controllers, gateways, monitoring, or debugging pods. |
| networkPolicies.envoyProxy.metrics | object | `{"enabled":null,"peers":[],"port":""}` | Allow Prometheus or monitoring scrapers to reach Envoy's dedicated read-only metrics listener (envoyProxy.metrics.port, serving only GET /stats/prometheus). |
| networkPolicies.envoyProxy.metrics.enabled | string | `nil` | Enable ingress to Envoy's read-only metrics port. Null (auto) enables ingress whenever envoyProxy.metrics is active (including when envoyProxy.serviceMonitor.enabled is true); set true or false to override. |
| networkPolicies.envoyProxy.metrics.peers | list | `[]` | Optional NetworkPolicyPeer entries restricting which pods or namespaces may scrape Envoy metrics. Empty allows scraping from any pod on the dedicated read-only metrics port, but explicit peers are required when targeting envoyProxy.adminPort. |
| networkPolicies.envoyProxy.metrics.port | string | `""` | Optional NetworkPolicy port for Envoy metrics scraping. Empty uses envoyProxy.metrics.port. |
| networkPolicies.envoyProxy.port | string | `""` | Optional NetworkPolicy port for the Envoy proxy. Empty uses envoyProxy.service.port. |
| networkPolicies.envoyProxy.sameReleasePods | object | `{"enabled":true}` | Allow pods from the same Helm release namespace that carry the chart selector labels to reach the Envoy proxy pods. |
| networkPolicies.envoyProxy.sameReleasePods.enabled | bool | `true` | Enable ingress from same-release pods. |
| networkPolicies.envoyProxy.tlsEndpoint | object | `{"enabled":null}` | Allow in-cluster TLS-terminating Ingress or Gateway pods configured in networkPolicies.tlsEndpoint.peers to reach the Envoy proxy pods. |
| networkPolicies.envoyProxy.tlsEndpoint.enabled | string | `nil` | Enable ingress from networkPolicies.tlsEndpoint.peers when networkPolicies.tlsEndpoint.enabled is true and peers are configured. Null (auto) allows ingress whenever Envoy is enabled (covering standard Envoy gateway mode and direct_bearer_ingress cutovers); set false when Envoy itself terminates TLS or to override. |
| networkPolicies.jobSteps | object | [See values.yaml](values.yaml#L770) | Per-step ingress NetworkPolicies created by the jobs controller for steps that declare `network`, such as sandboxed GRPO training. |
| networkPolicies.jobSteps.allowedIngressTcpPortRanges | list | `[{"high":4999,"low":3000}]` | Half-open TCP ranges a job step may open to pods outside its own job. vLLM picks each generation server's port from the first span. Must include NeMo-RL DEFAULT_GENERATION_PORT_RANGE_LOW/HIGH. |
| networkPolicies.jobSteps.allowedIngressTcpPorts | list | `[51234]` | TCP ports a job step may open to pods outside its own job, besides the generation range. The episode broker. Must include DEFAULT_BROKER_PORT. |
| networkPolicies.jobSteps.enabled | bool | `false` | Opt in to per-step ingress NetworkPolicies. Off by default; set true to write jobs.executor_defaults step_network_policies_enabled, which lets the jobs controller create and delete those policies. The ValidatingAdmissionPolicy that limits the controller to those policies is installed from that resolved flag, including a platformConfig override, so enabling this needs Kubernetes 1.30+ (or 1.28+ with the ValidatingAdmissionPolicy feature and v1beta1 API enabled) and permission to create cluster-scoped admission resources. |
| networkPolicies.jobs | object | [See values.yaml](values.yaml#L481) | NetworkPolicy configuration for pods created by the jobs controller. |
| networkPolicies.jobs.dns | object | [See values.yaml](values.yaml#L510) | Allow DNS lookup from managed job pods. |
| networkPolicies.jobs.dns.enabled | bool | `true` | Enable egress to DNS pods. |
| networkPolicies.jobs.dns.namespaceSelector | object | [See values.yaml](values.yaml#L514) | Namespace selector for DNS pods. |
| networkPolicies.jobs.dns.podSelector | object | `{"matchLabels":{"k8s-app":"kube-dns"}}` | Pod selector for DNS pods. |
| networkPolicies.jobs.dns.ports | list | [See values.yaml](values.yaml#L522) | DNS ports to allow. |
| networkPolicies.jobs.enabled | bool | `true` | Create NetworkPolicy resources that isolate managed job pod egress. |
| networkPolicies.jobs.externalEgress | object | [See values.yaml](values.yaml#L528) | Allow egress to external CIDR blocks. The default excludes common private, loopback, and link-local ranges so enabling the policy does not allow direct access to typical in-cluster service and pod networks. |
| networkPolicies.jobs.externalEgress.enabled | bool | `true` | Enable egress to external CIDR blocks. |
| networkPolicies.jobs.externalEgress.ipBlocks | list | [See values.yaml](values.yaml#L532) | External destination CIDR blocks for managed job pods. |
| networkPolicies.jobs.externalEgress.ipv6IPBlocks | list | `[]` | Opt-in IPv6 destinations for managed jobs. Enabling an IPv6 Service family alone does not expand the external egress allowlist. |
| networkPolicies.jobs.externalEgress.ports | list | `[]` | Optional list of ports for external egress. Empty allows all ports to the configured ipBlocks. |
| networkPolicies.jobs.extraEgress | list | `[]` | Extra NetworkPolicy egress rules appended to the managed job policy, for cluster-specific dependencies or additional allowed CIDRs. |
| networkPolicies.jobs.extraNamespaces | list | `[]` | Additional namespaces where managed job pods run (multi-namespace job execution profiles). The chart renders the jobs egress policy into the release namespace and each listed namespace. Must not include builder.namespace when builder.enabled is true (use networkPolicies.builder and networkPolicies.api.builderSteps instead). |
| networkPolicies.jobs.opensandbox | object | [See values.yaml](values.yaml#L498) | Allow managed job pods to reach the OpenSandbox server when sandboxClusterCapable (or platformConfig.platform.sandbox_cluster_capable) is true. |
| networkPolicies.jobs.opensandbox.enabled | string | `nil` | Enable egress to the OpenSandbox server in opensandbox.namespace. Null (auto) allows egress when sandboxClusterCapable (or platformConfig.platform.sandbox_cluster_capable) is true and opensandbox.namespace is set; set true or false to override. |
| networkPolicies.jobs.opensandbox.podSelector | object | `{}` | Optional pod selector for OpenSandbox server pods within opensandbox.namespace. Empty falls back to opensandbox.sandboxNetworkPolicy.serverPodSelector (or all pods in opensandbox.namespace when also empty). |
| networkPolicies.jobs.opensandbox.ports | list | [See values.yaml](values.yaml#L504) | Ports the OpenSandbox server listens on (covers both port 80 from the example manifests/managed deployments and upstream default port 8080). |
| networkPolicies.jobs.platformApi | object | `{"enabled":null,"port":""}` | Allow managed job pods to reach the Platform API pods directly. |
| networkPolicies.jobs.platformApi.enabled | string | `nil` | Enable direct egress to the Platform API pods. Null (auto) allows direct egress when workload identity auth (auth.oidc.workload) is not configured and denies it when workload identity auth is enabled; set true or false to override. |
| networkPolicies.jobs.platformApi.port | string | `""` | Optional NetworkPolicy port for the platform API. Empty uses api.service.port. |
| networkPolicies.jobs.podSelector | object | [See values.yaml](values.yaml#L487) | Pod selector for managed job pods. The default matches Kubernetes/Volcano pods created by the jobs controller. |
| networkPolicies.postgresql | object | `{"enabled":true,"extraIngress":[]}` | Ingress isolation for embedded PostgreSQL. Requires a NetworkPolicy-enforcing CNI and the top-level switch. Only same-release API and controller pods are allowed by default. |
| networkPolicies.postgresql.enabled | bool | `true` | Create the embedded PostgreSQL ingress policy. |
| networkPolicies.postgresql.extraIngress | list | `[]` | Additional ingress rules for cluster-specific database clients. Kubernetes NetworkPolicy allowances are additive. |
| networkPolicies.tlsEndpoint | object | [See values.yaml](values.yaml#L367) | Shared egress target for the TLS-terminating platform endpoint (for example an Ingress or Gateway controller on a private CIDR or in-cluster namespace). Applied to managed jobs, deployments, and builder step egress policies whenever peers or ipBlocks are configured. |
| networkPolicies.tlsEndpoint.enabled | bool | `true` | Enable the shared TLS endpoint egress rule when peers or ipBlocks are configured. |
| networkPolicies.tlsEndpoint.ipBlocks | list | `[]` | CIDR blocks (each with `cidr` and optional `except`) matching a private LoadBalancer or external TLS endpoint IP that externalEgress excludes. |
| networkPolicies.tlsEndpoint.peers | list | `[]` | NetworkPolicyPeer entries (namespaceSelector / podSelector) matching the TLS-terminating Ingress or Gateway pods. |
| networkPolicies.tlsEndpoint.ports | list | `[{"port":443,"protocol":"TCP"}]` | Ports allowed to the TLS endpoint. |
| networking | object | `{"ipFamilies":[],"ipFamilyPolicy":""}` | IP family settings for Helix Services and listeners. |
| networking.ipFamilies | list | `[]` | Ordered Service IP families (IPv4 and/or IPv6). Empty uses the cluster default. Set explicitly for IPv6-only clusters; the first family is the primary family and cannot be changed on an existing Service. |
| networking.ipFamilyPolicy | string | `""` | Service IP family policy: empty (cluster default), SingleStack, PreferDualStack, or RequireDualStack. Empty preserves existing Service allocations on upgrade. |
| ngcAPIKey | string | `"YOUR-NGC-API-KEY"` | Your NVIDIA GPU Cloud (NGC) API key authenticates API calls to NGC services, such as model downloads. The existing secret overrides this key if you provide one to the `existingSecret` key. |
| opensandbox | object | [See values.yaml](values.yaml#L147) | Connection settings for an already-installed OpenSandbox server. Used when sandboxClusterCapable is true. Copy the API-key Secret into the Helm release namespace (the namespace jobs run in). Override domain for a Kata Service. |
| opensandbox.apiKeySecret | string | `"opensandbox-server-api-key"` | Kubernetes Secret in the job/release namespace holding the API key. |
| opensandbox.apiKeySecretKey | string | `"api-key"` | Key inside apiKeySecret. |
| opensandbox.composeServices | object | [See values.yaml](values.yaml#L162) | Compose services for `harbor_opensandbox` tasks that ship a `docker-compose.yaml`. The extension is a ConfigMap the stock OpenSandbox server loads at start, so enabling it also takes a server restart. The server's Helm values must mount the ConfigMap; see k8s/helm/examples/opensandbox. Needs `sandboxClusterCapable`. |
| opensandbox.composeServices.enabled | bool | `false` | Render the extension ConfigMap into `opensandbox.namespace`, and the RBAC it needs into the sandbox namespace. |
| opensandbox.composeServices.kataServerServiceAccount | string | `""` | The Kata server's ServiceAccount. Empty if you don't run one. |
| opensandbox.composeServices.sandboxNamespace | string | `""` | Namespace the server runs sandboxes in, which is `[kubernetes] namespace` in the server values. Empty is the release namespace. |
| opensandbox.composeServices.serverServiceAccount | string | `"opensandbox-server"` | The server's ServiceAccount, in `opensandbox.namespace`. |
| opensandbox.domain | string | [See values.yaml](values.yaml#L149) | In-cluster OpenSandbox Service DNS with no scheme. |
| opensandbox.namespace | string | `"opensandbox-system"` | Namespace of the OpenSandbox server, which is where `composeServices` puts the extension ConfigMap. The default matches the default `domain`. |
| opensandbox.protocol | string | `"http"` | Scheme jobs use to reach the server. In-cluster Services speak http. |
| opensandbox.sandboxNetworkPolicy | object | [See values.yaml](values.yaml#L175) | Ingress isolation for OpenSandbox sandbox pods, a second layer over the per-sandbox execd token Harbor evaluations set. It also covers ports other than execd, such as Compose services, and sandboxes from other clients. OpenSandbox's egress sidecar filters only what leaves a sandbox, so without this policy any pod that can reach a sandbox's IP can connect to it. Rendered whenever `sandboxClusterCapable` or `platformConfig.platform.sandbox_cluster_capable` is true, whatever `networkPolicies.enabled` says, and has no off switch. It admits sandbox pod ingress only from `opensandbox.namespace`; add other sources to `extraIngress`. Needs a CNI that enforces NetworkPolicy. |
| opensandbox.sandboxNetworkPolicy.extraIngress | list | `[]` | Extra NetworkPolicy ingress rules appended to the sandbox policy, such as a gateway in ingress gateway mode. `[{}]` admits all ingress. |
| opensandbox.sandboxNetworkPolicy.probePort | int | `18080` | Port of the readiness probe `probeSourceCIDRs` admits: the egress sidecar's `/healthz`, which the OpenSandbox server hard-codes as 18080. Change it only if the server you run probes another port. With `composeServices` enabled, the rule also admits 18081-18099, where the extension moves the probe when a compose service takes 18080. |
| opensandbox.sandboxNetworkPolicy.probeSourceCIDRs | list | `[]` | CIDRs the kubelet probes sandbox pods from, admitted to `probePort` only. Leave empty unless sandbox pods never become Ready. Some CNIs, such as kube-router, apply NetworkPolicy to traffic from the node itself, so the policy blocks the readiness probe on the egress sidecar OpenSandbox adds to sandboxes with a network policy, which Harbor trials have. Set it to the nodes' address range, from the `INTERNAL-IP` column of `kubectl get nodes -o wide`. |
| opensandbox.sandboxNetworkPolicy.serverPodSelector | object | `{}` | Pod selector for the OpenSandbox server pods within `opensandbox.namespace`. Empty admits every pod in that namespace. Required when the server runs in the sandbox namespace. |
| openshell | object | `{"gatewayEndpoint":""}` | OpenShell gateway, installed separately (see docs/set-up/helm/openshell.mdx). Naming it adds an `openshell` deployment executor to `platformConfig.deployments.executors` after your values are merged, so platform values that set their own executors keep them. |
| openshell.gatewayEndpoint | string | `""` | In-cluster gateway URL, e.g. `http://openshell.openshell.svc.cluster.local:8080`. Empty adds no executor. |
| openshiftRoute | object | [See values.yaml](values.yaml#L1384) | OpenShift Route (route.openshift.io/v1). Use on OpenShift to expose the API via a Route instead of Ingress. |
| openshiftRoute.annotations | object | `{}` | Annotations for the route resource. |
| openshiftRoute.enabled | bool | `false` | Specifies whether to create an OpenShift Route for the API service. |
| openshiftRoute.host | string | `""` | Hostname for the route. If empty, the OpenShift router may assign a default hostname. |
| openshiftRoute.labels | object | `{}` | Labels for the route resource. |
| openshiftRoute.service | string | [See values.yaml](values.yaml#L1390) | Service name to route to. Defaults to Envoy when auth+envoy enabled, otherwise API (tpl-evaluated). |
| openshiftRoute.targetPort | string | [See values.yaml](values.yaml#L1392) | Target port on the service. Defaults to Envoy or API port depending on auth (tpl-evaluated). |
| openshiftRoute.tls | object | `{}` | Optional TLS configuration (termination, certificate, key, etc.). See OpenShift Route spec. |
| platformConfig | object | `{}` | Platform-wide configuration settings Set configuration here to apply custom, structured configuration across all services. Applied after the base platform config is evaluated for templates. Enables adding / overriding YAML-based elements in the evaluated platform config. It is usually recommended to use this config section instead of `baseHelixConfig` unless you need to use templating features. For example, you can set the NIM default StorageClass via models.controller.backends.deployments_plugin.default_storage_class. For full configuration reference, see https://docs.nvidia.com/nemo-helix. See the generated workspace roles at the end of `values.yaml` for role overrides. |
| platformSeedJob | object | [See values.yaml](values.yaml#L1628) | Platform seed Job (Helm hook: runs after install/upgrade) Runs the platform-seed task (guardrails configs, evaluator system entities, data designer filesets). Uses post-install,post-upgrade hooks so it runs on fresh installs and can be re-triggered on no-op upgrade. |
| platformSeedJob.activeDeadlineSeconds | int | `600` | Maximum time in seconds the Job can run. |
| platformSeedJob.affinity | object | `{}` | Affinity for the platform seeding Job pod. |
| platformSeedJob.backoffLimit | int | `6` | Number of retries before considering the Job failed. |
| platformSeedJob.enabled | bool | `true` | Specifies whether to enable the platform-seed Job. |
| platformSeedJob.extraEnv | list | `[]` | Extra environment variables for the platform-seed container (e.g. CONFIG_STORE_PATH, NHX_PLATFORM_SEED_*). |
| platformSeedJob.extraVolumeMounts | list | `[]` | Extra volume mounts for the platform-seed container. |
| platformSeedJob.extraVolumes | list | `[]` | Extra volumes for the platform-seed pod. |
| platformSeedJob.nodeSelector | object | `{}` | Node selector for the platform seeding Job pod. |
| platformSeedJob.podLabels | object | `{}` | Additional labels for the platform seeding Job pod. |
| platformSeedJob.podSecurityContext | object | [See values.yaml](values.yaml#L1639) | Pod-level security context for the platform seeding Job pod. Unless explicitly set, fsGroup follows the effective runAsGroup so the seed process can read group-readable Secret volumes. |
| platformSeedJob.podSecurityContext.runAsGroup | int | `1000` | GID of the `nvs` user. |
| platformSeedJob.podSecurityContext.runAsUser | int | `1000` | UID of the `nvs` user the image files are owned by. Set to `null` (and `runAsGroup`) where the platform assigns UIDs, such as OpenShift. An explicit global `podSecurityContext.runAsUser` / `runAsGroup` takes precedence over this default. |
| platformSeedJob.resources | object | `{}` | Resource requests/limits for the platform-seed container. |
| platformSeedJob.securityContext | object | [See values.yaml](values.yaml#L1646) | Container-level security context for the platform-seed container. seccompProfile falls back to the global `securityContext.seccompProfile`, then RuntimeDefault. |
| platformSeedJob.securityContext.allowPrivilegeEscalation | bool | `false` | Block setuid binaries from gaining privileges. |
| platformSeedJob.securityContext.capabilities | object | `{"drop":["ALL"]}` | Linux capabilities to drop. |
| platformSeedJob.securityContext.runAsNonRoot | bool | `true` | Refuse to start if the image resolves to UID 0. |
| platformSeedJob.tolerations | list | `[]` | Tolerations for the platform seeding Job pod. |
| platformSeedJob.ttlSecondsAfterFinished | int | `86400` | Seconds after the Job finishes (success or failure) before it is eligible for automatic deletion. |
| podSecurityContext | object | [See values.yaml](values.yaml#L1426) | Pod security context settings applied to all services by default. These can be overridden in individual service configurations, except `runAsUser` and `runAsGroup`: an explicit global value for either one takes precedence over the per-service default. |
| postgresql | object | [See values.yaml](values.yaml#L833) | Local PostgreSQL configuration for the NeMo Helix. |
| postgresql.affinity | object | `{}` | Affinity for the PostgreSQL pod. |
| postgresql.auth | object | [See values.yaml](values.yaml#L843) | PostgreSQL authentication configuration. |
| postgresql.auth.existingSecret | string | `""` | Name of an existing secret containing the PostgreSQL password. If set, the chart does not create a secret. |
| postgresql.auth.existingSecretPasswordKey | string | `"password"` | Key in the existing secret containing the PostgreSQL password. |
| postgresql.auth.password | string | `""` | PostgreSQL password. If unset, generate a random password on install and reuse the existing Secret on upgrade. This does not rotate passwords in an initialized database; coordinate role password changes and workload restarts separately. |
| postgresql.enabled | bool | `true` | Whether to deploy the embedded PostgreSQL. If enabled, the chart deploys a single-replica PostgreSQL instance using the official Postgres image. It is NOT recommended to use the built-in PostgreSQL for production deployments. It is enabled in the chart by default for ease of getting started with the platform. If you are using an existing PostgreSQL installation, set this to false and use the "externalDatabase" configuration section. |
| postgresql.nodeSelector | object | `{}` | Node selector for the PostgreSQL pod. |
| postgresql.persistence | object | [See values.yaml](values.yaml#L858) | PostgreSQL persistence configuration. |
| postgresql.persistence.claimTemplateLabels | object | `{}` | Labels to preserve on the PostgreSQL volume claim template. Copy existing StatefulSet claim-template labels exactly and retain them on future upgrades; these labels are immutable. Supplied labels override the default component label. |
| postgresql.persistence.storageClass | string | `""` | Storage class for the PostgreSQL PVC. If unset, the cluster default is used. |
| postgresql.podSecurityContext | object | `{}` | Optional pod security context for the PostgreSQL pod (e.g. for OpenShift SCC). |
| postgresql.resources | object | `{}` | Optional resource limits/requests for the PostgreSQL container. |
| postgresql.securityContext | object | `{}` | Optional container security context for the PostgreSQL container. |
| postgresql.service | object | `{"port":5432}` | PostgreSQL service configuration. |
| postgresql.serviceAccount | object | [See values.yaml](values.yaml#L873) | Service account for the PostgreSQL pod. |
| postgresql.serviceAccount.annotations | object | `{}` | Annotations to add to the service account. |
| postgresql.serviceAccount.automount | bool | `true` | Automatically mount the ServiceAccount's API credentials. |
| postgresql.serviceAccount.create | bool | `true` | Specifies whether a service account should be created for the PostgreSQL pod. |
| postgresql.serviceAccount.name | string | `""` | The name of the service account to use. If not set and create is true, a name is generated from the release fullname. |
| postgresql.tolerations | list | `[]` | Tolerations for the PostgreSQL pod. |
| sandboxClusterCapable | bool | `false` | Whether OpenSandbox is installed on this cluster. The chart does not install OpenSandbox. Defaults to false so sandboxed GRPO fail-closes until you deploy OpenSandbox and set this true. See the OpenSandbox section in this README. |
| scheduling.kai | object | [See values.yaml](values.yaml#L200) | Applies only when `scheduler` is `kai`, to the built-in Kubernetes Job profiles. Custom execution profiles must set `scheduler_name` and `queue` themselves. |
| scheduling.kai.priorityClassName | string | `""` | Priority class set as the `priorityClassName` label on the Job and its pods. KAI uses it only if a PriorityClass of that name exists. Empty adds no label. |
| scheduling.kai.queue | string | `"default-queue"` | Leaf queue the jobs of this deployment run in. The chart does not create it. Give each deployment in a cluster its own queue. |
| scheduling.kai.queueLabelKey | string | `"kai.scheduler/queue"` | Label key that carries the queue on the Job and its pods. NVIDIA Run:ai reads `runai/queue`. |
| scheduling.kai.schedulerName | string | `"kai-scheduler"` | Scheduler name set on job pods. NVIDIA Run:ai uses `runai-scheduler`. |
| scheduling.kai.waitForCapacitySeconds | int | `3600` | Seconds a job step may stay pending once its pods exist, so a node autoscaler has time to add nodes (the profile's `ttl_seconds_waiting_for_capacity`). It only extends `ttl_seconds_before_active` (30 minutes by default), so a smaller value changes nothing. `null` keeps `ttl_seconds_before_active`. |
| scheduling.scheduler | string | `"volcano"` | Scheduler for multi-node (`gpu_distributed`) jobs, and the scheduler RBAC the chart grants the core controller. `volcano` runs them as Volcano Jobs. `kai` runs them as indexed Kubernetes Jobs scheduled by KAI Scheduler (Kubernetes 1.28 or later). `none` removes the Volcano RBAC, so the default multi-node profiles fail. Use it only with a custom `gpu_distributed` profile that runs on `kubernetes_job`. |
| secrets | object | [See values.yaml](values.yaml#L23) | Platform secret material configuration. |
| secrets.defaultEncryptionKey.existingSecret | object | [See values.yaml](values.yaml#L36) | Existing Kubernetes Secret containing the key for encrypting platform secrets. If name is set, the chart does not create or generate the default api-env Secret. |
| secrets.defaultEncryptionKey.existingSecret.key | string | `"NHX_SECRETS_DEFAULT_ENCRYPTION_KEY"` | Key in the existing Secret. After Kubernetes decodes the Secret data, the loaded value must be the base64-encoded NHX_SECRETS_DEFAULT_ENCRYPTION_KEY string. |
| secrets.defaultEncryptionKey.existingSecret.name | string | `""` | Name of an existing Kubernetes Secret containing the encryption key. |
| secrets.defaultEncryptionKey.generated | object | [See values.yaml](values.yaml#L42) | Generated key configuration used only when value and envFromSecret are empty. The generated key is not rotated or recreated on upgrade. |
| secrets.defaultEncryptionKey.generated.activeDeadlineSeconds | int | `120` | Maximum seconds for the key generation hook to run. |
| secrets.defaultEncryptionKey.generated.affinity | object | `{}` | Affinity for the key generation hook. |
| secrets.defaultEncryptionKey.generated.backoffLimit | int | `3` | Number of retries before the key generation hook is marked failed. |
| secrets.defaultEncryptionKey.generated.image.pullPolicy | string | `"IfNotPresent"` | Image pull policy for the pre-install key generation hook. |
| secrets.defaultEncryptionKey.generated.image.repository | string | `"docker.io/library/python"` | Image repository for the pre-install key generation hook. |
| secrets.defaultEncryptionKey.generated.image.tag | string | `"3.12-slim"` | Image tag for the pre-install key generation hook. |
| secrets.defaultEncryptionKey.generated.nodeSelector | object | `{}` | Node selector for the key generation hook. |
| secrets.defaultEncryptionKey.generated.podSecurityContext | object | [See values.yaml](values.yaml#L66) | Pod security context for the key generation hook. |
| secrets.defaultEncryptionKey.generated.podSecurityContext.runAsGroup | int | `1000` | Non-root GID for the hook. |
| secrets.defaultEncryptionKey.generated.podSecurityContext.runAsUser | int | `1000` | Non-root UID for the hook. Set to `null` (and `runAsGroup`) where the platform assigns UIDs, such as OpenShift. An explicit global `podSecurityContext.runAsUser` / `runAsGroup` takes precedence over this default. |
| secrets.defaultEncryptionKey.generated.resources | object | `{}` | Optional resource limits/requests for the key generation hook. |
| secrets.defaultEncryptionKey.generated.securityContext | object | [See values.yaml](values.yaml#L73) | Container security context for the key generation hook. seccompProfile falls back to the global `securityContext.seccompProfile`, then RuntimeDefault. |
| secrets.defaultEncryptionKey.generated.securityContext.allowPrivilegeEscalation | bool | `false` | Block setuid binaries from gaining privileges. |
| secrets.defaultEncryptionKey.generated.securityContext.capabilities | object | `{"drop":["ALL"]}` | Linux capabilities to drop. |
| secrets.defaultEncryptionKey.generated.securityContext.runAsNonRoot | bool | `true` | Refuse to start if the image resolves to UID 0. |
| secrets.defaultEncryptionKey.generated.serviceAccount.annotations | object | `{}` | Annotations to add to the key generation hook service account. |
| secrets.defaultEncryptionKey.generated.serviceAccount.create | bool | `true` | Specifies whether a service account should be created for the key generation hook. |
| secrets.defaultEncryptionKey.generated.serviceAccount.name | string | `""` | The name of the service account to use. Required when create is false. If not set and create is true, a name is generated using the fullname template. |
| secrets.defaultEncryptionKey.generated.tolerations | list | `[]` | Tolerations for the key generation hook. |
| secrets.defaultEncryptionKey.generated.ttlSecondsAfterFinished | int | `300` | Seconds to keep the key generation hook Job after it finishes, if the hook is not deleted first. |
| secrets.defaultEncryptionKey.value | string | `""` | Optional base64-encoded key for encrypting platform secrets. The decoded key must be at least 32 bytes. If empty and envFromSecret is not set, a pre-install hook generates a per-install key. |
| secrets.sessionEncryptionKey.existingSecret.key | string | `"session-encryption-key"` | Key containing the high-entropy text value read by the OIDC session broker. |
| secrets.sessionEncryptionKey.existingSecret.name | string | `""` | Existing Secret containing the session encryption key. Only the API container receives the selected key. |
| secrets.sessionEncryptionKey.generate | bool | `false` | Generate a persistent OIDC session encryption key on first install. Upgrades verify rather than rotate it. Mutually exclusive with existingSecret.name. |
| secrets.tokenSigning.existingSecret | object | `{"key":"private-key.pem","name":""}` | Existing Kubernetes Secret containing an unencrypted PEM-encoded RSA private key for signing NeMo Helix JWTs (workload token exchange, Scoped Access Keys, and OIDC user token signing). When name is set, the chart mounts that Secret and sets auth.token_signing.private_key_file automatically instead of generating a Secret. |
| secrets.tokenSigning.existingSecret.key | string | `"private-key.pem"` | Key inside existingSecret containing the PEM-encoded RSA private key. |
| secrets.tokenSigning.existingSecret.name | string | `""` | Name of an existing Kubernetes Secret containing the RSA signing key. |
| secrets.tokenSigning.generated | object | `{"enabled":true}` | Automatic RSA signing key generation used when auth requires token signing (such as auth.oidc.workload), no existingSecret is set, and no private_key_file is explicitly configured in platformConfig. Reuses the existing Secret on upgrade via Helm lookup rather than rotating the key. |
| secrets.tokenSigning.generated.enabled | bool | `true` | Automatically generate a 4096-bit RSA private key Secret when token signing is needed. |
| secrets.tokenSigning.mountPath | string | `"/etc/nhx/token-signing"` | Directory where the chart mounts the token signing Secret on pods that sign platform tokens. |
| securityContext | object | [See values.yaml](values.yaml#L1431) | Container security context settings applied to all services by default. These can be overridden in individual service configurations. |
| telemetry.OTEL_EXPORTER_OTLP_ENDPOINT | string | `""` | The OpenTelemetry grpc collector endpoint to export traces and metrics to. |
| telemetry.OTEL_EXPORTER_OTLP_INSECURE | bool | `true` | Whether to use an insecure connection (no TLS) to the OpenTelemetry collector endpoint. |
| telemetry.OTEL_EXPORTER_OTLP_METRICS_ENDPOINT | string | `nil` | The OpenTelemetry metrics exporter endpoint to use. Defaults to `OTEL_EXPORTER_OTLP_ENDPOINT` if not set. |
| telemetry.OTEL_EXPORTER_OTLP_METRICS_INSECURE | bool | `true` | Whether to use an insecure connection (HTTP) to the OpenTelemetry metrics exporter endpoint. Defaults to `OTEL_EXPORTER_OTLP_INSECURE` if not set. |
| telemetry.OTEL_EXPORTER_OTLP_TRACES_ENDPOINT | string | `nil` | The OpenTelemetry traces exporter endpoint to use. Defaults to `OTEL_EXPORTER_OTLP_ENDPOINT` if not set. |
| telemetry.OTEL_EXPORTER_OTLP_TRACES_INSECURE | bool | `true` | Whether to use an insecure connection (HTTP) to the OpenTelemetry traces exporter endpoint. Defaults to `OTEL_EXPORTER_OTLP_INSECURE` if not set. |
| telemetry.OTEL_METRICS_EXPORTER | string | `"none"` | The OpenTelemetry metrics exporter to use. Options are "otlp", "prometheus" or "none" to disable export. |
| telemetry.OTEL_SDK_DISABLED | bool | `false` | Disable OpenTelemetry instrumentation and exporting for all services. |
| telemetry.OTEL_TRACES_EXPORTER | string | `"none"` | The OpenTelemetry traces exporter to use. Options are "otlp" or "none" to disable export. |
