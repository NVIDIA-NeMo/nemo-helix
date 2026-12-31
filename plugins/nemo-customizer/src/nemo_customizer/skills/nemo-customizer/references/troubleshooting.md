<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Troubleshooting

Read this file when submit fails, jobs fail on images, the platform is unreachable, W&B/MLflow integrations fail, gated HuggingFace model download fails, or the user asks for Unsloth.

Resolve the CLI and the platform URL first: `SKILL.md` § **Pre-flight**.

## Platform unreachable (connection error)

`SKILL.md` § **Pre-flight** decides whether to start the platform. When the user agrees, run this. It needs no repository checkout. It starts the platform in the background and logs to `nemo-services.log`; poll until healthy, then retry the failed command:

```bash
nohup nemo services run \
  --host 0.0.0.0 \
  --port 8080 \
  --controllers jobs,entities,models \
  --service-group all > nemo-services.log 2>&1 &
```

Health check (repeat until success or ~2 min):

```bash
curl -sf http://127.0.0.1:8080/health/ready
# or
nemo jobs list-execution-profiles -f json
```

Customization needs **jobs**, **entities** (filesets), and **models** controllers — the command above is the minimal local set for this skill.

If the user already has a listener on `:8080` but health fails, see **nemo-status** (stale lock / wedged platform) before starting a second instance.

## Execution profiles

`nemo jobs list-execution-profiles -f json` (REST: `GET /apis/jobs/v2/execution-profiles`) returns one entry per profile, with `provider`, `profile` (name) and `backend` (`docker`, `kubernetes_job`, `volcano_job`, `subprocess`). `SKILL.md` § **Plugin pick** maps them to a backend.

### Pick execution profile

**Automodel** — set `training.execution_profile` in job JSON to the **`profile`** string of a GPU row from the list (e.g. `default`, `docker_gpu`). If omitted, the plugin default is usually `gpu` — submit errors mentioning an unknown profile mean you should re-list and set an exact name from the API.

**Unsloth** — pass `--profile <name>` on `nemo customization unsloth --job-json …` when the default `gpu` profile is wrong. There is no `execution_profile` field in `UnslothJobInput` today.

Quick filter:

```bash
nemo jobs list-execution-profiles -f json 2>/dev/null | python3 -c "
import sys, json
for p in json.load(sys.stdin):
    if p.get('provider') in ('gpu', 'gpu_distributed'):
        print(p['profile'], p.get('backend'), p.get('provider'))
"
```

Do not run `nemo customization --help` unless submit returns unknown plugin.

## GPUs and training image

Check both before any data work, after `SKILL.md`'s platform check passes. Neither shows in `nemo jobs list-execution-profiles`, which lists a profile's `backend` and config (`node_selector`, `resources`) but not its GPUs. Where you check depends on where the jobs run, which is not the agent machine when the platform is remote (same rule as **Platform unreachable**). When you cannot check, ask the user; never assume.

**GPUs of the training profile.** You need the model and count, and the compute capability when the plan sets `training.backend.dispatcher` to `deepep` or `hybridep`, which need Hopper (9.0) or Blackwell (10.0 and up). A100 is 8.0 and runs every other job.

| Profile `backend` | Check |
|-------------------|-------|
| `docker`, local platform (default URL) | `nvidia-smi --query-gpu=name,compute_cap --format=csv,noheader` on this machine. Fewer GPUs than the plan needs, or `nvidia-smi` missing, means the job cannot train here. |
| `kubernetes_job` / `volcano_job`, with `kubectl` access to the cluster | `kubectl get nodes -l <key>=<value>,… -o custom-columns='NODE:.metadata.name,GPU:.metadata.labels.nvidia\.com/gpu\.product,MAJOR:.metadata.labels.nvidia\.com/gpu\.compute\.major,COUNT:.status.allocatable.nvidia\.com/gpu'`, with the profile's `node_selector` as the label selector (drop `-l` when it is empty). No node with a `COUNT` means no GPU a job can use. |
| Remote platform, no host or cluster access | Ask the user which GPUs the profile runs on, and how many. |

**Training image.** The platform resolves each backend's image when it starts, from its environment:

- `NHX_<BACKEND>_TRAINING_IMAGE` (`NHX_AUTOMODEL_…`, `NHX_UNSLOTH_…`, `NHX_RL_…`), if set, is the image verbatim.
- Otherwise it is `<registry>/nhx-<backend>-training:<tag>`: `<registry>` is `NHX_<BACKEND>_IMAGE_REGISTRY`, else `NHX_IMAGE_REGISTRY`; `<tag>` is `NHX_IMAGE_TAG`. With neither set, a platform run from a source checkout uses `my-registry` and `local`, which exist only if built on that host, while one installed from a published wheel uses that release's images: `nvcr.io/nvidia/nemo-helix` at the release version for stable releases and pre-releases (`0.12.0`, `0.12.0-rc1`), and `ghcr.io/nvidia-nemo/nemo-helix` at `rc-<timestamp>` for release candidates. A Helm install uses `nvcr.io/nvidia/nemo-helix` and the chart's app version. The CPU steps' image is resolved the same way, as `nhx-customizer-tasks` for automodel and rl and `nhx-unsloth-tasks` for unsloth, with `NHX_<BACKEND>_TASKS_IMAGE` as its override.

When you do not know the platform's environment (you did not start it), ask the user for the image or its registry and tag. Then check it:

| Platform | Check |
|----------|-------|
| Local platform with the `docker` backend | `docker image inspect <image>` finds it on this daemon. If it does not, `docker manifest inspect <image>` finds it in its registry, which the job pulls from when it starts. Neither: **Missing training images** below. |
| `kubernetes_job` / `volcano_job` | `docker manifest inspect <image>` (logged in to the registry with the credentials the cluster's image pull secrets hold). Not found: the job will fail to pull it. |
| Remote `docker` platform | The image must be on that host or pullable from it; checking your own daemon proves nothing. Ask the user to confirm it. |

## Gated HuggingFace models

Commands for the gated-model rule in `SKILL.md` § **Pre-flight**.

| Symptom / log excerpt | Likely cause | Fix |
|-----------------------|--------------|-----|
| Job fails in **download** step; `Failed to access upstream storage`; `InternalServerError` 502; `Verify that the referenced credentials are valid` | Missing/stale `hf-token` secret, or fileset created without `token_secret` | Steps below — then re-submit |
| Secret exists but download still fails | User has not **accepted the model license** on huggingface.co for that repo | Accept license with the same HF account as the token, then re-submit |
| Public model (e.g. `nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16`) | No secret needed | Omit `token_secret` on the fileset |

**Convention:** secret name `hf-token` in workspace `default`. Any valid secret name works if referenced consistently in `token_secret`.

### 1. Check whether the secret exists

```bash
nemo secrets list --workspace default
```

The token needs **Read** access (https://huggingface.co/settings/tokens), and the user must accept the model license on the model's Hugging Face page with the same account.

### 2. Create or update the secret

```bash
HF_SECRET=hf-token
printf '%s' "$HF_TOKEN" | nemo secrets create "$HF_SECRET" \
  --workspace default \
  --from-file -

# Or update if it already exists but is stale:
printf '%s' "$HF_TOKEN" | nemo secrets update "$HF_SECRET" \
  --workspace default \
  --from-file -
```

### 3. Create or update the model fileset with `token_secret`

**New fileset (gated repo):**

```bash
WEIGHTS=<weights-fileset>
HF_REPO=<hf-repo>          # gated repo, <org>/<model>
HF_SECRET=hf-token

nemo files filesets create "$WEIGHTS" --workspace default --purpose model --exist-ok \
  --storage '{"type":"huggingface","repo_id":"'"$HF_REPO"'","repo_type":"model","revision":"main","token_secret":"'"$HF_SECRET"'"}'
```

**Existing fileset missing `token_secret`:**

```bash
nemo files filesets update "$WEIGHTS" --workspace default \
  --input-data '{"storage":{"type":"huggingface","repo_id":"'"$HF_REPO"'","repo_type":"model","revision":"main","token_secret":"'"$HF_SECRET"'"}}'
```

Then create or reuse the model entity pointing at `default/<weights-fileset>`.

**Public repos** — omit `token_secret`:

```bash
nemo files filesets create "$WEIGHTS" --workspace default --purpose model --exist-ok \
  --storage '{"type":"huggingface","repo_id":"'"$HF_REPO"'","repo_type":"model","revision":"main"}'
```

### 4. Re-submit

After secret + fileset are wired, re-submit the same job JSON (use a fresh `output.name` if a prior partial run already registered an adapter).

**Note:** `files-hf-token` in platform config is **internal** service-to-service auth between Models and Files — it is **not** your HuggingFace Hub token. Do not confuse the two.

## Missing training images

Job errors like `Failed to pull image … nhx-unsloth-training:… Not Found`, `manifest unknown`, or a missing automodel training image mean the **connected platform's Docker daemon** (the one that runs GPU job steps) does not have the image. With the default `NHX_BASE_URL` (`127.0.0.1:8080` / `localhost:8080`), that daemon is usually on the same machine as the agent; with a user-overridden URL (e.g. `<remote-host>:8080`), it is on the remote target host instead.

**Did the user override the base URL?** (same rule as **Platform unreachable** — track this from the start of the workflow.)

| Situation | Action |
|-----------|--------|
| **Remote platform** — user gave a host/URL (e.g. `<remote-host>:8080`) or you set `NHX_BASE_URL` to something other than `http://127.0.0.1:8080` or `http://localhost:8080` | **Do not** run `docker build`, `docker pull`, or `docker buildx bake` on the agent machine — that only affects the agent's local daemon, not the remote platform. Tell the user they must build or load the image **on the target host** (the machine whose Docker daemon runs the GPU job steps). Report with the template in `references/reporting.md`, then append **Report follow-up — missing image (remote platform)** below. Stop; do not retry submit until the user confirms the image is available on the target. |
| **Local platform** — default URL only (`127.0.0.1:8080` / `localhost:8080`) | Build or pull on **that same host** where `nemo services run` and Docker share a daemon. See build commands below and `docker/unsloth/README.md` (unsloth) or automodel docker docs. Set env vars **before** starting/restarting the platform. |

Image env vars are read when the platform starts (not per job):

```bash
export NHX_IMAGE_REGISTRY=<registry>
export NHX_IMAGE_TAG=<tag>
```

**Automodel** — also set `NHX_AUTOMODEL_IMAGE_REGISTRY=$NHX_IMAGE_REGISTRY`.

**Unsloth** — set `NHX_UNSLOTH_TRAINING_IMAGE` (and optionally `NHX_UNSLOTH_TASKS_IMAGE`) to the full built ref, then restart Helix services so the env var takes effect.

### Build on the target host (unsloth)

Run on the **platform host** (SSH, console, or CI on that box — not from the agent when the platform is remote). The bake file lives in the nemo-helix repository, so this one needs a checkout:

```bash
cd /path/to/nemo-helix

# Local build (platform and Docker on the same machine)
docker buildx bake \
  -f docker-bake.hcl \
  nhx-unsloth-training \
  --load \
  --set "*.platform=linux/amd64"

export NHX_UNSLOTH_TRAINING_IMAGE="${IMAGE_REGISTRY:-my-registry/nemo-helix-dev}/nhx-unsloth-training:${BAKE_TAG:-local}"
# Restart platform so the env var is picked up
nemo services restart
```

Or push to a registry the target can pull from — see **Option B** in `docker/unsloth/README.md` — then set `NHX_UNSLOTH_TRAINING_IMAGE` to that full ref before restart.

After the image is on the target, re-submit the same job JSON (use a fresh `output.name` if a prior partial run already registered an adapter).

### Report follow-up — missing image (remote platform)

When submit or poll returns a missing-image error and the base URL is **user-overridden**, start with the **Report to user** template in `references/reporting.md` (status `error`, **Output adapter fileset (planned):**, Notes quoting the pull error and naming the target host). Then append these sections:

**What you need to do on the target host** — build or load the training image on the machine running the NeMo Helix (where `docker info` works for the platform's daemon), set `NHX_UNSLOTH_TRAINING_IMAGE` or automodel image env vars, and restart Helix services. Full steps: `docker/unsloth/README.md` (unsloth) or automodel docker docs.

**Re-submit after the image is available:**

```bash
export NHX_BASE_URL=<user's platform URL>
nemo customization <plugin> --job-json /tmp/job.json --workspace default [--profile <gpu-profile>]
```

Then poll until terminal status. Offer to re-submit once the user confirms the image is on the target — do not attempt a local Docker build from the agent for a remote platform.

## Deployment fails with `ImageNotFound` / `No such image`

This is a **model deployment** (vLLM, NIM, LoRA adapter serving), not a job step. The deployments plugin's Docker executor pulls missing images only when `pull_images` is `true` on the executor (the bundled local config sets it). If the platform runs with a custom `--config` that sets `pull_images: false` on `local-docker`, set it to `true` and restart the platform (`nemo services restart`), or pre-pull the missing image named in the error on the platform's daemon (`docker pull <image>`). Only after that, check the registry and credentials if the pull itself fails (`Failed to pull image …`).

## W&B / integrations not working

Job JSON has `integrations.wandb` (and/or `integrations.mlflow`) but tracking fails or never starts. Full setup: `references/integrations-setup.md`.

| Symptom / log excerpt | Likely cause | Fix |
|-----------------------|--------------|-----|
| Job step fails with `No jobs-launcher for the job container: ...` | The Docker executor could not find the **jobs-launcher** on the platform host or copy it out of `launcher_image` (default: the platform API image) | Make the API image pullable, or set `launcher_image` or an absolute `launcher_tool_path`, then restart services. See § **jobs-launcher missing** below and `integrations-setup.md` § **jobs-launcher**. |
| `wandb: ERROR` / HTTP 401 / `permission denied` after launcher lines present | Platform secret `wandb-api-key` has wrong or placeholder value; local `wandb login` cache is **not** used | `nemo secrets update wandb-api-key --value "$WANDB_API_KEY" --workspace default` (or `--from-file -`). Re-submit. |
| `RuntimeError: WandbCallback requires wandb to be installed` (unsloth) | `nhx-unsloth-training` image lacks `wandb` | Rebuild image with `nhx-unsloth[integrations]` extra; set `NHX_UNSLOTH_TRAINING_IMAGE`; restart platform. See **Missing training images**. |
| Compile/submit warning: `integrations.wandb is configured but api_key_secret is missing` | Job JSON has `wandb` block without `api_key_secret` | Add `"api_key_secret": "default/wandb-api-key"` (or your secret ref). |
| MLflow run never appears; W&B works | `tracking_uri` unreachable from container (`localhost`, wrong port) | Use `docker0` host IP + published port (e.g. `http://${DOCKER_HOST_IP}:5001`). See `integrations-setup.md` § **`tracking_uri`**. |

### jobs-launcher missing

The Docker executor runs every job container under **jobs-launcher**, which injects secrets such as `WANDB_API_KEY` and exports the logs. It uses the binary at `launcher_tool_path` (default `/tools/jobs-launcher`) when the platform host has it, and otherwise copies it out of `launcher_image`, which defaults to the platform API image. When neither works, the step fails with `No jobs-launcher for the job container: <path> is not on this machine and could not be copied from <image> (<reason>)`.

**Working** — launcher fetched the secret before training:

```text
[launcher] 2026/06/11 22:03:03 Fetching secret wandb-api-key from workspace default...
[launcher] 2026/06/11 22:03:03 Successfully fetched secret wandb-api-key and mapped to WANDB_API_KEY
[launcher] 2026/06/11 22:03:03 Injected 1 secret(s) as environment variables
[launcher] 2026/06/11 22:03:03 Running main process: /opt/venv/bin/python [-m nhx.unsloth.tasks.training]
...
wandb: Syncing run my-run
```

To fix the error, check the reason in the message. Usually the API image cannot be pulled from the platform host (registry login, or a placeholder `platform.image_registry` / `image_tag`). Otherwise set `launcher_image` on the Docker executor, in the platform config file Helix services run with (their `--config` file or `NHX_CONFIG_FILE_PATH`), to an image that has the launcher at `launcher_tool_path`, or set `launcher_tool_path` to the absolute path of a built binary (`services/core/jobs/jobs-launcher/build-manual.sh linux amd64`). Then `nemo services restart`, which reuses that file (or `--config <platform-config.yaml>` for an edited copy), and re-submit with a fresh `output.name`.

## Unsloth submit errors

| Error / symptom | Cause | Fix |
|-----------------|-------|-----|
| `Unsloth training requires platform.runtime: docker` | Platform not configured for Docker GPU jobs | Start platform with Docker runtime and a GPU execution profile |
| Unknown execution profile | Default `gpu` profile missing or wrong | Re-list profiles; pass `--profile <exact-name>` on submit |
| Missing `nhx-unsloth-training` image / `Failed to pull image` / `manifest unknown` | Image not on the **platform host's** Docker daemon | **Missing training images** above |
| `torch.cuda.is_available()` False in training step logs | GPU not exposed to the container step | Confirm the execution profile is GPU-backed; check platform Docker GPU setup |
| Job stuck in `active` after training step completes | Upload / model-entity steps still running | Keep waiting (`--wait` does; otherwise `references/in-depth-workflow.md` step 7) |


## Vision-language jobs

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| Dry-run says an image row needs a vision tower, or the job compiles as text SFT | Model spec is still empty, so `has_vision_tower` is not true yet | Poll `nemo models get` until the spec reports a vision tower, then dry-run |
| Training cannot find images, or paths look nested | Upload omitted the trailing slash, or a retry duplicated files | Upload `./cord-v2/` (trailing slash) to a new fileset name |
| vLLM exits at startup sizing a 1M-token cache, or Qwen3-VL sizes for 262144 | `--max-model-len` was not set | Super VL: `114688`. Qwen3-VL-8B on one GPU: `8192`. Pass it in `deployment_config.additional_args` |
| First image request 404s after the deployment is READY | The adapter route is not routable yet | Wait for `default/<model>&adapters/default/<adapter>` |
| `no matching PunicaWrapper` for `visual.*` | vLLM skips LoRA on the vision tower | Harmless. The vision-language compiler already freezes that tower |
| Evaluator says the reference must be a string | The label template resolved to a list | Use `{{ item.messages[-1].content }}` |
| GRPO vision package starts the wrong Gym | The package was built from a different Gym than the RL image pins | Rebuild with `--nemo-rl-root` pointed at the image's checkout |
| `expert_parallel_size` or `vllm_expert_parallel_size` rejected | The value does not divide the GPU count, or it spans nodes | Keep expert parallel within one node, and make it divide the world size. Leave `PYTORCH_CUDA_ALLOC_CONF` unset |
| `dispatcher 'deepep' cannot split an expert group across nodes` | `deepep` with `expert_parallel_size` larger than `num_gpus_per_node` on nodes with fewer than 8 GPUs, or an expert group that is not a multiple of 8 | Use `hybridep`, keep `expert_parallel_size` within one node, or use 8 GPUs per node with `expert_parallel_size` a multiple of 8 |
| `deepep` or `hybridep` fails at step 0 with `named symbol not found` or `cudaErrorNoKernelImageForDevice` | GPU older than Hopper (SM 8.x) | Use `dispatcher: torch`, or run on Hopper or Blackwell |
| `hybridep` across nodes aborts with `internode_doca.cu ... get_gpu_handler ... Assertion` | The NVIDIA driver is not loaded with `PeerMappingOverride=1`, which GPU-initiated RDMA needs | Ask the cluster admin to set it, keep the expert group within one node, or use `torch` |

## Runtime failures

For a job that starts but fails or misbehaves while training. The poll script's `ALERT:` and `WARN:` lines point here; for a failed job, read `nemo jobs get-logs <job>` for the first error before acting.

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| `CUDA out of memory` in the logs, or a training step exits with code 137 | Batch, sequence length or model too large for the GPU | Halve `micro_batch_size` (raise accumulation to keep the global batch), then turn on activation checkpointing (`activation_checkpointing: true`; unsloth `use_gradient_checkpointing`), then shorten `max_seq_length`. Automodel SFT, not retrieval: also `fused_linear_cross_entropy: true` (limits in `batch-sizing.md`). GRPO: also lower `num_generations_per_prompt`, keeping the batch divisible. Sizing tables: `batch-sizing.md` |
| NCCL timeout or a collective-operation watchdog error | One rank stalled or died, so the others waited; usually that rank ran out of memory first | Find the first error across all ranks' logs and fix that. If none, retry on one node to rule out the interconnect |
| `ALERT: train_loss is nan`, or loss that spikes then turns NaN | Learning rate too high, fp16 overflow, or broken rows | Cancel. Lower the learning rate 2–5×, train in `bf16`, and check the data for empty labels |
| Submit or compile rejects the batch: `global_batch_size (…) must be divisible by …`, `batch_size (…) must be divisible by micro_batch_size (…) * …`, or `Total GPUs (…) must be divisible by …` | The batch or parallel layout does not split evenly over the GPUs | Fix the numbers per the constraint in `batch-sizing.md`; for GRPO, `hyperparameters-rl.md` § **GRPO-specific** |
| `ALERT: every prompt group got the same reward …` (GRPO) | Every rollout in a group scores the same: the task is too hard or too easy for the model, the reward is broken, or sampling is near-greedy | Cancel. Check the environment's reward on a few rows by hand, keep `temperature` near 1.0, and adjust the data's difficulty |
| `WARN: train_loss is …, below 0.2` or `WARN: val_loss rose …` | The model is memorizing a small dataset | Fewer epochs, a lower learning rate or more data. The base-vs-tuned score on the test split decides whether it hurt |

## Older jobs missing from a backend's job list

`GET /apis/customization/v2/workspaces/{workspace}/automodel/jobs` (and `/unsloth/jobs`, `/rl/jobs`) returns jobs whose spec stores `backend`. Jobs submitted before that field existed appear only in `nemo jobs list` (`GET /apis/jobs/v2/workspaces/{workspace}/jobs`).

## Empty `neg_doc` on retrieval jobs

Symptom: `bi_encoder` / `cross_encoder` dies in the first batch with
`neg_doc must contain at least 1 document to sample N negatives`.

Cause: Data Designer convert-only Stage 1 (`enable_mining: false`) writes
`training.jsonl` with `neg_doc: []`. Dataset validation still accepts empty
lists. The collator then samples `train_n_passages - 1` negatives (default 4).

Fix: sample `training.jsonl` and require `neg_doc` to be a non-empty list on
every checked row. A single empty list can be selected by the collator and fail
the run. If any row is empty, run `nemo data-designer retrieval-prepare` with
`enable_mining: true` (or `train_input_file` on the existing convert-only
fileset so frozen `eval_beir` is not regenerated). Do not lower
`train_n_passages` to hide an unmined fileset. Conductor:
`nemo-retrieval-recipes` `references/sdg.md`.

## Tokenizer fails to load (`MistralCommonBackend`, `No tokenizer file found.`)

Symptom: an Automodel job or a `retrieval-prepare` mining step fails while loading the tokenizer with
`Some kwargs in {...} are not supported by MistralCommonBackend.from_pretrained` or
`ValueError: No tokenizer file found.`

Cause: Automodel's default tokenizer route (`nemo_auto`) uses a tokenizer registered for the checkpoint's
`model_type`. For Mistral-family types (`mistral`, `mistral3`, `ministral3`, ...) that is Mistral's
`tekken.json` format. A checkpoint of that type that ships only a Hugging Face `tokenizer.json`, such as
Nemotron 3 Embed 1B (`ministral3`), cannot load it.

Fix: load the checkpoint's Hugging Face tokenizer with `tokenizer_backend: "nemo_wrapped_auto"`:
- **Embedding and reranker training and mining:** already the default, so remove any `tokenizer_backend: "nemo_auto"` from the job or the `retrieval-prepare` spec.
- **`sft` or `distillation` on such a checkpoint:** set `training.tokenizer_backend: "nemo_wrapped_auto"`.

Details in `hyperparameters-automodel.md` § **Tokenizer backend**.

## CLI quick reference

Shared:

| Action | Command |
|--------|---------|
| Execution profiles | `nemo jobs list-execution-profiles -f json` |
| Create dataset fileset | `nemo files filesets create <name> --workspace default --purpose dataset` (a new name when the data changes: `SKILL.md` § **Workflow** step 1) |
| Create HF weights fileset (public) | `nemo files filesets create <name> --workspace default --purpose model --exist-ok --storage '{"type":"huggingface","repo_id":"<repo>","repo_type":"model","revision":"main"}'` |
| Create HF weights fileset (gated) | Same as above plus `"token_secret":"hf-token"` — see § **Gated HuggingFace models** |
| Upload | `nemo files upload <local> <fileset> --workspace default --remote-path train.jsonl` |
| List files | `nemo files list <fileset> --workspace default` |
| Create model | `nemo models create <name> --workspace default --exist-ok --input-data '<json>'` |
| Poll job | `nemo jobs get-status <automodel\|unsloth\|rl>-<job-id>` |

Automodel:

| Action | Command |
|--------|---------|
| Submit | `nemo customization automodel --job-json <job.json> --workspace default` |
| Status | `nemo jobs get-status <name>` (submit `"name"`, verbatim: already `automodel-…`) |
| Live schema | `nemo customization automodel explain` |

Unsloth:

| Action | Command |
|--------|---------|
| Submit | `nemo customization unsloth --job-json <job.json> --workspace default [--profile P]` |
| Status | `nemo jobs get-status <name>` (submit `"name"`, verbatim: already `unsloth-…`) |
| Live schema | `nemo customization unsloth explain` |

