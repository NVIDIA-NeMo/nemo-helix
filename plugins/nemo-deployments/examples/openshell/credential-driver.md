<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Connect a local OpenShell gateway to Helix secrets

The NeMo credential driver lets OpenShell retrieve Helix secrets for agents and store its own SSH keys and launch material. This example runs it alongside an OpenShell 0.1.10 gateway (`quay.io/ai-openshell/*:0.1.10`) whose providers are registered by Helix.

OpenShell workspace secrets are not supported with this driver. Keep `enable_workspace_secrets` off on the gateway; the driver refuses `workspace-secret-*` owners with `FAILED_PRECONDITION`, so OpenShell's workspace Secrets API fails cleanly instead of storing those values.

Before starting, follow the JWT-key generation instructions in [docker-compose.yml](docker-compose.yml) and check that another gateway is not using `/var/lib/openshell` or host port 17670. Both are fixed in the base configuration, regardless of the Compose project name.

## Prepare the credentials

The driver needs a signing key shared with the Helix controller and, when authentication is enabled, a token for calling Helix. Create a private directory outside the checkout with mode `0700` for these files:

- `registration.key` contains at least 32 random bytes. The controller uses this key to sign credential registrations, and the driver uses it to verify them.
- `helix.token` contains a platform-issued internal service workload access token. Its identity needs Secrets value access, read access to relevant Jobs and deployment entities, and permission to initialize the internal workspace and inspect its access grants. An ordinary user or service-account token is not sufficient. See [Mint the service token](#mint-the-service-token).

At startup, the driver creates or validates a private workspace for encrypted gateway-owned values. It defaults to `openshell-internal`; `NEMO_DRIVER_OWNED_SECRETS_WORKSPACE` selects another name in Compose, or `--owned-secrets-workspace` when running the driver directly. It rejects workspace grants to ordinary users and ensures its service identity can store, read and delete these values. Deleting an internal handle removes its owned Secret; deleting a provider binding leaves the user's source Secret intact.

The workspace is fixed once the driver stores an internal credential. Changing the setting does not migrate keys; startup rejects a name that differs from the existing state. The driver does not increase service permissions in an existing workspace. If initial setup stops between workspace creation and granting service access, an operator must grant the driver `ServiceSystem` in the selected workspace before restarting it.

The initializer copies these files into the driver's private credential volume. Each must be a regular file rather than a symlink, no larger than 64 KiB, with mode `0600`.

For Helix installations with authentication disabled, only `registration.key` is needed. Add `-f docker-compose.credentials-noauth.yml` after `-f docker-compose.credentials.yml` in the Compose commands below. If you are switching an existing installation between authentication modes, its workload providers must be recreated because bindings cannot be reused across modes.

## Configure and start the driver

Set the image tag to match your Helix installation, then fill in the credential directory and Helix URL. The gateway ID must match the Helix controller's credential configuration; it is separate from OpenShell's gateway JWT settings in `gateway-credentials.toml`.

```sh
export NEMO_HELIX_IMAGE=ghcr.io/nvidia-nemo/nemo-helix/nhx-api:YOUR_TAG
export NEMO_DRIVER_CREDENTIALS_DIR=/absolute/private/path/to/driver-credentials
export NEMO_DRIVER_HELIX_URL=https://helix.example
export NEMO_DRIVER_GATEWAY_ID=docker-dev
export NEMO_DRIVER_CACHE_LIFETIME_SECONDS=300
```

The Helix URL must use HTTPS with a certificate the driver trusts, in both authentication modes. The driver refuses an `http://` URL; `--allow-insecure-localhost` accepts only loopback hostnames, which a containerized driver cannot use to reach Helix. The overlay provides `host.docker.internal` for reaching Helix on the Docker host. For certificates issued by a private CA, mount the CA's PEM bundle read-only through an additional Compose overlay and point `NHX_CLIENT_SSL_CERT_FILE` in `credential-driver.environment` to that path. It adds the CA for Helix requests only; `SSL_CERT_FILE` would replace the system trust store instead. Python 3.13 rejects a CA certificate without the `keyCertSign` key usage, so issue the CA with `keyUsage=critical,keyCertSign,cRLSign`.

OpenShell may cache resolved provider credentials for `NEMO_DRIVER_CACHE_LIFETIME_SECONDS`, which defaults to 300 seconds and accepts values from 1–3600. Changing this setting requires recreating the driver container and affects newly resolved credentials; those already cached retain their existing deadlines. Internal SSH keys and launch material remain valid until OpenShell deletes their handles.

From this directory, start the driver and wait for its readiness check:

```sh
docker compose -p nemo-secrets-dev -f docker-compose.yml -f docker-compose.credentials.yml up -d --wait credential-driver
```

Once it is healthy, start the gateway and check the logs for credential-driver connection errors:

```sh
docker compose -p nemo-secrets-dev -f docker-compose.yml -f docker-compose.credentials.yml up -d gateway
docker compose -p nemo-secrets-dev -f docker-compose.yml -f docker-compose.credentials.yml logs --tail=50 credential-driver gateway
```

## Mint the service token

With authentication enabled, the driver authenticates as a direct `service:<name>` workload identity. The platform must run workload token auth (`auth.oidc.workload` set, which requires an HTTPS `platform.base_url`); an installation that authenticates internal callers with trusted identity headers cannot issue this token. Mint it inside the Helix API pod, which mounts the platform config and the token-signing key:

```sh
kubectl -n <namespace> exec deploy/<api-deployment> -- \
  python -m nhx.common.auth.mint_service_token --service-name openshell-credential-driver --ttl 30d \
  > "$NEMO_DRIVER_CREDENTIALS_DIR/helix.token"
chmod 0600 "$NEMO_DRIVER_CREDENTIALS_DIR/helix.token"
```

Add `openshell-credential-driver` to `auth.allowed_service_principals` in the platform config. Without it, auth rejects the principal as unknown and the driver exits at startup with `Could not validate the owned-credential workspace.`

For a local installation, run `uv run python -m nhx.common.auth.mint_service_token --config <platform config> ...` from the checkout instead. The tool refuses configs without `auth.oidc.workload`, prints only the token, and requires an explicit `--ttl` of at most `30d`. The token carries the `ServiceSystem` role and cannot be revoked individually before it expires, so pick the shortest lifetime your rotation process supports and rotate it as described below. Check it before use: `GET /apis/auth/authenticate` with the token returns principal `service:openshell-credential-driver`, `token_kind` `workload_access_token` and no `on_behalf_of`. See [Service tokens for external components](../../../../docs/auth/deployment/deployment-secrets.mdx#service-tokens-for-external-components).

## Connect the Helix controller

The Helix controller registers workload providers with the driver using the shared signing key and gateway ID. Mount `registration.key` into the controller and configure its OpenShell executor or job execution profile with that ID and the approved injection profiles, as described in the [environment integration guide](../../../nemo-agents/docs/provider-fulfillments.md#operator-configuration).

The controller reads the key only from a regular file it owns with mode `0600`. On Kubernetes, a Secret volume cannot provide that, so set `core.controller.openshellCredentials.registrationKeySecret.name` (and `.key`, default `registration.key`) in the Helix chart. An init container then stages the key at `/run/nhx-openshell-credentials/registration.key`, which `gateway_credentials.registration_key_file` must name.

Install each injection profile on the gateway with the OpenShell CLI. A profile for the bearer token slot `API_TOKEN` looks like this; OpenShell 0.1.10 requires `header_name` for `auth_style: bearer`, and Helix renewal requires `stable_placeholder: true`:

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

The readiness check confirms that the driver is listening, but does not exercise Helix authorization or credential injection. Leave `credential_refresh_verified: false` in the controller's `gateway_credentials` configuration until the installation passes the lifetime, rotation, cleanup and isolation checks in that guide.

## Rotate the service token

When the service token changes, replace the source `helix.token` and run the initializer again to copy it into the credential volume:

```sh
docker compose -p nemo-secrets-dev -f docker-compose.yml -f docker-compose.credentials.yml run --rm --no-deps credential-init
```

The running driver reads that copy on subsequent Helix requests, so it does not need a restart. The initializer refuses changes to `registration.key`; this command rotates only the service token.

Keep the signing key and the entire driver state directory across restarts, including the binding database and its `.owned-key` file. Recovery also depends on the Helix Secrets database and its encryption keys. This setup supports a single driver instance with persistent storage on one host.

The driver can also run as a foreground systemd service in a dedicated venv using `python -m nemo_deployments_plugin.backends.openshell.credential_driver.server`. The gateway and driver need the same trusted Unix user to share the private socket. Keep persistent state outside the venv and start the driver after Helix is available.
