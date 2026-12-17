<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Service credentials in OpenShell sandboxes

The agent sends a placeholder. The OpenShell gateway replaces it with a Helix secret only on requests that match an approved profile. This works for OpenShell jobs and deployments, not in-memory execution.

- **Agent authors:** [Bind a secret](#environment-configuration) to a profile your operator approved.
- **Operators:** [Configure the driver and profiles](#operator-configuration). If `auth.oidc.workload` is set, also [configure delegated Helix access](#delegated-helix-access), even for workloads without external secrets.

## Environment configuration

Agent behavior stays in `agent.yaml`. Add the service URL and credential binding to its environment spec:

```yaml
name: service-access
env:
  SERVICE_URL: https://service.example
settings:
  openshell:
    providers:
      service:
        profile: service-read
        credentials:
          API_TOKEN: team/service-token
```

| Example | Meaning |
| --- | --- |
| `service` | A name you choose for this binding. `EnvironmentSpec.provider` (singular) selects the Fabric environment instead. |
| `service-read` | Approved OpenShell profile. It controls where the gateway can inject the token. |
| `API_TOKEN` | Credential slot declared by the profile. Read the placeholder from this environment variable. Don't also set it in `env`. |
| `team/service-token` | Helix secret reference, never the value. A bare `service-token` uses the workload's workspace. |

For OpenShell, put **all** secret references in provider `credentials`. Top-level and MCP `secrets` inject values into the process and prevent launch. Non-secret `env` entries pass through. Other backends accept their usual environment secrets but reject OpenShell bindings.

Compilation rejects malformed references, duplicate slots, conflicting environment variables and references that also expose the same secret through `secrets`. It removes `settings.openshell` from the agent config and keeps references separately for provisioning.

## Runtime behavior

1. The Jobs and Deployments backends check profile approval and secret access, then create a dedicated OpenShell provider for each workload binding. They send a registration ticket: a signed request naming the provider slot, Helix secret, creator and workload, with time limits and no secret value.
2. The credential driver validates the ticket and stores reference and ownership metadata in a persistent registry. Registration does not fetch the secret value.
3. On credential resolution, the driver checks the owning job attempt/step or deployment and reads the secret. With platform auth enabled, it checks the signed creator's current permission through Auth, then reads using the driver's service identity. OpenShell receives the value; the sandbox receives a placeholder.
4. The Jobs and Deployments backends attach providers before launch and remove them after sandbox deletion. Ownership labels support retries and cleanup after controller restarts; an orphan sweep reclaims providers whose sandboxes are missing after a ten-minute creation grace period.

Provider-bearing sandboxes retain their external-service network rules and use a restricted platform REST allowlist enforced by OpenShell. It permits required workload operations, declared filesets, inference and telemetry, while excluding secret reads, entity access, token minting and new job submission. The gateway's network policy, TLS inspection and attachment authorization must remain enforced. Gateway administrators are trusted.

## Operator configuration

1. Upgrade all environment consumers first. Older versions discard `settings.openshell`. Mixed versions are unsupported.
2. Run the [credential driver](../../nemo-deployments/examples/openshell/credential-driver.md) beside a dedicated gateway. It cannot also serve unrelated raw provider credentials. Keep the signing key and gateway admin credentials outside sandboxes.
3. Install the [service-read example](../../nemo-deployments/examples/openshell/credential-driver.md#example-inject-a-bearer-token-into-a-get-request) or your own profile. Match the gateway ID and signing key to the driver.
4. Add this block inside the OpenShell executor `config` for deployments or execution profile `config` for jobs. If `auth.oidc.workload` is set, add `platform_profile` to the same block.

```yaml
gateway_credentials:
  gateway_id: production-gateway
  registration_key_file: /run/nemo-driver-credentials/registration.key
  renewal_mode: helix
  renewal_interval_seconds: 10
  credential_refresh_verified: false
  profiles:
    service-read:
      profile_workspace: openshell-team
      workspaces: [team]
      credential_keys: [API_TOKEN]
```

`profile_workspace` names the **OpenShell** workspace that owns the profile (empty for a global profile). `workspaces` lists the **Helix** workspaces allowed to use it. External profiles must declare the approved slots and explicit external hosts. Helix rejects platform destinations and profiles that require the gateway to mint refresh material.

For Helix renewal, configure profile credentials with `stable_placeholder: true` so a running process keeps using its startup reference as values change. A platform access profile without it is rejected in that mode. OpenShell's profile client checks gateway support before enabling this option; raw API clients must check `LintProviderProfilesResponse.supports_stable_placeholder`. The gateway and supervisor must both support it. Expiry and provider detachment still block credential resolution.

| Setting | Behavior |
| --- | --- |
| `renewal_mode: helix` | Jobs and Deployments controllers recheck access and trigger fresh credential resolution through existing provider handles, including idle sandboxes. |
| `renewal_interval_seconds` | Minimum interval between successful updates; default 10 seconds, range 1–15. Controller polling and gateway propagation add delay. |
| `renewal_mode: gateway` | Default; Helix sends no periodic updates. Requires renewal support in the selected gateway build. |
| `credential_refresh_verified` | Defaults to false and blocks provider workloads until the operator verifies refresh behavior. It is an attestation, not automatic capability detection. |

With auth enabled, Helix checks the creator's permission at provisioning and resolution. With auth disabled, start the driver with `--auth-disabled`. Provisioning checks existence only. Restrict API access to trusted administrators: there is no per-user authorization. Both modes enforce signed scopes, profile approval, workload checks and network restrictions, and reject tickets from the other mode.

### Verify renewal before production

Set `credential_refresh_verified: true` in an isolated test installation first. Keep the same process and startup placeholder throughout each test. Restarting the agent can hide a broken refresh.

- Make a request after the original credential expires. Rotate the secret and confirm the receiver sees the new value without logging it.
- Deny access or delete the secret. In Helix renewal mode, confirm the controller removes the provider.
- Interrupt resolution. Confirm cached credentials stop working by their expiry.
- Confirm the sandbox cannot reach disallowed platform endpoints.

Only then set the flag in production.

## Delegated Helix access

When `auth.oidc.workload` is set, Helix refuses identity headers, so a sandbox cannot say who it acts for. An OpenShell job step or deployment then calls Helix with its creator's delegated access token, which the gateway adds on the way out. The sandbox holds only an OpenShell placeholder.

1. The controller registers a workload delegation for the creator and sends its proof to the credential driver inside a signed registration ticket. The ticket is signed, not encrypted, and the gateway relays it, so the gateway can read the proof in transit. The proof is stored only in the driver's registry and never enters the sandbox or its environment.
2. The controller creates a provider from `platform_profile`, binds it to the Helix endpoint in the sandbox policy, and creates the sandbox with it attached. The delegation is bound once to the sandbox ID the gateway returns.
3. When the gateway resolves the provider, the driver exchanges the proof at Helix for a short-lived access token and returns only the token. Helix sees the workload as the principal, acting on behalf of the creator.
4. When the step finishes or the deployment is deleted, the controller deletes the delegation, then the provider. A deleted binding drops its proof.

A job step's launcher and task read the placeholder through `NHX_ACCESS_TOKEN_FILE`. A deployed agent keeps calling its loopback proxy, which sends the placeholder as its bearer and no identity headers.

### Install the platform profile

Save this as `helix-platform.yaml`. Leave out `endpoints`: the sandbox policy binds this profile only to Helix.

```yaml
id: helix-platform
display_name: NeMo Helix platform access
description: Delegated Helix access token for the workload creator
category: other
credentials:
  - name: platform_access
    description: Creator's delegated Helix access token
    env_vars: [NHX_PLATFORM_ACCESS_TOKEN]
    required: true
    stable_placeholder: true
    auth_style: bearer
    header_name: authorization
```

On the intended gateway, install it globally with the matching OpenShell CLI:

```sh
openshell profile lint -f helix-platform.yaml
openshell profile import -f helix-platform.yaml --global
```

For a workspace profile, omit `--global` and set `platform_profile_workspace` to the current OpenShell workspace. Import creates a new profile, not an update.

Add `platform_profile` to the existing `gateway_credentials` block. If no workload binds an external secret, the whole block can be as small as:

```yaml
gateway_credentials:
  gateway_id: production-gateway
  registration_key_file: /run/nemo-driver-credentials/registration.key
  renewal_mode: helix
  credential_refresh_verified: false  # Set true only after verifying renewal.
  platform_profile: helix-platform
```

### Check launch requirements

A workload fails before anything is created unless all of these hold:

- The workload has its creator's auth context.
- `platform_profile` and `platform_egress` are configured, and the egress endpoint keeps TLS inspection (`tls` is not `skip`).
- `credential_refresh_verified` is true. The access token lives for `auth.oidc.workload.token_ttl_seconds` (default 300), so a gateway that does not refresh it cuts the workload off mid-run.
- For jobs, the platform URL the sandbox uses is HTTPS. The launcher does not send a bearer over plain HTTP.

Check each connection separately:

| Connection | Requirement |
| --- | --- |
| Driver to Helix Secrets | Start the server with `--helix-token-file` or [a projected Kubernetes token](../../nemo-deployments/examples/openshell/kubernetes/README.md) via `--service-account-token-file`. Neither token goes to the sandbox. |
| Driver exchanging a workload proof | `/apis/auth/discovery` must advertise workload exchange. Configure `auth.oidc.enabled`, an issuer and `auth.oidc.workload`. The driver exchanges the proof separately from its own credentials. `--auth-disabled` rejects proof bindings. |
| Gateway to Helix | Trust the Helix certificate. For a private CA, set `additional_ca_bundle` under `[openshell.supervisor.network]`. |

The launcher uses the exchanged Job token to upload logs in the Job's workspace. This requires no `JobRunner` binding. OpenShell Job steps share the verified `nhx:docker:jobs:<workspace>` actor group with Docker jobs.

### Plan for token renewal

On OpenShell 0.1.10 use `renewal_mode: helix`. That gateway does not refresh an expiring credential on its own. The controller updates the provider so the gateway resolves a fresh token.

The driver serves each token until 30 seconds before it expires, and the controller renews at half that time: every 135 seconds with the default lifetime. `renewal_interval_seconds` and the driver's cache lifetime do not apply to platform access. Two things follow:

- **Retry interrupted requests.** A provider update closes all open sandbox connections, even to unrelated endpoints. A single request cannot outlast the renewal interval.
- **Allow for revocation delay.** After delegation deletion, the gateway's token remains usable until the next renewal or expiry.

For long requests, raise `auth.oidc.workload.token_ttl_seconds` to at most half the delegation lifetime (for deployments, `workload_identity.token_expiration_seconds`, one hour by default). Helix caps tokens at delegation expiry, but the controller schedules renewal from the configured lifetime. A larger value can leave a gap in access.

## Rotation, revocation and limits

The driver does not cache secret values. OpenShell may hold resolved secrets for 300 seconds by default (`--cache-lifetime-seconds`, 1–3600 seconds). Allow time for controller polling and propagation within that lifetime. Old values may remain usable until the next successful resolution and propagation. Retain overlapping source tokens when possible.

In Helix renewal mode, confirmed permission denial or a missing secret records cleanup intent, then detaches and deletes the affected provider. Cleanup retries after failure or controller restart. Restoring permission does not undo recorded cleanup or recreate a missing provider during renewal; start a new workload to restore access. After successful revocation cleanup, renewal continues for the remaining providers. Other failures end that pass and retry on the next reconciliation without extending existing expiry.

Provider removal does not promise immediate process termination or cancellation of requests already accepted by the external service. Removing a provider leaves the underlying Helix secret intact. Source-service token revocation is separate. The Jobs and Deployments controllers retain responsibility for workload lifecycle.

Provider credentials must be signed secret references. The driver stores OpenShell's internal keys separately.
