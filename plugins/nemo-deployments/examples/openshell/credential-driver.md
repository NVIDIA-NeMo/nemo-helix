<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Connect a local OpenShell gateway to Helix secrets

The NeMo credential driver lets OpenShell retrieve Helix secrets for agents and store its own SSH keys and launch material. This example runs it alongside an OpenShell 0.1.12 gateway (`quay.io/ai-openshell/*:0.1.12`) whose providers are registered by Helix.

OpenShell workspace secrets are not supported with this driver. Keep `enable_workspace_secrets` off on the gateway; the driver refuses `workspace-secret-*` owners with `FAILED_PRECONDITION`, so OpenShell's workspace Secrets API fails cleanly instead of storing those values.

Before starting, follow the JWT-key generation instructions in [docker-compose.yml](docker-compose.yml) and check that another gateway is not using `/var/lib/openshell` or host port 17670. Both are fixed in the base configuration, regardless of the Compose project name.

## Prepare the credentials

The driver needs a signing key shared with the Helix controller and, when authentication is enabled, a token for calling Helix. Create a private directory outside the checkout with mode `0700` for these files:

- `registration.key` contains at least 32 random bytes. The controller uses this key to sign credential registrations, and the driver uses it to verify them.
- `helix.token` contains a platform-issued workload access token for `service:openshell-credential-driver`. Mount a direct service token. The driver needs to read workload state, check creator access and initialize its storage workspace.

For authenticated Secret bindings, mount the same registration key read-only in the Secrets service. Map each gateway ID to its key path in the Helix configuration. Secrets checks the signed scope against the live Job attempt or Deployment configuration and reads the Secret on behalf of the recorded creator. The short ticket expiry limits initial registration. After registration, a workload binding can be resolved while the same workload is active and the creator retains Secret access. Authenticated reads require a workload. Standalone bindings are available with authentication disabled and expire at their signed binding deadline.

```yaml
secrets:
  openshell_registration_key_files:
    docker-dev: /run/openshell/docker-dev-registration.key
  openshell_owned_workspace: openshell-internal
auth:
  allowed_service_principals:
    - openshell-credential-driver
```

Append the unprefixed name `openshell-credential-driver` to the existing Auth list. The driver identity receives the platform's existing `ServiceSystem` privileges where they apply. Limit access to its token and protect the registration key in the controller, driver and Secrets service. If the driver connects to a trusted-header installation, start its server with `--trusted-headers` in place of `--helix-token-file`. The URL must reach the trusted service network where those headers are accepted.

At startup, the driver creates or validates a private workspace for encrypted gateway-owned values. It defaults to `openshell-internal`. If you set `NEMO_DRIVER_OWNED_SECRETS_WORKSPACE` in Compose or use `--owned-secrets-workspace`, set the same workspace in the Secrets service. The driver rejects workspace grants to ordinary users. Deleting an internal handle removes its owned credential. Deleting a provider binding leaves the user's source Secret intact.

The workspace is fixed once the driver stores an internal credential. If initial setup stops between workspace creation and granting service access, grant `service:openshell-credential-driver` the `ServiceSystem` role in that workspace before restarting the driver.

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

## Connect the Helix controller

The Helix controller registers workload providers with the driver using the shared signing key and gateway ID. Mount `registration.key` into the controller and configure its OpenShell executor or job execution profile with that ID and the approved injection profiles, as described in the [environment integration guide](../../../nemo-agents/docs/provider-fulfillments.md#operator-configuration).

The controller reads the key from any regular file of 32 to 65536 bytes and follows symlinks, like the token-signing key. On Kubernetes, store the key in a Secret, mount it read-only on the controller through `core.controller.extraVolumes` and `core.controller.extraVolumeMounts`, and point `gateway_credentials.registration_key_file` at the mounted file.

Install each injection profile on the gateway with the OpenShell CLI. A profile for the bearer token slot `API_TOKEN` looks like this; OpenShell 0.1.10+ requires `header_name` for `auth_style: bearer`, and Helix renewal requires `stable_placeholder: true`:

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

With `auth.oidc.workload` set, workloads also need a platform access profile so the gateway can inject the creator's delegated Helix token. The [environment integration guide](../../../nemo-agents/docs/provider-fulfillments.md#delegated-helix-access) has the profile and its requirements.

The readiness check confirms that the driver is listening, but does not exercise Helix authorization or credential injection. Leave `credential_refresh_verified: false` in the controller's `gateway_credentials` configuration until the installation passes the lifetime, rotation, cleanup and isolation checks in that guide.

## Upgrade an existing driver

1. Upgrade Auth, Entities and Secrets first. Leave the previous driver running until the private routes and authorization policy are available. Back up the driver state directory and Secrets database before switching the driver.
2. Stop the gateway and its driver to freeze updates. Use the new driver image or environment to list the legacy rows from the existing state directory. The inventory contains workspace and record names. It contains no credential values.

   ```sh
   python -m nemo_deployments_plugin.backends.openshell.credential_driver.sidecar export-legacy-migrations \
     --state-path /path/to/bindings.db \
     --gateway-id docker-dev \
     --registration-key-file /path/to/registration.key
   ```

3. For each inventory entry with an existing Secret, look up its immutable `id` through the metadata route `GET /apis/secrets/v2/workspaces/{workspace}/secrets/{name}` with an authorized operator identity. Approve the matching `name`, `storage_name` from the inventory, and the returned `id` in the Secrets config. An interrupted create whose older Secret is absent needs a retry from OpenShell. To approve that retry and deny unexpected Secret recreation, use `entity_id: absent` for that entry.

   ```yaml
   secrets:
     openshell_legacy_credentials:
       - name: credential-<legacy-name-suffix>
         storage_name: credential-<storage-name-suffix>
         entity_id: <original-metadata-id>
   ```

4. Restart Secrets with the approvals and start the new driver and gateway. The first resolution of an approved handle copies its encrypted record into private storage. Check that existing sandboxes can resolve their original handles before retiring the previous version.

Keep the approvals while the driver tracks those legacy handles. The original records remain available to roll back handles that predate the upgrade. Deleting a handle through the new driver removes both copies when they exist. A rollback after creating new handles requires recreating the affected OpenShell resources because the previous driver cannot read private records. Restore a coordinated backup only if you also intend to rewind the gateway and Helix state.

## Rotate the service token

When the service token changes, replace the source `helix.token` and run the initializer again to copy it into the credential volume:

```sh
docker compose -p nemo-secrets-dev -f docker-compose.yml -f docker-compose.credentials.yml run --rm --no-deps credential-init
```

The running driver reads that copy on subsequent Helix requests, so it does not need a restart. The initializer refuses changes to `registration.key`; this command rotates only the service token.

Keep the signing key and the entire driver state directory across restarts, including the binding database and its `.owned-key` file. Recovery also depends on the Helix Secrets database and its encryption keys. This setup supports a single driver instance with persistent storage on one host.

The driver can also run as a foreground systemd service in a dedicated venv using `python -m nemo_deployments_plugin.backends.openshell.credential_driver.server`. The gateway and driver need the same trusted Unix user to share the private socket. Keep persistent state outside the venv and start the driver after Helix is available.
