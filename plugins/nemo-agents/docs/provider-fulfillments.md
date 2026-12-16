<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Service credentials in OpenShell sandboxes

Helix binds existing Secrets references to operator-approved OpenShell injection profiles. The agent receives a placeholder; the trusted OpenShell gateway resolves the credential through the NeMo credential driver and injects it into matching outbound requests. Jobs and deployments support this feature when their OpenShell backend is configured and enabled by the operator.

In-memory execution rejects provider bindings.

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

`service` names the binding. `service-read` selects an approved injection profile. `API_TOKEN` is the profile's credential slot, and `team/service-token` references a Helix secret directly. A bare name uses the workload's workspace. The agent uses the `API_TOKEN` placeholder supplied by OpenShell; the spec contains no credential values.

OpenShell requires external injection bindings for all secrets. Put their references directly in provider `credentials`; top-level and MCP `secrets` are process-env injection and reject launch. Non-secret `env` entries pass through normally. Other backends retain their existing env-secret behavior and reject OpenShell provider bindings.

Compilation rejects malformed references, duplicate slots, plaintext env conflicts, and exposure of a provider-bound secret through top-level or MCP `secrets`, comparing references in the workload's workspace. It strips `settings.openshell` from the agent config and keeps the references separately for provisioning. `EnvironmentSpec.provider` (singular) selects the Fabric environment and is unrelated to credential bindings.

## Runtime behavior

1. The Jobs and Deployments backends check profile approval and secret access, then create a dedicated OpenShell provider for each workload binding. They send a registration ticket: a signed request naming the provider slot, Helix secret, creator and workload, with time limits and no secret value.
2. The credential driver validates the ticket and stores reference and ownership metadata in a persistent registry. Registration does not fetch the secret value.
3. On credential resolution, the driver checks the owning job attempt/step or deployment and reads the secret. With platform auth enabled, it checks the signed creator's current permission through Auth, then reads using the driver's service identity. OpenShell receives the value; the sandbox receives a placeholder.
4. The Jobs and Deployments backends attach providers before launch and remove them after sandbox deletion. Ownership labels support retries and cleanup after controller restarts; an orphan sweep reclaims providers whose sandboxes are missing after a ten-minute creation grace period.

Provider-bearing sandboxes retain their external-service network rules and use a restricted platform REST allowlist enforced by OpenShell. It permits required workload operations, declared filesets, inference and telemetry, while excluding secret reads, entity access, token minting and new job submission. The gateway's network policy, TLS inspection and attachment authorization must remain enforced. Gateway administrators are trusted.

## Operator configuration

Run the Helix credential driver beside a dedicated gateway. Add this block inside the OpenShell executor `config` for deployments or execution profile `config` for jobs:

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

The gateway ID and signing key must match the driver. Install profiles through OpenShell; `profile_workspace` must match the gateway workspace or be empty for a global profile. Profiles must target explicit external hosts and declare the approved credential slots. Platform destinations and profiles requiring gateway-minted refresh material are rejected. Signing keys and gateway administrator credentials stay outside sandboxes.

For Helix renewal, configure profile credentials with `stable_placeholder: true` so a running process keeps using its startup reference as values change. A platform access profile without it is rejected in that mode. OpenShell's profile client checks gateway support before enabling this option; raw API clients must check `LintProviderProfilesResponse.supports_stable_placeholder`. The gateway and supervisor must both support it. Expiry and provider detachment still block credential resolution.

| Setting | Behavior |
| --- | --- |
| `renewal_mode: helix` | Jobs and Deployments controllers recheck access and trigger fresh credential resolution through existing provider handles, including idle sandboxes. |
| `renewal_interval_seconds` | Minimum interval between successful updates; default 10 seconds, range 1–15. Controller polling and gateway propagation add delay. |
| `renewal_mode: gateway` | Default; Helix sends no periodic updates. Requires renewal support in the selected gateway build. |
| `credential_refresh_verified` | Defaults to false and blocks provider workloads until the operator verifies refresh behavior. It is an attestation, not automatic capability detection. |

Before enabling, verify that requests using the original startup placeholder continue beyond the configured credential lifetime; rotation reaches those requests; permission denial or secret deletion removes the provider; outages do not extend cached credentials; and sandbox requests to disallowed platform endpoints are blocked. Keep the original placeholder throughout validation: a fresh process environment can mask a failure affecting a running agent.

With platform auth enabled, the creator's permission is required at both provisioning and credential resolution. With auth disabled, provisioning checks secret existence; start the driver explicitly with `--auth-disabled`. Tickets from the other auth mode are rejected. Signed scopes, profile approval, workload checks and sandbox network restrictions apply in both modes. Auth-disabled installations provide no per-user access control, so reachable platform APIs remain a trusted administrative surface.

## Delegated Helix access

When `auth.oidc.workload` is set, Helix refuses identity headers, so a sandbox cannot say who it acts for. An OpenShell job step or deployment then calls Helix with its creator's delegated access token, which the gateway adds on the way out. The sandbox holds only an OpenShell placeholder.

1. The controller registers a workload delegation for the creator and sends its proof to the credential driver inside a signed registration ticket. The ticket is signed, not encrypted, and the gateway relays it, so the gateway can read the proof in transit. The proof is stored only in the driver's registry and never enters the sandbox or its environment.
2. The controller creates a provider from `platform_profile`, binds it to the Helix endpoint in the sandbox policy, and creates the sandbox with it attached. The delegation is bound once to the sandbox ID the gateway returns.
3. When the gateway resolves the provider, the driver exchanges the proof at Helix for a short-lived access token and returns only the token. Helix sees the workload as the principal, acting on behalf of the creator.
4. When the step finishes or the deployment is deleted, the controller deletes the delegation, then the provider. A deleted binding drops its proof.

A job step's launcher and task read the placeholder through `NHX_ACCESS_TOKEN_FILE`. A deployed agent keeps calling its loopback proxy, which sends the placeholder as its bearer and no identity headers.

Install one endpointless profile on the gateway. Its only endpoint is the one the sandbox policy binds, so the token can reach nothing but Helix:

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

Name it in `gateway_credentials`. `profiles` may be empty when no workload binds a secret:

```yaml
gateway_credentials:
  gateway_id: production-gateway
  registration_key_file: /run/nemo-driver-credentials/registration.key
  renewal_mode: helix
  credential_refresh_verified: true
  platform_profile: helix-platform
```

A workload fails before anything is created unless all of these hold:

- The workload has its creator's auth context.
- `platform_profile` and `platform_egress` are configured, and the egress endpoint keeps TLS inspection (`tls` is not `skip`).
- `credential_refresh_verified` is true. The access token lives for `auth.oidc.workload.token_ttl_seconds` (default 300), so a gateway that does not refresh it cuts the workload off mid-run.
- For jobs, the platform URL the sandbox uses is HTTPS. The launcher does not send a bearer over plain HTTP.

The driver refuses the registration when Helix does not advertise workload token exchange in `/apis/auth/discovery`, which requires `auth.oidc.enabled` with an issuer. It also needs `--helix-token-file`; an `--auth-disabled` driver refuses proof bindings. The gateway must trust the certificate Helix serves: for a private CA, set `additional_ca_bundle` under `[openshell.supervisor.network]`.

The launcher uploads logs with the submitting user's permissions. The user needs `filesets.update` on the job's fileset (Editor or above). OpenShell job steps share the `nhx:docker:jobs:<workspace>` actor group with Docker jobs. This group needs no `JobRunner` binding for log uploads.

On OpenShell 0.1.10 use `renewal_mode: helix`. That gateway does not resolve an expiring driver credential again by itself: with `renewal_mode: gateway`, Helix access ended when the first token expired. In Helix renewal mode the controller updates the provider so the gateway resolves a fresh token.

The driver serves each token until 30 seconds before it expires, and the controller renews at half that time: every 135 seconds with the default lifetime. `renewal_interval_seconds` and the driver's cache lifetime do not apply to platform access. Two things follow:

- OpenShell closes the sandbox's open connections when it applies a provider update. A request to any endpoint that is in flight at a renewal is cut, so workloads must retry, and a single request cannot outlast the renewal interval. Raise `auth.oidc.workload.token_ttl_seconds` for workloads that hold long requests, up to half the delegation lifetime: a deployment's `workload_identity.token_expiration_seconds`, one hour by default. Helix never issues a token that outlives the delegation, but the controller schedules renewals from the configured lifetime, so a larger value leaves the workload without Helix access between renewals.
- After a delegation is deleted, the token the gateway already holds stays usable until the next renewal or its expiry, at most the token lifetime.

## Rotation, revocation and limits

The driver has no value cache. OpenShell is trusted to hold resolved credentials for the advertised lifetime: 300 seconds by default, configurable from 1–3600 seconds with `--cache-lifetime-seconds`. Controller polling and propagation must fit within that lifetime. Rotation takes effect on a successful resolution and propagation; old values may remain usable during that interval. Retain overlapping source tokens when possible.

In Helix renewal mode, confirmed permission denial or a missing secret records cleanup intent, then detaches and deletes the affected provider. Cleanup retries after failure or controller restart. Restoring permission does not undo recorded cleanup or recreate a missing provider during renewal; start a new workload to restore access. After successful revocation cleanup, renewal continues for the remaining providers. Other failures end that pass and retry on the next reconciliation without extending existing expiry.

Provider removal does not promise immediate process termination or cancellation of requests already accepted by the external service. Removing a provider leaves the underlying Helix secret intact. Source-service token revocation is separate. The Jobs and Deployments controllers retain responsibility for workload lifecycle.

Upgrade all environment consumers before storing these specs. Older consumers that discard `settings.openshell` cannot provision these credentials; mixed-version consumers are unsupported. Provider credentials must be signed secret references; OpenShell-owned internal keys are stored separately. The gateway cannot also serve unrelated raw provider credentials.
