<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# NeMo Helix Evals Plugin

The Evals plugin connects the NeMo Helix Evals SDK to NeMo Helix. It
provides:

- **CLI** `nemo evals` commands for plugin status, job schema inspection, and
  durable job submissions.
- **Service** routes for evaluator job management: `plugins/nemo-evals/src/nemo_evals/service.py`.
- **SDK resource** built with `Evaluator.from_client(client)` for status checks, job
  submission, status polling, result retrieval, and artifact download.
- **Evaluator job** support for inline SDK metric specs, inline rows, and
  Fileset-backed datasets.
  - Dataset-driven `evals.evaluate` jobs.
  - Task-driven `evals.agent-evaluate` jobs.
- **Evaluator skill** published through the plugin entry point for
  evaluator-specific guidance and troubleshooting.

## Upgrading an existing deployment

Follow the [upgrade guidance](https://docs.nvidia.com/nemo-helix/documentation/evaluate-models/upgrading-from-evaluator)
before replacing an existing deployment. Drain jobs, preserve configuration and
sandbox overrides under `evals`, **rename all Studio feature-flag overrides**, and
update external service-identity and job-source filters. Existing classes, types,
permissions, and entity kinds retain their names. Older jobs remain stored in the
core Jobs service but do not appear in lists filtered by the new sources.

For Intake publication, upgrade all Intake instances to support Evaluation
PATCH with `expected_id` and `metadata_updates` before starting new publishers.
Drain older publishers that target the same Evaluations, including queued
retries, or give the new jobs separate Evaluations. Older publishers replace
the entire metadata dictionary and can erase a newer job link.

An older Intake server rejects the guarded update with HTTP 422. Trials
remain available, but the publisher logs a warning and skips both the
durations and the job link. Retrying with an unguarded write could modify
a different Evaluation. Upgrading does not backfill missing metadata.

## Linking uploaded run logs to Intake

After uploading a run's logs, you can pass `logs_fileset` directly to
[`publish_to_intake`](src/nemo_evals/intake/publish.py). The publisher records
the reference in each ATIF trajectory's `extra.logs_fileset`. It does not upload
or check files. The job publisher leaves this option unset because a saved
result bundle alone does not confirm a log upload.

Keep the reference separately and pass the same `logs_fileset` when retrying a
partial publish. The saved result does not include this argument. A new call
replays every trial, so omitting the reference removes the link from previously
published ATIF spans and changing it replaces the link.

| Input in workspace `demo` | Stored reference |
| --- | --- |
| `run-logs` | `demo/run-logs` |
| `archive/run-logs#` | `archive/run-logs` |
| `fileset://archive/run-logs#run-42/agent.log` | `archive/run-logs#run-42/agent.log` |

Use `[workspace/]fileset[#path]` with an optional `fileset://` prefix. Two names
separated by `/` always identify the workspace and fileset. Use `#` before a
relative path inside the fileset. Each name and path segment can contain
letters, digits, dots, underscores and hyphens. Empty segments, `.` and `..`
are rejected before publication.

To read this interim field, decode the root span's `raw_attributes` JSON in
Intake's detailed span response. OTLP traces do not carry the link. If you
supply `logs_fileset`, the publisher warns once per run when any trials use OTLP.

## Fileset cleanup

Metric bundles, taskset plans, and registered-agent snapshots retain their fileset IDs
for cleanup. Cleanup uses a recorded ID even if another fileset reuses the name. Older
name-only records capture the current allocation ID during supported mutations or cleanup;
this cannot recover the original allocation if its name was already reused. Missing
filesets need no cleanup, and cleanup failures are logged.

## Registered plugin interfaces

| Surface | Entry point | Behavior |
| --- | --- | --- |
| CLI | `nemo.cli:evals` | Plugin status, metric discovery, job schema inspection, and durable submissions |
| Service | `nemo.services:evals` | Health, job, stored-resource, and result routes |
| SDK | `nemo.sdk:evals` | `Evaluator.from_client(client)` execution, job lifecycle, stored resources, and result indexes |
| Dataset job | `nemo.jobs:evals.evaluate` | Scores inline or Fileset-backed datasets |
| Agent job | `nemo.jobs:evals.agent-evaluate` | Runs or rescores task-driven agent trials |
| Skill | `nemo.skills:evals` | Publishes the evaluator agent skill |

## Look up a candidate job for an agent evaluation

Anyone who can edit an Intake Evaluation's metadata can change its job
link. Use the link only as a lookup hint. It cannot prove who published
the trials or authorize access to a job.

1. Check that `metadata["agent_eval_run_id"]` matches the run you want.
   Several `evals.agent-evaluate` jobs can publish to one Evaluation.
2. Fetch `metadata["job_id"]` in the same workspace using your own Jobs API
   permissions. Confirm the returned job's `id` matches. This ID stays the
   same across retries, and the API also accepts job names.
3. Before attributing results, check the job's publication target and compare
   the trusted attempt's `agent-eval-results` bundle with the trial sessions.
   Combine `run_id` from `run.json` and each `id` from `trials.jsonl` as
   `<run_id>:<trial_id>`. If you cannot verify the match independently,
   treat the association as unverified.

The publisher updates the pair together. A retry can replace the pair,
and a failed update leaves any previous pair in place. If the run ID
is missing or differs, the Evaluation has no job link for your run. Local
runs, dataset runs, and taskset subjobs do not set these fields. Published
results remain available even if the metadata update fails.

## Developer setup

This plugin is a `uv` workspace member. From the repository root:

```bash
# The `make bootstrap` target creates the Python environment, syncs Python dependencies, builds Studio assets, and installs local plugins.
make bootstrap
source .venv/bin/activate
```

Verify the installation:

```bash
nemo --help
```

Check the plugin status:

```bash
uv run nemo evals info
```

Follow the repository `SETUP.md` for detailed setup instructions and starting local NeMo Helix services.

## Dataset-Driven vs. Task-Driven evaluation
Review the [Evals documentation](https://docs.nvidia.com/nemo-helix/documentation/evaluate-models#two-shapes-of-evaluation) for a detailed explanation of the difference between dataset-driven and task-driven evaluation.

## Dataset-Driven evaluation

### Dataset evaluation CLI commands

Inspect the current schema:

```bash
uv run nemo evals evaluate explain
```

Submit the checked offline example as a durable job:

```bash
uv run nemo evals evaluate \
  --spec-file skills/nemo-evals-plugin/assets/specs/exact_match_metric.json
```

The submit response includes a generated job name, for example `nemo-evals-zlhn1ecd`. Wait for the job to complete, then list and download its results:

```bash
nemo jobs get <job-name>
nemo jobs results list <job-name>
nemo jobs results download aggregate-scores --job <job-name> --output-file aggregate-scores.json
nemo jobs results download row-scores --job <job-name> --output-file row-scores.jsonl
```

See also the checked LLM-judge spec example in `skills/nemo-evals-plugin/assets/specs/llm_as_judge.json`.

### Platform SDK Execution

Use the mounted SDK resource to submit durable evaluation jobs:

```python
from nhx_evals_sdk import ExactMatchMetric, RunConfig
from nemo_helix_plugin.client.client import NemoClient
from nemo_evals.sdk import Evaluator

client = NemoClient(base_url="http://localhost:8080", workspace="default")
evaluator = Evaluator.from_client(client)
metric = ExactMatchMetric(
    reference="{{item.expected}}",
    candidate="{{item.output}}",
)
dataset = [
    {"expected": "Paris", "output": "Paris"},
    {"expected": "Paris", "output": "London"},
]

job = evaluator.submit(
    metric=metric,
    dataset=dataset,
    config=RunConfig(parallelism=2),
)

job.wait_until_done()
remote_result = job.get_result()
artifact_dir = job.download_artifacts("evaluation-artifacts")
```

`submit` returns an `EvaluatorJobResource`. Always call
`wait_until_done()` before retrieving result artifacts.

## Task-Driven Agent evaluation

### Agent evaluation CLI commands

#### Durable job

Inspect the task-driven job schema:

```bash
uv run nemo evals agent-evaluate explain
```

The checked spec gives Fabric one task and scores the runner's final response
with exact match. Copy it and set `target.source.model` to your provider/model
identifier. Choose either the CLI or Python to submit the edited file once.

```bash
cp skills/nemo-evals-plugin/assets/specs/fabric_agent_eval.json \
  fabric_agent_eval.local.json
# Edit target.source.model in fabric_agent_eval.local.json before submitting.
uv run nemo evals agent-evaluate \
  --spec-file fabric_agent_eval.local.json
```

Ensure the job environment includes the Fabric Codex adapter, Codex CLI, and
its provider credentials. Set
`capture_trajectory` to `true` only when NeMo Relay is also available.
For repository setup, follow
[Prepare Fabric in a repository checkout](../../skills/nemo-evals-plugin/SKILL.md#prepare-fabric-in-a-repository-checkout).

### SDK Execution

#### Durable platform job

Use the same JSON file with the configured workspace, deployment and credentials.
Save the job name to reconnect later with `evaluator.get_agent_eval_job_resource(name)`.

```python
from pathlib import Path

from nemo_evals.sdk import AgentEvalInputSpec, Evaluator
from nemo_helix_plugin.client.client import NemoClient

spec = AgentEvalInputSpec.model_validate_json(Path("fabric_agent_eval.local.json").read_bytes())
with NemoClient.from_config() as client:
    evaluator = Evaluator.from_client(client)
    job = evaluator.submit(spec=spec)
    print(job.name)
    job.wait_until_done()
    bundle = job.download_artifacts("evaluation-artifacts") / "agent-eval-results"
    print(job.get_result().scores)
```

Downloads require a fresh `evaluation-artifacts/<job name>` directory.
`get_result()` reads the optional standalone `AgentEvalSummary`. If that copy
is missing, [read the bundled summary](../../skills/nemo-evals-plugin/references/agent-evaluation.md#read-results)
from `bundle / "summary.json"` unless the job excluded it.

For a stored taskset, the shortcut
`evaluator.submit(tasks=TasksetRef("my-suite"), trials=trials)` rescores saved
trials. Pass a live Gym or Harbor runner as `target` to generate new trials.
See the [agent evaluation guide](../../skills/nemo-evals-plugin/references/agent-evaluation.md)
for target types, inline tasks and task references.

#### Standalone SDK

For an in-process agent callable, pass a direct `AgentTaskRunner` to the
standalone SDK:

```python
from nhx_evals_sdk import ExactMatchMetric
from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
from nhx_evals_sdk.agent_eval.runtimes.callable_runtime import CallableAgentTaskRunner
from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask


async def answer(task: AgentEvalTask) -> str:
    return "Paris"


task = AgentEvalTask(
    id="capital-france",
    intent="Name the capital of France.",
    inputs={"instruction": "What is the capital of France?"},
    reference={"expected": "Paris"},
    metrics=[
        ExactMatchMetric(
            reference="{{reference.expected}}",
            candidate="{{sample.output_text}}",
        )
    ],
)
result = AgentEvaluator().run_sync(
    tasks=[task],
    target=CallableAgentTaskRunner(answer),
)
print(result.summary)
```

See the [agent-evaluation reference](../../skills/nemo-evals-plugin/references/agent-evaluation.md)
for tasksets, other durable targets, and precomputed trials.

## Stored resources

The SDK namespace includes:

- `evaluator.metrics`
- `evaluator.tasks`
- `evaluator.tasksets`
- `evaluator.eval_results`
- `evaluator.agent_eval_results`

Metrics, tasks, and tasksets support create, retrieve, list, and delete. Result
resources support retrieve, list, and delete.

## Authentication

- Local model-backed evaluation resolves `api_key_secret` as a local
  environment-variable name, such as `NVIDIA_API_KEY`..
- Durable platformjobs resolve it as a NeMo Helix secret in the target workspace.

Never place a credential value in a spec or log.

## References

- [Evals documentation](https://docs.nvidia.com/nemo-helix/documentation/evaluate-models)
- [Canonical evaluator skill](../../skills/nemo-evals-plugin/SKILL.md)
- [Evaluator API auth](../../skills/nemo-evals-plugin/references/api-auth.md)
- [Troubleshooting](../../skills/nemo-evals-plugin/references/troubleshooting.md)
