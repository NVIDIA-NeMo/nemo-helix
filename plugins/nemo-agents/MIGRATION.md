<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# nemo-agents-plugin migration notes

## Registration and evaluation

New registrations and inline definitions default to Fabric (`nemo-agents-spec-v1`).
If you have a NAT workflow, use `--config-format nat-workflow-v1` with
`nemo agents register` and `nemo agents redeploy`, or pass
`config_format="nat-workflow-v1"` to `AgentsResource.register`. An explicit
format in the config still works. If you specify both formats, they must match.
For files shared with the native NAT CLI, set the format on the request so the
workflow YAML stays unchanged.

For mixed versions or rollbacks, keep `config_format: nemo-agents-spec-v1` in
Fabric YAML and API configs. Older CLIs and services can register an untagged
nonempty config as NAT. The older CLI also skips the Fabric file upload.
Check the tag before redeploying. If `nemo agents get <name>` shows NAT for a
Fabric definition, upgrading alone won't change the stored format. Re-register
the tagged definition with its files and verify readiness before switching traffic.

Existing NAT agents remain readable and deployable. There is no automatic
conversion or scheduled removal. Helix reads a stored agent's explicit format
first, then the tag inside its config. Persisted records predating both tags
retain NAT semantics. Local `run`, `invoke --agent-config`, and `package` still
accept untagged NAT files. Keep an explicit Fabric tag in files used by those commands.

`nemo agents evaluate` is deprecated. It still submits the NAT job for existing
workflows, including inline workflows and deployed endpoints. For new evaluations,
register a Fabric definition and put the following target in an AgentEval spec
along with your tasks and metrics.

```json
{"kind": "fabric", "source": {"agent": "default/calculator-agent"}}
```

Submit the spec with `nemo evals agent-evaluate --spec-file agent-eval.json`.
The Fabric, Harbor, and Gym runners resolve `source.agent` at submission and
run the registered definition independently of any deployment. Recreate NAT
tasks and scoring in the Evaluator spec. Changing only a tag or passing the
old NAT eval file to the new command will fail.

## NAT dependencies

Keep the six coordinated pins in [pyproject.toml](pyproject.toml) while the
plugin supports these legacy entry points. At NAT 1.10.0 the dependencies are
as follows.

| Package | Reason to keep it |
| --- | --- |
| `nvidia-nat-core` | Provides the `nat` executable, workflow runtime, and APIs used by the files exporter. |
| `nvidia-nat-langchain` | Registers workflow components used by legacy agents, including ReAct. Also requires eval and OpenTelemetry. |
| `nvidia-nat-atif` | Required by both core and eval for trajectory support. |
| `nvidia-nat-opentelemetry` | Registers tracing exporters including `otelcollector`, used by legacy Intake workflows. |
| `nvidia-nat-eval` | Registers `nat eval`, the subprocess still launched by `agents.evaluate`. |
| `nvidia-nat-config-optimizer` | Provides the documented native `nat optimize` command and requires eval. The current Helix config-tuning strategy has its own implementation. |

Revisit the eval pin when the NAT job is retired. Removing the direct pin alone
would still install eval through LangChain and the optimizer. The separate
`agents.evaluate-suite` prototype was already removed in
[#2851](https://github.com/NVIDIA-NeMo/nemo-helix/pull/2851).

## AgentsResource client constructor

`AgentsResource` and `AsyncAgentsResource` now take the typed platform clients
from `nemo_helix_plugin.client.client`. Do not pass the legacy generated
`NeMoHelix` or `AsyncNeMoHelix` SDK objects directly.

Before:

```python
from nemo_helix import NeMoHelix
from nemo_agents_plugin.sdk import AgentsResource

sdk = NeMoHelix(base_url="http://localhost:8080", workspace="default")
agents = AgentsResource(sdk)
```

After:

```python
from nemo_agents_plugin.sdk import AgentsResource
from nemo_helix_plugin.client.client import NemoClient

client = NemoClient(base_url="http://localhost:8080", workspace="default")
agents = AgentsResource(client)
```

Async jobs use `AsyncNemoClient` with `AsyncAgentsResource`:

```python
from nemo_agents_plugin.sdk import AsyncAgentsResource
from nemo_helix_plugin.client.client import AsyncNemoClient

async with AsyncNemoClient(base_url="http://localhost:8080", workspace="default") as client:
    job = await AsyncAgentsResource(client).jobs.execute.create(
        spec={"agent": "agent-name", "input": "hello"},
    )
```
