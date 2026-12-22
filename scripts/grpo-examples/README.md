<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# GRPO environment examples

**These are examples.** Nothing in the platform calls them, and they define no behaviour: the
supported contract is the environment FileSet layout that
`nhx.rl.tasks.environment.validate` defines. Use them to get a working environment and dataset
quickly, or as a starting point for your own.

A GRPO job needs three things that no deployment creates for you — a model entity, an
**environment** FileSet, and a **dataset** FileSet of Gym rollout rows. The job JSON fixtures in
`plugins/nemo-rl/tests/fixtures/` reference them by name; these scripts build two of them.

## Prerequisites

| Requirement | Check | If missing |
|---|---|---|
| Platform on `platform.runtime: kubernetes` | `nemo jobs list-execution-profiles -f json` reports `backend: kubernetes_job` | GRPO cannot run; refer to the skill's `rl-kubernetes-runtime.md` |
| Sandboxed Gym enabled | operator has set `NHX_SANDBOX_CLUSTER_CAPABLE` and `NHX_RL_JOB_STORAGE_PVC_CLAIM` | Submit fails before any GPU is claimed. Operator-only |
| A NeMo Gym checkout | `ls $GYM_ROOT/resources_servers` | Gym is **not** vendored here: `git clone https://github.com/NVIDIA-NeMo/Gym ~/workspace/Gym` |
| Internet on **this** host | — | `wheels-v1` resolves a wheel closure; the dataset script pulls from HuggingFace |

## 1. Build the environment package

Run packaging from a dedicated virtualenv, not the project `.venv`:

```bash
UV_PROJECT_ENVIRONMENT=.venv-conversion uv sync --frozen --package nhx-rl --extra conversion
```

`gym_to_env_package.py` packages **any** server from a Gym checkout:

```bash
.venv-conversion/bin/python scripts/grpo-examples/gym_to_env_package.py \
  --gym-root ~/workspace/Gym \
  --server resources_servers/math_with_judge \
  --format wheels-v1 --arch x86_64 \
  --out-dir /tmp/mwj-env
```

`wheels-v1` vendors the versions the Gym sandbox runs: `nhx-gym-host`, the image evaluations run
too. Gym pins every per-server virtualenv to that `nemo-gym`, `ray` and `openai`, and a closure
built against different ones is ignored and resolved from an index instead. `--host-lock-root`
is the sandbox image's lock project, `docker/locks/nhx-gym-host` in this checkout by default, so
run from a checkout at the platform's release. `ray`, `openai` and every other pin come from its
`uv.lock`, and its `[tool.uv]` limits the wheelhouse. `nemo-gym` comes from `--gym-root`'s
`package_info.py`, which must be the Gym commit that lock names.

The same script emits `native-v1` — one flag, not a second script:

```bash
.venv-conversion/bin/python scripts/grpo-examples/gym_to_env_package.py \
  --gym-root ~/workspace/Gym \
  --server resources_servers/math_with_judge \
  --format native-v1 \
  --out-dir /tmp/mwj-native
```

The two differ in exactly two ways, both handled for you:

| | `wheels-v1` | `native-v1` |
|---|---|---|
| `wheels/` | full closure vendored | absent — resolved from a package index at job start |
| `server-wheels/` | artifacts needed by individual server locks, including environment servers; a source-only lock gets its original hashed source archive even if `wheels/` has a locally built wheel | absent |
| `policy_model.yaml` | `configs/` | beside the packaged server's `configs/` (the format requires a Gym server prefix) |
| Cluster egress at job start | not needed | **required** (`NHX_RL_SANDBOX_ALLOW_INTERNET`) |

`--arch` is ignored for `native-v1`, since it vendors nothing.

| Flag | Notes |
|---|---|
| `--gym-root` | Required. Fails with clone instructions if omitted |
| `--server` | `<server_type>/<implementation>`, e.g. `resources_servers/math_with_judge` |
| `--format` | `wheels-v1` vendors the closure and needs no egress at job start; `native-v1` ships no wheels and resolves from an index, so the cluster must allow internet |
| `--arch` | `x86_64` or `aarch64` — the training images ship for both, so match the nodes: `kubectl get nodes -o jsonpath='{.items[*].status.nodeInfo.architecture}'` |
| `--config` | Repeatable. Defaults to `<implementation>.yaml`; other configs in the directory usually pair the server with an agent this package does not carry |
| `--host-lock-root` | `wheels-v1` only. The Gym host image's lock project; default `docker/locks/nhx-gym-host` in this checkout. Its `[tool.uv]` limits the wheelhouse, and its `uv.lock` supplies ray, openai and every other pin |

It copies the server tree (dropping `data/`, `tests/` and any `.jsonl`), strips inline
`datasets:` blocks pointing at in-tree files, writes `policy_model.yaml` where the format
requires it, and emits the manifest.

For a `verifiers` / Prime Intellect environment use the converter instead, which needs no Gym
checkout — note it vendors `x86_64` wheels today:

```bash
.venv-conversion/bin/pi-to-gym-conversion \
  --hub-id primeintellect/ascii-tree --hub-version 0.1.5 \
  --out-dir ./ascii-tree-pkg --dataset-dir ./ascii-tree-data --validation-fraction 0.1
```

## 2. Build the dataset

`prepare_math_with_judge.py` builds Gym rollout rows from DAPO-Math-17k (train) plus a holdout
or AIME24 (validation), adding the `agent_ref` every platform row needs and the
`expected_answer` field `math_with_judge` scores against. Every row asks for the answer inside
`\boxed{}`, the only answer `math_with_judge` grades. DAPO-Math-17k's own prompts ask for a final
`Answer: $Answer` line instead, so the script replaces them; a response in that format would score 0.
`--no-project` keeps this off the project `.venv`:

```bash
uv run --no-project --with datasets scripts/grpo-examples/prepare_math_with_judge.py \
  --out-dir /tmp/mwj-data --train-size 512
```

## 3. Validate and upload

```bash
.venv-conversion/bin/pi-to-gym-conversion --validate-only /tmp/mwj-env

nemo files filesets create math-with-judge-env --workspace default --purpose environment --exist-ok
nemo files upload /tmp/mwj-env/ math-with-judge-env --workspace default

nemo files filesets create math-with-judge-gym-data --workspace default --purpose dataset --exist-ok
nemo files upload /tmp/mwj-data/ math-with-judge-gym-data --workspace default
```

The trailing slash matters: it uploads the directory's *contents*. `--purpose
environment` is enforced at submit. Confirm with `nemo files list` before submitting.

## 4. Submit

The names above match what the shipped fixtures reference:

```bash
nemo customization rl --job-json plugins/nemo-rl/tests/fixtures/minimal_grpo_lora.json -w default
```

| Fixture | Shape |
|---|---|
| `minimal_grpo.json` | Full-weight GRPO, 8 GPUs |
| `minimal_grpo_lora.json` | GRPO + LoRA, 8 GPUs — cheaper and faster; start here |
| `minimal_moe_grpo_lora.json` | MoE + LoRA on 4 GPUs, with expert parallelism and reward shaping |

Each also needs the model entity it names. Create it the same way as for any other backend:

```bash
nemo files filesets create qwen3-8b-base --workspace default --purpose model --exist-ok \
  --storage '{"type":"huggingface","repo_id":"Qwen/Qwen3-8B-Base","repo_type":"model","revision":"main"}'
nemo models create qwen3-8b-base --workspace default --exist-ok \
  --input-data '{"name":"qwen3-8b-base","fileset":"default/qwen3-8b-base","custom_fields":{"hf_model_id":"Qwen/Qwen3-8B-Base"}}'
```

## Files

| File | Role |
|---|---|
| `gym_to_env_package.py` | Packages any Gym server directory as `wheels-v1` or `native-v1` from a local Gym checkout. `--server-dir` packages a server that lives outside that checkout |
| `prepare_math_with_judge.py` | Builds Gym rollout rows from DAPO-Math-17k and a holdout or AIME24 |
| `prepare_clevr_cogent.py` | Builds CLEVR-CoGenT Gym rows (inline images, `expected_answer`) for `servers/vlm` |
| `gym_rows.py` | Shared row writer and image-part helper used by both dataset scripts |
| `servers/vlm/` | Gym port of NeMo-RL `VLMEnvironment`'s verifier. `configs/clevr_cogent.yaml` is the CLEVR mix: `format` 0.2 + `exact_alnum` 0.8 |

## CLEVR-CoGenT (vision GRPO)

NeMo-RL scores CLEVR inside `VLMEnvironment`. Gym has no equivalent, so `servers/vlm` is that verifier: `expected_answer` is the ground truth, and `reward_functions` on the server config selects the same functions (`format`, `exact_alnum`, `math_expr`, `bbox_giou`, `geo3k`). The CLEVR config uses `format` at 0.2 and `exact_alnum` at 0.8. Pass `--config clevr_cogent.yaml` because the server directory is `vlm`, not `clevr_cogent`.

```bash
.venv-conversion/bin/python scripts/grpo-examples/gym_to_env_package.py \
  --gym-root ~/workspace/Gym \
  --server-dir scripts/grpo-examples/servers/vlm \
  --config clevr_cogent.yaml \
  --format wheels-v1 --arch x86_64 --out-dir /tmp/clevr-env

uv run --no-project --with datasets --with pillow \
  scripts/grpo-examples/prepare_clevr_cogent.py \
  --out-dir /tmp/clevr-data --train-size 32 --validation-size 16 --prompt qwen
```

`--prompt nemotron-omni` uses the Super VL CLEVR prompt. A positive size keeps the first N rows of that split; `-1` loads the whole split. Upload `/tmp/clevr-env/` as an environment FileSet and `/tmp/clevr-data/` as a dataset FileSet, trailing slash on both. The agent name on every row is `clevr_cogent_simple_agent`.

The published recipe is 8 GPUs, full weights, learning rate `5e-7`, 16 generations, and 1024 new tokens ([`examples/configs/vlm_grpo_3B.yaml`](https://github.com/NVIDIA-NeMo/RL/blob/main/examples/configs/vlm_grpo_3B.yaml) in NeMo-RL). A one-GPU smoke keeps the same reward and the same row shape, and scales the batch down: LoRA rank 16, batch 8, 4 generations, 2 prompts per step, sequence length 2048, 512 new tokens, vLLM tensor parallel 1.
