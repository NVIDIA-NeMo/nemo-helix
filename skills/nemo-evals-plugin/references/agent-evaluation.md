# Agent Evaluation

Read this file for agentic task-driven evaluation, direct SDK runners, platform
`agent-evaluate` jobs, tasksets, precomputed trials, or Harbor and custom runners.

## Choose standalone SDK or platform job

Use `AgentEvaluator` for lightweight in-process evaluation that does not require a running nemo-helix:

```python
from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator

result = await AgentEvaluator().run(tasks=tasks, target=target)
print(result.trials)
print(result.summary)
```

The standalone target union is:

- `Model`
- `GenericAgent`
- Any object implementing `nhx_evals_sdk.agent_eval.trials.AgentTaskRunner` protocol

For a minimal direct runner:

```python
from nhx_evals_sdk.agent_eval.runtimes.callable_runtime import (
    CallableAgentTaskRunner,
)

async def answer(task):
    return task.inputs["instruction"]

runner = CallableAgentTaskRunner(answer)
result = await AgentEvaluator().run(tasks=tasks, target=runner)
```

For a durable job, copy the bundled Fabric example and set `target.source.model`
in the copy to an available provider/model. Submit it once using the CLI or Python.

```bash
nemo evals agent-evaluate explain
nemo evals agent-evaluate --spec-file fabric_agent_eval.local.json
```

The Python SDK uses the workspace, base URL and credentials from the active CLI context.
Pass `spec` on its own. For a stored taskset, you can also submit a live Gym or
Harbor runner directly.

```python
from nemo_evals.api.schemas import TasksetRef
from nemo_evals.sdk import Evaluator
from nemo_helix_plugin.client.client import NemoClient
from nhx_evals_sdk.agent_eval.runtimes.gym import GymAgentTaskRunner, GymRuntimeConfig

client = NemoClient.from_config()
evaluator = Evaluator.from_client(client)
runner = GymAgentTaskRunner(
    config=GymRuntimeConfig(
        agent="simple_agent",
        agent_config="c.yaml",
        resources_server="mcqa",
    )
)
job = evaluator.submit(tasks=TasksetRef("my-suite"), target=runner)
job.wait_until_done()
```

Use `submit(metric=..., dataset=...)` for rows. The SDK rejects mixed calls
and row-only options such as `field_mapping` on a task evaluation. Passing an
unsupported live runner raises `UnsubmittableRunnerError`.
Use a supported target in an `AgentEvalInputSpec` or run that runner locally.

A Gym runner carrying state with no JSON form is refused for a different reason, and has a different
remedy. `hydra_params` is `dict[str, Any]`, so a callable or live object survives construction and
is rejected at submit. Writing the target by hand does not help: a hand-built `GymRunnerTarget`
fails the same `model_dump(mode="json")`, and a CLI `--spec` payload cannot encode the value either.
Replace it with something JSON-representable, or keep the run in-process with
`AgentEvaluator().run(...)`.

Both agent submission forms return an `AgentEvaluatorJobResource`. See [Read results](#read-results).

## Build the job input

`AgentEvalInputSpec.tasks` accepts a list of inline tasks, a list of `TaskRef`
values, a stored `TasksetRef`, or a Gym `FilesetTaskSource`.
Provide exactly one trial source:

- `target` to generate trials.
- `trials` to rescore precomputed trials.

`AgentEvalTaskInput` is the job-spec twin of the standalone SDK's
`AgentEvalTask`. The fields match; use `AgentEvalTaskInput` when building a
spec for `submit`. Replace `<provider>/<model>` with a model available to the
Codex adapter and store the `answer-exact` metric in the submission workspace.

```python
from nemo_evals.api.schemas import MetricRef, TaskInputs
from nemo_evals.jobs.agent_spec import FabricConfigSource, FabricRunnerTarget
from nemo_evals.sdk import AgentEvalInputSpec, AgentEvalTaskInput

spec = AgentEvalInputSpec(
    tasks=[
        AgentEvalTaskInput(
            id="capital-france",
            intent="Name the capital of France.",
            inputs=TaskInputs(instruction="What is the capital of France?"),
            metrics=[MetricRef("answer-exact")],  # Stored in this workspace
        )
    ],
    target=FabricRunnerTarget(
        source=FabricConfigSource(
            config={
                "metadata": {"name": "geography-smoke"},
                "harness": {"adapter_id": "nvidia.fabric.codex"},
            },
            model="<provider>/<model>",
        )
    ),
    max_concurrent_tasks=2,
    fail_fast=False,
    labels={"benchmark": "geography-smoke"},
)
job = evaluator.submit(spec=spec)
print(job.name)
job.wait_until_done()
print(job.get_result().scores)
```

`intent` is grader metadata and is never shown to the agent; only `inputs`
reaches it. Put the instruction the agent must act on in `inputs`.

Task metrics score against the task-driven template context
(`inputs.*`, `reference.*`, `task.*`, `trial.*`, `sample.output_text`), not the
dataset-driven `item.*` context.

Use `TasksetRef("default/geography")` with `submit` for persisted tasks. Stored
tasks carry the grader-only `reference` field too, so held-out per-task data
survives into taskset-driven runs; inline tasks are for one-off submissions.

Set `views` on a task to roll two or more of its metric outputs into one named,
reported score. See
[Score by Component](https://docs.nvidia.com/nemo-helix/documentation/evaluate-models/agent-eval/score-by-component).

## Choose a platform target

| Target | Use when |
| --- | --- |
| `ModelTarget` | Generate trials through an OpenAI-compatible model endpoint |
| `AgentTarget` | Generate trials through a generic HTTP or NeMo Agent Toolkit agent |
| `FabricRunnerTarget` | Run a configured NeMo [Fabric](https://github.com/nvidia/nemo-fabric) runner |
| `HarborRunnerTarget` | Run a Harbor task suite in Docker |
| `GymRunnerTarget` | Run a Gym environment and agent |

`ModelTarget` owns its `prompt_template` and online model params.
`AgentTarget` owns its agent request configuration. Runner targets are resolved
to an `AgentTaskRunner` inside the job runtime.

For submitted Fabric, Harbor, and Gym specs, select the agent under `target.source`.
When reusing a saved spec, remove the old top-level agent fields even if `source`
is already present. Helix reads existing jobs in memory without rewriting them.

A Fabric runner target's `source` is either an inline config or a **registered
agent**; the two shapes share no field. With an agent, the service resolves it
at submit: it looks the agent up, binds its models to the workspace Inference
Gateway exactly as a deployment would, merges the optional `environment` spec,
and translates the platform `agent.yaml` into the target's `resolved_config`,
kept next to the qualified `agent` ref. The agent runs fresh for every trial;
an existing deployment is never called.

```python
from nemo_evals.jobs.agent_spec import FabricRunnerTarget, GymRunnerTarget, HarborRunnerTarget, RegisteredAgentSource

on_host = FabricRunnerTarget(source=RegisteredAgentSource(agent="calculator-agent"))  # or "workspace/name"
in_task_containers = HarborRunnerTarget(source=RegisteredAgentSource(agent="calculator-agent"))
in_gym = GymRunnerTarget(source=RegisteredAgentSource(agent="calculator-agent"), resources_server="mcqa")
```

On Harbor the resolved agent runs as the SDK's installed Fabric agent with its
config in `agent_kwargs.fabric_config`; a registered source has no `model_name`.
On Gym the staging step assembles a `wheels-v1` environment package (the platform's
`nemo_registered_agent` component, the resolved config as an agent instance, the
agent's Ethos files, a wheelhouse with the Fabric harness) that only the sandboxed
Gym host runs; `policy_*` Hydra settings default to the agent's default model, and a
user `target.environment` FileSet must itself be `wheels-v1`.

There is no model override — a different model is a different registered
agent. To reshape the run, pass `environment=` (an `EnvironmentSpecInline`, the
same spec `nemo agents deploy` takes): MCP fulfilments redirect servers the agent
declares (mocks), `env` adds process env, `secrets` binds `{ENV_NAME: ref}` and
travels as `env_secrets` on the resolved target; a name the submitter's
`env_secrets` also binds keeps the submitter's ref. Skills and prompts the
config refers to by relative path are copied at submit into a job-owned
`agent-files-<id>` FileSet (deleted when the run completes) and staged from that
copy. Only `nemo-agents-spec-v1` agents resolve; a legacy `nat-workflow-v1`
agent is rejected at submit. When publishing to Intake,
`publication.intake.agent_name` defaults to the registered agent's name.

For [Fabric](https://github.com/nvidia/nemo-fabric), pass one complete `agent.yaml` as a JSON-shaped `source.config`. The
`harness.adapter_id` selects the harness:

```python
from nemo_evals.jobs.agent_spec import FabricConfigSource, FabricRunnerTarget

target = FabricRunnerTarget(
    source=FabricConfigSource(
        config={
            "metadata": {"name": "regression-suite"},
            "harness": {"adapter_id": "nvidia.fabric.codex"},
        },
        model="<provider>/<model>",
    )
)
```

Do not use profile overlays. Fold the complete configuration into `config`.

### Configure Gym as a task runner

Use `discover_gym_tasks` to turn Gym JSONL rows into task definitions and attach
`GymRewardMetric` to score each rollout's reward. A standalone
`GymAgentTaskRunner` requires `agent` and `agent_config`. Self-scoring agents can
omit `resources_server`.

For a durable job that uses components already installed in `nhx-gym-tasks`,
submit the validated live runner as shown above or build a `GymRunnerTarget`:

```python
from nemo_evals.jobs.agent_spec import GymAgentSource, GymRunnerTarget

target = GymRunnerTarget(
    source=GymAgentSource(
        component="simple_agent", config="responses_api_agents/simple_agent/configs/simple_agent.yaml"
    ),
    resources_server="mcqa",
    num_repeats=1,
    concurrency=4,
)
```

The caller chooses between a local SDK run and a durable platform job. A local
run executes Evaluator and the `gym` subprocesses on the caller's machine. For
a platform job, sandbox placement is an operator decision: sandbox-enabled
deployments run Gym in a separate `nhx-gym-host`; deployments without
OpenSandbox can run trusted, built-in Gym components together with Evaluator in
`nhx-gym-tasks`. The latter is the colocated compatibility path, not a separate
submission interface.

On Kubernetes, colocated Gym job pods pay a cold pull of `nhx-gym-tasks` (~100 s)
on each fresh node's first job. Before a large run that fans out across fresh
nodes, pre-warm the image with a DaemonSet; see
[Pre-warm the image before a large run](https://docs.nvidia.com/nemo-helix/documentation/evaluate-models/agent-eval/gym-runner#pre-warm-the-image-before-a-large-run).

A custom environment supplies Gym component configuration, code, and
dependencies that are not built into the platform's Gym runtime image. Package
those files in a FileSet with `purpose=environment`, place
`nemo-environment.yaml` at its root, and set `target.environment` to the whole
FileSet reference. Evaluator accepts `native-v1` and `wheels-v1` packages.

FileSet-backed environments require sandboxed platform execution. Evaluator
compiles them into two ordered Jobs steps:

1. `stage-environment` downloads the FileSet onto job-scoped shared storage.
2. `agent-evaluate` provisions `nhx-gym-host` with the environment mounted
   read-only, collects and scores rollouts, then destroys the host.

```python
from nemo_evals.filesets import FilesetRef
from nemo_evals.jobs.agent_spec import GymAgentSource, GymRunnerTarget

target = GymRunnerTarget(
    environment=FilesetRef(root="default/my-gym-environment"),
    source=GymAgentSource(
        component="simple_agent", config="responses_api_agents/simple_agent/configs/simple_agent.yaml"
    ),
    resources_server="custom_greeting",
    env_secrets={"MODEL_API_KEY": "default/my-model-api-key"},
)
```

`source.config` can be omitted when the FileSet declares the selected agent.
Set `source.instance` when the package registers that agent under a different
instance name than its component. Use `env_secrets`, not `env_vars`, for credentials; sandboxed
jobs reject credential-shaped plaintext environment variables.

From a live runner, `evaluator.submit(tasks=..., target=runner,
placement=GymPlacement(...))` builds this target without rebuilding it by hand.
`env_secrets` lives on `GymRuntimeConfig` (it means the same locally, resolved
from your environment); `gym_version`, `environment` and `agent_ref_name` live
on the `GymPlacement`, because only a deployment can honor them, and the
submission folds them into the target's `gym_version`, `environment` and
`source.instance`.

Omit `gym_version` to run the deployment's default Gym. Set it only to a name
the user gave or the operator listed in `evals.gym_versions`: names match
exactly, and a refusal lists the ones the deployment offers.

`max_concurrent_tasks` limits tasks evaluated concurrently. Target-specific
settings such as inference parallelism or Harbor
`n_concurrent_trials` control concurrency inside trial generation.

## Use precomputed trials

Pass `trials=[...]` and omit `target` to rescore stored outputs and/or trajectories
without invoking the original model, agent, or runner. Keep stable `task_id`
values so trials match task definitions.

Individual trials are stored in the run bundle, not as queryable result entities.
Retrieve the run index, download its bundle, and hydrate `trials.jsonl`. The index record names the
bundle in `stored.bundle_ref`:

```python
from nhx_evals_sdk.agent_eval.persistence import read_trials

stored = evaluator.agent_eval_results.retrieve("<result-name>")
print(stored.bundle_ref)
```

Download the bundle with the CLI, then read the trials from the extracted directory:

```bash
nemo jobs results download agent-eval-results \
  --job <job-name> --output-file agent-eval-results.tar.gz
mkdir -p previous-run
tar -xzf agent-eval-results.tar.gz -C previous-run --strip-components=1
```

```python
trials = read_trials("previous-run")
```

For remote rescoring, use self-contained trials or make sure the worker can read
any evidence files your metrics open. `read_trials()` resolves paths on your
machine, and `submit()` sends those paths without uploading the files.

For a job submitted over a stored taskset, rescore against the same task revisions.
Replace `my-suite#v1` with the taskset name and revision from the original job.

```python
from nemo_evals.api.schemas import TasksetRef

rescore = evaluator.submit(tasks=TasksetRef("my-suite#v1"), trials=trials)
rescore.wait_until_done()
print(rescore.get_result().scores)
```

## Read results

A standalone run returns an `AgentEvalResult`:

- `result.summary` contains aggregate values per metric output plus coverage
  counts for scored, failed, and missing-output trials.
- `result.scores` contains one entry per task, trial, and metric, including
  metric outputs, status, and diagnostics.
- `result.trials` contains each agent output, its evidence, and its
  `completed`, `partial`, or `failed` status.
- `result.run_id` identifies the run; `result.metadata` contains its run
  provenance — labels, target identity, timings, and SDK version.

Call `result.persist()` to write the same information as a run bundle. It
defaults to the run's `work_dir` (`AgentEvalRunConfig.work_dir`); pass
`output_dir=` to choose another location:

| File | Contents |
| --- | --- |
| `summary.json` | Aggregate mean, minimum, maximum, standard deviation, counts, and coverage |
| `scores.jsonl` | Per-task, trial, and metric outputs, status, and diagnostics |
| `trials.jsonl` | Trial outputs, evidence, metadata, and status |
| `tasks.jsonl` | Tasks included in the run |
| `run.json` | Run ID and artifact manifest |
| `metadata.json` | Run provenance — labels, target identity, timings, and SDK version |
| `report.html` | Browsable dashboard when dashboard generation is enabled |

Use the in-memory result for programmatic follow-up and the bundle for
inspection, sharing, or rescoring. Platform jobs persist the bundle and create
a queryable record under `evaluator.agent_eval_results`. A job spec's
`result_ignore_patterns` leaves matching files out of the saved bundle: `*.ext`
and `name` match files at any depth, `name/` and `name*/` match directory names
at any depth, and `dir/sub/` matches that directory at the bundle root, with
each folder name a glob such as `sub*`. Local saves and hosted uploads use the
same matching rules. Filename patterns do not remove directories; directory
patterns do not remove regular files. Omit the setting to keep every file.

A submitted or reconnected `AgentEvaluatorJobResource` supports `get_job_status()`
and `wait_until_done()`. After a successful wait, `job.get_result()` reads the
standalone summary. A job can complete even if publishing that copy failed.
If it is missing, read the summary from the downloaded bundle unless
`result_ignore_patterns` excluded `summary.json`.

```python
from nhx_evals_sdk.agent_eval.results import AgentEvalSummary

bundle = job.download_artifacts("results") / "agent-eval-results"
summary = AgentEvalSummary.model_validate_json((bundle / "summary.json").read_bytes())
print(summary.scores)
```

Reuse `bundle` if you already downloaded it. Downloads raise `FileExistsError`
if `results/<job name>` exists. Choose a fresh parent directory for another copy.
Keep dataset downloads in a separate parent directory because they can reuse an existing job directory.
Use `read_trials(bundle)` to inspect trials. With `AsyncEvaluator.from_client(async_client)`, await
submission, status, waiting and both reads. Save `job.name` to reconnect later
with `evaluator.get_agent_eval_job_resource(job_name)`.

Inspect failed and partial trials and score diagnostics before interpreting
aggregate values; a high mean with low coverage can hide missing or failed
work.

### Interpret sparse metric outputs

`MetricOutputSpec.required` is the producer contract:

- `required=True` is the default; the metric must emit the output.
- `required=False` permits the metric to omit an unmeasured output.
- Prefer omitting an unmeasured optional output so it stays out of the mean (it will be in `nan_count` for mean and `missing` for coverage ).
Emitting a filler (`0.0` or NaN) is allowed but not generally recommended: it changes aggregates. Emitting `None` is rejected.

Agent-eval averages finite measured values and exposes the denominator. For task A with two attempts,
`a1={reward:1.0, format_ok:1.0}` and `a2={reward:0.0}`:

| Consumer | Expected result |
| --- | --- |
| `harbor_reward.reward` | `mean=0.5`, `count=2`, `nan_count=0` |
| `harbor_reward.format_ok` | `mean=1.0`, `count=1`, `nan_count=1` |
| `format_ok` coverage | `total=2`, `scored=1`, `missing=1`, `failed=0` |
| View requiring `format_ok` | a2 is unmeasured; the view does not partially reduce or zero-fill |
| `format_ok.pass@1` | `mean=1.0`; measured `n=1` |
| `format_ok.pass@2` | unestimable: `count=0`, `nan_count=1`, `mean=None` |
| Persistence | `format_ok` stays absent for a2; no null, NaN label, or zero is synthesized |

- For ordinary aggregates, `count + nan_count` equals applicable opportunities.
- For coverage, `scored + missing + failed == total`.
- Pass@k's measured `n` includes failed trials as non-passes. A failed metric (the trial completed, but scoring raised an exception) or an omitted
  optional output is left out of `n` (unmeasured, not unsuccessful).
- If task A declares `format_ok` and task B does not, `format_ok`'s `count`, `nan_count`, and
  coverage are only over A's trials. B is omitted from that denominator, not counted as missing.

## Configure Harbor as a task runner

Harbor requires its Python package, Docker access, and a Harbor dataset. Task
discovery records the source dataset in each task's
`harbor_dataset_path` metadata; the durable runtime recovers the dataset from
that metadata.

**Standalone SDK:**

```python
from pathlib import Path

from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import (
    HarborAgentTaskRunner,
    HarborRuntimeConfig,
    discover_harbor_tasks,
)

tasks = discover_harbor_tasks("path/to/harbor-suite")
runner = HarborAgentTaskRunner(
    config=HarborRuntimeConfig(
        jobs_dir=Path("harbor-jobs"),
        agent_name="oracle",
        n_attempts=1,
        n_concurrent_trials=2,
        reward_key="reward",
    ),
)
result = await AgentEvaluator().run(tasks=tasks, target=runner)
```

**Platform SDK:**

```python
from nemo_evals.jobs.agent_spec import HarborBuiltinAgentSource, HarborRunnerTarget

target = HarborRunnerTarget(
    source=HarborBuiltinAgentSource(name="oracle"),
    n_attempts=1,
    n_concurrent_trials=2,
    max_retries=0,
    artifacts=["/workspace/output"],
    trace_dir="/app/traces",
    reward_key="reward",
)
```

- `reward_key` selects the required primary reward by name (default `reward`). Mapping order and
  alphabetical order do not select it.
- The SDK scores only Harbor-valid `result.json` files (Harbor's `TrialResult`). A `null`,
  nonnumeric string, or object in the reward mapping fails that check, so the whole attempt is
  skipped and sibling rewards are not scored. Harbor writes `NaN` and infinity as `null`, which
  hits this gate.
- On a Harbor-valid trial, a finite primary is emitted unchanged. A missing or unusable primary
  (including Boolean) emits `0.0` with a diagnostic; the trial is still scored.
- Other keys from that task's Harbor-valid results become optional secondaries. Finite numbers are
  emitted. Missing or Boolean values are omitted with a diagnostic; usable siblings are kept.
- A secondary reward discovered for one task does not apply to another task.

`source` names exactly one agent: `HarborBuiltinAgentSource(name=...)` or
`HarborImportedAgentSource(import_path=...)` for a custom Harbor agent. A built-in agent takes its
model as `model=HarborModelName(name=...)`, or as `model=HarborGatewayModel(ref=...)` for a model the
Inference Gateway serves; an imported agent takes `model_name`. Both also take
`mcp_servers=[{"name": ..., "transport": ..., "url": ...}]` for the run, with no agent to register;
these MCP servers carry no secrets. They add to the servers a task declares, and one named like a
task's replaces it. An imported agent given any must declare `AgentCapabilities(mcp_servers=True)`, or
its trials fail. A built-in agent also takes `skills=[...]`. Each skill is `{"skill": "workspace/name"}`, a
Skill registered with `nemo agents skills create <name> --fileset <fileset> --path <folder>`, where the
folder holds a `SKILL.md`; its files are copied at submit. Pass the agent's constructor arguments as
`agent_kwargs` (a JSON mapping, Harbor's `--ak key=value`). Do not put secrets
in `agent_kwargs`: Harbor persists them unredacted across the job directory and
needs the real value to run. Credential-shaped plaintext is rejected at submit
time, but that check recognizes common key names and token formats, not every
secret. Put them in `env_secrets` (`{ENV_NAME: secret-ref}`) instead; the service resolves
the reference into the job environment and Harbor hands the agent a `${ENV_NAME}`
template. The module must be importable in the execution environment. Durable execution additionally requires an execution image and
runtime that provide Harbor and Docker access.
