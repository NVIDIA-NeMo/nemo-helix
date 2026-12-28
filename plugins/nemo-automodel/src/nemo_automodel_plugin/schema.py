# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Automodel job input/output schemas (simplified JSON v1)."""

from typing import Any, Literal, Self

from nemo_helix_plugin.deployment import (
    DEPLOYMENT_CONFIG_DESCRIPTION,
    DeploymentParams,
    ToolCallParams,
    reject_lora_without_lora_enabled,
)
from nemo_helix_plugin.integrations import IntegrationsSpec
from nhx.automodel.entities.validators import (
    require_bf16_for_param_remainders,
    require_fused_adam,
    require_fused_linear_cross_entropy_compatible,
)
from nhx.automodel.entities.values import FusedAdamOptions, TrainingType
from nhx.customization_common.schema import (
    LearningRateDefault,
    NamespacedModel,
    learning_rate_defaults_schema_extra,
    match_learning_rate_default,
)
from nhx.customization_common.training.reporting import ProgressReportingConfig
from pydantic import ConfigDict, Field, model_validator

__all__ = [
    "AutomodelJobInput",
    "AutomodelJobOutput",
    "BackendSpec",
    "BatchSpec",
    "DatasetSpec",
    "DeploymentParams",
    "ExportSpec",
    "LoRAParams",
    "MTPSpec",
    "ModuleSelector",
    "OptimizerSpec",
    "OutputRequest",
    "OutputResponse",
    "ParallelismSpec",
    "PipelineSpec",
    "RetrievalSpec",
    "ScheduleSpec",
    "ToolCallParams",
    "TrainingSpec",
    "ValidationError",
]


class ValidationError(ValueError):
    """Raised when automodel job input validation fails."""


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


class AutomodelSchema(NamespacedModel):
    """Backend base: every Automodel-owned model emits an ``Automodel``-prefixed
    OpenAPI schema name (``TrainingSpec`` -> ``AutomodelTrainingSpec``), so it
    can't collide with another backend's same-named model in the merged
    ``/apis/customization`` spec. ``extra='forbid'`` is inherited from the base."""

    __schema_namespace__ = "Automodel"


class LoRAParams(AutomodelSchema):
    rank: int = Field(default=16, gt=0)
    alpha: int = Field(default=32, gt=0)
    dropout: float = Field(default=0.0, ge=0.0, le=1.0, description="LoRA dropout probability for regularization.")
    merge: bool = False
    target_modules: list[str] | None = None
    exclude_modules: list[str] | None = Field(
        default=None, description="Module name patterns to exclude from LoRA (e.g. ['*.out_proj'])."
    )
    use_triton: bool = Field(default=True, description="Use the optimized Triton LoRA kernel.")
    use_memory_efficient_lora: bool | None = Field(
        default=None,
        description="Use Automodel's lower-memory LoRA path. Recommended for large MoE checkpoints. Omit to use Automodel's default, which is on.",
    )

    @model_validator(mode="after")
    def _module_filters_are_mutually_exclusive(self) -> Self:
        """Automodel's PeftConfig takes one filter or the other, never both.

        It raises "target_modules and exclude_modules are mutually exclusive" inside the
        training container, which is an expensive place to learn the job spec named both.
        """
        if self.target_modules and self.exclude_modules:
            raise ValueError(
                "lora.target_modules and lora.exclude_modules are mutually exclusive; "
                "name the modules to adapt, or the ones to skip, but not both."
            )
        return self


class ModuleSelector(AutomodelSchema):
    """One module, and everything under it, picked by exact path or by glob."""

    # Mirrors ``_exactly_one`` into the OpenAPI schema.
    model_config = ConfigDict(json_schema_extra={"oneOf": [{"required": ["path"]}, {"required": ["glob"]}]})

    path: str | None = Field(
        default=None, min_length=1, description="Exact module path, e.g. 'model.multi_modal_projector'."
    )
    glob: str | None = Field(
        default=None,
        min_length=1,
        description="Case-sensitive shell-style pattern over module paths; '*' also crosses '.', e.g. '*.embed_tokens'.",
    )

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.path is None) == (self.glob is None):
            raise ValueError("A module selector takes exactly one of 'path' or 'glob'.")
        return self


class DatasetSpec(AutomodelSchema):
    training: str = Field(
        description=(
            "Dataset fileset as 'name', 'workspace/name', or either form with a '#path/' directory. "
            "Holds the training files and, optionally, the validation files, told apart by name "
            "(train.jsonl, validation.jsonl). Without validation files, schedule.validation_split "
            "of the training rows is held out for validation."
        )
    )
    prompt_template: str | None = None
    shuffle: bool = Field(
        default=True,
        description="Reshuffle training examples each epoch. Disable only for a deliberate curriculum order.",
    )


class ExportSpec(AutomodelSchema):
    """ONNX export and fileset layout. ``primary`` is the artifact at the root; the other is under ``alternates/``."""

    primary: Literal["onnx", "hf"] = Field(
        default="onnx", description="Artifact at the fileset root. Use 'hf' when the NIM loads PyTorch weights."
    )
    opset: int = Field(default=17, gt=0)
    precision: Literal["fp32", "fp16"] = Field(
        default="fp16",
        description="ONNX graph dtype. Defaults to fp16 to match typical Hugging Face checkpoints.",
    )
    attn_implementation: Literal["eager", "sdpa", "flash_attention_2"] = Field(
        default="eager", description="Attention backend for tracing. The exporter cannot trace SDPA/GQA."
    )
    dimensions: bool = Field(
        default=False, description="Add a Matryoshka 'dimensions' input that truncates and renormalizes embeddings."
    )


# Removed so the ONNX graph can't pool differently from how the model trained; retrieval.pooling sets both.
_REMOVED_EXPORT_FIELDS = ("pooling", "normalize")

# Accepted once, but never built into the training image.
_REMOVED_DISPATCHERS = ("uccl_ep",)


def _removed_export_fields(data: object) -> list[str]:
    """The removed ``training.retrieval.export`` fields present in a raw job spec."""
    training = data.get("training") if isinstance(data, dict) else None
    retrieval = training.get("retrieval") if isinstance(training, dict) else None
    export = retrieval.get("export") if isinstance(retrieval, dict) else None
    return [field for field in _REMOVED_EXPORT_FIELDS if isinstance(export, dict) and field in export]


class RetrievalSpec(AutomodelSchema):
    """Dataset, collator, and export knobs for bi_encoder / cross_encoder recipes."""

    train_n_passages: int = Field(default=5, ge=2)
    eval_negative_size: int | None = Field(default=None, ge=1)
    do_gradient_checkpointing: bool = False
    do_distributed_inbatch_negative: bool = Field(
        default=False,
        description=(
            "Score each query against every passage in the global batch rather than only its own "
            "train_n_passages. Ignored for cross_encoder."
        ),
    )
    pooling: Literal["avg", "cls", "last"] | None = Field(
        default=None,
        description=(
            "How a bi_encoder turns its token vectors into one embedding: 'avg' (mean of all tokens), "
            "'cls' (first token), or 'last' (last token). Omit to keep the pooling the base checkpoint was "
            "pretrained with: its Sentence Transformers files, else its config's 'pooling', else 'avg'. "
            "Ignored for cross_encoder."
        ),
    )
    normalize: bool | None = Field(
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
    temperature: float | None = Field(
        default=None,
        gt=0.0,
        description=(
            "Softmax temperature of the training loss: contrastive for bi_encoder, listwise for cross_encoder. "
            "Omit for 0.02 (bi_encoder) or 1.0 (cross_encoder). A Qwen3 causal reranker scores with raw yes/no "
            "logits, so this is its only temperature setting."
        ),
    )
    export: ExportSpec | None = Field(
        default=None, description="Artifact layout and ONNX export settings. Defaults are applied when omitted."
    )


class MTPSpec(AutomodelSchema):
    """Multi-Token Prediction overrides for checkpoints trained with MTP heads, e.g. Nemotron 3.5 Lightning.

    Automodel builds MTP from the checkpoint's own config; each field here overrides one
    setting, and only the fields that are set reach the model. Support differs per model.
    """

    num_nextn_predict_layers: int | None = Field(
        default=None, gt=0, description="How many tokens ahead to predict. Omit to keep the checkpoint's own value."
    )
    use_repeated_layer: bool | None = Field(
        default=None,
        description=(
            "Share one weight-tied layer across the prediction depths. Only some Automodel models accept it "
            "(Nemotron-H in r0.7.0); omit it for others."
        ),
    )
    loss_scaling_factor: float | None = Field(
        default=None,
        ge=0.0,
        description="Weight of the MTP loss term relative to the main loss. Omit to keep the model's default (0.1).",
    )


class BackendSpec(AutomodelSchema):
    """Which implementation Automodel uses for each model component.

    Every field except ``rope_fusion`` defaults to ``None``, meaning "leave it to Automodel".
    Its own defaults depend on what the training node has available (Transformer Engine,
    DeepEP, CUDA), so only explicitly set values are forwarded.
    """

    attn: Literal["te", "sdpa", "flex", "eager", "tilelang"] | None = Field(
        default=None,
        description="Attention kernel. 'te' uses Transformer Engine (Hopper or newer); "
        "'sdpa' is the portable PyTorch implementation.",
    )
    linear: Literal["torch", "te", "quack"] | None = Field(default=None, description="Linear-layer kernel.")
    rms_norm: Literal["torch", "torch_fp32", "te", "quack"] | None = Field(
        default=None, description="RMSNorm kernel. 'torch_fp32' normalises in fp32 for numerical stability."
    )
    rope: Literal["torch", "quack"] | None = Field(default=None, description="Rotary position embedding kernel.")
    rope_fusion: bool | None = Field(
        default=False,
        description="Fuse the rotary embedding into the attention kernel. Automodel v0.7.0 turns this off for "
        "every model, so true has no effect.",
    )
    experts: Literal["torch", "te", "gmm", "torch_mm", "torch_mm_mxfp8"] | None = Field(
        default=None,
        description="MoE expert compute kernel. 'torch_mm' is the grouped-matmul path used by the large MoE "
        "recipes; 'gmm' is a deprecated alias for it.",
    )
    dispatcher: Literal["torch", "deepep", "hybridep"] | None = Field(
        default=None,
        description="How MoE tokens are routed between expert-parallel ranks. Defaults to 'torch' for "
        "MoE models. 'deepep' and 'hybridep' are the high-throughput paths; the training image ships "
        "both, and they need Hopper or Blackwell GPUs. With expert_parallel_size larger than "
        "num_gpus_per_node, 'deepep' needs 8 GPUs per node; use 'hybridep' for partial nodes.",
    )
    fake_balanced_gate: bool | None = Field(
        default=None,
        description="Route tokens evenly across experts instead of using the trained router. Benchmarking aid.",
    )
    enable_hf_state_dict_adapter: bool | None = Field(
        default=None,
        description="Save and load checkpoints in HuggingFace layout. Needed when the trained model "
        "is consumed by HuggingFace tooling.",
    )
    enable_fsdp_optimizations: bool | None = Field(
        default=None, description="Enable Automodel's additional FSDP2 sharding optimizations."
    )


class PipelineSpec(AutomodelSchema):
    """How work is scheduled across pipeline stages. Read only when pipeline_parallel_size > 1."""

    pp_schedule: str | None = Field(
        default=None,
        description="Pipeline schedule name, e.g. '1f1b', 'interleaved1f1b', 'gpipe'. Defaults to 'interleaved1f1b'.",
    )
    pp_microbatch_size: int | None = Field(
        default=None, gt=0, description="Micro-batch size flowing through each pipeline stage."
    )
    round_virtual_stages_to_pp_multiple: Literal["up", "down"] | None = Field(
        default=None,
        description="Round the number of virtual stages to a multiple of the pipeline size, in the given direction.",
    )
    scale_grads_in_schedule: bool | None = Field(
        default=None, description="Scale gradients inside the schedule rather than afterwards."
    )
    patch_inner_model: bool | None = Field(
        default=None, description="Apply Automodel's pipeline patch to the inner transformer module."
    )
    patch_causal_lm_model: bool | None = Field(
        default=None, description="Apply Automodel's pipeline patch to the causal-LM wrapper."
    )


class TrainingSpec(AutomodelSchema):
    model_config = AutomodelSchema.model_config | {"populate_by_name": True}

    training_type: Literal["sft", "distillation", "partial_sft", "partial_distillation"] = Field(
        default="sft",
        description=(
            "Training algorithm. 'partial_sft' and 'partial_distillation' train like 'sft' and 'distillation', "
            "but only the modules that freeze_modules and unfreeze_modules leave trainable."
        ),
    )
    recipe: Literal["auto", "sft", "bi_encoder", "cross_encoder"] = Field(
        default="auto",
        description=(
            "Training recipe. 'auto' uses the model checkpoint head; explicit encoder recipes can wrap a causal-LM "
            "backbone for retrieval training."
        ),
    )
    finetuning_type: Literal["lora", "all_weights", "lora_merged"] = "lora"
    lora: LoRAParams | None = None
    max_seq_length: int = Field(default=2048, gt=0)
    processor_arguments: dict[str, Any] | None = Field(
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
    precision: Literal["bf16", "fp16", "fp32", "fp8"] | None = Field(
        default=None,
        description="Model precision for training. Auto-detected from the checkpoint when unset.",
    )
    attn_implementation: Literal["sdpa", "flash_attention_2", "eager"] = Field(
        default="sdpa",
        description="Attention backend: 'sdpa' (PyTorch native), 'flash_attention_2', or 'eager'.",
    )
    execution_profile: str | None = Field(default=None, min_length=1)
    teacher_model: str | None = None
    distillation_ratio: float = Field(default=0.5, ge=0.0, le=1.0)
    distillation_temperature: float = Field(default=1.0, gt=0.0)
    teacher_precision: Literal["bf16", "fp16", "fp32"] = "bf16"
    offload_teacher: bool = False
    retrieval: RetrievalSpec | None = Field(
        default=None,
        description="Retrieval dataset, collator, and export knobs. Used when recipe is bi_encoder or cross_encoder.",
    )
    activation_checkpointing: bool = Field(
        default=False,
        description="Recompute intermediate activations in the backward pass instead of storing them. "
        "Substantially lowers memory use for a modest slowdown, and is commonly enabled when training "
        "large MoE models.",
    )
    fused_linear_cross_entropy: bool = Field(
        default=False,
        description="Compute the loss from the final hidden states with a fused linear plus cross-entropy kernel, "
        "so the full [tokens, vocab] logits tensor is never materialized. Cuts memory for large vocabularies. "
        "Needs bf16 or fp16 weights and tensor_parallel_size 1. Not supported for distillation or the "
        "bi_encoder and cross_encoder recipes. Under pipeline parallelism, Automodel falls back to the standard "
        "loss for models that cannot return hidden states.",
    )
    mtp: MTPSpec | None = Field(
        default=None,
        description="Multi-Token Prediction settings. Omit for checkpoints trained without MTP heads.",
    )
    backend: BackendSpec | None = Field(
        default=None,
        description="Low-level kernel selection for the model's components. Omit to let Automodel "
        "choose based on the hardware it lands on.",
    )
    tokenizer_backend: Literal["nemo_auto", "nemo_wrapped_auto", "transformers_auto", "tokenizers"] | None = Field(
        default=None,
        description=(
            "How Automodel loads the tokenizer. Omit unless the default fails or does not match how the model is "
            "served. Omitted, bi_encoder and cross_encoder use 'nemo_wrapped_auto' (the checkpoint's Hugging Face "
            "tokenizer) and every other recipe uses Automodel's own default, 'nemo_auto', which prefers a "
            "model-specific tokenizer such as Mistral's tekken.json when Automodel has one for the model type. "
            "'transformers_auto' is Hugging Face AutoTokenizer without Automodel's wrapper; 'tokenizers' reads "
            "tokenizer.json directly. Not supported for vision-language models, which load a processor."
        ),
    )
    mask_generation_prompt: bool = Field(
        default=False,
        description=(
            "Leave out of the loss the tokens the chat template writes before each assistant reply: the role "
            "header and any empty reasoning block such as '<think></think>'. The model never generates them. "
            "Chat-format (messages) datasets only."
        ),
    )
    freeze_modules: list[ModuleSelector] | None = Field(
        default=None,
        description=(
            "Modules to freeze, each with everything under it. Partial training types only. A selector that "
            "matches no module fails the job."
        ),
    )
    unfreeze_modules: list[ModuleSelector] | None = Field(
        default=None,
        description=(
            "Modules to make trainable, each with everything under it. Wins over freeze_modules and over the "
            "frozen vision tower of vision-language jobs. Partial training types only."
        ),
    )

    @model_validator(mode="after")
    def _training_type_fields(self) -> Self:
        training_type = TrainingType(self.training_type)
        if training_type.is_distillation and not self.teacher_model:
            raise ValueError(f"teacher_model is required when training_type is {self.training_type}")
        if training_type.is_distillation and self.recipe not in ("auto", "sft"):
            raise ValueError("distillation only supports the sft recipe")
        if self.finetuning_type.startswith("lora") and self.lora is None:
            self.lora = LoRAParams()
        has_selectors = bool(self.freeze_modules or self.unfreeze_modules)
        if training_type.is_partial and not has_selectors:
            raise ValueError(f"training_type {self.training_type} needs freeze_modules or unfreeze_modules")
        if has_selectors and not training_type.is_partial:
            raise ValueError(
                "freeze_modules and unfreeze_modules need training_type partial_sft or partial_distillation, "
                f"not {self.training_type}"
            )
        if self.unfreeze_modules and self.finetuning_type == "lora" and not (self.lora and self.lora.merge):
            raise ValueError(
                "unfreeze_modules with LoRA needs finetuning_type lora_merged: an unmerged adapter has nowhere "
                "to keep the other trained weights"
            )
        if self.fused_linear_cross_entropy:
            require_fused_linear_cross_entropy_compatible(
                is_distillation=training_type.is_distillation,
                recipe=self.recipe,
                precision=self.precision,
            )
        return self


class ScheduleSpec(AutomodelSchema):
    epochs: int = Field(default=1, gt=0)
    max_steps: int | None = Field(default=None, gt=0)
    val_check_interval: float | None = None
    validation_split: float | None = Field(
        default=0.1,
        gt=0,
        lt=1,
        description="Validation split to use when a validation dataset is not provided.",
    )
    checkpoint_selection: Literal["best", "last", "both"] = Field(
        default="best",
        description=(
            "Checkpoint(s) to publish: 'best' selects the lowest validation loss, "
            "'last' preserves the end of training, and 'both' publishes best at the root "
            "with last under alternates/last."
        ),
    )
    seed: int | None = None
    progress_reporting: ProgressReportingConfig = Field(default_factory=ProgressReportingConfig)


# (global_batch_size, micro_batch_size) per retrieval recipe. bi_encoder takes its
# in-batch negatives from the micro batch, which accumulation does not widen, so
# lowering micro costs retrieval quality; cross_encoder scores pairs independently.
RETRIEVAL_BATCH_DEFAULTS: dict[str, tuple[int, int]] = {
    "bi_encoder": (256, 8),
    "cross_encoder": (128, 8),
}

# Applied by ``with_resolved_recipe`` when the request leaves ``optimizer.learning_rate`` unset,
# and published on ``AutomodelJobInput`` for Studio. A full-weight run updates every weight, so
# it takes a smaller step than LoRA; the retrieval recipes use their own rate whatever the type.
AUTOMODEL_LEARNING_RATE_DEFAULTS: list[LearningRateDefault] = [
    {"when": {"training.recipe": "bi_encoder"}, "value": 1e-5},
    {"when": {"training.recipe": "cross_encoder"}, "value": 3e-6},
    {"when": {"training.finetuning_type": "all_weights"}, "value": 5e-6},
]


class BatchSpec(AutomodelSchema):
    global_batch_size: int = Field(default=8, gt=0)
    micro_batch_size: int = Field(default=1, gt=0)
    sequence_packing: bool = False
    sequence_packing_max_samples: int = Field(
        default=1000, gt=0, description="Samples analyzed to estimate the optimal pack size when packing is enabled."
    )
    packed_sequence_size: int | None = Field(
        default=None,
        gt=0,
        description="Pin the packed sequence length instead of estimating it. Requires sequence_packing.",
    )

    @model_validator(mode="after")
    def _explicit_pack_size_needs_packing(self) -> Self:
        # Automodel reads packed_sequence_size only when packing is on, so a size set
        # against packing=false is silently ignored -- and the run is slower than asked for.
        if self.packed_sequence_size is not None and not self.sequence_packing:
            raise ValueError("batch.packed_sequence_size requires batch.sequence_packing=true.")
        return self


class OptimizerSpec(AutomodelSchema):
    learning_rate: float = Field(
        default=5e-5,
        gt=0.0,
        description=(
            "Peak learning rate. Left unset, it depends on the job: the bi_encoder and cross_encoder "
            "recipes use 1e-5 and 3e-6 whatever the finetuning_type; other recipes use 5e-5 for LoRA "
            "and 5e-6 for finetuning_type 'all_weights'."
        ),
    )
    min_learning_rate: float | None = Field(
        default=None, ge=0.0, description="Minimum learning rate for the cosine decay schedule."
    )
    weight_decay: float = Field(default=0.01, ge=0.0)
    adam_beta1: float = Field(default=0.9, ge=0.0, lt=1.0, description="Adam optimizer beta1.")
    adam_beta2: float = Field(default=0.999, ge=0.0, lt=1.0, description="Adam optimizer beta2.")
    warmup_steps: int = Field(default=0, ge=0)
    adam_eps: float = Field(default=1e-8, gt=0.0, description="Adam/AdamW epsilon for numerical stability.")
    optimizer: Literal["auto", "Adam", "AdamW", "FusedAdam"] = Field(
        default="auto",
        description=(
            "Optimizer algorithm. 'auto' selects Transformer Engine FusedAdam for retrieval recipes "
            "and torch Adam for SFT."
        ),
    )
    fused_adam: FusedAdamOptions | None = Field(
        default=None,
        description=(
            "FusedAdam options, such as fp32 master weights for bf16 full-weight training. "
            "Requires optimizer 'FusedAdam'."
        ),
    )
    lr_decay_style: Literal["cosine", "linear", "constant"] = Field(
        default="cosine", description="Learning-rate decay schedule."
    )

    @model_validator(mode="after")
    def _fused_adam_needs_fused_adam(self) -> Self:
        require_fused_adam(self.optimizer, self.fused_adam)
        return self


class ParallelismSpec(AutomodelSchema):
    num_nodes: int = Field(default=1, gt=0)
    num_gpus_per_node: int = Field(default=1, gt=0)
    tensor_parallel_size: int = Field(default=1, gt=0)
    pipeline_parallel_size: int = Field(default=1, gt=0)
    context_parallel_size: int = Field(default=1, gt=0)
    expert_parallel_size: int | None = Field(default=None, gt=0)
    sequence_parallel: bool = Field(default=False, description="Enable sequence parallelism.")
    pipeline: PipelineSpec | None = Field(
        default=None,
        description="Pipeline schedule settings. Only read when pipeline_parallel_size is greater than 1.",
    )


class OutputRequest(AutomodelSchema):
    name: str
    description: str | None = None


class OutputResponse(AutomodelSchema):
    name: str
    type: Literal["model", "adapter"]
    fileset: str
    description: str | None = None


class AutomodelJobInput(AutomodelSchema):
    """POST body / CLI JSON."""

    model_config = ConfigDict(json_schema_extra=learning_rate_defaults_schema_extra(AUTOMODEL_LEARNING_RATE_DEFAULTS))

    name: str | None = None
    model: str
    dataset: DatasetSpec
    training: TrainingSpec
    schedule: ScheduleSpec = Field(default_factory=ScheduleSpec)
    batch: BatchSpec = Field(default_factory=BatchSpec)
    optimizer: OptimizerSpec = Field(default_factory=OptimizerSpec)
    parallelism: ParallelismSpec = Field(default_factory=ParallelismSpec)
    output: OutputRequest | None = None
    integrations: IntegrationsSpec | None = None
    deployment_config: str | DeploymentParams | None = Field(
        default=None,
        description=DEPLOYMENT_CONFIG_DESCRIPTION,
    )

    @model_validator(mode="before")
    @classmethod
    def reject_legacy_fields(cls, data: object) -> object:
        if isinstance(data, dict) and "output_model" in data:
            raise ValueError("spec.output_model was removed. Use spec.output instead.")
        if _removed_export_fields(data):
            raise ValueError(
                "training.retrieval.export.pooling and export.normalize were removed: the ONNX graph pools the way "
                "the model trained. Set training.retrieval.pooling and training.retrieval.normalize instead."
            )
        return data

    def trains_standalone_lora_adapter(self) -> bool:
        """True when the job produces a LoRA adapter rather than a full-weight model.

        ``merge=True`` folds the adapter back into the base weights, which yields a
        standalone model; only the unmerged case needs a LoRA-enabled deployment.
        """
        lora = self.training.lora
        return self.training.finetuning_type == "lora" and lora is not None and not lora.merge

    @model_validator(mode="after")
    def _param_remainders_need_bf16(self) -> Self:
        require_bf16_for_param_remainders(self.training.precision, self.optimizer.fused_adam)
        return self

    @model_validator(mode="after")
    def _fused_linear_cross_entropy_needs_one_tensor_parallel_rank(self) -> Self:
        if self.training.fused_linear_cross_entropy:
            require_fused_linear_cross_entropy_compatible(
                is_distillation=False,
                recipe=None,
                precision=None,
                tensor_parallel_size=self.parallelism.tensor_parallel_size,
            )
        return self

    @model_validator(mode="after")
    def _reject_lora_without_lora_enabled(self) -> Self:
        reject_lora_without_lora_enabled(
            self.deployment_config,
            trains_lora_adapter=self.trains_standalone_lora_adapter(),
        )
        return self

    def with_resolved_recipe(self, checkpoint_head_type: str) -> Self:
        """Return the canonical job input after resolving its recipe and defaults."""
        recipe = self.training.recipe
        if recipe == "auto" and checkpoint_head_type in ("embedding", "cross_encoder"):
            recipe = "bi_encoder" if checkpoint_head_type == "embedding" else "cross_encoder"
        if TrainingType(self.training.training_type).is_distillation and recipe not in ("auto", "sft"):
            raise ValueError("distillation only supports the sft recipe")
        if self.training.fused_linear_cross_entropy and recipe in ("bi_encoder", "cross_encoder"):
            raise ValueError(f"fused_linear_cross_entropy is not supported for the {recipe} recipe")
        if recipe in ("bi_encoder", "cross_encoder") and self.training.unfreeze_modules:
            if self.training.finetuning_type.startswith("lora"):
                raise ValueError(f"unfreeze_modules with LoRA is not supported for the {recipe} recipe")

        training = self.training.model_copy(update={"recipe": recipe})
        learning_rate = match_learning_rate_default(
            AUTOMODEL_LEARNING_RATE_DEFAULTS,
            {"training.recipe": recipe, "training.finetuning_type": training.finetuning_type},
        )
        if recipe == "bi_encoder":
            warmup_steps = 5
            global_batch_size, micro_batch_size = RETRIEVAL_BATCH_DEFAULTS["bi_encoder"]
        elif recipe == "cross_encoder":
            warmup_steps = 100
            global_batch_size, micro_batch_size = RETRIEVAL_BATCH_DEFAULTS["cross_encoder"]
        else:
            optimizer = self.optimizer
            if learning_rate is not None and "learning_rate" not in optimizer.model_fields_set:
                optimizer = optimizer.model_copy(update={"learning_rate": learning_rate})
            return self.model_copy(update={"training": training, "optimizer": optimizer})

        batch_updates: dict[str, int] = {}
        if "global_batch_size" not in self.batch.model_fields_set:
            batch_updates["global_batch_size"] = global_batch_size
        if "micro_batch_size" not in self.batch.model_fields_set:
            batch_updates["micro_batch_size"] = micro_batch_size

        optimizer_updates: dict[str, float | int] = {}
        if learning_rate is not None and "learning_rate" not in self.optimizer.model_fields_set:
            optimizer_updates["learning_rate"] = learning_rate
        if "warmup_steps" not in self.optimizer.model_fields_set:
            optimizer_updates["warmup_steps"] = warmup_steps

        return self.model_copy(
            update={
                "training": training,
                "batch": self.batch.model_copy(update=batch_updates),
                "optimizer": self.optimizer.model_copy(update=optimizer_updates),
            }
        )


class AutomodelJobOutput(AutomodelSchema):
    """Stored canonical spec after ``to_spec()``."""

    name: str | None = None
    backend: Literal["automodel"] = "automodel"
    model: str
    dataset: DatasetSpec
    training: TrainingSpec
    schedule: ScheduleSpec
    batch: BatchSpec
    optimizer: OptimizerSpec
    parallelism: ParallelismSpec
    output: OutputResponse
    integrations: IntegrationsSpec | None = None
    deployment_config: str | DeploymentParams | None = Field(
        default=None,
        description=DEPLOYMENT_CONFIG_DESCRIPTION,
    )

    @model_validator(mode="before")
    @classmethod
    def drop_legacy_fields(cls, data: object) -> object:
        """Drop fields from jobs stored before they were removed, so those jobs still render.

        :class:`AutomodelJobInput` still rejects them: ``dataset.validation`` (the dataset fileset holds
        the validation files), ``training.retrieval.export.pooling``/``normalize`` (ONNX pools the
        way the model trained), and ``training.backend.dispatcher: uccl_ep`` (the training image does
        not build UCCL-EP, so such a job could not train; a rerun uses the default dispatcher).
        """
        if isinstance(data, dict) and isinstance(data.get("dataset"), dict) and "validation" in data["dataset"]:
            dataset = {key: value for key, value in data["dataset"].items() if key != "validation"}
            data = {**data, "dataset": dataset}
        if isinstance(data, dict) and _removed_export_fields(data):
            training = data["training"]
            retrieval = training["retrieval"]
            export = {key: value for key, value in retrieval["export"].items() if key not in _REMOVED_EXPORT_FIELDS}
            data = {**data, "training": {**training, "retrieval": {**retrieval, "export": export}}}
        training = data.get("training") if isinstance(data, dict) else None
        backend = training.get("backend") if isinstance(training, dict) else None
        if (
            isinstance(data, dict)
            and isinstance(training, dict)
            and isinstance(backend, dict)
            and backend.get("dispatcher") in _REMOVED_DISPATCHERS
        ):
            backend = {key: value for key, value in backend.items() if key != "dispatcher"}
            data = {**data, "training": {**training, "backend": backend}}
        return data

    def validate_for_training(self) -> None:
        """MoE / parallelism constraints (ported from legacy CustomizationJobOutput)."""
        p = self.parallelism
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
                f"tensor_parallel_size ({tp}) * pipeline_parallel_size ({pp}) * "
                f"context_parallel_size ({cp}) = {model_parallel_size}"
            )

        derived_dp = total_gpus // model_parallel_size
        gb = self.batch.global_batch_size
        mb = self.batch.micro_batch_size
        divisor = mb * derived_dp
        if gb % divisor != 0:
            raise ValidationError(
                f"global_batch_size ({gb}) must be divisible by "
                f"micro_batch_size ({mb}) * data_parallel_size ({derived_dp}) = {divisor}"
            )

        if ep is not None:
            dp_cp = derived_dp * cp
            if dp_cp % ep != 0:
                raise ValidationError(
                    f"(data_parallel_size * context_parallel_size) ({dp_cp}) "
                    f"must be divisible by expert_parallel_size ({ep})"
                )
            if ep > 1 and tp > 1 and total_gpus > 1:
                raise ValidationError(
                    f"Tensor parallelism (tensor_parallel_size={tp}) is not supported for MoE models "
                    f"when expert_parallel_size > 1 ({ep}); tensor_parallel_size must be 1."
                )
            _check_deepep_layout(
                self.training.backend.dispatcher if self.training.backend else None, ep, num_gpus_per_node
            )
