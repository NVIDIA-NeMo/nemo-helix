<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# nemo-optimization-plugin

Shared library for hyperparameter and GA prompt optimization,
and the ``config-tuning`` strategy behind ``nemo agents optimize run-strategy``.

``OptimizeJob`` declares ``nemo_agent_optimization_strategy`` as an
``OptimizationStrategy`` named ``config-tuning``, which is how nemo-agent-optimization-plugin's
router discovers it and how ``list-strategies`` describes it.

## Prerequisites

Install the agents CLI (``uv sync --package nemo-agents-plugin``) and a running
NeMo Helix instance you have access to (workspace + inference credentials).
See [examples/hermes-optimize/README.md](examples/hermes-optimize/README.md#one-time-setup-platform)
for the full one-time setup, including the Hermes harness install.

Primary user surface (Alt 5):

```bash
nemo agents optimize prepare-fileset \
  --source examples/hermes-optimize \
  --optimize-config optimize-chatonly.yaml \
  --fileset hermes-optimize-chatonly \
  --workspace default

nemo agents optimize run-strategy \
  --strategy config-tuning \
  --optimize-config-fileset default/hermes-optimize-chatonly \
  --optimize-config optimize-chatonly.yaml \
  --workspace default
```

``prepare-fileset`` validates a bundle directory
(:mod:`nemo_optimization.bundle`) and uploads it. ``optimize`` hands the study
to the platform, which cannot read the client's filesystem, so CLI submissions
require ``--optimize-config-fileset``: a fileset holding the whole bundle
(config, Agent under Test, dataset, ``eval.fabric.base_dir`` tree, hooks and MCP
configs) with ``--optimize-config`` given relative to its root.

Golden-path agent shape: Fabric Hermes (``nvidia.fabric.hermes``). See
``examples/hermes-optimize/`` — runnable ``optimize-*.yaml`` packages:

* ``optimize-chatonly.yaml`` — chat-only Hermes smoke
* ``optimize-chatonly-via-agent.yaml`` — same study with a platform ``--agent``
* ``optimize-mcp.yaml`` — phishing analyzer via MCP (separate agent checkout)
* ``optimize-mcp-mock.yaml`` — same study against a bundled mock analyzer

Install and QA steps live in that directory's README.

The platform does not vendor example-agent packages such as the email phishing
analyzer; MCP servers are declared statically under ``mcp.servers``.

Job registration: ``agent-optimization.optimize``, discovered as the ``config-tuning`` strategy of
``nemo agents optimize run-strategy``.  CLI registration: ``prepare-fileset`` under
``nemo.cli.agents.optimize``, which hangs that verb off the same shared group.
``compile`` prefers a ``subprocess`` profile with the requested name. A ``cpu``
profile of the same name uses its configured task image, with ``nhx-tasks`` as
the fallback. See [the Hermes example](examples/hermes-optimize/README.md#run-on-a-custom-cpu-task-image)
for a custom task image setup.
Backend registry: ``nemo.optimization.backends`` (``optuna``, ``ga`` stub).

Trials execute the Agent under Test in the study's own process tree; see
[docs/trial-sandboxing.md](docs/trial-sandboxing.md) for the proposed per-trial
container isolation (not implemented).

This package is intentionally not a Customizer contributor. A future
Customizer agent may call the same library.

## Next Steps

* Try the runnable bundle example: [examples/hermes-optimize](examples/hermes-optimize).
* Stage and launch a study on the platform with ``prepare-fileset`` + ``optimize``;
  see the "Primary user surface" commands above and that example's README for
  the full ``prepare-fileset`` → ``optimize`` workflow.
