<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Deployable plugin manifests

A manifest declares workloads for Helix to deploy. HTTP routes and UI bundles target the declared API component, never a separately hosted server. Publisher URLs can still identify SHA-256-pinned wheel or build inputs. Parsing YAML or JSON does not fetch artifacts, deploy code, or grant permissions.

```python
from nemo_helix_plugin.deployable_plugins.manifest import parse_manifest, review_manifest

manifest = parse_manifest(b"""
schema_version: 3
plugin:
  name: example
  title: Example
  components:
    api:
      source:
        image: example/app@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
      port: 8000
      health: /health
  endpoints:
    - method: GET
      path: /status
      access: read
      upstream: {component: api, path: /status}
""")
preview, consent_sha256 = review_manifest(manifest)
```

Display the **preview**, not the authored manifest. It shows environment names and secret references, not literal environment values. Consent hashes the full normalized document, including defaults, hidden values, and optional `bundle` and `navigation` declarations. A digest is not a signature or proof of publisher identity.

`permissions` defaults to empty: no callbacks. When permissions are requested, `callback_workspaces` defaults to `all`, which includes **current and future non-system workspaces**. This is only a ceiling: a callback still requires the invoking user's authority in the invocation workspace and the approved operation. Use an explicit list to restrict the ceiling; `[]` permits none. Preview shows the effective policy, and changing it changes the consent digest.

Version 3 is intentionally distinct from the prototype's external-URL v1 and narrower-default v2. Neither is accepted or automatically upgraded. Migrate and review explicitly: replace remote routes with component targets and specify `callback_workspaces: []` if the old empty scope must stay closed. This SDK contract does not implement authorization or UI deployment.

## Verify managed API requests

Protect managed FastAPI routes with `Depends(PluginTokenVerifier.from_environment())` from `nemo_helix_plugin.deployable_plugins.verifier`. The operator supplies `NHX_PLUGIN_ISSUER`, `NHX_PLUGIN_AUDIENCE` (`nhx-plugin:<name>`) and `NHX_PLUGIN_JWKS_URL` plus the expected `NHX_PLUGIN_KEY_ID`. Use a trusted HTTPS origin and `NHX_CLIENT_SSL_CERT_FILE` for a private CA. The gateway signs a fresh 60-second RS256 assertion for the effective subject, plugin, route workspace and read/write access. A workspace route must bind `{workspace}` in the plugin handler too. These assertions do **not** authorize calls back to Helix. For authenticated installs, generate a **dedicated** RSA key pair and a distinct key ID. Configure `auth.plugin_request_signing.private_key_file` on the Plugins gateway only and mount only the corresponding public PEM at `auth.plugin_request_signing.public_key_file` on Auth. Do not reuse or distribute this private key with workload, controller or seed secrets. `/apis/auth/plugin-jwks` publishes only that optional public key; an absent or invalid plugin public key does not affect `/apis/auth/jwks`. For rotation, coordinate the configured key ID, signer, and public key with workload redeployment.

With platform auth disabled the JWKS stays empty unless the local operator explicitly sets `NEMO_PLUGINS_LOCAL_ADMIN=true` and configures a signer. This publishes only the platform public key, not a workload grant or an exception to registry authorization.

## Register a manifest (metadata only)

Run the `plugins`, `entities` and `auth` services with signed human authentication and service workload tokens enabled. Configure `plugins.manifest_origins` (or `NEMO_PLUGINS_MANIFEST_ORIGINS`, a JSON array) on the platform with the exact HTTPS origins of trusted manifest publishers. An empty list denies downloads. Only use trusted publishers: the allowlist covers the **entire origin**, not a path. Explicit HTTP loopback origins are supported for local development. The server does not follow redirects or send the human's credentials to the publisher.

Using a CLI context authenticated as a human `HelixAdmin`:

```bash
nemo plugins preview https://publisher.example/plugin.yaml -f json
# Inspect the redacted manifest, permissions and workspace scope before consenting.
nemo plugins install https://publisher.example/plugin.yaml --manifest-sha256 "$REVIEWED_DIGEST" --yes
nemo plugins get example -f json
nemo plugins disable example --if-revision <revision-from-get>
nemo plugins enable example --if-revision <revision-from-disable>
nemo plugins uninstall example --if-revision <revision-from-enable>
```

Enable, disable and uninstall require the revision of the record the admin inspected. A replacement with the same name and even the same manifest has a different revision. If a mutation conflicts, get the current record and review it again. Registry writes are single-attempt in the typed SDK and CLI. If a response is lost, the server may already have committed the operation. Inspect the registration and coordinate with other operators before taking a new decision; do not blindly retry an install, enable/disable or uninstall by name. Custom HTTP clients and proxies must likewise not replay these mutations.

Install re-fetches the manifest and rejects changed consent; repeat preview rather than silently accepting a new digest. Enable/disable records intent only, not readiness. None of these commands builds an image, starts a workload, grants permissions or serves a UI. Manifests requiring UI deployment can be previewed but not installed. `plugins list` still discovers local Python entry points; `plugins get` reads a server registration.
