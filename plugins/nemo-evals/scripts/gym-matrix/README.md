# Gym regression matrix

A manual check to run before and after a NeMo Gym upgrade. It submits a fixed set of Gym
agent/resources-server pairs through the platform as Evals jobs and reports which ones pass, so you can
see what an upgrade broke. It is not part of CI.

## What it checks

Each case runs one pair on the first row of the resources server's bundled example dataset, with a
mock policy model, and passes when:

- the Evals job completes,
- the job persists exactly one trial whose status is `completed`, and
- the trial carries a numeric Gym reward in `metadata.reward`.

The mock model answers every prompt with the same sentence, so most rewards are 0. A pass means Gym
could start the pair's servers, run a rollout and grade it. It does not mean the grader is correct or
that a real model would score well, and the reward value itself is not compared with anything.

## Which pairs run

The default run covers the 21 pairs pinned in
[`e2e/gym_matrix/overrides.json`](../../../../e2e/gym_matrix/overrides.json) under `pinned`. They are
the same on both sides of an upgrade, so a difference in results comes from Gym and not from a changed
pair list. Each entry records the Gym release it was last known to pass on.

The same file lists `skip` pairs that are known not to run in this setup (for example, ones that need a
third-party API key), each with its reason.

`--tier all` runs every pair the Gym package declares. Pairs that need a GPU, an API key, a separate
code-execution service, a sandbox or a git-installed dependency are skipped, and the reason is
printed. This detection reads the configs and is a best guess, so expect some pairs in `--tier all`
to fail for reasons that have nothing to do with an upgrade.

Pass `--server` to run specific pairs, resources servers, agent instances or agent components instead
of a tier.

## Prerequisites

- **A deployed platform with mock-provider mode on**, set with
  `platformConfig.inference_gateway.mock_provider_prefix` (the mock model's name starts with that
  prefix, for example `igw-mock-`). Without it the run fails at the first case.
- **Colocated Gym.** The jobs run in the `nhx-gym-tasks` image. A deployment that runs Gym in a
  separate host image has not been tried.
- **One control plane per namespace.** A second install in the same namespace runs its own jobs
  controller, which can delete this install's Kubernetes Jobs right after they finish. The platform
  then marks a job that completed as `error`.
- **Python 3.13 and `uv`** on the machine running the script, with `NHX_BASE_URL` pointing at the
  platform's API.
- **Docker**, to read the Gym package out of the task image. Skip it with `--gym-root` if you have
  already extracted `resources_servers`.

## Usage

Run all commands from the repository root.

```bash
export NHX_BASE_URL=http://localhost:8080      # the platform's API, as seen from this machine
export NHX_GYM_TASKS_IMAGE=<nhx-gym-tasks image the platform runs>

# Preview what would run, without running anything.
uv run python plugins/nemo-evals/scripts/gym-matrix/run.py --list

# Run the pinned pairs, two at a time.
uv run python plugins/nemo-evals/scripts/gym-matrix/run.py --workers 2

# Run chosen pairs.
uv run python plugins/nemo-evals/scripts/gym-matrix/run.py --server mcqa,code_gen
```

Job pods reach the platform through `NHX_E2E_INTERNAL_BASE_URL` (default
`http://host.docker.internal:8080`). For a cluster, set it to the in-cluster service URL, for example
`http://nemo-helix-api:8080`.

### Upgrading Gym

1. Deploy the current release and run the matrix. Save the output as the baseline.
2. Deploy the release with the new Gym and run it again, with `NHX_GYM_TASKS_IMAGE` set to the new
   image.
3. Compare the two. A pair that passed before and fails now is a regression to look at. The new
   Gym can also change which pairs exist: the run fails if a pinned pair is no longer declared, and
   `--tier all` shows pairs the new release adds.

`NHX_GYM_TASKS_IMAGE` must be the image the platform itself runs, so the pairs the script reads match the
Gym the jobs use.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `--image` | `NHX_GYM_TASKS_IMAGE` | Task image to read the Gym package from. |
| `--gym-root` | none | An extracted `resources_servers` directory, instead of `--image`. |
| `--workers` | `1` (or `NEMO_GYM_MATRIX_WORKERS`) | Concurrent pytest workers, 1 to 16. Each runs one job at a time. |
| `--server` | none | Comma-separated pair IDs, resources servers, agent instances or components. Overrides `--tier`. |
| `--tier` | `pinned` | `pinned` or `all`. |
| `--list` | off | Print the pairs and any skip reasons, then exit. |

Environment variables read by the tests:

- `NEMO_GYM_MATRIX_JOB_TIMEOUT`: seconds to wait for each job (default 900). Raise it on a cold
  image cache, where starting a server can take minutes.
- `NEMO_GYM_MATRIX_KEEP_FAILED_JOBS=1`: leave a failed case's job and workspace in place so its pod
  logs can be read. Delete them by hand afterwards.

## Reading a failure

The assertion message includes the job's status and the tail of its logs. A pair ID looks like
`mcqa.mcqa+mcqa_simple_agent`: resources server, config name, then the agent instance.

## Limits

- Rewards are checked for being numeric, not for their value.
- `--tier all` skips pairs by guesswork (see above). Gym also rejects a few pairs whose judge model
  is defined under a different key than the one the test overrides (`agentif`, `arena_judge`,
  `arena.lmarena_v3`).
- The `--image` export (a `docker run` that tars the Gym package) has not been run against a real
  image. If it fails, extract `resources_servers` yourself and use `--gym-root`.
- `code_gen` is pinned, but newer Gym releases require a sandbox provider for it, so it is expected to
  fail on those without sandbox support in the deployment.
