---
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

name: nemo-customizer
description: >-
  Fine-tune or train an open model (Nemotron, Llama, Qwen and others) on your own
  data with NeMo Helix: SFT, LoRA, DPO preference tuning and GRPO reinforcement
  learning. Picks the backend, prepares the dataset, submits and monitors the job,
  and reports results. For embedding or reranking retrieval models, use
  nemo-retrieval-recipes.
compatibility: >-
  Requires nemo-customizer-plugin and a customization contributor (`nemo.customization.contributors`).
  Platform must expose jobs, files, and models APIs.
maturity: active
license: Apache-2.0
user-invocable: true
allowed-tools: Bash Read Grep
permissions:
  - env
  - network
  - file_write
metadata:
  author: NeMo Helix Team <nemo-helix@nvidia.com>
---

# NeMo Customizer

End-to-end **SFT + LoRA** (automodel/unsloth), **DPO**, and **GRPO** (rl) on NeMo Helix. Three backend plugins, all submitted with `nemo customization <plugin> --job-json …`. None has a local `run` verb, and none takes `--venv`:

| Backend | Invocation | Trains | Where it runs | Pick when |
|---------|------------|--------|---------------|-----------|
| **`automodel`** (default) | `automodel --job-json` | SFT / LoRA | **Kubernetes GPU pods or the platform's Docker GPU executor**. Multi-node (`num_nodes > 1`) needs Kubernetes | General SFT/LoRA; multi-GPU; distillation; full-weight SFT |
| **`unsloth`** | `unsloth --job-json` | SFT / LoRA | Same as automodel; single GPU inside the container | User asks for Unsloth, or its 4-bit LoRA path on one GPU |
| **`rl`** | `rl --job-json` | **DPO** (preference) or **GRPO** (Gym env) | **Kubernetes only**: provisions a **Ray** cluster, no Docker fallback | DPO (full-weight), or GRPO with an environment FileSet (or an approved environment image) + Gym rollout rows (full-weight or LoRA) |

The backend command posts to the platform API; training runs in container steps on the platform, **not** in the CLI shell. Batch shell work, and skip CLI `--help` unless a command fails.

## Pre-flight

**CLI, authentication, platform and profiles: one batch.** `nemo` must be on `PATH` (`uv tool install "nemo-helix[all]"`); no repository checkout is needed. Run once before any other step. When the user gave a platform URL, export it first so both platform calls use it (see **Platform URL**):

```bash
# export NHX_BASE_URL=<platform URL>   # only when the user gave one
command -v nemo || echo CLI_NOT_FOUND
nemo auth status
nemo jobs list-execution-profiles -f json
```

`CLI_NOT_FOUND` → in a source checkout, `uv run nemo --help` from its root works: take the `uv run` prefix for every command, and **re-run the last two commands of the batch with it** (they failed without `nemo` on `PATH`, so there is no profile list yet); otherwise stop and route to **nemo-setup**. A connection error from the last two commands is the **Platform URL** case below. The profile list feeds **Plugin pick**.

**Platform URL.** Export `NHX_BASE_URL` only when the user gives a platform URL, and remember whether they did. If a platform call fails with a connection error:

- **The user gave a URL** (or you exported a non-default one): stop and report the platform unreachable at that address. Do not offer to start services.
- **Default URL only:** **ask** whether to start the platform locally; never start it without a yes. The command is in `references/troubleshooting.md` § **Platform unreachable**. It starts a **Docker-runtime** platform, which runs automodel/unsloth only; never start or reuse one for `rl`.

**Authentication.** Read the `nemo auth status` output above. If authentication is disabled, skip login. Otherwise: unsigned JWT allowed (local dev) → `nemo auth login --unsigned-token --email <user email or admin@example.com>`; OIDC → `nemo auth login` (or `--username` / `--password` for non-interactive). On 401/403 run the matching login and retry. Use `admin@example.com` unless the user specifies another email. Run `nemo auth status` after login to confirm.

**Gated HF models.** Gated or private HF repos need a platform secret (convention: **`hf-token`**); the Files service does not read local `~/.cache/huggingface` or `HF_TOKEN`. Before submit, run `nemo secrets list --workspace default` and confirm it exists. If it is missing, **ask the user** for the token and **stop**; never paste it into job JSON. Then pass `--hf-token-secret hf-token` with `--upload-model` (**Workflow**). Creating the weights fileset yourself: `token_secret` on its storage, in `references/troubleshooting.md` § **Gated HuggingFace models**.

## Plugin pick

1. Use the `nemo jobs list-execution-profiles -f json` output from **Pre-flight**, which ran against the user's platform. Do **not** use local `docker info`: the platform runs the jobs, often on another host.
2. **DPO / preference optimization** (`{prompt, chosen, rejected}` data, "align", "RLHF-style"), **GRPO / Gym / Prime Intellect env**, or an explicit NeMo-RL request → **`rl`** (needs a GPU profile **and** `platform.runtime: kubernetes`).
3. Else explicit Unsloth request → **`unsloth`**. Unsloth trains text only: if the dataset has image rows, say so and offer **`automodel`** instead of proceeding.
4. Else explicit Automodel request → **`automodel`**.
5. Else any profile with `provider: gpu` or `gpu_distributed` → **`automodel`** (default).
6. Else stop and tell the user GPU customization is unavailable.

**Platform check, before any data work.** Use the profiles from step 1; a connection error there is the **Platform URL** case above. The plugin needs a profile with `provider: gpu` or `gpu_distributed` (the one the user named, when they named one), and `rl` needs that profile's `backend` to be `kubernetes_job` or `volcano_job`. If none qualifies, stop and show the user the configured profiles as `provider/profile (backend)`; do not convert or upload data. Then, still before any data work, check that the profile you will train on has GPUs, of the generation the plan needs, and that the backend's training image exists where the jobs run: `references/troubleshooting.md` § **GPUs and training image**. The profile list shows neither. When you cannot check one (a remote platform you have no access to), ask the user to confirm it instead of assuming. For `rl` on a Docker or subprocess platform, tell the user DPO and GRPO need a Kubernetes-runtime platform: do **not** start or reuse a Docker-runtime platform, and do **not** fall back to automodel/unsloth, which train neither. To configure one: `references/rl-kubernetes-runtime.md`.

## Plan the job

Settle the plan before any data work, and confirm it with the user in one message: model, method, fine-tuning type, dataset and GPUs.

- **Method.** SFT, unless the data is preference pairs (DPO) or the reward comes from an environment (GRPO).
- **Fine-tuning type.** LoRA by default, since it is much cheaper. Use full weights when the user asks for them or needs a standalone model. DPO trains full weights only. GRPO LoRA and full weights both use `AutomodelPolicyWorker` (`references/hyperparameters-rl.md` § **`policy_backend`**). Automodel `all_weights` on a bf16 checkpoint (SFT or retrieval) needs FusedAdam master weights: `references/hyperparameters-automodel.md` § **Full-weight jobs on bf16 checkpoints**.
- **Model, when the user names none.** SFT: `Qwen/Qwen3-1.7B`. It is ungated, Apache-2.0 and has a chat template, and it fits LoRA and full SFT on one GPU. For LoRA on **4 or more Hopper/Blackwell GPUs**, use `nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16` instead (`references/recipes.md`); full SFT stays on Qwen3-1.7B. Both are thinking models, so short-answer eval turns thinking off (`references/post-training-eval.md`). Image rows: `Qwen/Qwen3-VL-8B-Instruct` on **`automodel`**, under Apache-2.0 (`references/dataset-formats.md` § **Image rows**). DPO and GRPO: `references/defaults.md`.
- **Dataset, when the user names none.** SFT: `tau/commonsense_qa`, converted to CHAT rows (`references/hf-conversion.md`). DPO: `nvidia/HelpSteer3` preference pairs (`references/defaults.md`). GRPO: the environment supplies the rows (**GRPO** below).
- **User-supplied values win.** When the user gives hyperparameters or a job JSON, keep their values. Only validate them (`explain`, `--dry-run`, batch divisibility, the platform check), and tell the user every field you changed and why.

## Workflow

The default path: prepare the data, create the model and dataset at submit, and wait for the job in the same command. It needs no repository checkout. Image rows, reusing an existing fileset or model entity, a custom file layout, and loss or reward alerts during training need the step-by-step version, `references/in-depth-workflow.md`. Job JSON and per-backend commands: `references/fast-path-sft.md` (automodel, unsloth) and `references/fast-path-rl.md` (DPO, GRPO). Paths in this skill are relative to its directory.

1. **Prepare the data.** A Parquet, CSV or JSONL table, or Data Designer output → `nemo customization dataset prepare SOURCE --name <dataset> --format <format>`: it converts, splits, uploads `<dataset>` and the frozen test split `<dataset>-test`, and prints both refs; the `dataset` ref goes in the job JSON, and you pass no `--upload-dataset` (`references/dataset-formats.md` § **From Data Designer or a table**). An HF dataset id → convert it locally (`references/hf-conversion.md`), which writes `/tmp/<dataset>/` (train, validation) and `/tmp/<dataset>-test/` and freezes the test split; upload the test split with `nemo customization --upload-dataset /tmp/<dataset>-test`, and the training directory at step 3. Name the fileset after the HF dataset only (`tau/commonsense_qa` → `commonsense_qa`), not the model. Write CHAT `messages` rows when the model has a chat template (`references/dataset-formats.md`). DPO keeps its preference rows (`--format preference`, no test split); GRPO rows come from the environment (**GRPO**). Rows with images → `references/in-depth-workflow.md`, because the model spec must finish inspecting before submit (`references/dataset-formats.md` § **Image rows**). `scripts/import_cord.py` and `scripts/import_finance.py` are examples of that conversion.
   - **New data, new fileset name** (`sft-data-v2`). `--exist-ok`, on `dataset prepare` and on `--upload-dataset`, deletes the existing dataset fileset's files and uploads yours in their place. Ask the user first, and never delete a fileset without their explicit confirmation of the exact `<workspace>/<name>`.
2. **Create the model and score the base** (SFT and LoRA only). The base is scored before training, so the model entity must exist first: `nemo customization --upload-model <HF repo id or local path> [--hf-token-secret hf-token]` creates the weights fileset and entity, prints the `model` ref and submits nothing. Put that ref in the job JSON and pass no `--upload-model` at step 3. Then serve the base (LoRA: with `lora_enabled: true`) and hand off to **nemo-evals** (`references/post-training-eval.md` § **2. Serve the base model and score it**). GRPO compares validation reward inside the job, so DPO and GRPO skip this step and let step 3 create the model.
3. **Write the job JSON, dry-run, then submit and wait.** For a named model start from its recipe in `references/recipes.md`; otherwise use **Defaults**. Set `deployment_config` so the job serves its output. **Do not add `max_steps` to a real run**: it overrides `epochs` and can stop mid-epoch; a smoke run uses the **Quick smoke test** preset in `references/hyperparameters-automodel.md`. The live schema, `nemo customization <plugin> explain`, outranks this skill. **Leave out only the reference a flag creates, and keep the rest of that object.** The reference is `model` (automodel, rl) or `model.name` (unsloth), and `dataset.training` (automodel), `dataset.path` (unsloth) or `dataset` (rl). Unsloth's `dataset.apply_chat_template: true` for CHAT rows, `dataset.text_field`, and `model.load_in_4bit` stay in the file; dropping the whole `dataset` object resets them to their defaults. Submit refuses a reference set in both places.

   ```bash
   nemo customization automodel --job-json /tmp/job.json --workspace default \
     --upload-model <hf-repo-or-path> --hf-token-secret hf-token --upload-dataset /tmp/<dataset> --dry-run
   nemo customization automodel --job-json /tmp/job.json --workspace default \
     --upload-model <hf-repo-or-path> --hf-token-secret hf-token --upload-dataset /tmp/<dataset> --wait
   ```

   - Drop each flag whose ref the job JSON already holds (steps 1 and 2). `--hf-token-secret` is only for a gated or private repo. `--upload-model` and `--upload-dataset` each take one file or one directory; a dataset directory holds `train.jsonl` and, optionally, `validation.jsonl`. `--upload-environment <dir>` (GRPO only) uploads the Gym package that **nemo-gym-environments** built.
   - **Dry-run first.** With an `--upload-*` flag it checks the job JSON and the first 10 local dataset rows (`--dry-run-full`: every row, for merged or hand-edited data) and uploads nothing; submit checks the rest after the upload. Fix every failed check (`passed` false) before submitting.
   - **`--wait`** follows the job to a terminal status: exit 0 means top-level `completed`, 1 means `error`, `cancelled` or `--timeout`, 130 means interrupted. It shows status only, on stderr. A run can outlast your shell's timeout, so run it in the background with output redirected to a file, or add `--timeout <seconds>`. The job keeps running if the command is cut off: check `nemo jobs get-status <job>`, or `nemo jobs watch <job>` to follow it again. Never re-submit before `nemo jobs list` shows the job is not there.
   - **The job id** is the `name` field of the JSON that submit prints to stdout, already prefixed (`automodel-…`, `unsloth-…`, `rl-…`); pass it verbatim. `rl` has no `--name`, and the newest `rl-*` in `nemo jobs list` may be someone else's job.
   - On `error`, report the failing step and read `references/troubleshooting.md` § **Runtime failures**; a missing training image, a gated download or a platform error is also there.
4. **Verify, then score the tuned model** on the same test split with the same settings (`references/post-training-eval.md` § **3. Score the tuned model**): confirm `nemo jobs get-status <job>` shows `completed`. An eval failure never fails the run: report it separately. DPO and GRPO have no test split: report the validation metrics the job logs (`references/reporting.md` § **RL (DPO) example**, § **RL (GRPO) example**).
5. **Report** with `references/reporting.md`, leading with base vs tuned for SFT and LoRA.

## GRPO

A GRPO job takes two FileSets beyond the model: an **environment** package and a **dataset** of Gym rollout rows. The **nemo-gym-environments** skill builds, converts, validates and uploads both; this skill writes the GRPO job JSON (`references/fast-path-rl.md`), submits it and reports on reward.

**No environment supplied.** A dataset alone cannot produce a GRPO job: the reward comes from an environment written for that dataset's rows, and a mismatched pair does not error, it trains on a meaningless reward. If the user names a model and dataset but no environment, **do not guess, and do not pair their dataset with a demo environment.** Tell them, in order:

1. They have not supplied an environment, and GRPO requires one: unlike SFT or DPO, the labels do not come from the dataset.
2. Their dataset is probably not compatible with `math_with_judge`, the one worked example. It scores a short final answer against an `expected_answer` field per row, so it fits math and short-answer datasets only.
3. Offer exactly two ways forward. **A:** they supply an environment (or a hub / `verifiers` env) written to score their dataset; build it with **nemo-gym-environments**. **B:** run a reference pair, which **replaces** their dataset. Text: `math_with_judge` with **DAPO-Math-17k**. Vision: `clevr_cogent` (the Gym port of NeMo-RL `VLMEnvironment`) with **CLEVR-CoGenT**. Building either pair from a checkout is `../nemo-gym-environments/references/example-scripts.md`. Do not offer a third path that keeps their dataset.

## Defaults

| Field | Value |
|-------|-------|
| Workspace | `default` |
| Plugin | `automodel` (override per **Plugin pick**) |
| Model, dataset | `Qwen/Qwen3-1.7B` on `tau/commonsense_qa`; `Qwen/Qwen3-VL-8B-Instruct` for image rows (**Plan the job**) |
| Training | SFT + LoRA, `max_seq_length` 2048 |
| Schedule | `epochs` ≥ 1 |
| Automodel batch | `global_batch_size` 4, `micro_batch_size` 1 (unknown VRAM; ≥48 GB → `references/batch-sizing.md`) |
| Learning rate | Leave `learning_rate` unset: each backend's schema picks it per method and fine-tuning type, and `explain` lists the values |

Unsloth, rl DPO and rl GRPO defaults: `references/defaults.md`. Worked examples (Nemotron LoRA, small dense, unsloth, DPO): `references/worked-examples.md`.

## Reference files

| When | Read |
|------|------|
| The step-by-step path: image rows, reusing a fileset or model, custom layout, health alerts | `references/in-depth-workflow.md` |
| Commands + job JSON: automodel, unsloth | `references/fast-path-sft.md` |
| Commands + job JSON: rl DPO, GRPO | `references/fast-path-rl.md` |
| Defaults per backend | `references/defaults.md` |
| Worked examples | `references/worked-examples.md` |
| Hyperparameters for a named model (benchmarked recipes) | `references/recipes.md` |
| HF dataset conversion / MCQA shaping | `references/hf-conversion.md` |
| CORD-v2 fileset (already multimodal JSONL; upload the script output) | `scripts/import_cord.py` |
| Finance filesets (OCR, reasoning, code; upload each script directory) | `scripts/import_finance.py` |
| Dataset formats (CHAT/MULTIMODAL/SFT/CUSTOM, unsloth text, DPO preference data) | `references/dataset-formats.md` |
| Field glossary, JSON templates, distillation, W&B/MLflow fields | `references/hyperparameters.md` → `references/hyperparameters-automodel.md`, `references/hyperparameters-unsloth.md`, `references/hyperparameters-rl.md` |
| Batch sizing, multi-GPU, OOM / throughput | `references/batch-sizing.md` |
| Reporting template | `references/reporting.md` |
| Before submit: GPUs and training image. Errors: platform unreachable, profiles, images, gated HF | `references/troubleshooting.md` |
| rl Kubernetes runtime, sandboxed Gym | `references/rl-kubernetes-runtime.md` |
| W&B secret, MLflow, jobs-launcher | `references/integrations-setup.md` |
| Evaluation: frozen test split, base vs tuned, model IDs | `references/post-training-eval.md` |
| Optional: loss or reward alerts while training (not part of the default path) | `scripts/poll_customization_job.sh`, `scripts/job_health.py`, via `references/in-depth-workflow.md` |
| GRPO environment package and rollout rows | the **nemo-gym-environments** skill |
| CLEVR-CoGenT vision GRPO (VLM verifier + image rows) | `../nemo-gym-environments/references/example-scripts.md` |
Related skills: **`nemo-files`**, **`nemo-status`**, **`nemo-secrets`**.
