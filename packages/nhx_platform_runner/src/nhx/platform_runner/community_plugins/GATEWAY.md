<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Community plugin gateway and backend demo

Version 1 manifests map gateway endpoints to external APIs. Version 2 can
instead declare a local Docker API by image digest: Helix creates a Deployment
in `system` and routes to the endpoint published by its executor. See
[the deployment manifest contract](README.md#version-2-single-local-docker-api).
Neither path installs a wheel into the platform.
Studio runs approved UI code inside its own React tree; this is trusted code,
not an iframe or a sandbox.

## API contract for Studio

All management routes are under `/apis/plugins/-/`:

| Method / suffix | Behavior |
| --- | --- |
| `GET installed` | Installed manifest snapshots, including endpoints, navigation, bundle pin, and secret **names**, never values. |
| `GET catalog` | Available URL suggestions from the operator's local `catalog.json`; empty by default. No marketplace or automatic remote discovery. |
| `POST preview` | `{ "url": "https://.../manifest.json" }` → validated manifest, `manifest_sha256`, and trust warning. Fetches metadata only; does not install or execute a bundle. |
| `POST installed` | `{ "url": "...", "manifest_sha256": "...", "consent": true }` → refetch/revalidate, compare consented digest, download/verify bundle, atomically persist. Returns name, digest and `bundleUrl` (null while a managed API is deploying). |
| `PATCH installed/{name}` | `{ "enabled": false }` (or true). |
| `DELETE installed/{name}` | Remove registration, retaining workspace secrets and content-addressed cached bytes. Removed bytes are no longer served. |

Preview and every mutation require a human **HelixAdmin**, plus the normal
`plugins:write` / `platform:write` scope checks. They have static `@path_rule`
admin permissions, not dynamically registered OPA routes. A conflicting install
returns 409; replace only by an explicit uninstall and newly consented install.
A changed manifest between preview and install also returns 409. An external
bundle is verified before registration. A managed bundle can only be verified
after its API starts: failure leaves a non-routable registration, not a Studio
navigation entry. The CLI waits for `ready` when installing an image.

For an **auth-disabled, loopback-only throwaway demo**, the operator can explicitly
set `NEMO_PLUGINS_LOCAL_ADMIN=true` before platform startup. It is off by default;
only loopback clients with a loopback Host and no forwarded headers qualify.
Cross-origin browser administration is rejected. Never enable this flag on a
shared deployment or behind a reverse proxy. With auth enabled the flag cannot
bypass HelixAdmin checks. Studio development on a separate origin should use a
same-origin reverse proxy or a built Studio for admin requests.

The add-by-URL screen should show the complete endpoint mapping, navigation,
credential binding and bundle hash, plus the returned trust warning, **before**
sending explicit consent. Studio provides this workflow under Community Plugins.

## Gateway → managed API authentication

For a version 2 `upstream.component`, Helix strips the caller's Authorization,
cookies and identity headers. After selecting the declared route it sends a fresh
`Authorization: Bearer <JWT>` signed with the platform RSA key. V1 and external
`upstream_url` targets keep the existing optional workspace-secret behavior; a
platform assertion is never sent to an external URL. Do not declare a legacy
bearer `credential` on a plugin with component routes.

| Header / claim | Required value |
| --- | --- |
| `alg`, `kid`, `typ` | `RS256`, platform signing key ID, `nhx-plugin-request+jwt` |
| `iss` | `auth.token_signing.issuer`, default `<platform.base_url>/apis/auth` |
| `aud` | One string, `nhx-plugin:<installed name>` |
| `sub` | Effective principal ID; **`local-anonymous`** in auth-disabled mode, never an asserted user |
| `workspace` | Concrete caller path workspace, or JSON `null` for an unscoped route |
| `access` | `read` for GET/HEAD, `write` otherwise |
| `iat`, `exp`, `jti` | Integer issue and expiration times 60 seconds apart; unique ID per forwarded request |

The gateway and Auth service need the same `auth.token_signing.private_key_file`
and key ID. `GET /apis/auth/jwks` publishes **only public keys**. With no key
configured an otherwise empty JWKS stays empty; an image install or managed API
request fails (503), not an unsigned fallback. No OIDC provider or user bearer
is necessary for the trusted local demo. See the [Christmas demo](../../../../../../plugins/is-it-christmas/README.md)
for temporary local key setup. Do not put the private key in a plugin image or manifest.

Helix sets `NHX_PLUGIN_ISSUER`, `NHX_PLUGIN_AUDIENCE` and `NHX_PLUGIN_JWKS_URL`
in the workload. Local Docker reaches loopback Helix via `host.docker.internal`.
The plugin must verify the signature against that trusted URL, not any URL in
a token; enforce type, issuer, audience, lifetime and route workspace/access.
Use `PluginTokenVerifier.from_environment()` from
`nemo_helix_plugin.community_plugins.verifier` as a FastAPI `Depends` on API
routes, or see the Rust verifier in `plugins/is-it-christmas/backend/src/gateway.rs`.
Health checks and pinned JS downloads do not carry user credentials. Rebuild
and reinstall previous demo images: injecting a token does not make an older
backend verify it. These are short-lived bearer assertions, **not** one-time-use
proofs, callback tokens, or a way to authenticate a local user to Helix.

## Plugin → Helix callbacks

A callback is a separate credential flow. A managed Docker API must call a
loopback auth proxy, not forward the incoming gateway JWT or delegate to the
installer. With workload token exchange enabled, Auth verifies the proxy's opaque
Docker proof against its active delegation. Only a registry-created API in
`system` with the `auth-proxy` container role can receive the direct subject
`service:plugin-<name>` and the installation UUID. The primary container's
proof does not qualify. No creator identity, groups, or permissions are copied.
The proxy requires a Docker-reachable HTTPS upstream; it cannot fall back to
trusted service headers if its proof is missing. Auth-disabled Docker continues
to inject no proxy.

The embedded PDP uses normal IAM workspace bindings and route permissions. A
reserved callback role is specific to the plugin, the installation UUID and one
concrete workspace. That workspace must be in `plugin.callback_workspaces`
**and** have a matching IAM binding. Omitting the list grants no callbacks.
The role contains only catalog permissions from the consented, ready registration;
adding a workspace or permission changes the consent digest. Removal or disable invalidates the role, even if a binding or
signed token remains. A missing role never grants `ServiceSystem`. This path
does not grant an IAM role to the human invoking the gateway. The list is a
temporary service-identity limit, not the user's workspace boundary: the
gateway authorizes the caller, but downstream Intake calls run as the plugin.
Do not treat this as enforcing the user's own Intake permissions.

On an authenticated Docker install, the registry creates a generation-specific
IAM binding in each consented callback workspace. An omitted list cannot grant
access. Disable withdraws routes and revokes the bindings; enable restores the
same installation's bindings. Uninstall revokes them and removes the registration.
There is no separate service allowlist entry to add for each plugin. The platform
requires native OIDC with a discoverable client profile, signed workload token
exchange, the embedded PDP, and a Docker-reachable HTTPS `platform.advertised_base_url`.
The auth-proxy image must trust the operator's TLS CA; plugin-provided CA paths
are never copied into the proxy. Auth-disabled installs cannot request these
grants or silently turn into authenticated installs after a config change.

## YAML manifest (version 1)

```yaml
schema_version: 1
plugin:
  name: tavily
  title: Tavily
  endpoints:
    - method: POST
      path: /v2/workspaces/{workspace}/mcp
      access: write
      upstream_url: https://mcp.tavily.com/mcp
  credential:
    secret_name: tavily-api-key
    scheme: bearer
```

JSON remains accepted for compatibility. YAML comments/key ordering/formatting do
not change consent: both formats validate to the same canonical snapshot and
hash. YAML uses a bounded safe loader: no Python constructors, anchors/aliases,
merge keys, duplicate keys, or non-JSON values. Unknown deployment fields such as
`wheel`, `image`, or `command` are rejected, not executed.

For a UI, add `bundle` and optional `navigation` inside `plugin`:

```yaml
bundle:
  url: https://publisher.example/index.js
  sha256: "<64 lowercase hexadecimal characters>"
  sidecar:
    contractVersion: "1.0.0"
    specifiers: [react]
    builtAgainst:
      react: "19.2.8"
navigation:
  - label: Tavily
    path: /workspaces/{workspace}/plugin/tavily
    section: Community
```

The sidecar is the existing plugin build's `plugin.manifest.json` content, embedded
in the consented manifest. Studio still performs its compatibility check before
import. Export the normal `Root` and `navItems`; no separate React root/router.
The bundle is a single built ESM file with Studio-provided shared imports, not a
remotely fetched tree of unpinned chunks or CSS assets.

After installation, existing `GET /apis/plugins` discovery includes enabled
community bundles. It exposes only name and `bundleUrl`. URLs have the form
`/plugin-ui/<name>/<revision>/index.js`, with the sidecar adjacent. The revision
covers **both** bundle digest and sidecar content. The platform verifies cached
JS bytes on every serve, so cache corruption fails closed. Only these two exact
files are served. No public proxy or on-demand remote bundle fetch is involved.
These are public static assets, like existing Python plugin UIs: **never embed
secrets**. Hash pinning verifies integrity, not code safety. Disabling a plugin
blocks new API/asset requests and discovery; it cannot revoke code already loaded
or cached in a browser.

## State, authorization, and upstream credentials

Both manifest versions use private `plugins_installation` entities in `system`.
The record retains the approved snapshot, digest, desired state, and observed
resource IDs. Installations from the branch's file-registry prototype must be
registered again. Verified UI bytes are cached under the platform data directory;
the catalog is `<platform data directory>/plugins/catalog.json`, shaped as:

```json
{"entries": [{"name": "tavily", "title": "Tavily", "url": "https://publisher.example/tavily.json"}]}
```

Only declared method/path mappings are callable at
`/apis/plugins/<name>/<endpoint>`. Templates substitute safe single URL segments,
never authorities. Upstream/artifact URLs require HTTPS except explicit loopback
HTTP development servers. Credentials in URLs, static query strings, redirects,
ambiguous mappings, and undeclared calls are rejected. Artifact downloads are
bounded and uncompressed (256 KiB manifests, 16 MiB bundles).

Fixed gateway permissions: GET/HEAD require `plugins.gateway.read`; supported
mutating methods require `plugins.gateway.write`. Their normal scope gates are
`plugins:read` / `plugins:write` (or platform equivalents). GET/HEAD mappings must
be declared read, other methods write; POST-as-read is conservatively unsupported.
Permissions are currently gateway-wide, not per-plugin.

Use `/v2/workspaces/{workspace}/...` for workspace operations. Static OPA patterns
extract and check that workspace. Other paths are platform/system-scoped; query
parameters and arbitrary headers do not establish workspace authorization.
Wildcard workspace `-` is rejected. Mapping an authorized workspace to the correct
external tenant remains the administrator's responsibility.

An optional `credential` binding is restricted to workspace-shaped endpoints.
The gateway uses `AsyncSecretsClient.from_client(request_client)` to access the
named secret **as the caller in the URL's workspace**, then sends only
`Authorization: Bearer <secret value>` to the approved upstream. It never uses a
service-wide privileged identity. Missing keys return 412; denied access returns
403 without contacting the provider. Scoped keys need the permissions/scopes for
both the plugin call and secret access. No implicit environment-based credentials
are forwarded.

Caller platform tokens, cookies, identity/forwarded headers, and ambient client
cookies/proxy settings are never relayed externally. JSON/NDJSON/SSE responses
stream; redirects, upstream cookies and unsafe response headers are blocked.
The API proxy cannot serve unpinned executable JS/HTML: active/other content is a
non-executable attachment. Pinned bundles use the separate static route above.

## Reproducible demo

### Automated, no provider key required

```bash
uv run --frozen pytest packages/nhx_platform_runner/tests/test_community_plugin_installation.py -v
```

This covers preview/consent, change detection, hash failures, durable registration,
Studio discovery and pinned assets, workspace secret access/denial, proxying, and
teardown. `test_demo_lifecycle_against_real_loopback_http_provider` uses actual HTTP
to the demo server and downloads the real example UI bundle/sidecar. Platform
secret access is fixture-backed; it does **not** claim a live Tavily call or a
browser-rendered demo.

### Manual backend / Studio demo

First follow repository `SETUP.md` (do not wipe existing data). The platform must
have configured entities/secrets, the `plugins` service, and Studio. For a new
foreground process after setup, a minimal explicit service selection is:

```bash
export NHX_BASE_URL=http://localhost:8080
# Only for an auth-disabled local demo, BEFORE starting the platform:
export NEMO_PLUGINS_LOCAL_ADMIN=true
uv run nemo services run --services auth,entities,secrets,plugins,studio
```

Do not start a second process over an existing platform. Use a human HelixAdmin
bearer instead of local demo mode when authentication is enabled. In another
terminal, start the operator-owned manifest server:

```bash
uv run python -m nhx.platform_runner.community_plugins.demo_provider
```

Default mode is a clearly labeled **LOCAL Tavily STUB**; it makes no web calls.
Use the following shell flow against the running platform (set `HELIX_TOKEN` for
an authenticated deployment):

```bash
BASE=http://localhost:8080
AUTH=()
if [ -n "${HELIX_TOKEN:-}" ]; then AUTH=(-H "Authorization: Bearer $HELIX_TOKEN"); fi
SOURCE=http://127.0.0.1:8099/tavily.yaml

curl -fsS "${AUTH[@]}" -H 'Content-Type: application/json' \
  -d '{"name":"tavily-api-key","value":"demo-tavily-key"}' \
  "$BASE/apis/secrets/v2/workspaces/default/secrets"

curl -fsS "${AUTH[@]}" -H 'Content-Type: application/json' \
  -d "$(jq -n --arg url "$SOURCE" '{url:$url}')" \
  "$BASE/apis/plugins/-/preview" > /tmp/community-plugin-preview.json
jq . /tmp/community-plugin-preview.json
# STOP and review the endpoints, credential name, hash, and trust warning.
SHA=$(jq -r .manifest_sha256 /tmp/community-plugin-preview.json)
curl -fsS "${AUTH[@]}" -H 'Content-Type: application/json' \
  -d "$(jq -n --arg url "$SOURCE" --arg sha "$SHA" '{url:$url,manifest_sha256:$sha,consent:true}')" \
  "$BASE/apis/plugins/-/installed"

curl -fsS "${AUTH[@]}" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"tavily_search","arguments":{"query":"demo"}}}' \
  "$BASE/apis/plugins/tavily/v2/workspaces/default/mcp"
```

Creating an existing secret returns 409; do not overwrite a real Tavily key with
the dummy key. Use a throwaway workspace for the stub in that case, changing both
secret and proxy paths. To demonstrate pinned UI installation from a source
checkout, repeat the preview/review/install flow with `/example.yaml`; refresh
Studio and open the Example navigation. It reuses the existing example UI (not
a new Tavily UI). An already installed Python Example UI intentionally conflicts.

For **live Tavily**, stop the demo manifest server and restart it with
`--live-tavily`. Preview again; the manifest now maps to `https://mcp.tavily.com/mcp`.
Store a real Tavily key in the selected workspace, explicitly uninstall the stub
registration, review the changed mapping, and install with the new consent digest.
The legacy Tavily Python plugin may coexist; its `/apis/tavily/...` routes are
not used by the new gateway. No live provider key is bundled in this repository.

Disable and uninstall:

```bash
curl -fsS "${AUTH[@]}" -X PATCH -H 'Content-Type: application/json' \
  -d '{"enabled":false}' "$BASE/apis/plugins/-/installed/tavily"
curl -fsS "${AUTH[@]}" -X DELETE "$BASE/apis/plugins/-/installed/tavily"
```

## Deployment is composed separately

The YAML is a registry contract, not a workload definition. An external publisher
can serve it as a static file. Running its API (a hosted API, a Python service,
an image, or another deployment system) is a separate concern for v1. Registering a
manifest only connects the running service to the gateway; it never starts it.
Tavily needs no Helix-managed deployment because its MCP service is hosted.
The local stub demonstrates the same separation with an operator-started server.

The Phoenix example in `plugins/phoenix-traces/README.md` follows this separation:
an operator-started FastAPI adapter maps declared workspace-shaped routes to
Intake's typed client, with ClickHouse persistence behind Intake. Each instance
is bound to one workspace and uses a dedicated adapter capability key plus a
separate Intake credential, never a forwarded browser token. See that runbook
for its explicit trust boundaries, verification, and current demo limits.

The installed-plugins/add-by-URL/consent **UI** remains Nathan's work. This change
provides the backend and existing Studio loader integration; it does not add a
marketplace, automatic upgrades, container deployment, or security sandbox.
