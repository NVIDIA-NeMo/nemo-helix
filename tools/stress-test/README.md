<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Job stress

This tool submits jobs to a NeMo Helix platform that is already running and writes a report from the records those jobs leave behind. It does not start a cluster, install packages, or build an image. Run the commands from the repository root.

The shipped sweep is `sweep.yaml`. Each step is one measurement. `count` is the number of jobs started in each workspace. A step with more than one workspace starts that count in every workspace, round-robin, so the job total is `count` times the workspace count. The report keeps a separate section for exit, idle, barrier, and each hammer service, because those sections do not share a metric. A section with no completed steps says so. Raw operation logs stay in the run records.

A result from the docker backend describes that backend. It is not a Kubernetes capacity number, and the report is not a pass/fail gate.

## What each test measures

### Exit

Exit runs `/bin/bash -c` with `exit 0`. The job does not download the worker. This measures how quickly the platform accepts a job and reports it finished when the task itself does no work.

The sweep grows the count through 1, 10, 25, 50, 100, and 500, all in one workspace. Throughput is completed jobs divided by the time from the first submit until the controller last saw a job finished, in jobs per second. That window includes submission, queueing, the task, and the controller's polling. Scheduling counts creates the platform refused, plus accepted jobs that reached error without becoming active. These jobs exit immediately, so they do not hold executor slots. The number is an admission and lifecycle rate.

### Barrier

Barrier jobs download the worker, write a ready file under `barrier/<step>/<attempt>/ready/<job>`, and wait. The controller writes a release file under the same attempt in each workspace fileset once every job is ready and the deadline is still open. A job that reads the release before its deadline writes `barrier` and exits 0. A job that reaches its deadline first writes `timeout` and exits 1. If a release reaches only some workspaces, the controller cancels the jobs still running and the next run drains that attempt before starting a fresh cohort.

Release means every job announced readiness and the controller had sampled no terminal status. The controller polls workspaces in sequence, so release does not establish that all jobs were active at the same instant.

- Ready is how many jobs wrote a ready file before the timeout.
- Peak running is the largest number of these jobs the controller saw in the active status while it waited for ready files.
- Submit is the seconds from the first create until the last create returned. The controller issues creates one at a time.
- Ready time runs from the start of submit until every job is ready, or until the timeout. It includes submit.
- Release to finalized is the seconds from the release write until every job was terminal and deleted. The cell says `not released` when the cohort missed the ready deadline.
- Barrier, timeout, and unknown count how the jobs left: the release was seen, the timeout elapsed, or the job ended with neither reason recorded.

Steps with 10 jobs per workspace use a 180 second timeout. Steps with 100 jobs per workspace use 600 seconds. Steps whose id ends in `-w2` use two workspaces, so `barrier-10-w2` is 20 jobs and `barrier-100-w2` is 200. When a step uses more than one workspace, the report repeats accepted, ready, peak, barrier, timeout, and unknown per workspace. Similar counts across those workspaces are what fair sharing would look like.

### Service hammers

Files, secrets, and auth hammers download the worker, then call that one service for `duration_seconds` at `rate_per_second`. The shipped steps use 60 seconds and 5 calls per second. Files and auth grow through 1, 10, and 25 jobs. Secrets also has 100 and 300. Each job keeps one call in flight and sleeps only when the call returns sooner than `1 / rate_per_second`. The worker round-robins that service's operations.

This measures how that service responds as the number of concurrent jobs grows.

Throughput in the report is the mean rate each worker reported during its operation loop, in operations per second. Multiply by the count for a cluster total only when those jobs actually overlap. The operation table splits the rate by operation. Zip fetch is the mean seconds spent downloading the worker before the calls. Missing counts accepted jobs whose `service-stress` result was not copied. Partial is `yes` when any job is missing that result or its operation log.

Auth steps run only when discovery says authentication is enabled. When it is off, `run` prints their ids and skips them. `run --step` on one of those steps fails before any job is submitted. The create sample requests a named access key scoped to Files with a five-minute expiry. The worker attempts to revoke it and logs the key identifier if cleanup fails.

### Idle

Idle runs `/bin/bash -c` with `sleep` for the step duration and does not download the worker. The shipped sweep has no idle steps. A report that included one would use the exit columns plus duration. It does not sample peak active.

## How to run

The platform has to be listening, and `nemo` needs a saved context for it. `run` requires `--context`. With no arguments the tool prints help and does not use the CLI's current context. `-h` is the same as `--help` on every command.

`--job-profile` defaults to `default`. Pass a profile name, or `provider/profile` as printed by a profile error, such as `cpu/gpu`. Startup uses that profile when its backend is `kubernetes_job` or `docker` and its task image is unset or contains `nhx-tasks`. A profile that is also registered as `subprocess` is rejected, because a CPU job with that name runs on the host. `nemo services run` registers `default` that way, so a local Docker test passes `cpu/gpu`. The error lists the profiles that can be used.

`image` in the sweep is sent with every job. `--image` overrides it for one run. Omit both and the job uses the profile's task image, which is unset on a local `cpu/gpu` profile, and the run stops before submitting. Hammer and barrier jobs need the SDK the worker imports. Exit and idle need `/bin/bash` in that image.

```bash
uv run python tools/stress-test/main.py list
uv run python tools/stress-test/main.py run --context local --job-profile cpu/gpu --step exit-01
uv run python tools/stress-test/main.py run --context local --job-profile cpu/gpu
uv run python tools/stress-test/main.py report --context local --job-profile cpu/gpu
```

`exit-01` is the first live check: one job that exits immediately. A bare `run` then continues through the sweep.

`list` prints every sweep file in this directory and the steps in each file. It does not contact the platform. `list --config path/to/sweep.yaml` prints one file.

`run` without `--step` skips a step when the completion marker matches its settings, resolved task image and execution profile, and worker digest for worker-based steps. Files steps also match the payload size. Older markers without execution inputs cause one rerun. `--step` replaces one configured step, and `--force` reruns the sweep. `--workspaces` overrides every step's workspace count. A single workspace is named `stressr-<run_key>`. Numbered workspaces use `stressw-<run_key>-1`, `stressw-<run_key>-2`, and so on. Recovery and cleanup also consult the bundle for workspace names used by earlier attempts.

`run` writes progress and the report path to stderr. With `--debug`, stderr also includes HTTP request logs, status changes, and any log tail collected during diagnosis. Capture stderr to retain the HTTP trace. The job record saves sampled statuses and any collected diagnostic tail.

The controller writes the completion marker after the jobs are terminal and deleted and a follow-up listing is empty. It retries a failed marker upload on resume using the saved measurements. Hammer jobs copy a `service-stress` result when the platform has one. A missing result stays in the report. A failed download leaves the job available for a retry. If jobs are still listed when the wait ends, `run` stops before later steps.

On controller restart, recovered jobs get a fresh wait budget. Reports omit intervals when the timestamps have missing or different clock IDs.

`run` writes and publishes the report when the step or sweep stops. `report` rebuilds it from the local records and the saved step settings, including workspace overrides, then copies it to the run fileset.

Reports are written to `tools/stress-test/output/<run_key>/`. Raw records stay in `tools/stress-test/runs/<run_key>/`. Both directories are gitignored. Pod sizes come from `sweep.yaml` and are saved with each step's measurements. Shared values go in the section's parameter table. Values that differ between steps go in the comparison table.

`publish` uploads the worker zip to the run fileset. `run` uploads it too for hammer or barrier steps when the fileset copy differs. Workers verify the submitted digest before extracting and running the archive.

`clean-jobs` cancels and deletes stress jobs identified by the run key, including jobs with unpublished results. `clean-results` deletes stress-tool files from filesets with a matching owner marker, then removes the local bundle and reports. It keeps the filesets and their ownership records. For a nonempty fileset from an earlier development run with no owner marker, verify ownership before cleaning it up manually.
