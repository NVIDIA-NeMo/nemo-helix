<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# DeepSWE with a Gym environment FileSet

Prepare inputs on a trusted machine in the NeMo workspace. Keep the output private. The environment contains grading programs and solutions. Only the selected instructions and public task metadata go to the taskset. The agent uses no model for golden verification.

```sh
export GYM=/path/to/Gym
export SOURCE=/path/to/deep-swe
export BUILD=/private/path/to/new-build
# Use clean checkouts at the indicated revisions.
git -C "$GYM" rev-parse HEAD     # b4c8b03daf3f531ee0e43ab6bcbbd0306c013e25
git -C "$SOURCE" rev-parse HEAD  # 435ee89ec2f2e2289f33b0da4f992f0b7b7266b9
export PYTHONPATH="$GYM:plugins/nemo-evals/examples"
curl --fail --location 'https://files.pythonhosted.org/packages/99/91/8acff4f5e50511b911bbccb72b8628a49c68ce14148cd9f6431094859a90/annotated_types-0.8.0-py3-none-any.whl' -o "$BUILD.whl"
uv run --frozen python -m deepswe_gym.deepswe "$GYM" "$SOURCE" "$BUILD" --wheel "$BUILD.whl"
shasum -a 256 "$BUILD/approval.json"
```

Repeat in a different directory and compare approval records before publication. Save the approved SHA-256 separately. The builder verifies the annotated-types wheel against the host lock. The wheels-v1 package uses the image's prebuilt Gym environment offline. The default is three tasks. Use `--full` for the 113-task rehearsal after capacity qualification. The builder checks every task's timeouts in either mode.

Use an authenticated `NemoClient` with permission to publish private environments, tasks and tasksets. Supply a dedicated sandboxed Gym profile with the paired host image and broker installed. Run publication once per approved build. The example below submits a diagnostic golden run.

```python
from pathlib import Path
from deepswe_gym.submit import approved_refs, discover, golden_request, publish, submit_once

workspace = "deepswe-e2e"
environment, suite = publish(client, workspace, Path(build), approved_sha256)
import json
approval = json.loads((Path(build) / "approval.json").read_text())
tasks, mapping = discover(approval['rows'], [m['task_id'] for m in approval['mapping']])
refs = approved_refs(client, suite, tasks)
request = golden_request(workspace, profile, run_id, environment, refs,
                         approval["digest"], approval["concurrency"])
job = submit_once(client, workspace, request)
print(job.name)
```

The client’s workspace must also be `deepswe-e2e`. A taskset stores a set of members. Read back its pinned revisions and restore the approval order before submission so each trial keeps its original index. If publication stopped after all files uploaded, `publish(..., reuse_environment=True)` checks the exact file inventory and every hash before publishing tasks.

Use a new run ID for each authorized run. If the reply is lost, look up the original job by workspace and name before taking any further action. The host checks the pinned environment digest before starting Gym. Treat staging, launch and verifier evidence as separate checks.

Run `tests/unit/test_deepswe.py` in the NeMo workspace. Run `test_golden.py` with pytest and asyncio auto mode in the pinned Gym environment.

## Verify three golden tasks from pytest

Set the profile’s `sandboxed_gym_limits.<profile>.min_dispatch_budget_s` below the collection timeout. This enables bounded admission and requires a host advertising `rollout_recording_v1`. Remove any old `sandboxed_gym_checkpoint_profiles` setting. Use one repeat and the default scalar Gym reward.

A lost rollout reply retires its slot. Other slots can finish. The worker adds launch, collector and shutdown evidence to the private SDK bundle before publication. Report recovery reads that completed bundle. A worker lost before publication fails the run. Never resubmit paid work during recovery.

Use the approved golden inputs published above. The submitter needs a scoped Helix identity with access to the restricted `deepswe-golden` profile and private FileSets. Set `NHX_E2E_CLUSTER_URL` to the trusted HTTPS API and provide `NHX_E2E_ACCESS_TOKEN` through the environment. The client needs no Kubernetes credentials, mounted report volume or model access. The evaluator still needs its normal staging storage.

```sh
export DEEPSWE_APPROVAL="$BUILD/approval.json"
export DEEPSWE_APPROVAL_SHA256="<independently approved SHA-256>"
export DEEPSWE_PROFILE=deepswe-golden
export DEEPSWE_RUN_ID="<fresh DNS-compatible run ID>"
DEEPSWE_DIAGNOSTIC=1 uv run --frozen pytest e2e/test_deepswe_gym.py \
  --kubernetes --feature deepswe-gym --run-external-network --workspace deepswe-e2e \
  -o junit_family=xunit1 --junitxml=golden.xml
```

The explicit submit switch creates `output-<run-id>` and submits one bounded evaluation with pinned task revisions. After a lost reply, inspect `deepswe-<run-id>` in the original workspace. Do not retry the test automatically. Keep the Job, attempt and output FileSet available for investigation.

Require the original completed attempt, three passing SDK scores matching the bundled collector evidence, one confirmed verifier per task, no model usage and explicit host and episode closure. Check actual sandbox removal and effective network isolation separately with the deployment owner. Keep the private inputs and raw results out of test logs.

## Check a claimed golden run

Build `e2e/deepswe.Dockerfile` with the matching worker image digest as `WORKER_IMAGE`. Use a manual Kubernetes Job with a fresh `--run-id`, the intended start time in `--slot-at` and a claim expiry in `--expires-at` (both Unix seconds). The driver verifies the owning Job name, UID and active deadline before claiming the run. Set the Job deadline from `manual_timing(...).driver_active_s` in `deepswe_gym/execution.py`.

- Set `NHX_WORKSPACE=deepswe-e2e`, `DEEPSWE_PROFILE` and `NHX_BASE_URL`. Use HTTPS for a remote API. For a trusted local tunnel, use its loopback URL. Inject `NHX_ACCESS_TOKEN` from a Secret with access to the selected workspace and profile.
- Mount the private approval file at `DEEPSWE_APPROVAL`, supply its independent `DEEPSWE_APPROVAL_SHA256` and set `DEEPSWE_REPORTS` to a persistent private directory.
- Supply `DRIVER_NAMESPACE`, `DRIVER_JOB_NAME` and `DRIVER_JOB_UID` from Job metadata. The golden driver reads the owning Job and creates a namespace ConfigMap to reserve the run ID. Keep that claim if the response is lost.

To check a completed run, point `DEEPSWE_REPORT` at its JSON report, set `DEEPSWE_RUN_ID` and leave `DEEPSWE_DIAGNOSTIC` unset. Run the same pytest command without the submit switch. This verifies the original Job, attempt, collector evidence, scores and closure without creating a FileSet, submitting or cancelling. The two modes are mutually exclusive.

## Prepare the live variant offline

On x86_64 Linux with glibc, run `bash "$GYM/responses_api_agents/codex_agent/install_codex_runtime.sh" "$RUNTIME" 0.144.4` in a clean build directory. Pass `--runtime "$RUNTIME"` to the same builder with a new output directory. The allowlist covers Node 22.19.0, Codex 0.144.4, ripgrep 15.1.0 and launch files. The builder excludes downloads, caches and task assets from the runtime archive. Check the approval digest before publication.

The host verifies the FileSet and extracts the runtime before Gym starts. For live agents, the provider sends Gym’s repacked archive in 8 MiB parts over the existing broker. Each encoded request fits a 16 MiB body limit. The agent uses `cat`, `sha256sum` and `mv` to publish the archive only after verification. Allow room for both the parts and the assembled archive during staging. The broker defaults and golden profile stay unchanged.

Before enabling live submission, check two simultaneous transfers on the target deployment, including proxy limits, memory, staging time and offline startup.

## Check a live run

Use `--live` only with spending approval, a qualified `deepswe-live` profile and provider, and a live package. The driver checks the provider ID and Hub origin against `DEEPSWE_PROVIDER_ID` and `DEEPSWE_HUB_ORIGIN`. Supply a gateway credential to the driver through `DEEPSWE_GATEWAY_TOKEN` and its workspace Secret name through `DEEPSWE_GATEWAY_SECRET`. Keep the Hub key on the provider. The preflight and the host startup check each send one billable Responses request.

- For a private HTTPS origin, pass `--gateway-ca <public.pem>` alongside `--runtime` when building the live FileSet. The builder accepts one public certificate and includes it in the inventory. Approve the new digest and mount the same certificate for the driver via `SSL_CERT_FILE` and `NHX_CLIENT_SSL_CERT_FILE`. The host uses the packaged certificate. Never include a private key.
- Mount delivery records at `DEEPSWE_DELIVERIES/<run-id>.json`. An exhausted balance stops the run. A missing or stale snapshot leaves the balance unknown. The shared limit can be spent by a single run. The shared balance feed at `DEEPSWE_BALANCE` and NeMo Shipmate budget alerts are Phase 2 work. The driver emits filtered `deepswe_budget` events on stderr. The first observation and each state change carry the run ID and one of `ok`, `low`, `unknown` or `exhausted`.
- Read the filtered JSON and JUnit reports in `DEEPSWE_REPORTS/<run-id>/public`. Keep the SDK bundle and private reports restricted. Missing delivery evidence for a scored task fails reconciliation.
- After a driver failure, retain the original Job and claim. Use `--report-only --run-id <run-id>` with the same approval and report volume for live recovery. Recovery skips both preflight and submission.

### Run weekly from a CronJob

Pass only `--live --weekly`. The driver takes the run ID, slot and claim expiry from its Job, so it refuses `--run-id`, `--slot-at`, `--expires-at` and `--report-only` alongside `--weekly`. It needs the live settings above and:

- A live package built with `--full`. The driver requires all 113 tasks.
- A CronJob named `weekly-deepswe-gym` that owns the Job and runs at `17 7 * * 0` UTC. The run must be claimed within an hour of that slot.
- `DEEPSWE_CRON_UID` set to the CronJob’s UID. Update it if the CronJob is recreated. If it is unset, the driver prints only `driver_failed`.
- The Job’s `activeDeadlineSeconds` set to `manual_timing(...).driver_active_s`. It depends on the collection window, which `DEEPSWE_WINDOW_S` sets in seconds (default 9000).

A weekly run that scores at least 80% of its tasks can finish as `partial`. Recover one with `--report-only --run-id <run-id>`, using the `weekly-…` ID from its report.

### Interrupted live runs

The driver may repeat a registered result GET once after a transport interruption. It checks the remaining deadline again and reads from byte zero. This applies only to the registered SDK bundle. A download retry cannot repeat an evaluation POST, a model request or a probe.

Count every HTTP attempt independently, including retries with the same request ID. A pending receipt stays unknown. A later completion cannot settle it. The driver reports `unresolved_usage` with verified counts if it can reconcile the capture and receipt groups. An inconsistent capture fails with `invalid_model_evidence`. Neither verdict qualifies a run. Keep individual request IDs, response bodies and charges private. Report a rate-based estimate separately from a provider charge.

For a conditional cancellation use `POST /apis/jobs/v2/workspaces/{workspace}/jobs/{job}/cancel-if-current/{expected_attempt_id}` with the original immutable Job ID. On conflict stop and inspect the current attempt. Never fall back to cancellation by name.


After publication mark the live claim finished. Keep it through the saved cleanup deadline. A subsequent run may remove the expired claim using its UID. Retain the per-run marker.
