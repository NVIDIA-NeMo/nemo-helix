<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Connect OpenShell to Helix Secrets

Run one NeMo credential driver beside a dedicated OpenShell gateway. The gateway asks the driver for credentials over a private Unix socket. The driver reads Helix Secrets and stores the gateway's SSH keys and launch material. Sandboxes receive placeholders, not the driver's credentials.

## Choose how the driver calls Helix

| Setup | `credential-init` runs `sidecar init` with | `credential-driver` runs `server` with |
| --- | --- | --- |
| [Kubernetes service account](kubernetes/README.md) | `--service-account-token` (no path) | `--service-account-token-file /var/run/helix/token` |
| [Compose with a static service token](#start-with-docker-compose) | No mode flag | `--helix-token-file` pointing to the staged `helix.token` |
| [Compose with Helix auth disabled](docker-compose.credentials-noauth.yml) | `--auth-disabled` | `--auth-disabled` |

Both programs run from the Helix API image. [Compose](docker-compose.credentials.yml) sets the Python module in `entrypoint` and its arguments in `command`. The [Kubernetes patch](kubernetes/driver-sidecar.yaml) uses `command` and `args`. `init` stages files and exits. The server stays running. [Gateway TOML](gateway-credentials.toml) selects `nemo` and the socket path, not the startup flags.

Every mode needs the same `registration.key` on the driver and the Helix controller. It signs provider registrations, not Helix access tokens. Keep it out of sandboxes. Leave OpenShell's `enable_workspace_secrets` off: this driver does not support OpenShell workspace secrets.

## Start with Docker Compose

Use this OpenShell 0.1.12 example only for local development. The gateway accepts unauthenticated users and has access to the host Docker socket, even when Helix requires authentication.

### If Helix authentication is enabled

- Configure [workload exchange and signing](../../../../docs/auth/deployment/configuration.mdx#oidc-workload-identity-exchange). Add `openshell-credential-driver` (without `service:`) to `auth.allowed_service_principals`. Otherwise a valid token can authenticate but get HTTP 403 when the driver opens its workspace.
- Have the Helix operator issue a direct token with the server-side [issuance helper](../../../../packages/nhx_common/src/nhx/common/auth/workload_tokens.py): `await issue_service_workload_access_token_async(get_auth_config(), service_name="openshell-credential-driver")`. Keep the signing key on Helix. Protect the token: by default, the service gets `ServiceSystem` in every workspace.
- The driver does not renew a static token. [Restage a replacement](#rotation-and-recovery) before `auth.oidc.workload.token_ttl_seconds` elapses (default 300 seconds from issuance). A healthy socket does not detect an expired token.

### Start the stack

1. Follow only the JWT key generation step in [docker-compose.yml](docker-compose.yml). Check that `/var/lib/openshell` and port `17670` are free. A different project name does not isolate them.
2. Create a directory outside the checkout with mode `0700`. Use regular files, not symlinks, with mode `0600` and a maximum size of 64 KiB each:
   - `registration.key`: at least 32 random bytes. For a new installation, use `openssl rand -out registration.key 32` with `umask 077`. Preserve the key across restarts.
   - `helix.token`: the token above. User tokens and Helix `service-account:` tokens won't work. Omit this file only if Helix auth is disabled.
3. From this directory, set the image, absolute path and HTTPS URL reachable from the container. Match `NEMO_DRIVER_GATEWAY_ID` to the controller's `gateway_credentials.gateway_id`. The separate gateway JWT ID happens to use the same `docker-dev` default.

```sh
export NEMO_HELIX_IMAGE=ghcr.io/nvidia-nemo/nemo-helix/nhx-api:YOUR_TAG
export NEMO_DRIVER_CREDENTIALS_DIR=/absolute/private/path/to/driver-credentials
export NEMO_DRIVER_HELIX_URL=https://helix.example
export NEMO_DRIVER_GATEWAY_ID=docker-dev
export COMPOSE_PROJECT_NAME=nemo-secrets-dev
export COMPOSE_FILE=docker-compose.yml:docker-compose.credentials.yml
# Only if Helix itself has authentication disabled:
# export COMPOSE_FILE="$COMPOSE_FILE:docker-compose.credentials-noauth.yml"
```

Use `host.docker.internal` for Helix on the Docker host. The certificate must cover the hostname. For a private CA, save this as `docker-compose.ca.yml`, replace the host path and run `export COMPOSE_FILE="$COMPOSE_FILE:docker-compose.ca.yml"` before starting:

```yaml
services:
  credential-driver:
    volumes:
      - /absolute/path/to/ca.crt:/etc/helix-ca/ca.crt:ro
    environment:
      NHX_CLIENT_SSL_CERT_FILE: /etc/helix-ca/ca.crt
```

Keep these exports for all Compose commands, including rotation and shutdown. Start the gateway only after the driver passes its health check:

```sh
docker compose up -d --wait credential-driver
docker compose up -d gateway
docker compose ps -a
docker compose logs --tail=50 credential-driver gateway
```

Expect `credential-init` to exit with code 0, `credential-driver` to be healthy and `gateway` to run without socket errors. The driver can be silent on success. Stop with `docker compose down` without `-v` to keep the state volumes.

### Check the gateway and driver together

With the matching 0.1.12 CLI, run a disposable sandbox on this gateway. Pass the [local policy](local-sandbox-policy.yaml) explicitly: an incompatible policy in the default image can leave the sandbox in `Provisioning` with `ConfigurationInvalid`.

```sh
openshell --gateway-endpoint http://127.0.0.1:17670 sandbox create \
  --policy local-sandbox-policy.yaml --no-keep -- /bin/echo sandbox-ready
```

Expect `sandbox-ready`. This exercises the gateway's SSH credential, not [provider injection](#verify-before-enabling-workloads).

## Connect the Helix controller

1. Mount the same `registration.key` read-only in the Helix controller. Set `gateway_credentials.registration_key_file` to the path **inside the controller** and `gateway_id` to the driver's `--gateway-id`.
2. Add [gateway_credentials](../../../nemo-agents/docs/provider-fulfillments.md#operator-configuration) to the OpenShell deployment executor or Jobs execution profile `config`. Approve only the workspaces and credential slots each profile needs.
3. If `auth.oidc.workload` is set, install the [platform access profile](../../../nemo-agents/docs/provider-fulfillments.md#delegated-helix-access) and set `platform_profile` even if the workload uses no external secrets. The workload acts for its creator, not as the driver.

### Example: inject a bearer token into a GET request

Save this as `service-read.yaml`. Replace the host, path and allowed binary with those used by the workload. `stable_placeholder` lets the same running process use a rotated value with Helix renewal.

```yaml
id: service-read
display_name: Service read access
description: Bearer token for the example service
category: data
credentials:
  - name: api_token
    description: Service API token
    env_vars: [API_TOKEN]
    required: true
    stable_placeholder: true
    auth_style: bearer
    header_name: authorization
endpoints:
  - host: service.example
    port: 443
    path: /v1/items
    protocol: rest
    enforcement: enforce
    rules:
      - allow:
          method: GET
          path: /v1/items
binaries:
  - /usr/local/bin/python3.13
```

Target the intended gateway and workspace with the matching OpenShell CLI. Set `profiles.service-read.profile_workspace` in Helix to that workspace.

```sh
openshell profile lint -f service-read.yaml
openshell profile import -f service-read.yaml
```

### Verify before enabling workloads

The socket check confirms the driver answers `GetCapabilities`. It does not test injection or renewal. Keep `credential_refresh_verified: false` in production while testing the same configuration in an isolated installation with the flag enabled.

- Bind a disposable secret using the [environment example](../../../nemo-agents/docs/provider-fulfillments.md#environment-configuration). Check the receiver gets the expected header without logging its value. The sandbox should see only a placeholder.
- Keep the process running past the credential lifetime. Rotate the secret and check the original placeholder still works with the new value. Check that denial or deletion stops access and disallowed destinations stay blocked.
- Complete the [renewal checks](../../../nemo-agents/docs/provider-fulfillments.md#verify-renewal-before-production) before setting the production flag to `true`. The [credential E2E](../../../../e2e/resources/openshell_credentials/README.md) exercises the auth-disabled path only.

## Rotation and recovery

| Change | Action |
| --- | --- |
| Static service token | Replace the source `helix.token`, then run `docker compose run --rm --no-deps credential-init`. The driver rereads the staged file on its next request. No restart needed. |
| Projected token | Kubelet rotates it. The driver [rereads the live file](kubernetes/README.md#token-refresh) on each exchange. |
| Switch Helix auth on or off | Change both commands and recreate workload providers. Bindings cannot cross auth modes. |
| Provider cache lifetime | Set `NEMO_DRIVER_CACHE_LIFETIME_SECONDS` in Compose or `--cache-lifetime-seconds` on the server (1–3600, default 300). Recreate the driver. Existing deadlines, gateway-owned keys and delegated token lifetimes do not change. |

Keep `registration.key`, the gateway ID and the entire state directory, including `bindings.db.owned-key`. Recovery also requires the Helix Secrets database and its encryption keys. Deleting an internal handle deletes its owned Secret. Removing a provider leaves the user's source Secret intact.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Initializer fails | Run `docker compose logs credential-init`. Check regular files, sizes and the selected mode. A different signing key requires migration, not restaging. |
| TLS error | Mount the private CA bundle read-only and set `NHX_CLIENT_SSL_CERT_FILE` in the driver container to its path. Python 3.13 requires CA key usage `keyCertSign`. `--allow-insecure-localhost` only permits HTTP on loopback, not `host.docker.internal`. |
| Driver cannot open its workspace | The driver creates or validates `openshell-internal`. Set `NEMO_DRIVER_OWNED_SECRETS_WORKSPACE` or `--owned-secrets-workspace` before first use. It rejects ordinary user grants and cannot migrate existing state. |
| Service lacks permissions | Check Secrets value access, Jobs and deployment reads, workspace creation and grants. The driver does not expand permissions on an existing workspace. If creation was interrupted, grant its service `ServiceSystem` in that private workspace and restart. |
| Gateway cannot connect | Match the socket path and Unix UID on both sides. Only the driver should write to the socket directory. |

For systemd, use the same module arguments as Compose in `ExecStartPre` (initializer) and `ExecStart` (foreground server). Use a dedicated virtual environment, keep state outside it and start after Helix is available.
