<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# nhx-automodel container images

All Automodel Docker build files live under **`docker/automodel/`** (wheel vendor script: `docker/base/build-ffmpeg-vendor.sh`).

Two images for the **nhx-automodel** customization backend, plus the shared **`nhx-customizer-tasks`** CPU image used by all customization backends. Published as flat repo names under **`my-registry/nemo-helix-dev/nhx-*`** (no nested `nhx/...` path — some registries reject that on push).

| Image | Dockerfile | Role |
|-------|------------|------|
| `nhx-automodel-base` | `docker/automodel/Dockerfile.nhx-automodel-base` | PyTorch 26.09 + Automodel v0.7.0 + cu13.4 `mamba-ssm` / `causal-conv1d` / `magi-attention` wheels |
| `nhx-customizer-tasks` | `docker/Dockerfile.nhx-customizer-tasks` | Shared CPU tasks (`file_io`, `model_entity`, `model_spec`, LoRA sidecar) |
| `nhx-automodel-training` | `docker/automodel/Dockerfile.nhx-automodel-training` | Training (`nhx.automodel.tasks.training`) and retrieval mining (`nhx.automodel.tasks.retrieval_mine`) |

Full references (default tag `local`):

- `my-registry/nemo-helix-dev/nhx-automodel-base:local`
- `my-registry/nemo-helix-dev/nhx-customizer-tasks:local`
- `my-registry/nemo-helix-dev/nhx-automodel-training:local`

Bake file: **`docker-bake.hcl`** at the NeMo Helix repo root (`context = "."`). Run all commands from the NeMo Helix repo root.

## `docker buildx bake --print`

`--print` only parses the HCL and prints JSON. A **0.0s FINISHED** result is normal — no image is built. Use it to verify targets, tags, and platforms before a real build.

## Prerequisites

1. **CUDA extension wheels** (`causal-conv1d-wheel`, `mamba-ssm-wheel`, `magi-attention-wheel`) - built from this directory or pulled from NGC. The wheel Dockerfile and uv locks live under `docker/locks/` (ported from `nhx`).

2. **Base image tag** - after building the base, set `BASE_TAG_AUTOMODEL` (or push to `BASE_REGISTRY`) before building tasks/training.

## Build wheels and push to NGC (from NeMo Helix root)

```bash
cd /path/to/nemo-helix

docker login nvcr.io

export WHEELS_TAG="$(git rev-parse --short HEAD)"
# Bake variables (WHEELS_REGISTRY, WHEELS_TAG, IMAGE_REGISTRY) are overridden via env, not --set.
# Example:
#   export WHEELS_REGISTRY=my-registry/nemo-helix-dev
#   export IMAGE_REGISTRY=my-registry/nemo-helix-dev

docker buildx bake --print -f docker-bake.hcl nhx-automodel-gpu-wheels

docker buildx bake \
  -f docker-bake.hcl \
  nhx-automodel-gpu-wheels \
  --push \
  --set "*.platform=linux/amd64"
```

Override platform: `export BUILD_PLATFORM=linux/amd64` or `--set "*.platform=linux/amd64"`.

## Build automodel images (from NeMo Helix root)

```bash
cd /path/to/nemo-helix

export WHEELS_TAG="${WHEELS_TAG:-3fd6986ff173b598446ffac06d9be3f84b482495}"
export BAKE_TAG="${WHEELS_TAG}"

docker buildx bake \
  -f docker-bake.hcl \
  nhx-automodel-base-builder \
  --push \
  --set "*.platform=linux/amd64"

docker buildx bake \
  -f docker-bake.hcl \
  nhx-automodel \
  --push \
  --set "*.platform=linux/amd64"
```

To use wheels already published without rebuilding, `export WHEELS_TAG=<existing-tag>` and matching `BAKE_TAG`.

Override registry: `export WHEELS_REGISTRY=...` and `export IMAGE_REGISTRY=...` before bake.

### Automodel patches

`patches/*.patch` are applied with `git apply` to the pinned Automodel checkout in `Dockerfile.nhx-automodel-base` (the `automodel-clone` stage). A patch that no longer applies fails the build, so when you re-pin `AUTOMODEL_COMMIT`, drop the patches that landed upstream and refresh the rest.

| Patch | Why |
| --- | --- |
| `automodel-chat-dataset-tool-call-arguments.patch` | `ChatDataset` stringified tool-call `arguments`, which Qwen3.5's chat template rejects. Arguments are now passed as a mapping, matching vLLM at serve time. |
| `automodel-chat-dataset-thinking-and-tool-call-ids.patch` | The platform's SFT chat rows keep reasoning in separate `{"role": "assistant", "thinking": ...}` messages and send `tool` messages with no `tool_call_id`. `ChatDataset` rendered the first as an empty assistant turn (reasoning lost) and raised on the second. `thinking` is now folded into `reasoning_content` on the next assistant message, and an id-less tool result takes the id of the next unanswered tool call before it. Applies after the tool-call-arguments patch. |
| `automodel-vlm-collate-thinking-and-tools.patch` | A checkpoint with a vision tower (Qwen3.5 included, even for text-only data) trains through the VLM recipe, whose `default_collate_fn` never passed `example["tools"]` to the chat template and did not recognise `thinking` messages. Agent rows trained with no tool definitions and with an extra empty assistant turn (reasoning lost). The collate now merges `thinking` into `reasoning_content` and passes the batch's tools, and raises if examples in one batch carry different tools. Applies after the thinking-and-tool-call-ids patch, whose `_merge_thinking_messages` it imports. |

## Tasks / training runtime (platform glue)

**Base (`nhx-automodel-base`):** NGC PyTorch 26.09, Automodel v0.7.0 `uv sync --locked`, pinned `transformers`/`torch`.

**Media dependencies:** The base syncs only the Automodel extras training needs (`extra`, `delta-databricks`, `vlm`, and `tracking` for W&B and MLflow, which are optional extras since v0.7.0). Since r0.6.0, Automodel keeps `opencv-python-headless` and FFmpeg-bearing wheels (`av`, `imageio-ffmpeg`, `decord`) in the opt-in `vlm-media` / `diffusion-media` extras, so they are not installed. Earlier releases needed a local cherry-pick (`3d98f6e3.diff`) to get the same result.

**Customizer tasks image (`nhx-customizer-tasks`):** `uv sync --package nhx-customization-common --package nhx-models --no-dev --inexact` from the customizer workspace slice (`docker/customizer/`). Hosts shared CPU steps (`file_io`, `model_entity`, `model_spec`, LoRA sidecar) for all customization backends.

**Training image (`nhx-automodel-training`):** GPU training (`nhx.automodel.tasks.training`), LoRA merging (`nhx.automodel.tasks.merge_adapter`), and retrieval mining (`nhx.automodel.tasks.retrieval_mine`). NeMo Helix glue is installed with `uv pip install --overrides /app/docker/automodel/no_override_requirements.txt -e "/app/services/automodel[training]"` (alongside its platform dependencies), then `uv pip install --no-deps -e /opt/Automodel` re-pins `nemo_automodel` from the base clone (not PyPI). `uv sync` is not used here: it upgrades `transformers` and breaks `PreTrainedModel`.

**Retrieval mining:** Data Designer's `retrieval-prepare` stages the encoder into shared job storage with `nhx-customizer-tasks`, then the training image loads it with `HF_HUB_OFFLINE=1`. All retrieval steps share one container-backed profile (`data_designer.job_executor_profile`, or `--profile`).

## Runtime

Entrypoint is `/opt/venv/bin/python` on both images. The compiler routes CPU steps to `nhx-customizer-tasks` and the GPU training step to `nhx-automodel-training` (see `nhx.automodel.app.jobs.compiler` and `nhx.automodel.images`). Local smoke:

```bash
# Customizer tasks image — default CMD prints file_io help.
docker run --rm my-registry/nemo-helix-dev/nhx-customizer-tasks:local

# Automodel CPU step (file_io).
docker run --rm my-registry/nemo-helix-dev/nhx-customizer-tasks:local \
  -m nhx.customization_common.tasks.file_io --service-source automodel --service-name customizer --help

# Training image — default CMD prints training help.
docker run --rm my-registry/nemo-helix-dev/nhx-automodel-training:local

# Training image — retrieval hard-negative mining.
docker run --rm my-registry/nemo-helix-dev/nhx-automodel-training:local \
  -m nhx.automodel.tasks.retrieval_mine --help
```

The job compiler resolves `nhx-customizer-tasks` and `nhx-automodel-training` under `NHX_AUTOMODEL_IMAGE_REGISTRY` (default `my-registry/nemo-helix-dev`). See `nhx.automodel.images`.
