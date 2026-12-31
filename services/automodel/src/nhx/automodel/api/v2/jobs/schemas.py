# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""API schemas for customization job endpoints."""

from typing import Annotated, Any, Dict, Literal, Optional, Self, Union

from nemo_helix_plugin.deployment import DeploymentParams
from nemo_helix_plugin.integrations import IntegrationsSpec
from nhx.automodel.entities.validators import (
    require_bf16_for_param_remainders,
    require_fused_adam,
    require_fused_linear_cross_entropy_compatible,
    validate_fileset_uri,
)
from nhx.automodel.entities.values import (
    CheckpointSelection,
    FinetuningType,
    FusedAdamOptions,
    OutputNameType,
    Precision,
    TrainingType,
)
from nhx.common.entities.constants import (
    MAX_LENGTH_255,
    REGEX_WORD_CHARACTER_DOT_DASH,
)
from nhx.customization_common.training.reporting import ProgressReportingConfig
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    model_validator,
)

# Important!!! Do not import Pydantic models from this file into tasks.
# Instead, duplicate models from this file into corresponding task module schemas.py.


class ValidationError(ValueError):
    """Raised when job input validation fails."""

    pass


def _check_deepep_layout(dispatcher: str | None, expert_parallel_size: int, num_gpus_per_node: int) -> None:
    """Reject a DeepEP expert group that spans partial nodes.

    DeepEP treats every 8 consecutive ranks as one NVLink domain, so an expert group larger
    than one node works only on full 8-GPU nodes, in multiples of 8.
    """
    if dispatcher != "deepep" or expert_parallel_size <= num_gpus_per_node:
        return
    if num_gpus_per_node == 8 and expert_parallel_size % 8 == 0:
        return
    raise ValidationError(
        f"dispatcher 'deepep' cannot split an expert group across nodes with {num_gpus_per_node} GPUs per node "
        f"(expert_parallel_size={expert_parallel_size}). DeepEP treats every 8 consecutive ranks as one NVLink "
        "domain, so across nodes it needs num_gpus_per_node=8 and expert_parallel_size a multiple of 8. Keep "
        "expert_parallel_size within one node, use full 8-GPU nodes, or use dispatcher 'hybridep', which detects "
        "the NVLink domain size."
    )


# ============================================================
# Sub-Configurations
# ============================================================


class QuantizationParams(BaseModel):
    """Base model quantization for memory-efficient PEFT training.

    Supports two scenarios:
    - Full-precision base model: quantized on-the-fly at load time
    - Pre-quantized base model: loaded directly at the specified precision

    In both cases, base model weights are frozen and only the PEFT adapter
    parameters are trained in full precision.
    """

    precision: Literal["4bit", "8bit"] = Field(
        default="4bit",
        description="Quantization precision. '4bit' (NF4) for maximum memory savings, "
        "'8bit' (LLM.int8) for a balance of quality and memory.",
    )


class _PEFTParams(BaseModel):
    """Base configuration shared by all PEFT methods."""

    # Quantization only makes sense with PEFT (quantized base weights are frozen, so you need trainable
    # adapter parameters), which is why it lives here rather than on _TrainingBase.
    quantization: Optional[QuantizationParams] = Field(
        default=None,
        description="Enable quantized training to reduce GPU memory. "
        "If the base model is full-precision, it will be quantized at load time. "
        "If the base model is already pre-quantized, this configures the expected precision. "
        "The trained adapter remains full-precision.",
    )


class LoRAParams(_PEFTParams):
    """LoRA adapter configuration."""

    type: Literal["lora"] = "lora"

    rank: int = Field(
        default=8,
        ge=1,
        le=256,
        description="LoRA rank (low-rank dimension). Higher values increase capacity but use more memory.",
    )
    alpha: int = Field(
        default=32,
        ge=1,
        description="LoRA alpha scaling factor. Common practice: alpha = 2-4x rank.",
    )
    dropout: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="LoRA dropout probability for regularization.",
    )
    target_modules: Optional[list[str]] = Field(
        default=None,
        description="Module name patterns to apply LoRA to (e.g., ['*.q_proj', '*.v_proj']). "
        "If not set, applies to all '*proj' linear layers.",
    )
    exclude_modules: Optional[list[str]] = Field(
        default=None,
        description="Module name patterns to exclude from LoRA (e.g., ['*.out_proj']).",
    )
    use_triton: bool = Field(
        default=True,
        description="Use the optimized Triton LoRA kernel.",
    )
    merge: bool = Field(
        default=False,
        description="Merge LoRA weights into base model after training. "
        "Produces a full-weight checkpoint instead of an adapter.",
    )
    use_memory_efficient_lora: Optional[bool] = Field(
        default=None,
        description="Use Automodel's lower-memory LoRA path. Recommended for large MoE checkpoints. Omit to use Automodel's default, which is on.",
    )
    use_dora: bool = Field(
        default=False,
        description="Enable DoRA (Weight-Decomposed Low-Rank Adaptation). "
        "Decomposes weight updates into magnitude and direction components. "
        "Can improve quality especially at low ranks, but adds training overhead.",
    )

    @model_validator(mode="after")
    def _module_filters_are_mutually_exclusive(self) -> Self:
        """Automodel's PeftConfig takes one filter or the other, never both."""
        if self.target_modules and self.exclude_modules:
            raise ValueError(
                "target_modules and exclude_modules are mutually exclusive; "
                "name the modules to adapt, or the ones to skip, but not both."
            )
        return self

    @model_validator(mode="after")
    def _validate_unsupported_features(self) -> Self:
        if self.quantization is not None:
            raise ValueError("Quantized LoRA training is not yet supported.")
        if self.use_dora:
            raise ValueError("DoRA is not yet supported.")
        return self


# When a second PEFT method is added (e.g., IA3Config), change this to:
#   PeftMethod = Annotated[Union[LoRAParams, IA3Config], Discriminator("type")]
PeftMethod = LoRAParams


class ExportParams(BaseModel):
    """ONNX export and fileset layout. ``primary`` is the artifact at the root; the other is under ``alternates/``."""

    primary: Literal["onnx", "hf"] = Field(
        default="onnx",
        description="Artifact at the fileset root. Use 'hf' when the NIM loads the PyTorch checkpoint.",
    )
    opset: int = Field(default=17, gt=0, description="ONNX opset version.")
    precision: Literal["fp32", "fp16"] = Field(
        default="fp16",
        description="ONNX graph dtype. Defaults to fp16 to match typical Hugging Face checkpoints.",
    )
    attn_implementation: Literal["eager", "sdpa", "flash_attention_2"] = Field(
        default="eager",
        description="Attention backend for the traced model. The exporter cannot trace SDPA/GQA.",
    )
    dimensions: bool = Field(
        default=False,
        description="Add a Matryoshka 'dimensions' input that truncates and renormalizes embeddings.",
    )


class RetrievalParams(BaseModel):
    """Collator, dataset, and export knobs for ``bi_encoder`` / ``cross_encoder``."""

    train_n_passages: int = Field(default=5, ge=2, description="Passages per query: 1 positive + (n-1) negatives.")
    eval_negative_size: Optional[int] = Field(
        default=None,
        ge=1,
        description="Negatives per query at eval. Defaults to train_n_passages - 1.",
    )
    do_gradient_checkpointing: bool = Field(default=False)
    do_distributed_inbatch_negative: bool = Field(
        default=False,
        description=(
            "Score each query against every passage in the global batch instead of only its own "
            "train_n_passages. Widens the negative pool to num_gpus * micro_batch_size * train_n_passages "
            "at the cost of an all-gather per step. Ignored for cross_encoder."
        ),
    )
    pooling: Optional[Literal["avg", "cls", "last"]] = Field(
        default=None,
        description=(
            "How a bi_encoder turns its token vectors into one embedding: 'avg' (mean of all tokens), "
            "'cls' (first token), or 'last' (last token). Omit to keep the pooling the base checkpoint was "
            "pretrained with: its Sentence Transformers files, else its config's 'pooling', else 'avg'. "
            "Ignored for cross_encoder."
        ),
    )
    normalize: Optional[bool] = Field(
        default=None,
        description=(
            "Scale bi_encoder embeddings to unit length, so a dot product equals cosine similarity. Omit to keep "
            "the base checkpoint's choice: normalize unless its Sentence Transformers files leave out Normalize. "
            "Ignored for cross_encoder."
        ),
    )
    query_max_length: int = Field(default=512, ge=1)
    passage_max_length: int = Field(default=512, ge=1)
    query_prefix: str = Field(
        default="query: ",
        description="Literal prefix prepended to each query. Empty string disables prefixing.",
    )
    passage_prefix: str = Field(
        default="passage: ",
        description="Literal prefix prepended to each passage. Empty string disables prefixing.",
    )
    temperature: Optional[float] = Field(
        default=None,
        gt=0.0,
        description=(
            "Softmax temperature of the training loss: contrastive for bi_encoder, listwise for cross_encoder. "
            "Omit for 0.02 (bi_encoder) or 1.0 (cross_encoder). A Qwen3 causal reranker scores with raw yes/no "
            "logits, so this is its only temperature setting."
        ),
    )
    export: Optional[ExportParams] = Field(
        default=None,
        description="Output artifact layout and ONNX export settings. Defaults are applied when omitted.",
    )


# (batch_size, micro_batch_size) defaults per retrieval recipe.
RETRIEVAL_BATCH_DEFAULTS: dict[str, tuple[int, int]] = {
    "bi_encoder": (256, 8),
    "cross_encoder": (128, 8),
}


class ParallelismParams(BaseModel):
    """Distributed training parallelism configuration.

    Most users only need num_gpus_per_node. Advanced users can configure
    tensor/pipeline/context/expert parallelism for large models.
    """

    num_gpus_per_node: int = Field(default=1, gt=0, description="Number of gpus per node.")
    num_nodes: int = Field(default=1, gt=0, description="Number of nodes.")
    tensor_parallel_size: int = Field(default=1, gt=0, description="Tensor parallel size.")
    pipeline_parallel_size: int = Field(default=1, gt=0, description="Pipeline parallel size.")
    context_parallel_size: int = Field(default=1, gt=0, description="Context parallel size.")
    expert_parallel_size: Optional[int] = Field(default=None, gt=0, description="Expert parallel size (MoE models).")
    sequence_parallel: bool = Field(default=False, description="Enable sequence parallelism.")
    pipeline: Optional["PipelineParams"] = Field(
        default=None, description="Pipeline schedule settings. Read only when pipeline_parallel_size > 1."
    )


# ============================================================
# Training Method Discriminated Union
# ============================================================


class BackendParams(BaseModel):
    """Which implementation Automodel uses for each model component.

    Fields other than ``rope_fusion`` default to ``None`` meaning "leave it to Automodel", whose
    own defaults depend on what the training node provides; only explicitly set values are forwarded.
    """

    attn: Optional[Literal["te", "sdpa", "flex", "eager", "tilelang"]] = Field(
        default=None, description="Attention kernel."
    )
    linear: Optional[Literal["torch", "te", "quack"]] = Field(default=None, description="Linear-layer kernel.")
    rms_norm: Optional[Literal["torch", "torch_fp32", "te", "quack"]] = Field(
        default=None, description="RMSNorm kernel."
    )
    rope: Optional[Literal["torch", "quack"]] = Field(default=None, description="Rotary embedding kernel.")
    rope_fusion: Optional[bool] = Field(
        default=False,
        description="Fuse rotary embedding into attention. Automodel v0.7.0 turns this off for every model, "
        "so true has no effect.",
    )
    experts: Optional[Literal["torch", "te", "gmm", "torch_mm", "torch_mm_mxfp8"]] = Field(
        default=None, description="MoE expert compute kernel."
    )
    dispatcher: Optional[Literal["torch", "deepep", "hybridep"]] = Field(
        default=None,
        description="MoE token routing between expert-parallel ranks. 'deepep' and 'hybridep' need "
        "Hopper or Blackwell GPUs. With expert_parallel_size larger than num_gpus_per_node, 'deepep' needs "
        "8 GPUs per node; use 'hybridep' for partial nodes.",
    )
    fake_balanced_gate: Optional[bool] = Field(default=None, description="Route tokens evenly; benchmarking aid.")
    enable_hf_state_dict_adapter: Optional[bool] = Field(
        default=None, description="Save and load checkpoints in HuggingFace layout."
    )
    enable_fsdp_optimizations: Optional[bool] = Field(
        default=None, description="Enable Automodel's additional FSDP2 sharding optimizations."
    )


class ModuleSelectorParams(BaseModel):
    """One module, and everything under it, picked by exact path or by glob."""

    # Mirrors ``_exactly_one`` into the OpenAPI schema.
    model_config = ConfigDict(json_schema_extra={"oneOf": [{"required": ["path"]}, {"required": ["glob"]}]})

    path: Optional[str] = Field(
        default=None, min_length=1, description="Exact module path, e.g. 'model.multi_modal_projector'."
    )
    glob: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Case-sensitive shell-style pattern over module paths; '*' also crosses '.', e.g. '*.embed_tokens'.",
    )

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.path is None) == (self.glob is None):
            raise ValueError("A module selector takes exactly one of 'path' or 'glob'.")
        return self


class PipelineParams(BaseModel):
    """How work is scheduled across pipeline stages. Read only when pipeline_parallel_size > 1."""

    pp_schedule: Optional[str] = Field(default=None, description="Pipeline schedule name, e.g. 'interleaved1f1b'.")
    pp_microbatch_size: Optional[int] = Field(default=None, gt=0, description="Micro-batch size per stage.")
    round_virtual_stages_to_pp_multiple: Optional[Literal["up", "down"]] = Field(
        default=None, description="Round virtual stages to a multiple of the pipeline size."
    )
    scale_grads_in_schedule: Optional[bool] = Field(default=None, description="Scale gradients inside the schedule.")
    patch_inner_model: Optional[bool] = Field(default=None, description="Patch the inner transformer module.")
    patch_causal_lm_model: Optional[bool] = Field(default=None, description="Patch the causal-LM wrapper.")


class MTPParams(BaseModel):
    """Multi-Token Prediction overrides for checkpoints trained with MTP heads.

    Automodel builds MTP from the checkpoint's own config; each field here overrides one
    setting, and only the fields that are set reach the model. Support differs per model.
    """

    num_nextn_predict_layers: Optional[int] = Field(
        default=None, gt=0, description="How many tokens ahead to predict. Omit to keep the checkpoint's own value."
    )
    use_repeated_layer: Optional[bool] = Field(
        default=None,
        description=(
            "Share one weight-tied layer across the prediction depths. Only some Automodel models accept it "
            "(Nemotron-H in r0.7.0); omit it for others."
        ),
    )
    loss_scaling_factor: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Weight of the MTP loss term relative to the main loss. Omit to keep the model's default (0.1).",
    )


class _TrainingBase(BaseModel):
    """Common training configuration shared by all methods.

    Flat hyperparameters match the ML practitioner mental model
    (like HuggingFace TrainingArguments / TRL SFTConfig).
    Only parallelism is grouped — it's enterprise infrastructure.
    """

    recipe: Literal["auto", "sft", "bi_encoder", "cross_encoder"] = Field(
        default="auto",
        description="Training recipe; explicit encoder recipes may wrap a causal-LM checkpoint.",
    )

    # --- PEFT (orthogonal to training method) ---
    peft: Optional[PeftMethod] = Field(
        default=None,
        description="PEFT adapter configuration. If set, trains a parameter-efficient adapter. "
        "If omitted, performs full-weight fine-tuning.",
    )

    # --- Optimizer ---
    learning_rate: float = Field(
        default=1e-4,
        description="Peak learning rate. Optimal value will depend on training type and PEFT. "
        "For SFT without LoRA, start with 5e-5. If using LoRA start with 1e-4.  Lowering the value "
        "can enable for slower, more precise training; Raising the value speeds up learning.",
    )
    min_learning_rate: Optional[float] = Field(
        default=None,
        description="Minimum learning rate for cosine decay. Optional; used with learning rate schedules.",
    )
    weight_decay: float = Field(
        default=0.01,
        description="Weight decay coefficient. Helps prevent overfitting.",
    )
    adam_beta1: float = Field(
        default=0.9,
        description="Adam beta1 parameter. Adjust for optimizer tuning.",
    )
    adam_beta2: float = Field(
        default=0.999,
        description="Adam beta2 parameter. Adjust for optimizer tuning.",
    )
    adam_eps: float = Field(
        default=1e-8,
        gt=0.0,
        description="Adam/AdamW epsilon for numerical stability.",
    )
    warmup_steps: int = Field(
        default=0,
        ge=0,
        description="Linear warmup steps. Recommended: 10% of total training steps for stable training.",
    )
    optimizer: Literal["auto", "Adam", "AdamW", "FusedAdam"] = Field(
        default="auto",
        description=(
            "Optimizer algorithm. 'auto' selects Transformer Engine FusedAdam for retrieval recipes "
            "and torch Adam for SFT."
        ),
    )
    fused_adam: Optional[FusedAdamOptions] = Field(
        default=None,
        description=(
            "FusedAdam options, such as fp32 master weights for bf16 full-weight training. "
            "Requires optimizer 'FusedAdam'."
        ),
    )
    lr_decay_style: Literal["cosine", "linear", "constant"] = Field(
        default="cosine", description="Learning-rate decay schedule."
    )

    # --- Schedule ---
    epochs: int = Field(
        default=1,
        gt=0,
        description="Number of complete passes through the dataset. The ideal number of epochs depends "
        "on the training method, the number of training samples, and size of the model. Start with 3 for "
        "a reasonable value. Monitor the validation and training loss curves. If both are still "
        "decreasing, you can increase this number.",
    )
    max_steps: Optional[int] = Field(
        default=None,
        gt=0,
        description="Max training steps. Overrides epochs if set.",
    )
    val_check_interval: Optional[float] = Field(
        default=None,
        description="Validation interval. Float <= 1.0 is fraction of epoch; > 1.0 is step count.",
    )
    validation_split: Optional[float] = Field(
        default=0.1,
        gt=0,
        lt=1,
        description="Validation split to use when a validation dataset is not provided.",
    )
    checkpoint_selection: CheckpointSelection = Field(
        default=CheckpointSelection.BEST,
        description=(
            "Checkpoint(s) to publish: 'best' selects the lowest validation loss, "
            "'last' preserves the end of training, and 'both' publishes best at the root "
            "with last under alternates/last."
        ),
    )
    # `log_every_n_steps` used to sit here, described as "Logging frequency in steps.
    # Controls how often training metrics are logged." It controlled nothing: no
    # code read it, it never reached the recipe config, and it was absent from the
    # submitter-facing plugin schema and from every generated spec, so no request
    # could set it in the first place. `progress_reporting` below is the knob it
    # was reaching for. Removing it is invisible -- this model ignores extras, so a
    # stored spec that still carries the key parses exactly as it did before.
    progress_reporting: ProgressReportingConfig = Field(default_factory=ProgressReportingConfig)

    # --- Batch ---
    batch_size: int = Field(
        default=32,
        gt=0,
        description="Global batch size across all GPUs. Higher = faster but more memory. If OOM, reduce this first.",
    )
    micro_batch_size: int = Field(
        default=1,
        gt=0,
        description="Per-GPU micro batch size. Keep small (1-2) for large models to avoid OOM.",
    )
    sequence_packing: bool = Field(
        default=False,
        description="Enable sequence packing for efficiency. Can improve training speed.",
    )
    sequence_packing_max_samples: int = Field(
        default=1000,
        gt=0,
        description="Samples analyzed to estimate the optimal pack size when sequence packing is enabled.",
    )
    packed_sequence_size: Optional[int] = Field(
        default=None,
        gt=0,
        description="Pin the packed sequence length instead of estimating it. Requires sequence_packing.",
    )
    activation_checkpointing: bool = Field(
        default=False,
        description="Recompute intermediate activations in the backward pass instead of storing them. "
        "Substantially lowers memory use for a modest slowdown.",
    )
    fused_linear_cross_entropy: bool = Field(
        default=False,
        description="Compute the loss from the final hidden states with a fused linear plus cross-entropy kernel, "
        "so the full [tokens, vocab] logits tensor is never materialized. Cuts memory for large vocabularies. "
        "Needs bf16 or fp16 weights and tensor_parallel_size 1. Not supported for distillation or the "
        "bi_encoder and cross_encoder recipes. Under pipeline parallelism, Automodel falls back to the standard "
        "loss for models that cannot return hidden states.",
    )
    mtp: Optional[MTPParams] = Field(
        default=None,
        description="Multi-Token Prediction settings. Omit for checkpoints trained without MTP heads.",
    )
    backend: Optional[BackendParams] = Field(
        default=None,
        description="Low-level kernel selection for the model's components. "
        "Omit to let Automodel choose based on the hardware it lands on.",
    )
    shuffle: bool = Field(
        default=True,
        description="Reshuffle training examples each epoch.",
    )
    mask_generation_prompt: bool = Field(
        default=False,
        description=(
            "Leave out of the loss the tokens the chat template writes before each assistant reply: the role "
            "header and any empty reasoning block such as '<think></think>'. Chat-format (messages) datasets only."
        ),
    )
    freeze_modules: Optional[list[ModuleSelectorParams]] = Field(
        default=None,
        description=(
            "Modules to freeze, each with everything under it. Partial training types only. A selector that "
            "matches no module fails the job."
        ),
    )
    unfreeze_modules: Optional[list[ModuleSelectorParams]] = Field(
        default=None,
        description=(
            "Modules to make trainable, each with everything under it. Wins over freeze_modules and over the "
            "frozen vision tower of vision-language jobs. Partial training types only."
        ),
    )

    # --- Model ---
    max_seq_length: int = Field(
        default=2048,
        gt=0,
        description=(
            "Maximum token sequence length for training. Higher means more memory and longer training. "
            "For a vision-language model, each image's tokens count toward it, so it must exceed the "
            "tokens one image uses plus the text in the row."
        ),
    )
    processor_arguments: Optional[dict[str, Any]] = Field(
        default=None,
        description=(
            "Keyword arguments passed as-is to AutoProcessor.from_pretrained for a vision-language model. "
            "They set how the processor resizes images, and each processor reads different keys: "
            "min_num_patches and max_num_patches for Nemotron Omni, size for Qwen3-VL. "
            "A key the model's processor config does not set is rejected rather than ignored, except "
            "use_fast, which AutoProcessor itself reads. When the model records no processor config keys, "
            "nothing is checked and a key the processor does not read is ignored. "
            "Rejected for text checkpoints."
        ),
    )
    precision: Optional[Precision] = Field(
        default=None,
        description="Model precision for training. Auto-detected if unset.",
    )
    attn_implementation: Literal["sdpa", "flash_attention_2", "eager"] = Field(
        default="sdpa",
        description="Attention backend: 'sdpa' (PyTorch native), 'flash_attention_2', or 'eager'.",
    )
    tokenizer_backend: Optional[Literal["nemo_auto", "nemo_wrapped_auto", "transformers_auto", "tokenizers"]] = Field(
        default=None,
        description=(
            "How Automodel loads the tokenizer. Omitted, bi_encoder and cross_encoder use 'nemo_wrapped_auto' (the "
            "checkpoint's Hugging Face tokenizer) and every other recipe uses Automodel's default, 'nemo_auto'. "
            "Not supported for vision-language models."
        ),
    )
    seed: Optional[int] = Field(
        default=None,
        description="Random seed for reproducibility. Optional.",
    )
    retrieval: Optional[RetrievalParams] = Field(
        default=None,
        description="Retrieval dataset, collator, and export knobs. Used when recipe is bi_encoder or cross_encoder.",
    )

    # --- Enterprise Infrastucture ---
    parallelism: ParallelismParams = Field(default_factory=ParallelismParams)
    execution_profile: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Execution profile for the GPU training step. Maps to an operator-configured profile "
        "(e.g., 'a100', 'high_priority'). If omitted, uses the service-level default.",
    )

    model_config = {"protected_namespaces": (), "populate_by_name": True}

    def with_resolved_recipe(self, recipe: str) -> Self:
        """Return this training config with its resolved recipe defaults."""
        if recipe == "bi_encoder":
            lr, warmup = 1e-5, 5
            batch, micro_batch = RETRIEVAL_BATCH_DEFAULTS["bi_encoder"]
        elif recipe == "cross_encoder":
            lr, warmup = 3e-6, 100
            batch, micro_batch = RETRIEVAL_BATCH_DEFAULTS["cross_encoder"]
        else:
            return self.model_copy(update={"recipe": recipe})
        if TrainingType(getattr(self, "type", TrainingType.SFT)).is_distillation:
            raise ValueError("Knowledge distillation only supports the sft recipe.")
        if self.unfreeze_modules and self.finetuning_type != FinetuningType.ALL_WEIGHTS:
            raise ValueError(f"unfreeze_modules with LoRA is not supported for the {recipe} recipe.")
        updates: dict[str, object] = {"recipe": recipe}
        if "batch_size" not in self.model_fields_set:
            updates["batch_size"] = batch
        if "micro_batch_size" not in self.model_fields_set:
            updates["micro_batch_size"] = micro_batch
        if "learning_rate" not in self.model_fields_set:
            updates["learning_rate"] = lr
        if "warmup_steps" not in self.model_fields_set:
            updates["warmup_steps"] = warmup
        return self.model_copy(update=updates)

    @model_validator(mode="after")
    def _fused_adam_options_need_fused_adam(self) -> Self:
        require_fused_adam(self.optimizer, self.fused_adam)
        require_bf16_for_param_remainders(self.precision, self.fused_adam)
        return self

    @model_validator(mode="after")
    def _fused_linear_cross_entropy_is_supported(self) -> Self:
        if self.fused_linear_cross_entropy:
            require_fused_linear_cross_entropy_compatible(
                is_distillation=TrainingType(getattr(self, "type", TrainingType.SFT)).is_distillation,
                recipe=self.recipe,
                precision=self.precision,
                tensor_parallel_size=self.parallelism.tensor_parallel_size,
            )
        return self

    @model_validator(mode="after")
    def _explicit_pack_size_needs_packing(self) -> Self:
        # Automodel reads packed_sequence_size only when packing is on, so a size set
        # against packing=false is silently ignored -- and the run is slower than asked for.
        if self.packed_sequence_size is not None and not self.sequence_packing:
            raise ValueError("packed_sequence_size requires sequence_packing=true.")
        return self

    @model_validator(mode="after")
    def _selectors_need_partial_type(self) -> Self:
        training_type = TrainingType(getattr(self, "type", TrainingType.SFT))
        has_selectors = bool(self.freeze_modules or self.unfreeze_modules)
        if training_type.is_partial and not has_selectors:
            raise ValueError(f"training type {training_type.value} needs freeze_modules or unfreeze_modules")
        if has_selectors and not training_type.is_partial:
            raise ValueError(
                "freeze_modules and unfreeze_modules need training type partial_sft or partial_distillation, "
                f"not {training_type.value}"
            )
        if self.unfreeze_modules and self.finetuning_type == FinetuningType.LORA:
            raise ValueError(
                "unfreeze_modules with LoRA needs a merged adapter (peft.merge): an unmerged adapter has nowhere "
                "to keep the other trained weights"
            )
        return self

    @property
    def finetuning_type(self) -> FinetuningType:
        """Derived from peft config: presence → adapter type, absence → full-weight."""
        if self.peft is None:
            return FinetuningType.ALL_WEIGHTS
        if isinstance(self.peft, LoRAParams):
            return FinetuningType.LORA_MERGED if self.peft.merge else FinetuningType.LORA
        raise ValueError(f"Unknown PEFT type: {type(self.peft).__name__}")


class SFTTraining(_TrainingBase):
    """Supervised Fine-Tuning. ``partial_sft`` trains only the modules the selectors leave trainable."""

    type: Literal["sft", "partial_sft"] = "sft"


class DistillationTraining(_TrainingBase):
    """Knowledge Distillation with a teacher model.

    Customizer's differentiator — not available in Unsloth.
    Trains the student model to match the teacher's output distribution.
    """

    type: Literal["distillation", "partial_distillation"] = "distillation"
    teacher_model: str = Field(
        description="Teacher model URN (e.g., 'workspace/model-name'). "
        "Must have the same vocabulary as the student model.",
    )
    teacher_precision: Literal["bf16", "fp16", "fp32"] = Field(
        default="bf16",
        description="Precision for loading the frozen teacher model. "
        "Lower precision reduces memory but may affect logit quality.",
    )
    distillation_ratio: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Balance between CE loss and KD loss. 0.0 = CE only, 1.0 = KD only.",
    )
    distillation_temperature: float = Field(
        default=1.0,
        gt=0.0,
        description="Softmax temperature for KD. Higher = softer probability distributions.",
    )


class DPOTraining(_TrainingBase):
    """Direct Preference Optimization."""

    type: Literal["dpo"] = "dpo"
    ref_policy_kl_penalty: float = Field(
        default=0.05, ge=0.0, description="KL penalty coefficient (beta in DPO paper)."
    )
    preference_average_log_probs: bool = Field(
        default=False, description="Average log probabilities for preference loss calculation."
    )
    sft_average_log_probs: bool = Field(
        default=False, description="Average log probabilities for SFT regularization loss."
    )
    preference_loss_weight: float = Field(default=1.0, ge=0.0, description="Weight for the preference (DPO) loss term.")
    sft_loss_weight: float = Field(
        default=0.0, ge=0.0, description="Weight for SFT regularization loss (0 = disabled)."
    )
    max_grad_norm: float = Field(default=1.0, ge=0.0, description="Maximum gradient norm for clipping.")

    @model_validator(mode="after")
    def _peft_not_yet_supported(self) -> Self:
        if self.peft is not None:
            raise ValueError(
                "PEFT is not yet supported with DPO training. Use full-weight training by omitting the 'peft' field."
            )
        return self


AnyTraining = Union[SFTTraining, DistillationTraining, DPOTraining]
TrainingMethod = Annotated[AnyTraining, Discriminator("type")]


# ============================================================
# Output
# ============================================================


class _OutputBase(BaseModel):
    """Shared fields for output artifact request and response."""

    name: str = Field(
        pattern=REGEX_WORD_CHARACTER_DOT_DASH,
        max_length=MAX_LENGTH_255,
        description="Name of the output artifact. Used to identify it during deployment and inference.",
        examples=["my-finetuned-llama", "llama-3-8b-lora-v2"],
    )


class OutputRequest(_OutputBase):
    """Output artifact configuration provided by the user."""


class OutputResponse(_OutputBase):
    """Resolved output artifact details returned by the server."""

    type: OutputNameType = Field(
        description="Output artifact type. Either `model` (full fine-tuned weights) or `adapter` (LoRA adapter weights).",
        examples=["model", "adapter"],
    )
    fileset: str = Field(
        pattern=REGEX_WORD_CHARACTER_DOT_DASH,
        max_length=MAX_LENGTH_255,
        description="FileSet name where output artifacts are stored.",
        examples=["my-model-a1b2c3d4e5f6"],
    )


# ============================================================
# Job Schemas
# ============================================================


class _CustomizationJobBase(BaseModel):
    """Base schema with common fields for customization jobs."""

    model: str = Field(description="Model reference (e.g., 'workspace/model-name').")
    dataset: Annotated[str, AfterValidator(validate_fileset_uri)] = Field(
        description="Training dataset fileset as 'workspace/name' or 'name' (resolved in the job path workspace)."
    )
    training: TrainingMethod = Field(description="Training method and hyperparameters.")
    integrations: Optional[IntegrationsSpec] = Field(
        default=None,
        description="Third-party integrations (e.g., Weights & Biases, MLflow).",
    )
    deployment_config: Optional[str | DeploymentParams] = Field(
        default=None,
        description="Deployment configuration for auto-deploying the model after training. "
        "Pass a string to reference an existing ModelDeploymentConfig by name "
        "(e.g., 'my-config' or 'workspace/my-config'). "
        "An object provides inline deployment parameters, deployed with vLLM unless engine is 'nim'. "
        "Omit to skip deployment.",
    )
    custom_fields: Dict[str, Any] = Field(default_factory=dict, description="Custom user-defined fields.")

    model_config = ConfigDict(protected_namespaces=(), regex_engine="python-re")


class CustomizationJobInput(_CustomizationJobBase):
    """Input schema for creating customization jobs."""

    output: Optional[OutputRequest] = Field(
        default=None,
        description="Output artifact configuration. If omitted, name is auto-generated as "
        "`{model}-{dataset}-<random-hex>`. The output type (model vs adapter) is always "
        "inferred from the training configuration.",
        examples=[{"name": "my-finetuned-llama"}],
    )

    @model_validator(mode="before")
    @classmethod
    def reject_legacy_fields(cls, data: object) -> object:
        if isinstance(data, dict) and "output_model" in data:
            raise ValueError("spec.output_model was removed. Use spec.output instead.")
        return data

    @model_validator(mode="after")
    def _reject_lora_without_lora_enabled(self) -> Self:
        peft = self.training.peft
        dc = self.deployment_config
        if isinstance(peft, LoRAParams) and not peft.merge and isinstance(dc, DeploymentParams) and not dc.lora_enabled:
            raise ValueError(
                "deployment_config.lora_enabled must be true (or omitted) when training a LoRA adapter. "
                "Setting lora_enabled=false would deploy the base model without LoRA support, "
                "making the trained adapter unservable."
            )
        return self


class CustomizationJobOutput(_CustomizationJobBase):
    """Customization job details returned by the server."""

    output: OutputResponse = Field(
        description="Output artifact created by this job.",
        examples=[
            {"name": "my-finetuned-llama", "type": "model", "fileset": "my-finetuned-llama"},
            {"name": "llama-3-8b-lora-v2", "type": "adapter", "fileset": "llama-3-8b-lora-v2-a1b2c3d4e5f6"},
        ],
    )

    def validate_for_training(self) -> None:
        """Validate this job input for training execution.

        Call this after any enrichment has been applied.

        Raises:
            ValidationError: If validation fails.
        """
        training = self.training
        p = training.parallelism
        num_nodes = p.num_nodes
        num_gpus_per_node = p.num_gpus_per_node
        tp = p.tensor_parallel_size
        pp = p.pipeline_parallel_size
        cp = p.context_parallel_size
        ep = p.expert_parallel_size

        total_gpus = num_gpus_per_node * num_nodes
        model_parallel_size = tp * pp * cp
        if total_gpus % model_parallel_size != 0:
            raise ValidationError(
                f"Total GPUs ({total_gpus}) must be divisible by "
                f"tensor_parallel_size ({tp}) * "
                f"pipeline_parallel_size ({pp}) * "
                f"context_parallel_size ({cp}) = {model_parallel_size}"
            )

        derived_dp = total_gpus // model_parallel_size

        # Note: Expert model parallelism (EP) is NOT a dimension that divides world_size like TP/PP.
        # Instead, EP operates orthogonally, therefore we validate it separately.
        # It distributes experts across the dp × cp dimension.
        # FSDP2 requires: (dp_size × cp_size) % ep_size == 0
        if ep is not None:
            dp_cp = derived_dp * cp
            if dp_cp % ep != 0:
                raise ValidationError(
                    f"(data_parallel_size * context_parallel_size) ({derived_dp} * {cp} = {dp_cp}) "
                    f"must be divisible by expert_parallel_size ({ep})"
                )
            # MoE models on multi-GPU don't support tensor parallelism
            # in Automodel's MoE parallelizer. See: nemo_automodel/components/moe/parallelizer.py
            if ep > 1 and tp > 1 and total_gpus > 1:
                raise ValidationError(
                    f"Tensor parallelism (tensor_parallel_size={tp}) is not supported for MoE models. "
                    f"When expert_parallel_size > 1 ({ep}), tensor_parallel_size must be 1."
                )
            _check_deepep_layout(training.backend.dispatcher if training.backend else None, ep, num_gpus_per_node)

        gb = training.batch_size
        mb = training.micro_batch_size
        divisor = mb * derived_dp
        if gb % divisor != 0:
            raise ValidationError(
                f"batch_size ({gb}) must be divisible by "
                f"micro_batch_size ({mb}) * data_parallel_size ({derived_dp}) = {divisor}. "
                f"Consider adjusting batch_size to {divisor * max(1, gb // divisor)} or {divisor * (gb // divisor + 1)}."
            )
