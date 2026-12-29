<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Run the NeMo credential driver in the OpenShell gateway pod

The driver exchanges the gateway pod's rotating Kubernetes token for `service:openshell-credential-driver`. You don't need a static `helix.token`. Workloads still act for their creators.

Use this example with:

- Kubernetes 1.33+ (native sidecars), a CNI that enforces NetworkPolicy and a default storage class that supports SQLite locking and preserves private permissions.
- The [Agent Sandbox CRDs and controller](https://github.com/ai-openshell/openshell/tree/v0.1.12/deploy/helm/openshell#prerequisites) installed before the gateway.
- A dedicated, single-replica [OpenShell 0.1.12 gateway](https://github.com/ai-openshell/openshell/tree/v0.1.12/deploy/helm/openshell). The example uses `openshell` for the release, namespace and gateway service account.
- Helix in `nemo-helix` in the same cluster with [workload exchange](../../../../../docs/auth/deployment/configuration.mdx#oidc-workload-identity-exchange), `auth.enabled` and `auth.oidc.enabled`. Set both `auth.oidc.issuer` (needed for discovery) and `auth.oidc.audience`. Use HTTPS for `platform.base_url` and, if set, `platform.advertised_base_url`.

For a fresh Helix installation, the chart defaults to `existingSecret: ngc-api`. Provide that Secret with key `NGC_API_KEY` in `nemo-helix`, or set `existingSecret: ""` to have the chart create it from `ngcAPIKey`.

| File | Where it goes |
| --- | --- |
| [state.yaml](state.yaml) | Persistent claim in the gateway namespace. Keep it across upgrades. |
| [helix-values.yaml](helix-values.yaml) | Helix chart: service account mapping and controller key mount. |
| [gateway-values.yaml](gateway-values.yaml) | OpenShell Helm values. Selects `nemo` and the Unix socket in `gateway.toml`. |
| [driver-sidecar.yaml](driver-sidecar.yaml) | Strategic merge patch for the rendered gateway StatefulSet. Adds the initializer, driver, probes and mounts. Do not apply it as a standalone manifest. |

## 1. Prepare the key and storage

Set `KEY_FILE` to the absolute path of the controller's `registration.key`. For a new installation, generate it once outside the checkout with `umask 077` and `openssl rand -out registration.key 32`. From this directory, create only the missing Secrets, once per namespace:

```sh
kubectl -n openshell create secret generic openshell-registration --from-file=registration.key="$KEY_FILE"
kubectl -n nemo-helix create secret generic openshell-registration --from-file=registration.key="$KEY_FILE"
kubectl -n openshell apply -f state.yaml
```

| File | Why the mounts differ |
| --- | --- |
| `registration.key` | The initializer refuses symlinks, so it mounts the Secret key via `subPath`. `init --service-account-token` stages only this key and removes any stale `helix.token`. |
| `/var/run/helix/token` | Only the driver mounts this projection. Mount the whole directory: `subPath` would hide kubelet rotations. |

## 2. Map the gateway service account in Helix

**By default, the mapped service gets `ServiceSystem` in every workspace.** Only trusted operators should be able to run pods as this account. Never map the sandbox service account.

1. Merge [helix-values.yaml](helix-values.yaml) into your Helix values. Match `system:serviceaccount:<namespace>:<serviceAccountName>` to the gateway pod. Keep the existing client ID and append the volume and mount to any existing lists.
2. Grant the **Helix API** service account `get` on `pods` and `serviceaccounts/openshell` in the gateway namespace. If the gateway runs outside the Helix release and build namespaces, [apply the Role and RoleBinding and verify both grants](../../../../../docs/auth/deployment/deployment-secrets.mdx#kubernetes-workload-pod-access). Helix checks both UIDs on every exchange.
3. Roll out Helix. Check discovery at your Helix URL. Expect `true`, the client ID and a token endpoint:

```sh
curl -fsS https://helix.example.com/apis/auth/discovery | \
  jq '.oidc | {workload_token_exchange_enabled, workload_client_id, workload_token_endpoint}'
```

## 3. Render and deploy the gateway

Edit [driver-sidecar.yaml](driver-sidecar.yaml) before rendering:

| Example value | Replace with |
| --- | --- |
| `nhx-api:YOUR_TAG` | A Helix API image containing both driver modules, matching the Helix installation. The YAML anchor sets both images. |
| `https://helix.example.com` | Helix HTTPS base URL reachable from the pod, not the OpenShell endpoint. Allow egress and [configure CA trust](../credential-driver.md#troubleshooting) if needed. |
| `production-gateway` | The controller's `gateway_credentials.gateway_id`. Keep it stable across restarts. |
| `nemo-helix-workload` | The discovery `workload_client_id`, not `workload_audience`. |
| `1000` | The gateway's Unix UID for both containers. Ensure the group can read the Secret and write the volume roots. |

For a private CA, mount its public bundle from a ConfigMap read-only in `credential-driver`. Set the container's `NHX_CLIENT_SSL_CERT_FILE` to the mounted path, for example `/etc/helix-ca/ca.crt`. Configure trust separately for Helix clients such as the controller and seed job in `nemo-helix`. Python 3.13 requires `keyCertSign` in the CA certificate's key usage.

Replace `openshell-values.yaml` in **both commands** with your usual OpenShell values file. Omit `-f openshell-values.yaml` only if you use chart defaults. On upgrade, passing just `gateway-values.yaml` can reset other settings.

Preview the merged StatefulSet. Disable preflight only for this offline preview:

```sh
helm pull oci://quay.io/ai-openshell/charts/openshell --version 0.1.12
helm template openshell ./openshell-0.1.12.tgz -n openshell \
  -f openshell-values.yaml -f gateway-values.yaml \
  --set agentSandbox.preflight.enabled=false --show-only templates/statefulset.yaml | \
  kubectl patch --local -f - --type=strategic --patch-file driver-sidecar.yaml -o yaml
```

Deploy the chart values and patch together on every install and upgrade. Without the patch, the gateway waits for a socket that no process creates. For a Kustomize post-renderer, put the edited patch and this `kustomization.yaml` in a private temporary directory. Save Helm's input there as `resources.yaml`, emit `kubectl kustomize` output and remove the directory:

```yaml
resources:
  - resources.yaml
patches:
  - path: driver-sidecar.yaml
```

Set `POST_RENDERER` to the installed `postrenderer/v1` plugin name on Helm 4 (check `helm plugin list`), or the renderer executable path on Helm 3. If the release name differs, match the rendered StatefulSet name in the patch.

```sh
helm upgrade --install openshell ./openshell-0.1.12.tgz -n openshell \
  -f openshell-values.yaml -f gateway-values.yaml \
  --post-renderer "${POST_RENDERER:?Set the patch renderer}" --wait --timeout 8m
```

## 4. Verify the driver and connect the controller

```sh
kubectl -n openshell get pod openshell-0 -o jsonpath='{.spec.serviceAccountName}{"\n"}'
kubectl -n openshell logs openshell-0 -c credential-init
kubectl -n openshell logs openshell-0 -c credential-driver
kubectl -n openshell rollout status statefulset/openshell --timeout=3m
```

Expect service account `openshell`, a completed initializer and a ready driver and gateway. Both logs can be empty on success. The driver's startup probe waits for the service token exchange, private workspace check and socket to succeed before Kubernetes starts the gateway.

Check [controller-to-gateway authentication](../../../../../docs/set-up/helm/openshell.mdx#prerequisites) separately. The projected token authenticates the driver to Helix, not the controller to OpenShell. Install the [delegated access profile](../../../../nemo-agents/docs/provider-fulfillments.md#delegated-helix-access). Its `gateway_credentials` example matches the key mount and gateway ID here.

- Deployments: add `gateway_credentials` to the OpenShell executor's `config` in `platformConfig.deployments.executors`. Preserve other executors. The `openshell.gatewayEndpoint` shortcut does not set credentials.
- Jobs: add the same block to the OpenShell execution profile's `config`.

[Verify injection and renewal](../credential-driver.md#verify-before-enabling-workloads) before enabling production workloads. A healthy socket alone does not prove either works.

| Symptom | Check |
| --- | --- |
| Initializer cannot read `registration.key` | Check the Secret key name, `subPath`, group permissions and controller copy. Never print key or token contents. |
| Exchange disabled or refused | Check discovery, the projected audience, the exact mapping and both API read permissions in step 2. A delegated token cannot authenticate the driver. |
| Driver fails after rescheduling | Check PVC ownership and permissions. The `private` directory must stay `0700` and files private. Avoid storage that recursively grants group access on remount. |
| Gateway cannot reach the driver | Compare the rendered `socket_path` with `--socket-path`, the mounts and the UIDs. Check [workspace and TLS errors](../credential-driver.md#troubleshooting) first. |

## Token refresh

The driver rereads the projection on the first request after half the Helix token lifetime. Each refresh has a five-second timeout to leave time for the Secrets request. After a failure, the driver waits five seconds before another request can trigger a retry.

During the wait, the driver uses the cached token only until its safety cutoff: 30 seconds before expiry or a quarter of its lifetime before expiry, whichever interval is shorter. From that point, calls return `UNAVAILABLE` until an exchange succeeds.

Restart the driver after changing the mapped service name to recheck access to the private workspace. Removing a mapping stops new service tokens after rollout, but [does not revoke existing tokens](../../../../../docs/auth/deployment/configuration.mdx#kubernetes-service-accounts-for-platform-components).
