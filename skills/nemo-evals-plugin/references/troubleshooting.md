# Evaluation Troubleshooting

The plugin CLI surface is `nemo evals`. In a repository checkout, prefix
the commands below with `uv run`.

## Inspect the installed contracts

```bash
nemo evals info
nemo evals metric-types
nemo evals evaluate explain
nemo evals agent-evaluate explain
```

## Common failures

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `No such command 'evaluation'` | The legacy generated CLI group is not the plugin surface | Use `nemo evals ...` |
| Guidance or `--help` references a local plugin `run` verb | That execution path is retired; `Evaluator.run()` is already gone | Use the matching plugin job command, or the standalone SDK for local iteration |
| Agent-eval metric fails every trial with a missing template key | The metric uses the dataset-driven `item.*` context in a task-driven run | Use `inputs.*`, `reference.*`, `task.*`, `trial.*`, or `sample.output_text` |
| Metric validation reports a missing required output | `compute_scores` omitted an output whose spec defaults to `required=True` | Emit the output on every scoreable trial, or set `required=False` only when absence means unmeasured or not expected on every trial |
| An optional output has `missing > 0` or `nan_count > 0` | The output was omitted, the metric or trial failed, or an emitted value was non-finite | Compare `missing` and `failed` coverage, then inspect score diagnostics and the effective `count`; do not fill omissions with zero |
| Metric bundle rejects `required` or `bundle_format_version` | `required` is not Boolean, the bundle format is not v1, or the reader is an evaluator release that predates optional outputs (`outputs.N.required: Extra inputs are not permitted`) | Regenerate with `bundle_metric`; it omits `required=True` and writes `required=False` explicitly. If the error names an extra `required` input, upgrade the service or job image instead |
| Spec validation error | Fields do not match the current job schema | Run the matching `explain` command and validate against the spec class before submission |
| Dataset row has missing fields | Jinja templates or `field_mapping` do not match row keys | Inspect one row and every referenced template before rerunning |
| Standalone model/agent authentication fails | `api_key_secret` names a platform secret instead of an environment variable, or the variable is unset | Use the name of a populated local environment variable |
| Remote submission returns 409 | The response may describe a missing platform secret, not a duplicate job | Read the response body and verify the workspace secret |
| Built-in metric bundle contains cloudpickle | A legacy or explicit packager was used | Regenerate with `InlineMetricBundlePackager` or the current default |
| `cloudpickle metric payload was created with Python ...` (HTTP 422) | The bundle was created with a different Python major/minor runtime | For a built-in metric, regenerate the checked inline JSON spec; for an intentional custom metric, recreate the bundle with the worker's Python major/minor version |
| Custom metric submission rejects the default packager | Shipping custom code requires explicit opt-in | Pass `HybridMetricBundlePackager()` (preferred) or `CloudpickleMetricBundlePackager()` |
| `cloudpickle metrics are disabled on this deployment` (HTTP 422) | The deployment has not opted in to cloudpickle metrics, which is the default | Use `HybridMetricBundlePackager()` so built-in metrics bundle inline; for a custom metric, an operator must set `evals.allow_insecure_cloudpickle_metrics` and `NEMO_EVALS_ALLOW_INSECURE_CLOUDPICKLE_METRICS` in the job executor env (Helm: `evals.allowInsecureCloudpickleMetrics`) |
| `ModelRef` fails with the standalone SDK | Model references are resolved by the platform submission path | Use a concrete `Model` with the standalone SDK or use `submit` with `ModelRef` |
| Fileset evaluation cannot load data | The reference, fragment, or workspace is wrong | Verify the `FilesetRef` and access it through the same workspace |
| Result download fails while progress shows 100% | Metric progress finished before the platform job finalized artifacts | Call `job.wait_until_done()` before `get_result()` or `download_artifacts()` |
| `get_result()` cannot find the separate `summary` result after a successful agent evaluation | The job saved its bundle but could not publish a separate summary | Check `summary.json` under `job.download_artifacts() / "agent-eval-results"` unless the job excluded it |
| `TypeError` naming `config`, `field_mapping`, `prompt_template`, or `metric_bundle_packager` on `submit(tasks=...)` | Those configure a *row* evaluation; a taskset run is configured by its runner | Drop them and configure the runner passed as `target` |
| `UnsubmittableRunnerError` for a live runner | The SDK can convert supported Gym and Harbor configurations only | Use `evaluator.submit(spec=spec)` with a supported platform target or run locally |
| `UnsubmittableRunnerError` for a Gym runner | A `hydra_params` value has no JSON form; a hand-built target or CLI payload cannot carry it either | Replace the value with something JSON-representable, or run in-process with `AgentEvaluator()` |
| Agent-eval rejects the spec | Both or neither of `target` and `trials` were provided | Provide exactly one |
| Runner target fails to start | The runtime dependency, CLI, config, credentials, or Docker access is missing | Check the selected Fabric, Harbor, or Gym runner prerequisites. Gym resolves the `gym` CLI from `PATH` only, and installs into its own environment because it requires Ray |
| Gym environment FileSet requires sandboxed execution | A `GymRunnerTarget.environment` was submitted to a deployment that runs Gym colocated | Enable `sandboxed_gym_default` and configure the sandbox prerequisites, or omit the environment FileSet |
| Sandboxed Gym reports a missing capability, runtime image, PVC, or egress route | The Evaluator deployment cannot provision a usable Gym host | Configure `sandbox_cluster_capable`, `sandbox_runtime_image`, `sandbox_job_storage_pvc_claim`, and at least one model or additional egress destination |
| `gym_version` is refused at submission | The deployment does not offer that name, has no image of it for the way the job runs Gym, runs the job as a host process, or packages registered agents for another Gym build | Follow the message: pick an offered version or another execution profile, or omit `gym_version` to use the default Gym |
| FileSet-backed Gym reports a PVC mismatch | The Jobs execution profile stages onto a different claim from the OpenSandbox host | Set `sandbox_job_storage_pvc_claim` to the execution profile's job-storage PVC |
| Sandboxed Gym rejects a credential-shaped `env_vars` entry | Plaintext credentials would be readable by environment code | Store the value in NeMo Helix Secrets and map it through `GymRunnerTarget.env_secrets` |
| Gym environment FileSet is invalid | The FileSet has the wrong purpose, lacks a root `nemo-environment.yaml`, or violates the `native-v1` / `wheels-v1` layout | Use `purpose=environment`, upload the directory contents at the FileSet root, and fix the named manifest or package error |
| A registered agent on a Gym target is refused with `wheels-v1` in the message | The `target.environment` FileSet is `native-v1`; the agent's harness can only be installed offline from a wheelhouse | Vendor the environment's dependencies as `wheels-v1`, or drop the FileSet |
| Sandboxed Gym returns no rollout for the selected agent | The environment registers the agent under a different instance name | Set `GymRunnerTarget.source.instance` to the registered instance |
| Colocated Gym job pods take ~100 s to start on fresh Kubernetes nodes | Each cold node must pull `nhx-gym-tasks` (and the launcher image) before the first pod can start | Pre-warm the images on Gym nodes with a DaemonSet before large runs; see [Pre-warm the image before a large run](https://docs.nvidia.com/nemo-helix/documentation/evaluate-models/agent-eval/gym-runner#pre-warm-the-image-before-a-large-run) |
| `nemo evals runs submit` 422 `unknown execution.sandbox.profile '…'` | The profile isn't defined on this deployment | Use a name from `nemo evals runs sandbox-profiles list`, or omit the profile for the default |
| `nemo evals runs submit` 403 `restricted_sandbox_profile: …` | The operator restricts the profile and the caller wasn't granted it in this workspace, or authentication is off | Check ACCESS in `nemo evals runs sandbox-profiles list`; ask a workspace admin for the `EvalsRestrictedSandbox` role, or use a profile whose ACCESS is `open` |
| `nemo evals runs submit` 422 `tasks without images: <task>: <code>: …` | Each rejected task is listed with a code | Unbuilt image: `nemo evals tasksets build-images <taskset> --wait`, then resubmit. `resources_exceed_policy`: lower the task's `task.toml` resources or use a profile with higher ceilings. `gpu_unsupported`, `invalid_task_config`, `invalid_compose_file`: fix the task |
| `nemo evals runs submit` 422 `closed_book_required` | `closed_book: true` without a closed-book `model.ref` | Create a closed-book virtual model and reference it in the spec, or drop `closed_book` to run open-book |
| `platform auth is on, so the agent needs a key to call the Inference Gateway` | The spec has no gateway key in `env_secrets` | Store an inference-scoped access key in a secret and map it to the agent's key variable (`LLM_API_KEY` for openhands, `OPENAI_API_KEY` for codex) |
| Task Job fails with `could not issue … trials their own Inference Gateway key` | Platform auth is on and the job can't create each trial's Scoped Access Key (usually `auth.access_keys.enabled` is off, or `auth.access_keys.max_expires_in_seconds` is under 86400: trial keys last 24 h) | Ask the operator to enable Scoped Access Keys with a maximum lifetime of at least 24 h |
| 401 `… records evaluation trials, so calls to it must carry the credential the evaluation issued` | A direct call, with platform auth off, to a virtual model with `nemo-evals-trial-recording` | Call the model entity, or a virtual model without trial recording |
| `nemo evals runs submit` returns HTTP 409 | The idempotency key was used for a different request | Use a new key, or resend the identical request |
| Taskset run trials error during agent install | The sandbox profile blocks an install host | Ask the cluster admin to add the host to the profile's `agent_setup_egress` (https://docs.nvidia.com/nemo-helix/latest/documentation/kubernetes-deployment/setup/helm/harbor-sandbox-profiles#network) |
| Taskset run is `completed` with result `failed`, or `failed` with result `none` | The merge didn't finish, or no task succeeded | Read per-task scores with `nemo evals runs results "$RUN_ID" --workspace "$WS"`; check failed tasks with `nemo evals runs tasks "$RUN_ID" --workspace "$WS" --phase failed` |

## Debug in the smallest scope

1. Validate one expected pass and one expected failure.
2. Inspect row scores or task trials before aggregates.
3. Reproduce metric behavior with the standalone SDK before diagnosing platform infrastructure.
4. For submitted jobs, inspect terminal status and error details.
5. Retry only the failed row, task, or runner configuration when possible.
