<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# IPv6 runtime verification

Run the commands below from the repository root (`$PWD`). Final verification
uses this checkout's uv-provisioned `.venv`, with caches and test artifacts under
`.cache/`. This is runtime evidence, not certification of upstream sandbox
products; chart and live-cluster evidence is maintained by separate workstreams.

## Runtime changes audited

- `packages/nhx_platform_runner/src/nhx/platform_runner/local_network.py`:
  explicitly sets `IPV6_V6ONLY=0` for an IPv6 wildcard (including its expanded
  representation). Specific IPv6 addresses remain IPv6-only. Socket ownership
  and cleanup stay with the existing context manager.
- `packages/nhx_platform_runner/src/nhx/platform_runner/server.py` and
  `packages/nemo_helix_ext/src/nemo_helix_ext/local/services.py`: IPv6 API,
  reload, and embedded/controller-only HTTP paths use explicitly bound sockets,
  rather than asyncio's implicitly IPv6-only listener.
- `packages/sandboxed_gym/src/sandboxed_gym/broker.py`, `netutil.py`, and
  `config.py`: broker wildcard sockets explicitly accept both families when
  supported, with IPv4 fallback; fixed and random ports are covered. Startup
  failures close the socket. Node-address discovery can fall back to IPv6.
  Broker URL construction preserves IPv6 brackets.
- `packages/sandboxed_gym/src/sandboxed_gym/serve.py`: parses IPv6 bind addresses,
  brackets advertised IPv6 URL authorities, and passes an explicitly configured
  socket to uvicorn for IPv6 proxies. Wildcard proxies accept both families, so
  a preferred IPv4 advertised node address remains reachable.
- `packages/sandboxed_gym/src/sandboxed_gym/runtime/gym_host_runtime.py`:
  self-contained, in-sandbox HTTP server supports explicit dual-stack sockets,
  with IPv4 fallback. It does not depend on platform-runner imports.
- `packages/sandboxed_gym/src/sandboxed_gym/host/opensandbox.py`: endpoint URL
  handling was inspected; regression tests confirm bracketed IPv6 endpoints,
  both schemeless and absolute, retain their authority and proxy path. No code
  change was needed there. `packages/nhx_sandbox/src/nhx_sandbox/` OpenSandbox
  driver/environment paths use SDK connection/base URLs rather than rebuilding
  the audited authority themselves.
- `services/core/auth/src/nhx/core/auth/api/v2/workload_token_exchange.py`:
  brackets IPv6 `KUBERNETES_SERVICE_HOST` for TokenReview requests.
- `plugins/nemo-agents/src/nemo_agents_plugin/runner/deployments_backend.py`:
  brackets IPv6 OpenShell platform-egress hosts.
- `services/guardrails/src/nhx/guardrails/entities/values/_private.py`:
  brackets IPv6 hosts when migrating deprecated `nim_url`/`nim_port` settings.

Real socket tests connect over both `127.0.0.1` and `::1`. Real HTTP tests fetch
platform `/health/live` and Gym-host `/health` over both families on a single
IPv6 wildcard listener. Those tests ran successfully, not skipped, on this host.

## Sandbox bind and endpoint requirements

The sandbox serve CLI/function intentionally retains the backward-compatible
IPv4 default `0.0.0.0:8090`. For an IPv6-reachable orchestrator proxy, explicitly
pass `--bind '[::]:8090'` to the serve CLI, or `bind="[::]:8090"` to the Python
`serve(...)` function. The explicit wildcard enables both IPv4 and IPv6; merely
setting an IPv6 `advertise_url` does not change the listener. If automatic node
address discovery does not select an address routable from the Gym host, also
provide an appropriate `--advertise-url`, for example
`--advertise-url 'http://[2001:db8::10]:8090'` (replace with a real reachable
address). Service DNS can be used instead of an IP literal.

OpenSandbox provider route tests assume the SDK returns either a bracketed IPv6
`[address]:port[/proxy/path]` endpoint or an absolute URL containing that
bracketed authority. Schemes and proxy paths are retained; a schemeless endpoint
uses `connection.protocol` (default HTTPS, so in-cluster HTTP deployments must
set it to `http`). The returned endpoint must actually route to the sandbox
listener, and any SDK route headers must remain valid. Tests preserve those
headers but do not certify the upstream gateway, proxy, or DNS/network route.
They do not repair malformed, unbracketed IPv6 authorities returned upstream.

## Current verification results

The final Python 3.13 run in this checkout's fully uv-provisioned `.venv`
recorded **556 passed, 1 failed**, with no skips. It includes all changed runtime
test files and five Helm test files. The guardrails entity suite's 11 tests
passed with normal conftest loading; the Hermes case was not skipped. These are
parts of the 556 passes, not additional counts.

- Final run log: `.cache/ipv6-publish/pytest-final.log`.
- The sole failure is
  `test_an_extras_only_wheels_package_links_no_venv_but_still_stages_its_wheels`.
  Its existing subprocess mock returns `None`, and
  `_install_wheels_v1_dependencies` accesses `result.stdout`, raising
  `AttributeError`.
- **Baseline confirmed:** the same failure was reproduced against
  `git archive HEAD packages/sandboxed_gym`, extracted under
  `.cache/ipv6-publish/pristine`, using the archived source via `PYTHONPATH`
  and the archived conftest. The baseline run recorded 1 failed, 128 deselected,
  with the identical `None.stdout` error. Evidence:
  `.cache/ipv6-publish/pytest-pristine-known-failure.log`.

### Historical evidence (superseded environment limitations)

Earlier runs used an existing Python 3.14 interpreter with source imports
explicitly directed at this checkout, followed by disposable uv environments
using system Python 3.12 and checkout-local caches. Their overlapping results
must not be added to the final run: the earlier core/URL selection recorded
346 passed and 1 skipped, and the isolated four-file sandbox selection recorded
42 passed. Focused listener/main/bootstrap tests also passed.

The earlier Python 3.14 environment could not collect guardrails normally
because its `nemoguardrails.actions.llm.utils` lacked `LLMCallException`, and it
skipped a Hermes case because that adapter was unavailable. The guardrails
entity file then passed 11 tests with `--noconftest`. Both environment limitations
are resolved in the final checkout-local Python 3.13 run above. Initial Gym-host
failure attribution had not yet been checked against pristine source; the
subsequent archived-source reproduction now proves it is a baseline failure.

Ruff check and format check passed for all 22 changed/new Python files, and
`git diff --check` passed in the runtime workstream. No full-repository type
check or platform deployment certification is claimed by this record.

## Current reproducible command

From the repository root, after provisioning this checkout's dependencies with
uv, use the local environment and cache. `UV_SYSTEM_CERTS=true` was required for
TLS verification on the verification host. No borrowed virtualenv or absolute
home-directory path is required.

```bash
UV_SYSTEM_CERTS=true \
UV_PROJECT_ENVIRONMENT="$PWD/.venv" \
UV_CACHE_DIR="$PWD/.cache/uv" \
uv run --frozen pytest --import-mode=importlib -o addopts='' \
  --basetemp="$PWD/.cache/ipv6-publish/pytest-tmp" \
  packages/nhx_platform_runner/tests/test_local_network.py \
  packages/nhx_platform_runner/tests/test_server.py \
  packages/nemo_helix_ext/tests/local/test_services.py \
  packages/sandboxed_gym/tests/test_session_and_advertise.py \
  packages/sandboxed_gym/tests/test_serve_advertise.py \
  packages/sandboxed_gym/tests/test_opensandbox_host_provider.py \
  packages/sandboxed_gym/tests/test_broker_network.py \
  packages/sandboxed_gym/tests/test_gym_host_runtime.py \
  services/core/auth/tests/test_workload_token_exchange.py \
  services/guardrails/tests/entities/test_rails_config.py \
  plugins/nemo-agents/tests/unit/test_runner_deployments.py \
  tests/unit/test_helm_ip_families.py \
  tests/unit/test_helm_component_labels.py \
  tests/unit/test_helm_opensandbox.py \
  tests/unit/test_helm_clickhouse.py \
  tests/unit/test_helm_openshell.py -q
```

The command intentionally retains the known baseline failure rather than
excluding it or claiming a clean run. Verification logs are local artifacts;
reproduce them in the checkout rather than relying on personal filesystem paths.

## Remaining audit scope / not certified

The temporary scaled-evals plugin still interpolates Kubernetes host literals
without IPv6 brackets in these paths; they were reported and deliberately left
outside this runtime patch:

- `plugins/_temporary-scaled-evals/deploy/k8s/registry-auth-refresh.py`
- `plugins/_temporary-scaled-evals/src/nemo_scaled_evals_plugin/tasks/evaluation_execution.py`
- `plugins/_temporary-scaled-evals/src/scaled_evals/sandbox_egress_qualification.py`

Local socket/HTTP tests do not certify upstream OpenSandbox/OpenShell gateways,
egress sidecars, Docker IPv6 networking, Nemo Gym/Ray component listeners, remote
sandbox route discovery, or complete end-to-end IPv6 model/agent execution.
Chart rendering, ClickHouse merged listener configuration, and live kind cluster
smoke evidence belong to the separate chart/kind workstreams.
