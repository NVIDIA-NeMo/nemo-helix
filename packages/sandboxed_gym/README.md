<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# nemo-sandboxed-gym

Trusted **episode broker** + **job-level Gym host** orchestrator for running NeMo-Gym
inside an OpenSandbox (or compatible) isolation boundary.

This package has **no NeMo-RL / GRPO dependency**. Callers get raw Gym host
`/health` and `/rollouts/run` results. RL-specific postprocessing belongs in the
training client (e.g. NeMo-RL's thin `SandboxedGymActor` adapter).

## Provenance

Vendored from [`soluwalana/RL`](https://github.com/soluwalana/RL) branch `nhx/customizer` at
**`67821a9`** (2026-08-03), the fork this code still shares an ancestor with. Upstream changes have
been applied selectively since; the divergences are deliberate and documented where they occur.

Recorded because the original vendoring landed as one squashed commit with no provenance, and
recovering this took a per-file comparison against every revision of the upstream tree. Diffing
from any earlier commit shows `host/entrypoint.py` and `host/gym_host.sh` as drift when they are
already here. Update this line whenever upstream is merged again; it becomes moot once the shared
wheel exists.

## Architecture

![Architecture](docs/architecture.svg)

The trusted side holds the OpenSandbox credential and the episode broker; the sandbox gets a
per-run token and nothing else. The episode tier is only used by environments that ask for nested
sandboxes -- an ordinary evaluation never creates one.

### Job-host providers

![Host provider paths](docs/host-provider-paths.svg)

`get_host_provider` selects by name. **`docker` is for local execution only**: it runs the host as
a container, records the egress allowlist rather than applying it, and bind-mounts host
directories. It is not an isolation boundary. **`opensandbox`** is the real one -- Kubernetes pod,
PVC mounts, enforced egress, kata-qemu -- and is where the isolation properties actually live.

**`sandbox-backend`** runs the host on any sandbox backend registered with `nhx_sandbox` (in the
`nhx_sandbox.backends` entry-point group), such as a managed sandbox service's. It uses only what
every backend offers: running commands, transferring files, and labelling sandboxes. In practice:

- **Requests go through a mailbox.** Some services offer no way to reach a port inside a sandbox. So
  a small server on the job's own machine stands in for the host, and carries each request into the
  sandbox, and its response back out, as files.
- **The job's files are copied in, not mounted.** At create, the staged environment (and dataset, if
  any) is copied from the job's storage under `root_dir`.
- **Secrets stay out of commands.** The host's environment goes in as a file that's deleted once
  read, because a backend may log commands.
- **Episode sandboxes aren't supported yet.** An environment that asks for one fails at once with a
  clear reason.
- **Serve in orchestrator mode only.** The host is served on the job's own loopback, which other jobs
  can't reach, so `--mode host-urls` is refused.

With OpenSandbox, the orchestrator calls the host directly, through the sandbox server's proxy. With
`sandbox-backend`, the same calls go through the mailbox:

```mermaid
sequenceDiagram
  participant O as Orchestrator (job)
  participant S as Loopback shim (job)
  participant M as Mailbox (job)
  participant G as mailbox_guest.py (sandbox)
  participant H as Gym host (sandbox)
  O->>S: POST /rollouts/run
  S->>M: request()
  Note over M,G: One command, a "round", at a time. Each round carries every waiting request.
  M->>G: exchange (backend exec): new requests, acknowledgements
  G->>H: forward: HTTP on the sandbox's loopback
  H-->>G: response, saved as files
  G-->>M: a later round's output: finished responses (large bodies read back as files)
  M-->>S: response
  S-->>O: HTTP response
```

```yaml
host_provider: sandbox-backend
sandbox:
  # Copied to, not mounted, so the backend must be able to write these paths.
  env_mount_path: /workspace/job/environment
  work_mount_path: /workspace/job/work
  host_provider_options:
    backend: <registered backend name>
    backend_options: {}       # sandbox shape only; the backend reads its endpoint and credentials itself
    root_dir: <the job's storage root>
    state_dir: /workspace/nhx-gym-host
    platform_egress: true     # for a backend that can't set egress per sandbox
```

## Install

```bash
pip install -e packages/sandboxed_gym
# optional Ray wrappers
pip install -e "packages/sandboxed_gym[ray]"
```

## Serve (always starts the episode broker)

```bash
# Mode A — local orchestrator proxy (recommended for cross-job clients)
sandboxed-gym serve --config serve.yaml --mode orchestrator --bind 0.0.0.0:8090 \
  --session-file /tmp/session.json

# Mode B — print Gym host URLs and wait
sandboxed-gym serve --config serve.yaml --mode host-urls --session-file /tmp/session.json
```

### Cross-job pattern

1. **Job A** runs `sandboxed-gym serve --mode orchestrator` with environment/dataset
   PVC mounts (same `SandboxConfig` shape as sandboxed GRPO).
2. Job A writes a `SandboxedGymSessionDescriptor` (`--session-file`).
3. **Job B** POSTs to Job A's orchestrator Service: `POST /rollouts/run`.

A wildcard `--bind` advertises the node address, which is routable from another pod but not from
outside the cluster. Pass `--advertise-url` when the reachable address is not the one Job A binds
-- a published container port, or an ingress in front of the proxy.

Set `episode_broker.advertise_url` to a stable Service DNS name so the Gym host
egress allowlist does not depend on a pod IP.

## Library

```python
from sandboxed_gym import SandboxedGymOrchestrator, SandboxedGymServeConfig

session = SandboxedGymOrchestrator().start(SandboxedGymServeConfig.model_validate(...))
results = session.run_rollouts([{"agent_ref": {...}, ...}])
session.shutdown()
```

## Config sketch

See `examples/serve.yaml`. Key fields:

- `sandbox.environment_pvc_claim` / `dataset_pvc_claim` / `workspace_pvc_claim`
- `episode_broker` (allowlists, TTL, `advertise_url`)
- `gym_global_config` — opaque Gym JSON injected as `NHX_GYM_GLOBAL_CONFIG`
- `rollout_auth_token` — optional bearer for the orchestrator proxy

The in-sandbox Gym host listens on IPv4 by default. Set `NHX_RUNTIME_HTTP_HOST=::` **inside the sandbox** only when ingress restricts access to trusted callers on both families; the proxy's bearer token does not authenticate direct host requests.
