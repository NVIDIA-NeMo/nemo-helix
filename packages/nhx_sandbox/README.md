<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# nhx-sandbox

> **Work in progress.** This package is the first slice of a shared sandbox library. It currently holds the egress-policy code and the OpenSandbox Harbor environment, and its API may change without notice as code is added. `sandboxed_gym` still carries its own copy of an OpenSandbox integration; eventually, we'll standardize on a common base implementation.

Shared sandbox semantics for NeMo Helix components that create sandboxes.

## The backend protocol

One interface for every sandbox backend, so Harbor environments and Gym brokers can run on any of them. So far only the local test backend implements it. OpenSandbox and OpenShell come next, and the interface also fits a managed sandbox service.

- `nhx_sandbox.core.backend`: `SandboxBackend` (check, create, get, list, delete, exec, files and directories), plus two optional features: `EgressControl` for changing a running sandbox's egress, and `PortConnector` for opening a byte connection to a port inside a sandbox, on backends whose sandboxes can't be reached over the network. Callers describe what they want in a `SandboxSpec`, and each backend declares what it supports, including how strongly it isolates workloads, in `Capabilities`. `check` reports why a task won't fit before anything is created, and backends raise `UnsupportedOperation` rather than quietly doing less. A task that accepts the platform's own network rules says so with `PlatformEgress`.
- `nhx_sandbox.core.errors`: the errors backends raise in place of their SDKs' own, and how a runner should treat each one: retry the call (`TransientBackendError`, such as `PortRefused` while nothing listens on a port yet), retry the trial (`SandboxLost`, `ExecInterrupted`) or refuse the task (`UnsupportedOperation`).
- `nhx_sandbox.core.archive`: the gzipped tar format directories move in, with safe extraction.
- `nhx_sandbox.conformance`: `run_suite` checks a live backend against the interface's promises, including that egress is denied by default. It runs against the local backend in CI.
- `nhx_sandbox.backends.registry`: `create_backend(name, options)` creates a backend registered by an installed package (see [Registering a backend](#registering-a-backend)). Options come from job authors, so they must not contain secrets or anything that decides where credentials go or what the backend trusts, such as its endpoint; backends read those from operator config. nemo-helix itself registers no backends.
- `nhx_sandbox.backends.local:LocalProcessBackend`: sandboxes as local temporary directories. It isolates nothing and is for tests only, so it isn't registered; `create_local_backend` is an example factory that tests register themselves.
- `nhx_sandbox.harbor_backend_environment`: `SandboxBackendEnvironment`, a Harbor environment that runs trials on any registered backend. Harbor loads it by import path, and its kwargs name the backend:

  ```yaml
  environment:
    import_path: nhx_sandbox.harbor_backend_environment:SandboxBackendEnvironment
    kwargs:
      backend: <registered backend name>
      backend_options: {}
      inject_skills: true   # only when the job gives its agent skills
  ```

  It describes each task's sandbox as a `SandboxSpec` and asks the backend's `check` first, so a task the backend can't run fails before any sandbox is created. All trials in a process share one backend instance per configuration. Compose tasks, GPU types and streamed output are refused, because backends can't express them yet.

### Registering a backend

A backend package provides an async factory that validates its options and returns the backend. Options only shape the sandboxes; the backend reads its endpoint and credentials from operator config, never from options. The local backend's factory is the example:

```python
# nhx_sandbox/backends/local.py
class LocalBackendOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")  # reject misspelt options

    base_dir: Path | None = None


async def create_local_backend(options: Mapping[str, object]) -> LocalProcessBackend:
    return LocalProcessBackend(base_dir=LocalBackendOptions.model_validate(options).base_dir)
```

The package then registers the factory under a name in its `pyproject.toml`:

```toml
[project.entry-points."nhx_sandbox.backends"]
local = "nhx_sandbox.backends.local:create_local_backend"
```

Once that package is installed, any runner can create the backend by name:

```python
from nhx_sandbox.backends.registry import create_backend

backend = await create_backend("local", {"base_dir": "/tmp/sandboxes"})
try:
    ...
finally:
    await backend.aclose()
```

The local backend is only meant for testing, so nemo-helix doesn't register it by default.

## Egress and OpenSandbox

- `nhx_sandbox.egress`: provider-neutral, deny-by-default egress policy built from an allow-only list (`EgressAllowlist`, `EgressPolicy`, `build_egress_policy`).
- `nhx_sandbox.opensandbox_policy`: renders that policy into OpenSandbox's create options and verifies the policy a live sandbox reports (`to_opensandbox_policy`, `create_options_with_policy`, `verify_applied_egress`).

- `nhx_sandbox.harbor_opensandbox_environment`: `NemoOpenSandboxEnvironment`, the Harbor environment that runs trials in OpenSandbox. Harbor loads it by import path.
- `nhx_sandbox.harbor_opensandbox_driver`: the Harbor-free OpenSandbox SDK wrapper the environment drives.
- `nhx_sandbox.harbor_opensandbox_cleanup`: sandbox cleanup, also run as `python -m` inside a Harbor runner venv.
- `nhx_sandbox.harbor_opensandbox_services`: the Docker Compose services model, shared with the OpenSandbox server extension.

The base install depends only on Pydantic, so the package can be installed into third-party runner environments such as Harbor's. Only `harbor_opensandbox_environment` imports Harbor (and `httpx`) at module level, and the OpenSandbox SDK is imported lazily, so import the submodules you need rather than expecting them all to load everywhere.
