<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Manifest-based community plugins

A community plugin is a **YAML manifest**, not an installed Python distribution.
The registry declares gateway endpoint mappings, optional workspace credential
bindings, and optional pinned Studio UI assets. JSON remains accepted as a wire
format. Both formats validate to the same snapshot and consent digest.

In version 1 (the default), the API service runs elsewhere. Its deployment can be composed independently
using any language/runtime/host; registration neither deploys it nor invokes its
Python entry points. The earlier wheel/virtualenv/subprocess prototype has been
removed from this implementation.

## Version 2: local Docker API

`schema_version: 2` adds `plugin.components` and requested `permissions` (dotted
Helix permission IDs, not OAuth scopes). Preview validates declarations only; it
never pulls an image, builds a context, downloads a wheel, or grants access.
In local auth-disabled mode, install accepts one API component using an image
pinned by digest. The deployments service and its Docker controller must be
running. Start Auth as well, with `auth.token_signing.private_key_file` set;
see the [gateway JWT contract](GATEWAY.md#gateway--managed-api-authentication).
No user credential is needed in the local demo. The API returns a registration
while the CLI waits for readiness.
For `boot`, set `platform.plugin_wheel_runtime_image` to a digest-pinned runtime built with
`docker/Dockerfile.plugin-wheel` from the matching `nhx-api` image (`NHX_API_IMAGE` build argument).
The wheel URL must be reachable from the container and end in a valid wheel filename. The runtime
verifies its SHA-256, installs it offline without dependencies, and starts the wheel's
`nhx.community.api` entry point named `app` (an ASGI app factory). It does not start Helix services.
For Phoenix, build the Studio bundle first, then `uv build --wheel plugins/phoenix-traces/backend`.
Phoenix requires authenticated invocation callbacks. For `build`, a configured Builder must be able
to publish an image that Docker can pull. The installation records the output digest before rollout;
re-enabling the same installation does not rebuild. Builder artifacts are retained after uninstall.
An API install may include one digest-pinned controller. It runs its own entrypoint in a separate
Deployment, without a published port, user credential, auth proxy or workload proof. The registry
waits for both components before serving the API. Disable stops both; uninstall removes both configs.
An API install may also register named tasks in its consented manifest. Install and enable **never run a task**.
A HelixAdmin can explicitly `POST /apis/plugins/-/installed/{name}/task-runs` with `task`, a caller-generated
UUID `run_id`, and the installation's `manifest_sha256`. The response is `202` with the `system` workspace
and Deployment name; poll that Deployment for `SUCCEEDED` or `FAILED`. Each run uses the declared image and
argv as a one-shot Docker Deployment (`Never`), without callback access, a sidecar, or a workload credential.
This is an operator action, not a workspace-user job submission. Retrying a UUID returns the same Deployment
while the run is retained. At most 32 runs are retained per installation; disable/uninstall cancels and removes
all of them. After re-enabling, use a fresh UUID for new work.

On Docker, `components.api` is optional. A tasks-only install is ready without creating a container; use the task-runs endpoint above to launch a task explicitly. A controller-only install becomes ready when its singleton Deployment is ready. You may combine a controller and tasks without an API. These headless installs expose no gateway route and cannot declare endpoints, UI, workspace credentials, or invocation callback permissions. Controller secret references still require consent. Kubernetes remains API-only; use v1 for external services.

### Kubernetes API rollout

For an authenticated API-only install, mount a platform config with `platform.runtime: kubernetes`.
Select a named `k8s` executor under `deployments.default_executor` and explicitly set that executor's
`config.default_namespace` to a dedicated workload namespace. `components.api.replicas` may be 1–32;
the gateway waits for the requested count and uses the expected ClusterIP Service. Phoenix pods do not
mount a Kubernetes service-account token. The advertised Helix HTTPS origin must be reachable and
trusted from the pods. Controllers and one-shot tasks are still Docker-only.

On a fresh authenticated cluster, verify that the chart's `platform-seed` Job completes **before preview**.
Setting `auth.admin_email` identifies the recipient; it does not itself create a binding. If the Job logs
`403` creating the `role_binding` in `system`, check the **workload** token scopes (not just the human
admin's scopes). A read-only workload scope cannot perform the seed write. In the disposable Phoenix
fixture the seed used `platform:read platform:write`, the HTTPS gateway as `NHX_BASE_URL`, and the
fixture CA via `NHX_CLIENT_SSL_CERT_FILE`. Don't disable authorization or TLS verification to seed it.

Phoenix pods and gateway workers scale independently. A single gateway needs no extra setup. For multiple
workers, configure [callback owner routing](GATEWAY.md#multiple-gateway-workers) so a callback that lands on
another worker can reach its live invocation without sharing the user's bearer.

With authenticated Docker workload exchange and the embedded PDP, `plugin.callback_workspaces` lists the concrete, non-system
workspaces where the gateway may broker the listed operations during a user invocation.
The invocation must be in that workspace and the user must be authorized by Intake.
The list defaults to empty (no callback grants) and is covered by the consent
digest. It is not a user-access setting or a per-workspace installation switch;
see [callback authorization](GATEWAY.md#plugin--helix-callbacks).

```yaml
schema_version: 2
plugin:
  name: calendar
  title: Calendar
  components:
    api:
      source:
        image: ghcr.io/example/calendar@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
      port: 6010
      health: /health
      env: [{name: MODE, value: auto}]
  endpoints:
    - method: GET
      access: read
      path: /v2/workspaces/{workspace}/date
      upstream: {component: api, path: '/date/{workspace}'}
```

`api` and singleton `controller` each take one source: `image` by digest,
`build` with a `fileset: workspace/name` or `{url, sha256}` archive and optional
context-relative `dockerfile`, or `boot: {wheel: {url, sha256}}`. A fileset is a
reference, not a pinned output image. Boot uses only dependencies already supplied by the pinned runtime image.
An image keeps its own entrypoint: **no API or controller command overrides**.
Only `components.tasks` accept `command` (an argv list) and require a pinned image.
The UI is a `bundle`, served by `component: api` + `path` or by external `url`.
Both forms require `sha256` and `sidecar`. Endpoints select one target form:
`upstream_url` or `upstream: {component: api, path: ...}`.

The v2 consent digest is SHA-256 of the full validated versioned document as
canonical JSON (including defaults and env values). The preview is a redacted
copy: it shows env and secret binding names, not env values. Changing a hidden
value invalidates prior consent. Use secret references rather than literal
credentials. The v1 digest still covers the normalized v1 plugin object.

- [GATEWAY.md](GATEWAY.md): API contract, trust model, and runnable demo flow.
- [`../../../../examples/community_plugins/tavily.yaml`](../../../../examples/community_plugins/tavily.yaml):
  deployment-independent example targeting Tavily's hosted MCP API.
- `gateway.py`: declared external API proxy and workspace-secret binding.
- `installation.py`: URL preview, explicit consent, registration, and lifecycle.
- `demo_provider.py`: separately operator-started local stub; never launched by
  Helix. It serves example YAML manifests and a fake Tavily-compatible API.

Shared manifest validation, atomic state, and pinned asset helpers live in
`nemo_helix_plugin.community_plugins` so Studio and the gateway use the same
contract without depending on each other's service packages.

Legacy Python plugin/Studio discovery remains a compatibility surface, separate
from this community registry. A legacy API-only Tavily package can coexist with
the new `/apis/plugins/tavily/...` mapping; it is not needed to register the YAML.
