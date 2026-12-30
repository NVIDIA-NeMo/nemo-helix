<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!-- Automodel job JSON reference. Index + integrations: `hyperparameters.md`. Batch sizing / multi-GPU / 48 GB VRAM tables: `batch-sizing.md`. -->

# Automodel job JSON

Job JSON for `nemo customization automodel --job-json` uses **`AutomodelJobInput`**. Only fields in that schema are accepted (`extra="forbid"`). For per-model values (LR, LoRA rank, batch, MoE layout), start from the model's recipe in **`recipes.md`**.

**Schema dump:**

```bash
nemo customization automodel explain
```

## Job JSON layout

| Section | Purpose |
|---------|---------|
| `model` | **Base model entity** ref (`default/<model-entity>`) — weights to fine-tune |
| `dataset` | **Dataset filesets** (`default/<dataset-fileset>`); optional `prompt_template` for CUSTOM schema |
| `training` | Method, LoRA, `max_seq_length`, distillation/KD fields |
| `schedule` | Epochs, optional step cap, validation cadence, seed |
| `batch` | Global/micro batch, sequence packing |
| `optimizer` | LR, weight decay, warmup |
| `parallelism` | Nodes, GPUs, TP/PP/CP/EP |
| `output` | Output adapter/model fileset name |
| `integrations` | Optional W&B / MLflow |

### `model` field (base model entity)

`model` must name a **Models API entity** for the checkpoint being trained — not a dataset fileset, not an output adapter from a prior job, and not a raw Hugging Face repo id.

| Valid | Invalid |
|-------|---------|
| `default/nemotron-3-5-lightning-30b-a3b` (entity from `nemo models create`) | `nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16` (HF id) |
| `default/qwen3-0.6b` | `default/commonsense_qa` (dataset fileset) |
| `other-ws/my-model` (qualified ref) | `nemotron-3-5-lightning-commonsense-qa-lora` (output fileset only, unless registered as entity) |

Register before submit (same as skill fast path): HF **model** fileset → `nemo models create <model-entity> …` with `"fileset":"default/<weights-fileset>"`. List: `nemo models list --workspace default`.

Full template:

```json
{
  "model": "default/<model-entity>",
  "dataset": {
    "training": "default/<dataset-fileset>",
    "prompt_template": null
  },
  "training": {
    "training_type": "sft",
    "recipe": "auto",
    "finetuning_type": "lora",
    "lora": {
      "rank": 16,
      "alpha": 32,
      "dropout": 0.0,
      "merge": false,
      "target_modules": null,
      "exclude_modules": null,
      "use_triton": true
    },
    "max_seq_length": 2048,
    "precision": null,
    "attn_implementation": "sdpa",
    "execution_profile": null
  },
  "schedule": {
    "epochs": 1,
    "max_steps": null,
    "val_check_interval": null,
    "seed": null
  },
  "batch": {
    "global_batch_size": 4,
    "micro_batch_size": 1,
    "sequence_packing": false,
    "sequence_packing_max_samples": 1000
  },
  "optimizer": {
    "learning_rate": 5e-5,
    "min_learning_rate": null,
    "weight_decay": 0.01,
    "adam_beta1": 0.9,
    "adam_beta2": 0.999,
    "adam_eps": 1e-8,
    "optimizer": "auto",
    "lr_decay_style": "cosine",
    "warmup_steps": 0
  },
  "parallelism": {
    "num_nodes": 1,
    "num_gpus_per_node": 1,
    "tensor_parallel_size": 1,
    "pipeline_parallel_size": 1,
    "context_parallel_size": 1,
    "expert_parallel_size": null,
    "sequence_parallel": false
  },
  "output": { "name": "<output-name>", "description": null },
  "integrations": null
}
```

---

## Field reference

### Automodel `training`

| Field | Default | Notes |
|-------|---------|-------|
| `training_type` | `sft` | `distillation` requires `teacher_model` (entity ref). `partial_sft` / `partial_distillation` train only the modules the selectors leave trainable; see **Module freezing** below |
| `recipe` | `auto` | `auto` uses the checkpoint head; `sft`, `bi_encoder`, or `cross_encoder` explicitly selects the recipe. Explicit encoder recipes can wrap a causal-LM checkpoint. A Qwen3 reranker without a `pipeline_tag: text-ranking` model card (any Customizer output, or one fine-tuned elsewhere) reads as a chat model, so set `cross_encoder` explicitly for it. Unset batch/LR/warmup fields are rewritten for encoder recipes — see **Retrieval recipe defaults** below. |
| `finetuning_type` | `lora` | `all_weights` (full fine-tune), `lora_merged` (merge adapter into base) |
| `lora.rank` | `16` | Higher → more capacity, more VRAM. Typical training range 8–32. Default vLLM deployments load adapters up to **rank 32** and model-free NIM deployments up to **rank 16**; above that the deployment needs a raised `--max-lora-rank` (`post-training-eval.md` § **LoRA rank limit**) |
| `lora.alpha` | `32` | Scaling; common rule of thumb **alpha ≈ 2× rank** |
| `lora.dropout` | `0.0` | LoRA dropout (0.0–1.0) for regularization |
| `lora.merge` | `false` | If true with `lora_merged`, output is full weights not adapter |
| `lora.target_modules` | `null` | e.g. `["q_proj","v_proj"]`; null = platform default targets |
| `lora.exclude_modules` | `null` | Patterns to exclude from LoRA, e.g. `["*.out_proj"]` |
| `lora.use_triton` | `true` | Use the optimized Triton LoRA kernel |
| `max_seq_length` | `2048` | Token cap. Longer rows are truncated. For a vision-language model each image's tokens count toward it, so it must exceed the tokens one image uses plus the text in each row. Lower it if the run OOMs |
| `processor_arguments` | `null` | Keyword arguments passed as-is to the vision-language processor, set in the spec file. Use it to bound image size: each processor reads its own keys (Qwen3-VL `size` as `{longest_edge, shortest_edge}` pixel areas; Nemotron 3.5 Super VL `min_num_patches` and `max_num_patches`). Each key must be one the model's processor config sets (`vision_processor_keys` in the model spec), plus `use_fast`; an unknown key is rejected. A model whose spec records no `vision_processor_keys` is not checked, so a misspelled key is silently ignored there |
| `precision` | `null` | `bf16` \| `fp16` \| `fp32` \| `fp8`; null loads weights in the checkpoint's format (usually bf16) and trains them in it, for every training type, distillation included, as Automodel does. With `Adam`/`AdamW`, bf16 weights mean bf16 updates and Adam state, so very small updates are rounded away. For long full-weight runs with a small learning rate, set `fp32` to keep them; it roughly doubles weight, gradient and optimizer memory. Compute stays bf16 on any GPU count |
| `attn_implementation` | `sdpa` | `sdpa` (PyTorch native) \| `flash_attention_2` \| `eager` |
| `fused_linear_cross_entropy` | `false` | `true` computes the loss from hidden states with a fused kernel, so the full `[tokens, vocab]` logits are never built. Use it for large-vocabulary models that OOM in the loss; stacks with `activation_checkpointing`. Needs bf16/fp16 weights (set `precision: bf16` for an fp32 checkpoint) and `tensor_parallel_size` 1. Rejected for distillation, `bi_encoder`/`cross_encoder`, and a checkpoint that rescales logits (`logits_scaling`, `logit_scale`, `output_multiplier`). A `final_logit_softcapping` is applied by the fused loss. Under pipeline parallelism, or for a model that cannot return hidden states, Automodel logs a warning and keeps the standard loss |
| `tokenizer_backend` | `null` | **Leave unset** unless the tokenizer fails to load. See **Tokenizer backend** below |
| `mask_generation_prompt` | `false` | Chat (messages) data only. `true` stops training on the role header and empty `<think></think>` the chat template writes before each reply. See below |
| `freeze_modules` | `null` | Partial training types only. List of `{"path": ...}` or `{"glob": ...}` selectors to freeze. See **Module freezing** below |
| `unfreeze_modules` | `null` | Partial training types only. Selectors to make trainable; wins over `freeze_modules`. **With LoRA, not saved** (see below) |
| `teacher_model` | — | **Model entity ref** (not HF id). Required for distillation; see below |
| `distillation_ratio` | `0.5` | KD blend (0–1) |
| `distillation_temperature` | `1.0` | KD temperature |
| `teacher_precision` | `bf16` | `bf16` \| `fp16` \| `fp32` |
| `offload_teacher` | `false` | Offload teacher weights to CPU |

LoRA block is auto-created when `finetuning_type` is `lora` or `lora_merged`.

### Tokenizer backend (`training.tokenizer_backend`)

**Default: leave it unset.** Set it only when a job fails while loading the tokenizer, or when you must match how the model is served.

| Recipe | Unset means |
|--------|-------------|
| `bi_encoder`, `cross_encoder` | `nemo_wrapped_auto`: the checkpoint's own Hugging Face tokenizer (`tokenizer.json`), the one Retriever/Ranking NIM and vLLM serve with |
| `sft`, `distillation` | Automodel's default, `nemo_auto`, exactly as before this field existed. Helix writes no tokenizer setting |
| Vision-language models | Not supported: VLM jobs load the checkpoint's processor, and setting the field fails the job at submission |

| Value | Loads | Use when |
|-------|-------|----------|
| `nemo_auto` | A tokenizer Automodel registers for the checkpoint's `model_type` when there is one (Mistral's `tekken.json` for Mistral-family types, TikToken for Kimi K3), otherwise the Hugging Face tokenizer | Mistral-family LLMs published with `tekken.json` |
| `nemo_wrapped_auto` | The checkpoint's Hugging Face tokenizer, skipping Automodel's registry, with Automodel's BOS/EOS/pad handling | The checkpoint's `model_type` has a registered tokenizer but the checkpoint ships only `tokenizer.json` |
| `transformers_auto` | Plain Hugging Face `AutoTokenizer`, without Automodel's wrapper | You need byte-identical behavior to an external Hugging Face pipeline |
| `tokenizers` | `tokenizer.json` read directly | `AutoTokenizer` cannot resolve the checkpoint's tokenizer class |

What setting it does:

- **`sft` and `distillation`:** Helix adds a `dataset.tokenizer` block. Automodel builds one tokenizer from it and uses it for both the training and validation data. Distillation caveat: Automodel's student/teacher vocabulary check always uses its default tokenizer, so a student that needs a non-default backend can still fail that check.
- **`bi_encoder` and `cross_encoder`:** it replaces the `nemo_wrapped_auto` default.

**Nemotron models:**

- **Nemotron 3 Embed 1B needs the Hugging Face tokenizer.** Its `config.json` says `model_type: ministral3`, and Automodel v0.7.0 maps that type to Mistral's `tekken.json` tokenizer, but the checkpoint ships only `tokenizer.json`. Under `nemo_auto`, training fails with `No tokenizer file found.`, and mining fails with `Some kwargs ... are not supported by MistralCommonBackend.from_pretrained`. Helix's retrieval default (`nemo_wrapped_auto`) already handles this, so leave the field unset. Never set `nemo_auto` for it.
- **Leave it unset for the others.** Llama Nemotron Embed/Rerank (`llama_bidirec`), Nemotron LLMs (`nemotron_h`, `llama`), and Qwen models have no registered tokenizer, so every backend loads the same `tokenizer.json`.
- **Mining** takes its own `tokenizer_backend` on `retrieval-prepare` (`nemo_wrapped_auto` by default, or `nemo_auto`); see `nemo-retrieval-recipes` `references/sdg.md`.

### `mask_generation_prompt` (chat SFT)

At inference, the chat template writes the assistant role header, and for hybrid reasoning models an empty `<think></think>`, before the model generates anything. By default those tokens are part of the training loss, the same as before this field existed.

`true` removes them from the loss for both the training and validation data. Then:
- **The model learns only the reply.** Supervising an empty think block also teaches Qwen3 and Nemotron hybrid models to close `<think>` immediately, which can hurt their thinking mode after fine-tuning.
- **Loss and validation loss read lower**, because the hard-to-predict template tokens no longer count.

Chat-format (messages) data only. Prompt/completion data fails the job, and vision-language and retrieval recipes are rejected at submission.

### Module freezing (`partial_sft` / `partial_distillation`)

Set `training_type` to `partial_sft` or `partial_distillation` to train only some modules. These run the same algorithm as `sft` and `distillation`, with every `finetuning_type`, and need at least one of `freeze_modules` / `unfreeze_modules` (the selectors are rejected on the other training types). The output is the usual one for the `finetuning_type`: a full checkpoint, an adapter, or a merged model.

Each selector is `{"path": "<exact module path>"}` or `{"glob": "<pattern>"}`, where `*` also crosses `.`. A selected module's whole subtree is frozen or unfrozen. Training starts from the `finetuning_type`'s baseline (`all_weights`: everything trains; LoRA: only the adapters train) plus Helix's built-in settings (for VLM jobs, the frozen vision tower). Then `freeze_modules` apply, then `unfreeze_modules`, which win on overlap. To train only some modules, freeze everything and unfreeze those: `"freeze_modules": [{"glob": "*"}], "unfreeze_modules": [...]`. A selector that matches no module fails the job, so check the module names first (for example, the weight names in `model.safetensors.index.json`, minus the trailing `.weight`). For models that Automodel trains with its own implementation, such as Nemotron-H, module paths can differ from those names.

- **`freeze_modules` with LoRA** freezes the adapters inside the selected modules. `lora.exclude_modules` gets the same result by not adding them.
- **`unfreeze_modules` with LoRA (`lora`, `lora_merged`): the trained modules are lost.** Automodel 0.7.0 trains them, but its adapter save keeps only LoRA tensors, so the adapter and the merged model fall back to the base weights for those modules (a resumed run most likely does too). Use `all_weights` to keep them until Automodel saves them.

Examples:
- Train a VLM's projector along with the language model: `"training_type": "partial_sft", "finetuning_type": "all_weights", "unfreeze_modules": [{"path": "model.multi_modal_projector"}]`.
- Keep the embeddings fixed during full fine-tuning: `"training_type": "partial_sft", "finetuning_type": "all_weights", "freeze_modules": [{"glob": "*.embed_tokens"}]`.
- Train only the last two layers: `"freeze_modules": [{"glob": "*"}], "unfreeze_modules": [{"glob": "*.layers.30.*"}, {"glob": "*.layers.31.*"}]`.

### Automodel `schedule`

| Field | Default | Notes |
|-------|---------|-------|
| `epochs` | `1` | Must be **≥ 1**. Full passes over training set |
| `max_steps` | `null` | **Global step cap.** Overrides `epochs` when it is reached first |
| `val_check_interval` | `null` | `≤ 1.0` = fraction of epoch; `> 1` = every N steps |
| `seed` | `null` | Reproducibility |

### Automodel `batch`

| Field | Default | Notes |
|-------|---------|-------|
| `global_batch_size` | `8` (schema) | Encoder recipes rewrite unset values (**256** bi-encoder, **128** cross-encoder). Effective batch across all GPUs; **≥48 GB LoRA tables → `batch-sizing.md`** |
| `micro_batch_size` | `1` (schema) | Encoder recipes rewrite unset values (**8** bi-encoder, **8** cross-encoder). **Per GPU**; same SKILL tables for single- and multi-GPU (TP=1) |
| `sequence_packing` | `false` | Pack short sequences for throughput (needs compatible data) |
| `sequence_packing_max_samples` | `1000` | Samples analyzed to estimate the optimal pack size (only when packing) |

**Validation:** `global_batch_size` must be divisible by `micro_batch_size × data_parallel_size`, where:

`data_parallel_size = (num_nodes × num_gpus_per_node) / (tensor_parallel_size × pipeline_parallel_size × context_parallel_size)`

Example: 1 node, 2 GPUs, TP=1 → DP=2 → GBS must be a multiple of `2 × micro_batch_size`. See **`batch-sizing.md` § Multi-GPU** for data parallel vs tensor parallel.

### Automodel `optimizer`

| Field | Default | Notes |
|-------|---------|-------|
| `learning_rate` | `5e-5` (LoRA); `5e-6` when `finetuning_type` is `all_weights` | Encoder recipes rewrite unset values (`1e-5` bi-encoder, `3e-6` cross-encoder); see tuning below |
| `min_learning_rate` | `null` | Floor for the cosine LR decay; null lets it decay toward 0 |
| `weight_decay` | `0.01` | L2-style regularization |
| `adam_beta1` | `0.9` | Adam optimizer beta1 |
| `adam_beta2` | `0.999` | Adam optimizer beta2 |
| `adam_eps` | `1e-8` | Adam/AdamW epsilon for numerical stability |
| `optimizer` | `auto` | `auto` \| `Adam` \| `AdamW` \| `FusedAdam`; `auto` picks FusedAdam (without master weights) for retrieval recipes, Adam for SFT |
| `fused_adam` | `null` | `{master_weights, store_param_remainders, adam_w_mode}`; master weights off unless set. Requires `optimizer: "FusedAdam"` written explicitly: with `optimizer: "auto"` the job is rejected, also for retrieval recipes. When to set it: § **Full-weight jobs on bf16 checkpoints** |
| `lr_decay_style` | `cosine` | `cosine` \| `linear` \| `constant` |
| `warmup_steps` | `0` | Encoder recipes rewrite unset values (`5` bi-encoder, `100` cross-encoder). Linear warmup; try ~10% of total steps for long SFT runs |

### Full-weight jobs on bf16 checkpoints

A bf16 weight rounds away any update smaller than about 0.2–0.4% of its value. Adam moves each weight by about the learning rate per step, so for typical weights (0.01–0.05) learning rates under about `1e-4` lose part or all of every update, and training stalls. This hits every job that trains the model's own weights (`finetuning_type: "all_weights"`, including `partial_sft` and `partial_distillation`) while they are loaded and trained in bf16 (`training.precision` null on a bf16 checkpoint, or `"bf16"`):

| Job | Default LR | `auto` optimizer | Keeps small updates? | Set in the job JSON |
|-----|------------|------------------|----------------------|---------------------|
| `sft`, `partial_sft`, `distillation`, `partial_distillation` | `5e-6` | torch Adam | No | FusedAdam + master weights |
| `bi_encoder` recipe | `1e-5` | FusedAdam, no master weights | No | FusedAdam + master weights |
| `cross_encoder` recipe | `3e-6` | FusedAdam, no master weights | No | FusedAdam + master weights |

FusedAdam + master weights:

```json
"optimizer": {
  "optimizer": "FusedAdam",
  "fused_adam": {"master_weights": true, "store_param_remainders": true}
}
```

- `master_weights` applies every update to an fp32 copy in the optimizer; weights, gradients and checkpoints stay bf16. `store_param_remainders` stores only the 16 bits bf16 lacks (needs `master_weights` and bf16 weights; rejected with `precision` `"fp16"` or `"fp32"`). About 14 bytes per trained weight, against 8 for torch Adam on bf16 and 12 for FusedAdam without master weights.
- Write `"FusedAdam"` even for retrieval: `fused_adam` with `optimizer: "auto"` fails validation.
- FusedAdam uses AdamW-style weight decay; `"adam_w_mode": false` keeps the L2 decay of the torch Adam that `auto` picks for SFT.
- Alternative: `training.precision: "fp32"` (about 16 bytes per weight, fp32 training checkpoints). Don't combine it with `fused_adam`.

### Retrieval recipe defaults

When the resolved recipe is `bi_encoder` or `cross_encoder` (explicit, or `auto` after the checkpoint head is known), unset batch and optimizer fields are filled with Nemotron retrieval values. Fields you set in the job JSON are left alone. `sft` keeps the schema defaults above.

| Field | Schema default | `bi_encoder` | `cross_encoder` |
|-------|----------------|--------------|-----------------|
| `batch.global_batch_size` | `8` | `256` | `128` |
| `batch.micro_batch_size` | `1` | `8` | `8` |
| `optimizer.learning_rate` | `5e-5` LoRA, `5e-6` `all_weights` | `1e-5` | `3e-6` |
| `optimizer.warmup_steps` | `0` | `5` | `100` |

`optimizer.optimizer: auto` still selects FusedAdam for these recipes, without master weights, and Adam for SFT. Both retrieval learning rates are under the bf16 threshold: for `all_weights` retrieval on a bf16 checkpoint, set `"optimizer": "FusedAdam"` and `fused_adam` as in § **Full-weight jobs on bf16 checkpoints**.

For `bi_encoder`, `micro_batch_size` also sets the in-batch negative pool, so
lowering it costs retrieval quality rather than just speed — see
**`batch-sizing.md` § Retrieval recipes** before overriding it. On 48 GB, `micro`
12 / GBS 384 is the confirmed ceiling; prefer more data-parallel GPUs over a
higher `micro` to widen negatives.

### Retrieval data from Stage 1

Previous: the Data Designer `retrieval-prepare` / `retrieval-run` `artifacts`
fileset, holding `training.jsonl` (`query`, `pos_doc`, `neg_doc`) and `eval_beir/`
at the root. Wrapped `train.json`, corpus parquet, and mining caches live under
`additional/`. Pass that fileset as `dataset.training`.

**Pre-submit:** convert-only Stage 1 leaves `neg_doc: []`. The retrieval collator
samples `train_n_passages - 1` negatives (default 4) and raises
`neg_doc must contain at least 1 document to sample N negatives`. Count
`len(neg_doc)` on a sample of `training.jsonl` (see `nemo-retrieval-recipes`
`references/sdg.md`). Every checked row must contain a non-empty list: a single
empty `neg_doc` can be selected by the collator and fail the run. If any row is
empty, run `retrieval-prepare` with `enable_mining: true` before `automodel
submit`. Do not paper over this by lowering `train_n_passages`.

The base model must be a model entity with a non-null `fileset`. An Inference
Gateway auto-discovered entity with only `api_endpoint` cannot be downloaded for
training.

Next after a successful job: `nemo-retrieval-recipes` or `nemo evals
retrieve-eval` on the **frozen** `eval_beir` — not CHAT `evaluate`.

```json
{
  "model": "default/nemotron-3-embed-1b",
  "dataset": {"training": "default/retrieval-stage1-artifacts"},
  "training": {
    "recipe": "bi_encoder",
    "training_type": "sft",
    "finetuning_type": "lora_merged"
  },
  "output": {"name": "nemotron-3-embed-1b-tuned"}
}
```

Use `"recipe": "cross_encoder"` and the rerank model entity for ranking. Leave batch/LR unset to take the table above. `finetuning_type` must be `all_weights` or `lora_merged` (unmerged LoRA cannot be exported to ONNX for ranking NIM).

### `training.retrieval`

Dataset, collator, and export knobs for `bi_encoder` / `cross_encoder`. Use `training.retrieval` only; `training.embedding` is rejected.

`retrieval.temperature` is the loss softmax temperature. Unset means `0.02` for `bi_encoder` and `1.0` for `cross_encoder`. Lower values sharpen the contrast between the positive and the negatives. For a Qwen3 causal reranker it is the only temperature setting; Automodel's Qwen3-Reranker example recipe uses `0.3`.

`retrieval.pooling` (`avg`, `cls`, or `last`) and `retrieval.normalize` set how a `bi_encoder` turns its token vectors into one embedding. Leave them unset to keep what the base was pretrained with: its Sentence Transformers files, else its config's `pooling`, else `avg` with normalization. Both supported bases use `avg` with normalization. The HF output, `lora_merged` included, carries Sentence Transformers files (`modules.json`, `1_Pooling/`) with this pooling and the job's `query_prefix`/`passage_prefix` as prompts, so vLLM and Sentence Transformers pool it the way it trained.

`retrieval.export` writes ONNX plus the HF checkpoint. `primary` (`onnx` by default, or `hf`) selects the fileset root; the other artifact goes under `alternates/`. `precision` defaults to `fp16` to match typical Hugging Face checkpoints. Embeddings emit `embeddings` pooled the way the model trained (`retrieval.pooling` and `normalize`). Cross-encoders emit `logits`. Set `dimensions: true` for Matryoshka truncation. Unmerged LoRA is not exported.

**Qwen3 causal rerankers** (a `cross_encoder` job on a `Qwen3ForCausalLM` base such as Qwen3-Reranker) have no score head:
- **Training prompt.** Helix trains them on Qwen3-Reranker's own prompt: system message, `<Instruct>`/`<Query>`/`<Document>`, then the empty think block. Classifier rerankers keep `question:{query} \n \n passage:{passage}`.
- **Score.** `logit("yes") - logit("no")` at the last token. The HF output stays a plain Qwen3 causal LM, and the ONNX `logits` holds that score.
- **Re-tuning.** The output's files look like a chat model's, so model registration labels it a chat model and `recipe: auto` picks `sft`. Set `training.recipe: cross_encoder` explicitly when you train from a tuned Qwen3 reranker, including one fine-tuned outside Helix.
- **Serving.** Score the tuned model with the same prompt, for example vLLM's Qwen3 reranker template. Other formatting reads the yes/no logits at the wrong position. On vLLM, train with `retrieval.export.primary: hf` (vLLM serves the fileset root) and deploy with `executor_config.additional_args`: `["--runner", "pooling", "--hf-overrides", "{\"architectures\": [\"Qwen3ForSequenceClassification\"], \"classifier_from_token\": [\"no\", \"yes\"], \"is_original_qwen3_reranker\": true}", "--chat-template", "<Qwen3 reranker template>"]`. The overrides make vLLM score with the yes/no logits instead of loading a chat model.

### `parallelism`

| Field | Default | Notes |
|-------|---------|-------|
| `num_nodes` | `1` | Multi-node distributed jobs |
| `num_gpus_per_node` | `1` | GPUs per node |
| `tensor_parallel_size` | `1` | **> 1** when the model does not fit on one ≥48 GB GPU — see **`batch-sizing.md` § Multi-GPU** |
| `pipeline_parallel_size` | `1` | Pipeline stages |
| `context_parallel_size` | `1` | Long-context sharding |
| `expert_parallel_size` | `null` | MoE only; must divide `data_parallel_size × context_parallel_size` |
| `sequence_parallel` | `false` | Shard activations along the sequence dim (pairs with tensor parallelism) |

**MoE:** If `expert_parallel_size > 1` and multiple GPUs, `tensor_parallel_size` must be **1**.

### MoE dispatcher (`training.backend.dispatcher`)

How MoE tokens move between expert-parallel ranks. **Leave it unset** (the compiler uses `torch`) unless the user asks for a faster dispatcher or a recipe sets one.

| Value | Choose it when | Requirements |
|-------|----------------|--------------|
| `torch` (default) | Any MoE job | Any GPU, any layout |
| `hybridep` | Hopper or Blackwell, including expert groups that span nodes with any number of GPUs per node | Across nodes: RDMA interfaces in the job pods, and the NVIDIA driver loaded with `PeerMappingOverride=1` |
| `deepep` | Hopper or Blackwell, **and the job uses every GPU on each node** | Within one node: any GPU count. Across nodes (`expert_parallel_size` > `num_gpus_per_node`): `num_gpus_per_node` must be 8 and `expert_parallel_size` a multiple of 8 |

- **Use `deepep` only when the job takes all 8 GPUs of each node it spans.** DeepEP treats every 8 consecutive ranks as one NVLink domain, so a job on part of each node (for example 4 GPUs on each of 2 nodes) with an expert group across nodes cannot work; the API rejects it. Use `hybridep` there: it detects the NVLink domain size.
- **Never pick `deepep` or `hybridep` on A100 or older (SM 8.x).** The image builds them for SM 9.0 and later, and they fail with a CUDA error after the model loads.

### Automodel `integrations` (optional)

See **Integrations (all backends)** in `hyperparameters.md`.

---

## Tuning guide (when the user asks)

Apply user overrides to `/tmp/job.json` before submit. For **batch / GPU count / parallelism**, follow **`batch-sizing.md`** (defaults table + § Batch sizing + § Multi-GPU). Below covers **non-batch** fields and defers VRAM/batch symptoms to the skill.

| Symptom / goal | Try first |
|----------------|-----------|
| CUDA OOM | **`batch-sizing.md` tuning loop:** halve `micro_batch_size`, then `global_batch_size`, then `max_seq_length`; use TP > 1 only if the model does not fit one ≥48 GB GPU. MoE with `expert_parallel_size` > 1 needs TP 1: add GPUs and raise `expert_parallel_size`, or set `training.activation_checkpointing: true`. If the loss itself OOMs (large vocabulary, long `max_seq_length`), set `training.fused_linear_cross_entropy: true` (text SFT, TP 1, bf16/fp16) |
| Slow / low GPU use | **`batch-sizing.md`:** step toward high-util column or double `micro`+GBS until ~35–40 GiB; multi-GPU data parallel if model fits one GPU |
| Underfitting | More `epochs`, slightly higher `learning_rate`, higher LoRA `rank` (above the deployment's max rank, 32 on vLLM or 16 on model-free NIM, raise its `--max-lora-rank`) |
| Overfitting | Fewer `epochs`, lower `learning_rate`, higher `weight_decay`, smaller `rank` |
| Quick smoke test | `max_steps` only (e.g. 10–50), **omit or ignore epoch goal**; or `epochs: 1` on tiny slice |
| Reproducibility | Set `schedule.seed` |

### Automodel learning rate (LoRA SFT, starting points)

| Model scale | Suggested `learning_rate` |
|-------------|---------------------------|
| ≤ 3B | `5e-5` – `1e-4` |
| 3B – 8B | `2e-5` – `5e-5` |
| > 8B | `1e-5` – `2e-5` |

The schema default for LoRA is `5e-5`.

### Automodel LoRA rank / alpha

**Deployment limit:** Default **vLLM** deployments load adapters up to rank **32**, **model-free NIM** deployments up to **16**, and the multi-LLM NIM up to 32. Keep `rank` at or below the deployment's limit unless it raises its max rank (`post-training-eval.md` § **LoRA rank limit**).

| Use case | `rank` | `alpha` |
|----------|--------|---------|
| Default / balanced | 16 | 32 |
| Low VRAM / light touch | 8 | 16 |
| More capacity (a model-free NIM deployment needs `--max-lora-rank 32`) | 32 | 64 |

### Epochs vs dataset size

One epoch = one full pass over `train.jsonl`. Steps per epoch ≈ `train_samples / global_batch_size` (e.g. ~10k samples, GBS 64 → ~153 steps). Plan poll time from the **GBS you chose in `batch-sizing.md`**, not the unknown-VRAM default (GBS 4).

---

## Presets (non-batch fields)

Use **`batch-sizing.md` § Batch sizing** and **§ Multi-GPU** for `batch` and `parallelism` on ≥48 GB GPUs. Presets below only override schedule / training / optimizer.

**Smoke test (step-capped)**

```json
"schedule": { "epochs": 1, "max_steps": 50 }
```

**Higher-quality LoRA (more VRAM/time)**

```json
"training": { "lora": { "rank": 32, "alpha": 64 }, "max_seq_length": 2048 },
"schedule": { "epochs": 3 },
"optimizer": { "learning_rate": 2e-5, "warmup_steps": 100 }
```

Rank 32 adapters load on default vLLM deployments; a model-free NIM deployment needs `--max-lora-rank` ≥ 32 (`post-training-eval.md` § **LoRA rank limit**). Pair with batch rows from **`batch-sizing.md`** (e.g. ≤4B default `micro` 32 / GBS 128, not `micro` 1 / GBS 4).

---

## Distillation (`training_type: "distillation"`)

Use only when the user requests KD/distillation. **`model`** is the **student** entity; **`teacher_model`** is a separate **teacher** entity in the same workspace (unless qualified as `other-ws/name`).

### Teacher model entity

`teacher_model` must be a registered **model entity ref**, same shape as `model`:

| Form | Example |
|------|---------|
| Same workspace | `default/qwen3-8b` |
| Explicit workspace | `default/<teacher-entity>` |

It is **not** a Hugging Face repo id. Register the teacher like the student before submit:

```bash
TEACHER_WEIGHTS=qwen3-8b   # fileset name
TEACHER_ENTITY=qwen3-8b    # entity name
TEACHER_HF=Qwen/Qwen3-8B

nemo files filesets create "$TEACHER_WEIGHTS" --workspace default --purpose model --exist-ok \
  --storage '{"type":"huggingface","repo_id":"'"$TEACHER_HF"'","repo_type":"model","revision":"main"}'

nemo models create "$TEACHER_ENTITY" --workspace default --exist-ok \
  --input-data '{"name":"'"$TEACHER_ENTITY"'","fileset":"default/'"$TEACHER_WEIGHTS"'","custom_fields":{"hf_model_id":"'"$TEACHER_HF"'"}}'
```

Verify: `nemo models get <teacher-entity> --workspace default`. Reuse an existing entity with `nemo models list` when present.

**Compatibility:** Student and teacher must share the **same vocabulary / tokenizer family** (compiler loads both for KD). Mismatched tokenizers fail at runtime. Prefer a larger instruct model as teacher and a smaller base/chat model as student in the same family when possible.

**VRAM:** Set `offload_teacher: true` if the job OOMs loading student + teacher; `teacher_precision: "bf16"` is the default.

### Job JSON

```json
{
  "model": "default/<student-entity>",
  "dataset": { "training": "default/<dataset-fileset>" },
  "training": {
    "training_type": "distillation",
    "finetuning_type": "lora",
    "teacher_model": "default/<teacher-entity>",
    "distillation_ratio": 0.5,
    "distillation_temperature": 1.0,
    "teacher_precision": "bf16",
    "offload_teacher": false,
    "max_seq_length": 2048
  },
  "schedule": { "epochs": 1 },
  "batch": { "global_batch_size": 64, "micro_batch_size": 16 },
  "optimizer": { "learning_rate": 8e-5 },
  "parallelism": { "num_nodes": 1, "num_gpus_per_node": 1, "tensor_parallel_size": 1 },
  "output": { "name": "<output-name>" }
}
```

(`batch` / `parallelism` example uses an 8B-scale row from **`batch-sizing.md`**; adjust for student size.)

| Field | Meaning |
|-------|---------|
| `distillation_ratio` | Blend of KD vs CE loss (`0` = CE only, `1` = KD only) |
| `distillation_temperature` | Softmax temperature for teacher logits |
| `offload_teacher` | CPU-offload frozen teacher weights to save GPU memory |

