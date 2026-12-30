# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Automodel configuration compiler.

This module transforms the standardized TrainingStepConfig into the format
expected by nemo_automodel's TrainFinetuneRecipeForNextTokenPrediction
or KnowledgeDistillationRecipeForNextTokenPrediction.
"""

import logging
import math
import os
from pathlib import Path
from typing import Any

from nemo_automodel._transformers.registry import ModelRegistry
from nhx.automodel.app.constants import PAUSE_SENTINEL_FILE_NAME, PAUSE_SIGNAL
from nhx.automodel.tasks.training.backends.checkpoints import (
    auto_torch_dtype,
    embedding_pooling,
    logit_post_processing,
)
from nhx.automodel.tasks.training.backends.registry import (
    causal_reranker_class,
    causal_reranker_collator,
    is_causal_reranker_checkpoint,
)
from nhx.automodel.tasks.training.backends.vlm import CONVERSATION_DATASET_TARGET, rewrite_fileset_rows
from nhx.automodel.tasks.training.chat_templates import resolve_chat_template
from nhx.automodel.tasks.training.datasets.preparation import (
    DatasetSchema,
    PreparedDataset,
    compute_val_check_interval,
    detect_dataset_schema,
    prepare_dataset,
)
from nhx.automodel.tasks.training.datasets.validation import DatasetValidator
from nhx.automodel.tasks.training.integrations import (
    build_mlflow_config,
    build_wandb_config,
)
from nhx.automodel.tasks.training.schemas import (
    FinetuningType,
    LoRAConfig,
    RetrievalConfig,
    TrainingRecipe,
    TrainingStepConfig,
    TrainingType,
)
from nhx.automodel.tasks.training.sequence_packing import (
    calculate_optimal_pack_size,
    calculate_target_packing_factor,
    estimate_dataset_sequence_lengths,
)
from nhx.customization_common.schemas.checkpoint import (
    CheckpointTraits,
    traits_from_step_model,
    vlm_lora_exclude_modules,
)
from nhx.customization_common.service.context import NHXJobContext

logger = logging.getLogger(__name__)

_OPTIMIZER_TARGETS = {
    "Adam": "torch.optim.Adam",
    "AdamW": "torch.optim.AdamW",
    "FusedAdam": "transformer_engine.pytorch.optimizers.fused_adam.FusedAdam",
}


def resolve_compiled_recipe(customizer_config: TrainingStepConfig) -> TrainingRecipe:
    """Resolve AUTO from the checkpoint head. Cross-encoder must not fall through to SFT."""
    recipe = getattr(customizer_config.training, "recipe", TrainingRecipe.AUTO)
    if not isinstance(recipe, TrainingRecipe):
        recipe = TrainingRecipe.AUTO
    if recipe != TrainingRecipe.AUTO:
        return recipe
    head = getattr(customizer_config.model, "checkpoint_head_type", "unknown")
    if head == "cross_encoder":
        return TrainingRecipe.CROSS_ENCODER
    if head == "embedding":
        return TrainingRecipe.BI_ENCODER
    if head in (None, "unknown") and getattr(customizer_config.model, "is_embedding_model", False):
        return TrainingRecipe.BI_ENCODER
    return TrainingRecipe.SFT


def _collator_prefix(value: str) -> str:
    """BiEncoderCollator inserts a space after the prefix; Nemotron YAML uses ``"query: "``."""
    return value.rstrip(" ")


_RETRIEVAL_RECIPES = (TrainingRecipe.BI_ENCODER, TrainingRecipe.CROSS_ENCODER)


def compile_automodel_config(
    customizer_config: TrainingStepConfig,
    workspace_dir: Path,
    job_ctx: NHXJobContext,
) -> dict[str, Any]:
    """
    Compile Automodel-specific configuration.

    This transforms the standardized TrainingStepConfig into the format expected
    by nemo_automodel's recipes.

    Retrieval and causal-LM recipes do not differ by a few values in otherwise
    common sections -- they want different sections: a bare seed against an rng
    block, an encoder target plus tokenizer against a causal-LM target, their own
    collating dataloaders against the default collater, and no packing, LM loss,
    or MoE backend at all. Each is compiled by its own function over the section
    builders they share, so a recipe reads top to bottom in one place.
    """
    recipe = resolve_compiled_recipe(customizer_config)
    if recipe in _RETRIEVAL_RECIPES:
        cfg = _compile_retrieval_config(customizer_config, workspace_dir, job_ctx, recipe)
    elif recipe == TrainingRecipe.SFT and traits_from_step_model(customizer_config.model).has_vision_tower:
        # The fileset can be entirely text. The checkpoint is still image-text,
        # so the causal-LM class cannot load it.
        cfg = _compile_vlm_config(customizer_config, workspace_dir, job_ctx)
        recipe = TrainingRecipe.VLM_SFT
    else:
        cfg = _compile_llm_config(customizer_config, workspace_dir, job_ctx, recipe)
    cfg["_recipe"] = recipe.value  # ours; create_automodel_recipe reads this
    # Ours too: where global rank 0 records that training stopped for a pause.
    cfg["_pause_sentinel"] = str(workspace_dir / PAUSE_SENTINEL_FILE_NAME)
    return cfg


_BACKEND_CONFIG_TARGET = "nemo_automodel.components.models.common.utils.BackendConfig"

# MTPConfig field -> key Automodel reads off the model block.
_MTP_MODEL_KEYS = {
    "num_nextn_predict_layers": "num_nextn_predict_layers",
    "use_repeated_layer": "mtp_use_repeated_layer",
    "loss_scaling_factor": "mtp_loss_scaling_factor",
}


def _explicit_backend_settings(customizer_config: TrainingStepConfig) -> dict[str, Any]:
    """The backend fields the caller actually set.

    Automodel's own BackendConfig defaults depend on what the node provides (Transformer
    Engine, DeepEP, CUDA), so emitting our own value for an unset field would override a
    hardware-aware choice with a blind one.
    """
    backend = customizer_config.training.backend
    if backend is None:
        return {}
    return {key: value for key, value in backend.model_dump(mode="python").items() if value is not None}


def _compile_retrieval_config(
    customizer_config: TrainingStepConfig,
    workspace_dir: Path,
    job_ctx: NHXJobContext,
    recipe: TrainingRecipe,
) -> dict[str, Any]:
    """Compile a bi-encoder or cross-encoder recipe config.

    Mirrors Nemotron Stage 2 (``nemotron embed|rerank finetune``): TE FusedAdam
    by default,
    inline retrieval data with its own collator, and no sequence packing or LM loss.
    """
    if customizer_config.training.training_type.is_distillation:
        raise ValueError(
            f"Knowledge distillation is not supported by the '{recipe.value}' recipe; "
            "use the 'sft' recipe or drop the teacher model."
        )

    cfg: dict[str, Any] = {}
    is_bi_encoder = recipe == TrainingRecipe.BI_ENCODER
    retrieval_config = customizer_config.retrieval or RetrievalConfig()
    seed = _resolve_seed(customizer_config)

    _build_dist_env(cfg)

    # Retrieval recipes construct StatefulRNG from the seed internally, so they
    # take a bare seed rather than the LLM recipe's full rng config object.
    cfg["seed"] = seed
    if retrieval_config.temperature is not None:
        cfg["temperature"] = retrieval_config.temperature
    else:
        cfg["temperature"] = 0.02 if is_bi_encoder else 1.0

    _build_base_model(cfg, customizer_config)
    cfg["model"].update(
        {
            "_target_": (
                "nemo_automodel._transformers.auto_model.NeMoAutoModelBiEncoder.from_pretrained"
                if is_bi_encoder
                else "nemo_automodel._transformers.auto_model.NeMoAutoModelCrossEncoder.from_pretrained"
            ),
            "pooling": "avg",
            "use_liger_kernel": True,
            "use_sdpa_patching": True,
        }
    )
    if is_bi_encoder:
        # The job's pooling, else the base's own. Sent explicitly so the compiled config shows it.
        cfg["model"]["pooling"], cfg["model"]["l2_normalize"] = embedding_pooling(customizer_config)
        cfg["model"]["do_distributed_inbatch_negative"] = retrieval_config.do_distributed_inbatch_negative
    else:
        cfg["model"]["num_labels"] = 1
        if is_causal_reranker_checkpoint(
            customizer_config.model.path, trust_remote_code=customizer_config.model.trust_remote_code
        ):
            # Automodel scores this causal LM by its yes/no next-token logits. That reranker
            # has no classifier head to pool for, and takes the recipe's temperature (above).
            del cfg["model"]["pooling"]
            if customizer_config.model.precision is None:
                # Its from_pretrained passes every kwarg through the config loader, which stores
                # "auto" as the config dtype; transformers then fails to resolve it. Send the dtype
                # "auto" would have resolved to instead.
                cfg["model"]["torch_dtype"] = auto_torch_dtype(customizer_config.model.path)
        else:
            cfg["model"]["temperature"] = 1.0
    if customizer_config.model.attn_implementation:
        cfg["model"]["attn_implementation"] = customizer_config.model.attn_implementation

    cfg["tokenizer"] = {
        "_target_": "nemo_automodel._transformers.auto_tokenizer.NeMoAutoTokenizer.from_pretrained",
        "pretrained_model_name_or_path": customizer_config.model.path,
        # Default to the checkpoint's Hugging Face tokenizer, the one Retriever/Ranking NIM and vLLM
        # serve with. Automodel's own default prefers a tokenizer registered for the model type, which
        # the checkpoint may not ship: Nemotron 3 Embed is model type ministral3, mapped to Mistral's
        # tekken.json, but carries only tokenizer.json.
        "tokenizer_backend": customizer_config.model.tokenizer_backend or "nemo_wrapped_auto",
    }
    if freeze_config := _module_selector_freeze_config(customizer_config):
        cfg["freeze_config"] = freeze_config

    _build_distributed(
        cfg,
        customizer_config,
        activation_checkpointing=(
            retrieval_config.do_gradient_checkpointing or customizer_config.training.activation_checkpointing
        ),
    )

    prepared = _prepare_and_validate_dataset(customizer_config, workspace_dir)

    # A retrieval sample is a query with its passages, so there is nothing to pack.
    max_steps = _build_schedule(cfg, customizer_config, prepared, packing_factor=None)

    _build_optimizer(
        cfg,
        customizer_config,
        max_steps=max_steps,
        optimizer_target=_resolve_optimizer_target(customizer_config, recipe),
    )
    _build_checkpoint(cfg, customizer_config, workspace_dir)

    # Retrieval datasets bring their own dataloaders and collators.
    _configure_datasets(
        cfg,
        customizer_config,
        prepared,
        customizer_config.model.max_seq_length,
        seed,
        recipe,
        retrieval_config,
    )

    _build_peft(cfg, customizer_config)
    _build_integrations(cfg, customizer_config, job_ctx)

    return cfg


def _compile_llm_config(
    customizer_config: TrainingStepConfig,
    workspace_dir: Path,
    job_ctx: NHXJobContext,
    recipe: TrainingRecipe,
) -> dict[str, Any]:
    """Compile a causal-LM recipe config (SFT or knowledge distillation)."""
    cfg: dict[str, Any] = {}
    trust_remote_code = customizer_config.model.trust_remote_code
    seed = _resolve_seed(customizer_config)

    _build_dist_env(cfg)

    # The LLM recipe expects the full rng config object.
    cfg["rng"] = {
        "_target_": "nemo_automodel.components.training.rng.StatefulRNG",
        "seed": seed,
        "ranked": True,  # Different seed per rank for data augmentation
    }

    _build_base_model(cfg, customizer_config)
    cfg["model"].update(
        {
            "_target_": "nemo_automodel.NeMoAutoModelForCausalLM.from_pretrained",
            "attn_implementation": customizer_config.model.attn_implementation,
        }
    )

    _build_distributed(
        cfg,
        customizer_config,
        activation_checkpointing=customizer_config.training.activation_checkpointing,
    )

    prepared = _prepare_and_validate_dataset(customizer_config, workspace_dir)

    # Compute packing before the schedule so its estimated reduction in dataset
    # length is reflected in steps_per_epoch, validation, and warmup.
    effective_seq_length, packing_factor = _configure_sequence_packing(
        cfg,
        customizer_config,
        prepared,
        trust_remote_code=trust_remote_code,
    )

    max_steps = _build_schedule(cfg, customizer_config, prepared, packing_factor=packing_factor)
    _build_optimizer(
        cfg,
        customizer_config,
        max_steps=max_steps,
        optimizer_target=_resolve_optimizer_target(customizer_config, recipe),
    )
    _build_checkpoint(cfg, customizer_config, workspace_dir)

    _configure_datasets(cfg, customizer_config, prepared, effective_seq_length, seed, recipe, None)
    if customizer_config.model.tokenizer_backend is not None:
        # Only when asked: without this block Automodel builds its default tokenizer, as it always
        # has. The recipe builds one tokenizer from it for both the training and validation loaders.
        cfg["dataset"]["tokenizer"] = {
            "pretrained_model_name_or_path": customizer_config.model.path,
            "tokenizer_backend": customizer_config.model.tokenizer_backend,
        }

    cfg["dataloader"] = {
        "_target_": "torchdata.stateful_dataloader.StatefulDataLoader",
        "collate_fn": "nemo_automodel.components.datasets.utils.default_collater",
        "shuffle": customizer_config.dataset.shuffle,
    }
    cfg["validation_dataloader"] = {
        "_target_": "torchdata.stateful_dataloader.StatefulDataLoader",
        "collate_fn": "nemo_automodel.components.datasets.utils.default_collater",
    }

    _build_peft(cfg, customizer_config)
    if freeze_config := _module_selector_freeze_config(customizer_config):
        cfg["freeze_config"] = freeze_config

    _build_loss_fn(cfg, customizer_config, is_vlm=False)

    # Check for custom Automodel implementations (e.g., MoE models) and
    # configure backend/parallelizer settings.
    _configure_moe_backend(cfg, customizer_config)

    if customizer_config.training.training_type.is_distillation:
        _configure_kd(cfg, customizer_config, trust_remote_code=trust_remote_code)

    _build_integrations(cfg, customizer_config, job_ctx)

    return cfg


def _compile_vlm_config(
    customizer_config: TrainingStepConfig,
    workspace_dir: Path,
    job_ctx: NHXJobContext,
) -> dict[str, Any]:
    """Compile FinetuneRecipeForVLM for a checkpoint that has a vision tower.

    Text rows and image rows share this recipe. The causal-LM target cannot
    load an image-text checkpoint, and a mixed fileset cannot be two recipes.
    """
    if customizer_config.training.training_type.is_distillation:
        raise ValueError(
            "Knowledge distillation is not supported for a vision-language checkpoint; "
            "use the 'sft' recipe without a teacher model."
        )
    if customizer_config.batch.sequence_packing:
        raise ValueError("Sequence packing is not supported for a vision-language checkpoint.")

    traits = traits_from_step_model(customizer_config.model)
    customizer_config = _with_vlm_expert_parallel(customizer_config, traits)
    trust_remote_code = customizer_config.model.trust_remote_code
    seed = _resolve_seed(customizer_config)
    cfg: dict[str, Any] = {}

    _build_dist_env(cfg)
    # FinetuneRecipeForVLM.setup reads cfg.seed. The LLM rng block is not consulted.
    cfg["seed"] = seed

    _build_base_model(cfg, customizer_config)
    cfg["model"].update(
        {
            "_target_": "nemo_automodel.NeMoAutoModelForImageTextToText.from_pretrained",
            "attn_implementation": customizer_config.model.attn_implementation,
        }
    )
    caller_set_nextn = (
        customizer_config.training.mtp is not None
        and customizer_config.training.mtp.num_nextn_predict_layers is not None
    )
    if traits.has_mtp_layers and not caller_set_nextn:
        cfg["model"]["num_nextn_predict_layers"] = 0

    cfg["processor"] = {
        **(customizer_config.model.processor_kwargs or {}),
        # After the caller's arguments, so they cannot change what is loaded or the registered trust policy.
        "_target_": "transformers.AutoProcessor.from_pretrained",
        "pretrained_model_name_or_path": customizer_config.model.path,
        "trust_remote_code": trust_remote_code,
    }
    freeze_config: dict[str, Any] = {
        "freeze_vision_tower": True,
        "freeze_language_model": False,
    }
    if traits.has_audio_tower:
        freeze_config["freeze_audio_tower"] = True
    # Automodel applies the booleans first, then freeze_modules, then unfreeze_modules, which wins.
    freeze_config.update(_module_selector_freeze_config(customizer_config))
    cfg["freeze_config"] = freeze_config

    _build_distributed(
        cfg,
        customizer_config,
        activation_checkpointing=customizer_config.training.activation_checkpointing,
    )

    prepared = _prepare_and_validate_dataset(customizer_config, workspace_dir, allow_multimodal=True)
    max_steps = _build_schedule(cfg, customizer_config, prepared, packing_factor=None)
    _build_optimizer(
        cfg,
        customizer_config,
        max_steps=max_steps,
        optimizer_target=_resolve_optimizer_target(customizer_config, TrainingRecipe.SFT),
    )
    _build_checkpoint(cfg, customizer_config, workspace_dir)
    _configure_vlm_datasets(cfg, customizer_config, prepared, workspace_dir)

    cfg["dataloader"] = {
        "_target_": "torchdata.stateful_dataloader.StatefulDataLoader",
        "shuffle": customizer_config.dataset.shuffle,
        "num_workers": 0,
    }
    cfg["validation_dataloader"] = {
        "_target_": "torchdata.stateful_dataloader.StatefulDataLoader",
        "num_workers": 0,
    }

    _build_peft(cfg, customizer_config)
    _apply_vlm_lora_excludes(cfg, customizer_config)

    _build_loss_fn(cfg, customizer_config, is_vlm=True)
    _configure_moe_backend(cfg, customizer_config)
    _build_integrations(cfg, customizer_config, job_ctx)
    return cfg


def _with_vlm_expert_parallel(
    customizer_config: TrainingStepConfig,
    traits: CheckpointTraits,
) -> TrainingStepConfig:
    """Keep expert parallel inside the node. One GPU stays at size 1."""
    parallelism = customizer_config.parallelism
    total_gpus = parallelism.num_nodes * parallelism.num_gpus_per_node
    requested = parallelism.expert_parallel_size
    if requested is not None and requested > parallelism.num_gpus_per_node:
        raise ValueError(
            f"expert_parallel_size ({requested}) must stay inside the node "
            f"(num_gpus_per_node={parallelism.num_gpus_per_node})."
        )
    is_moe = traits.expert_count is not None and traits.expert_count > 1
    if is_moe and total_gpus > 1 and requested is None:
        if parallelism.num_gpus_per_node <= 1:
            raise ValueError(
                f"MoE model detected (num_experts={traits.expert_count}) but num_gpus_per_node is 1. "
                "Expert parallel stays inside the node and needs more than one GPU on the node."
            )
        requested = parallelism.num_gpus_per_node
    elif requested is None:
        requested = 1
    if requested == parallelism.expert_parallel_size:
        return customizer_config
    return customizer_config.model_copy(
        update={"parallelism": parallelism.model_copy(update={"expert_parallel_size": requested})}
    )


def _apply_vlm_lora_excludes(cfg: dict[str, Any], customizer_config: TrainingStepConfig) -> None:
    peft = cfg.get("peft")
    if not isinstance(peft, dict):
        return
    lora = customizer_config.training.lora
    target = None if lora is None else lora.target_modules
    exclude = None if lora is None else lora.exclude_modules
    # PeftConfig takes target_modules or exclude_modules, not both. A named target
    # list is the caller's filter. An exclude list is unioned with the vision patterns.
    if target and list(target) != ["*proj"]:
        return
    peft.pop("target_modules", None)
    peft["match_all_linear"] = False
    peft["exclude_modules"] = vlm_lora_exclude_modules(
        exclude,
        checkpoint_model_name=customizer_config.model.checkpoint_model_name,
    )


def _configure_vlm_datasets(
    cfg: dict[str, Any],
    customizer_config: TrainingStepConfig,
    prepared: PreparedDataset,
    workspace_dir: Path,
) -> None:
    """Rewrite fileset rows into Automodel conversation JSONL."""
    schema, column_keys = detect_dataset_schema(
        prepared.train_file,
        prompt_template=customizer_config.dataset.prompt_template,
    )
    if schema == DatasetSchema.EMBEDDING:
        raise ValueError(
            "Dataset is in retrieval format (query/pos_doc/neg_doc), but the checkpoint "
            "has a vision tower. Select 'bi_encoder' or 'cross_encoder', or provide a chat fileset."
        )
    dataset_path = Path(customizer_config.dataset.path)
    dataset_root = dataset_path if dataset_path.is_dir() else dataset_path.parent
    image_dir = workspace_dir / "dataset" / "images"
    train_out = workspace_dir / "dataset" / "vlm_train.jsonl"
    val_out = workspace_dir / "dataset" / "vlm_validation.jsonl"
    rewrite_fileset_rows(
        prepared.train_file,
        train_out,
        dataset_root=dataset_root,
        image_dir=image_dir,
        column_keys=column_keys,
    )
    rewrite_fileset_rows(
        prepared.validation_file,
        val_out,
        dataset_root=dataset_root,
        image_dir=image_dir,
        column_keys=column_keys,
    )
    chat_template = resolve_chat_template(
        model_path=customizer_config.model.path,
        model_name=customizer_config.model.name,
        user_template=customizer_config.model.chat_template,
    )
    # max_length is Automodel's token cap. Setting it also enables the pretokenized
    # wrapper, which truncates to this length and replaces a sample whose truncation
    # would split image tokens.
    seq_length = customizer_config.model.max_seq_length
    cfg["dataset"] = {
        "_target_": CONVERSATION_DATASET_TARGET,
        "path_or_dataset": str(train_out),
        "max_length": seq_length,
    }
    cfg["validation_dataset"] = {
        "_target_": CONVERSATION_DATASET_TARGET,
        "path_or_dataset": str(val_out),
        "max_length": seq_length,
    }
    if chat_template:
        cfg["dataset"]["chat_template"] = chat_template
        cfg["validation_dataset"]["chat_template"] = chat_template
    cfg["_resolved_chat_template"] = chat_template


def _resolve_seed(customizer_config: TrainingStepConfig) -> int:
    """Seed for reproducibility across restarts and multi-node training."""
    return int(os.environ.get("PL_GLOBAL_SEED", customizer_config.seed))


def _build_dist_env(cfg: dict[str, Any]) -> None:
    """Required for torch.distributed initialization."""
    cfg["dist_env"] = {
        "backend": "nccl",
        "timeout_minutes": 30,  # Higher timeout for large model loading
    }


_MASKED_CE_TARGET = "nemo_automodel.components.loss.masked_ce.MaskedCrossEntropy"
_FUSED_LINEAR_CE_TARGET = "nemo_automodel.components.loss.linear_ce.FusedLinearCrossEntropy"


def _build_loss_fn(cfg: dict[str, Any], customizer_config: TrainingStepConfig, *, is_vlm: bool) -> None:
    """Pick the training loss: ``MaskedCrossEntropy``, or the fused linear loss when the job asks for it.

    ``FusedLinearCrossEntropy`` consumes the final hidden states and the LM-head weight, so the
    ``[tokens, vocab]`` logits are never materialized. The recipe requests the hidden states on every
    forward and gathers the head itself; nothing else in the config changes. Automodel falls back to
    ``MaskedCrossEntropy`` on its own for a model that cannot return hidden states. The checkpoint's
    ``final_logit_softcapping`` is passed on as ``logit_softcapping``, as the loss would otherwise skip it.
    """
    if not customizer_config.training.fused_linear_cross_entropy:
        cfg["loss_fn"] = {"_target_": _MASKED_CE_TARGET}
        return

    # The default cut-cross-entropy kernel only takes bf16/fp16 operands, and the LM head it receives is the
    # FSDP master weight, which keeps the loaded dtype. Fail here, before any GPU is used, rather than in the kernel.
    precision = customizer_config.model.precision
    dtype = precision.to_torch_dtype() if precision else auto_torch_dtype(customizer_config.model.path)
    if dtype == "float32":
        raise ValueError(
            "fused_linear_cross_entropy needs bf16 or fp16 weights, but the model loads as float32. "
            "Set training.precision to 'bf16' or turn fused_linear_cross_entropy off."
        )

    # The fused loss projects the final hidden states with the raw head weight, so it skips whatever the model
    # applies to the logits afterwards. A softcap is forwarded to the kernel; a rescaling cannot be, so reject it.
    softcap, rescaling = logit_post_processing(customizer_config.model.path)
    if rescaling:
        raise ValueError(
            f"fused_linear_cross_entropy cannot reproduce the logit rescaling this model's config sets "
            f"({', '.join(rescaling)}). Turn fused_linear_cross_entropy off."
        )
    loss_fn: dict[str, Any] = {"_target_": _FUSED_LINEAR_CE_TARGET}
    if softcap:
        loss_fn["logit_softcapping"] = softcap
    cfg["loss_fn"] = loss_fn
    if not is_vlm:
        # Matches the Automodel LLM docs and examples. VLMs are left alone: the recipe requests the hidden
        # states itself, and `text_config` does not exist on every VLM config.
        cfg["model"]["output_hidden_states"] = True


def _build_base_model(cfg: dict[str, Any], customizer_config: TrainingStepConfig) -> None:
    """Model fields common to the retrieval and causal-LM recipes."""
    cfg["model"] = {
        "pretrained_model_name_or_path": customizer_config.model.path,
        "torch_dtype": customizer_config.model.precision.to_torch_dtype()
        if customizer_config.model.precision
        else "auto",
        # trust_remote_code is required for models like nvidia/llama-nemotron-embed-1b-v2
        # which use custom model_type "llama_bidirec" with custom modeling code.
        "trust_remote_code": customizer_config.model.trust_remote_code,
    }
    if customizer_config.model.override_custom_impl:
        cfg["model"]["force_hf"] = True
    mtp = customizer_config.training.mtp
    if mtp is not None:
        # Automodel reads these off the model block as model constructor arguments, and
        # support differs per model (``mtp_use_repeated_layer`` is Nemotron-H only in
        # r0.7.0). Forward only what the caller set, so an unset field keeps the
        # checkpoint's own value instead of reaching a model that does not accept it.
        for field_name, model_key in _MTP_MODEL_KEYS.items():
            value = getattr(mtp, field_name)
            if value is not None:
                cfg["model"][model_key] = value
    backend = _explicit_backend_settings(customizer_config)
    if backend:
        cfg["model"]["backend"] = {"_target_": _BACKEND_CONFIG_TARGET, **backend}


def _build_distributed(
    cfg: dict[str, Any],
    customizer_config: TrainingStepConfig,
    *,
    activation_checkpointing: bool = False,
) -> None:
    """Configure FSDP2 sharding and, for retrieval, activation checkpointing."""
    p = customizer_config.parallelism
    total_gpus = p.num_nodes * p.num_gpus_per_node
    # Note dp_size is typically auto-derived by Automodel (world_size / (tp * pp * cp)),
    # but we calculate it explicitly here because:
    # 1. It's validated upstream in validators.py
    # 2. Passing an explicit value ensures consistency rather than relying on Automodel's derivation
    dp = total_gpus // (p.tensor_parallel_size * p.pipeline_parallel_size * p.context_parallel_size)

    # Recipes read ``strategy`` and the size keys, then build FSDP2Config.
    # ``_target_: FSDP2Manager`` is the old constructor; that class now takes a
    # config object and a device mesh, not these sizes.
    cfg["distributed"] = {
        "strategy": "fsdp2",
        "dp_size": dp,
        "tp_size": p.tensor_parallel_size,
        "pp_size": p.pipeline_parallel_size,
        "cp_size": p.context_parallel_size,
        "ep_size": p.expert_parallel_size,
        "sequence_parallel": p.sequence_parallel,
    }
    if activation_checkpointing:
        cfg["distributed"]["activation_checkpointing"] = True
    if p.pipeline_parallel_size > 1:
        pipeline: dict[str, Any] = {
            "pp_schedule": "interleaved1f1b",
            "pp_microbatch_size": 1,
            "scale_grads_in_schedule": False,
        }
        if p.pipeline is not None:
            pipeline.update({k: v for k, v in p.pipeline.model_dump(mode="python").items() if v is not None})
        cfg["distributed"]["pipeline"] = pipeline


def _prepare_and_validate_dataset(
    customizer_config: TrainingStepConfig,
    workspace_dir: Path,
    allow_multimodal: bool = False,
) -> PreparedDataset:
    """Discover, merge, and optionally split dataset files."""
    split_kwargs = (
        {}
        if customizer_config.schedule.validation_split is None
        else {"val_split_ratio": customizer_config.schedule.validation_split}
    )
    prepared = prepare_dataset(
        dataset_path=Path(customizer_config.dataset.path),
        output_dir=workspace_dir / "dataset",
        seed=customizer_config.seed,
        **split_kwargs,
    )
    logger.info(
        f"Prepared dataset: train={prepared.train_samples} samples, validation={prepared.validation_samples} samples, files: "
        f"train={prepared.train_file.absolute()}, validation={prepared.validation_file.absolute()}"
    )
    validator = DatasetValidator(
        training_type=customizer_config.training.training_type,
        allow_multimodal=allow_multimodal,
    )
    validator.validate_dataset(str(prepared.train_file))
    validator.validate_dataset(str(prepared.validation_file))
    logger.info("Validated datasets successfully")
    return prepared


def _configure_sequence_packing(
    cfg: dict[str, Any],
    customizer_config: TrainingStepConfig,
    prepared: PreparedDataset,
    *,
    trust_remote_code: bool,
) -> tuple[int, float | None]:
    """Write ``packed_sequence`` when packing is on.

    Returns the effective sequence length and packing factor, which the caller
    feeds to the schedule and the dataset configuration.
    """
    if not customizer_config.batch.sequence_packing:
        return customizer_config.model.max_seq_length, None

    packing_estimate = estimate_dataset_sequence_lengths(
        customizer_config,
        train_file=prepared.train_file,
        max_samples=customizer_config.batch.sequence_packing_max_samples,
        seed=customizer_config.seed,
        trust_remote_code=trust_remote_code,
    )

    explicit_pack_size = customizer_config.batch.packed_sequence_size
    if explicit_pack_size is not None:
        # The caller pinned the length, but the schedule still has to count packs rather
        # than raw samples: an inflated max_steps stretches the val/ckpt interval and lets
        # a warmup through that Automodel's lr_warmup_steps < lr_decay_steps assert rejects.
        packing_factor = None
        if packing_estimate is not None and packing_estimate.avg_seq_length > 0:
            packing_factor = round(explicit_pack_size / packing_estimate.avg_seq_length, 2)
        logger.info(
            f"Sequence packing enabled with caller-supplied pack_size={explicit_pack_size}, "
            f"packing_factor={packing_factor}"
        )
        cfg["packed_sequence"] = {"packed_sequence_size": explicit_pack_size}
        return explicit_pack_size, packing_factor

    if packing_estimate is not None:
        optimal_pack_size = packing_estimate.pack_size
        packing_factor = packing_estimate.packing_factor
        logger.info(
            f"Sequence packing enabled: pack_size={optimal_pack_size}, "
            f"avg_seq={packing_estimate.avg_seq_length}, max_seq={packing_estimate.max_seq_length}, "
            f"packing_factor={packing_factor}, samples={packing_estimate.samples_analyzed}"
        )
    else:
        optimal_pack_size = calculate_optimal_pack_size(customizer_config)
        packing_factor = float(calculate_target_packing_factor(customizer_config))
        logger.info(
            f"Sequence packing enabled with fallback pack_size={optimal_pack_size}, packing_factor={packing_factor}"
        )

    cfg["packed_sequence"] = {
        "packed_sequence_size": optimal_pack_size,
    }
    return optimal_pack_size, packing_factor


def _build_schedule(
    cfg: dict[str, Any],
    customizer_config: TrainingStepConfig,
    prepared: PreparedDataset,
    *,
    packing_factor: float | None,
) -> int:
    """Write the step scheduler and progress reporting; return effective max_steps."""
    batch_size = customizer_config.batch.global_batch_size
    epochs = customizer_config.schedule.epochs

    steps_per_epoch = estimate_steps_per_epoch(
        train_samples=prepared.train_samples,
        batch_size=batch_size,
        packing_factor=packing_factor,
    )
    total_steps = steps_per_epoch * epochs

    # Determine effective max_steps
    user_max_steps = customizer_config.schedule.max_steps
    if user_max_steps and user_max_steps > 0:
        max_steps = min(user_max_steps, total_steps)
    else:
        max_steps = total_steps

    logger.info(
        f"Training schedule: {prepared.train_samples} samples, batch_size={batch_size}, "
        f"packing_factor={packing_factor or 1.0}, steps_per_epoch={steps_per_epoch}, "
        f"epochs={epochs}, max_steps={max_steps}"
    )

    cfg["step_scheduler"] = {
        "global_batch_size": batch_size,
        "local_batch_size": customizer_config.batch.micro_batch_size,
        "max_steps": max_steps,
        "num_epochs": epochs,
        # Automodel installs a preemption handler for this signal. A pause sets that handler's flag on
        # global rank 0, and at the next step Automodel saves a checkpoint, skips validation, and stops
        # on every rank.
        "preemption_signal": PAUSE_SIGNAL.name,
    }

    # Ours, not the recipe's -- underscore-prefixed like `_resolved_chat_template`
    # below, which is the existing convention for a key that rides in the recipe
    # config because the config file is the only channel to the training process.
    # AutomodelRecipeWrapper reads it back off `recipe.cfg`.
    cfg["_progress_reporting"] = {
        "time_series_metrics": customizer_config.schedule.progress_reporting.time_series_metrics,
        "min_report_interval_seconds": customizer_config.schedule.progress_reporting.min_report_interval_seconds,
    }

    val_every_steps = compute_val_check_interval(
        steps_per_epoch=steps_per_epoch,
        max_steps=max_steps,
        val_check_interval=customizer_config.schedule.val_check_interval,
    )
    cfg["step_scheduler"]["val_every_steps"] = val_every_steps
    cfg["step_scheduler"]["ckpt_every_steps"] = val_every_steps
    logger.info(f"Validation interval: {customizer_config.schedule.val_check_interval} -> {val_every_steps} steps")

    return max_steps


def _resolve_optimizer_target(customizer_config: TrainingStepConfig, recipe: TrainingRecipe) -> str:
    """Resolve ``auto`` by recipe, then map the optimizer to its implementation.

    Nemotron retrieval defaults ``auto`` to Transformer Engine FusedAdam.
    Existing causal-LM jobs retain torch Adam as their ``auto`` default. Explicit
    choices override either default.
    """
    optimizer_name = customizer_config.optimizer.optimizer_name
    if optimizer_name == "auto":
        optimizer_name = "FusedAdam" if recipe in _RETRIEVAL_RECIPES else "Adam"
    if optimizer_name not in _OPTIMIZER_TARGETS:
        raise ValueError(
            f"Unsupported optimizer_name {optimizer_name!r}; expected 'auto' or one of {sorted(_OPTIMIZER_TARGETS)}."
        )
    return _OPTIMIZER_TARGETS[optimizer_name]


def _build_optimizer(
    cfg: dict[str, Any],
    customizer_config: TrainingStepConfig,
    *,
    max_steps: int,
    optimizer_target: str,
) -> None:
    """Write the optimizer and its learning-rate schedule."""
    warmup_steps = resolve_warmup_steps(
        warmup_steps=customizer_config.optimizer.warmup_steps,
        max_steps=max_steps,
    )

    cfg["optimizer"] = {
        "_target_": optimizer_target,
        "lr": customizer_config.optimizer.learning_rate,
        "weight_decay": customizer_config.optimizer.weight_decay,
        "betas": [customizer_config.optimizer.beta1, customizer_config.optimizer.beta2],
        "eps": customizer_config.optimizer.eps,  # Adam epsilon for numerical stability
        **(customizer_config.optimizer.fused_adam.model_dump() if customizer_config.optimizer.fused_adam else {}),
    }

    cfg["lr_scheduler"] = {
        "lr_decay_style": customizer_config.optimizer.lr_decay_style,
        "lr_warmup_steps": warmup_steps,
    }
    if customizer_config.optimizer.min_learning_rate:
        cfg["lr_scheduler"]["min_lr"] = customizer_config.optimizer.min_learning_rate


def _build_checkpoint(
    cfg: dict[str, Any],
    customizer_config: TrainingStepConfig,
    workspace_dir: Path,
) -> None:
    cfg["checkpoint"] = {
        "enabled": True,
        "model_save_format": "safetensors",
        "checkpoint_dir": str(workspace_dir / "checkpoints"),
        # Resume and rerun continue from the newest complete checkpoint. Naming it explicitly, rather
        # than leaving it unset, also makes a model config mismatch warn and restore instead of
        # silently starting over.
        "restore_from": "LATEST",
        "save_consolidated": True,
        # Required for models with quantized base weights (e.g., GPT-OSS)
        # Safe to enable even for non-quantized models
        "dequantize_base_checkpoint": True,
    }


def _build_peft(cfg: dict[str, Any], customizer_config: TrainingStepConfig) -> None:
    """Write the LoRA adapter config for both unmerged and merged LoRA."""
    if customizer_config.training.training_type not in (
        TrainingType.SFT,
        TrainingType.PARTIAL_SFT,
        TrainingType.DISTILLATION,
        TrainingType.PARTIAL_DISTILLATION,
    ):
        return
    if customizer_config.training.finetuning_type not in (
        FinetuningType.LORA,
        FinetuningType.LORA_MERGED,
    ):
        return

    lora = customizer_config.training.lora
    if lora is None:
        lora = LoRAConfig()
    peft_cfg: dict[str, Any] = {
        "_target_": "nemo_automodel.components._peft.lora.PeftConfig",
        "dim": lora.rank,
        "alpha": lora.alpha,
        "dropout": lora.dropout,
        "use_triton": lora.use_triton,
    }
    # Mutually exclusive in Automodel's PeftConfig, and the compiler guarantees at most
    # one is populated.
    if lora.target_modules:
        peft_cfg["target_modules"] = lora.target_modules
    if lora.exclude_modules:
        peft_cfg["exclude_modules"] = lora.exclude_modules
    # Automodel defaults this to on; forward the caller's choice either way, so an
    # explicit False actually turns it off instead of being dropped.
    if lora.use_memory_efficient_lora is not None:
        peft_cfg["use_memory_efficient_lora"] = lora.use_memory_efficient_lora
    cfg["peft"] = peft_cfg


def _build_integrations(
    cfg: dict[str, Any],
    customizer_config: TrainingStepConfig,
    job_ctx: NHXJobContext,
) -> None:
    """Attach WandB and MLflow when the runtime environment supplies credentials."""
    wandb_config = build_wandb_config(
        customizer_config=customizer_config,
        job_ctx=job_ctx,
        framework="automodel",
    )
    if wandb_config:
        # Automodel passes its own ``settings=`` to ``wandb.init``, so a ``settings`` entry here
        # would raise a duplicate-keyword TypeError. A self-hosted server reaches the workers as
        # WANDB_BASE_URL instead, which the launcher sets from ``_wandb_base_url``.
        settings = wandb_config.pop("settings", None) or {}
        if base_url := settings.get("base_url"):
            cfg["_wandb_base_url"] = base_url
        cfg["wandb"] = wandb_config
        logger.info(f"WandB enabled: project={wandb_config.get('project')}")

    mlflow_config = build_mlflow_config(
        customizer_config=customizer_config,
        job_ctx=job_ctx,
        framework="automodel",
    )
    if mlflow_config:
        cfg["mlflow"] = mlflow_config
        logger.info(f"MLflow enabled: {mlflow_config.get('tracking_uri')}")


def estimate_steps_per_epoch(
    *,
    train_samples: int,
    batch_size: int,
    packing_factor: float | None = None,
) -> int:
    """Estimate optimizer steps per epoch, accounting for sequence packing."""
    effective_packing_factor = packing_factor if packing_factor and packing_factor > 1 else 1.0
    return math.ceil(train_samples / (batch_size * effective_packing_factor))


def resolve_warmup_steps(*, warmup_steps: int, max_steps: int) -> int:
    """Return warmup steps that satisfy Automodel's ``lr_warmup_steps < lr_decay_steps``.

    A large global batch size can leave a run with fewer optimizer steps than the
    requested warmup. That is a schedule too short to warm up over rather than a
    misconfiguration, so warm up over the whole run instead of failing.
    """
    if warmup_steps <= 0:
        return warmup_steps

    if warmup_steps < max_steps:
        return warmup_steps

    clamped_warmup_steps = max(0, max_steps - 1)
    logger.warning(
        f"warmup_steps ({warmup_steps}) must be less than lr_decay_steps ({max_steps}); "
        f"clamping warmup_steps to {clamped_warmup_steps}"
    )
    return clamped_warmup_steps


def _configure_moe_backend(cfg: dict[str, Any], customizer_config: TrainingStepConfig) -> None:
    """
    Configure custom Automodel model implementations for MoE models.

    The model-spec task records the architecture name and expert count when it has them.
    A model entity with no spec leaves both unset; those fall back to AutoConfig.
    Only MoE models require additional backend and parallelizer configuration.

    Dense models like LlamaForCausalLM may have custom Automodel implementations
    (for combined QKV projections, etc.) but don't need MoE-specific config.

    This function:
    1. Detects if the model is an MoE model from the step config, or from AutoConfig
    2. Only for MoE: Configures the backend (torch dispatcher, i.e. DeepEP off, for stability)
    3. Only for MoE: Configures the parallelizer for expert distribution
    """
    architecture, num_experts = _recorded_or_loaded_moe_traits(customizer_config)
    if not architecture:
        logger.debug(
            "No architecture name on the step config for %s. Using the standard HuggingFace model implementation.",
            customizer_config.model.path,
        )
        return

    has_custom_impl = architecture in ModelRegistry.model_arch_name_to_cls

    if has_custom_impl:
        is_moe_model = num_experts is not None and num_experts > 1
        if is_moe_model:
            logger.info(
                f"Detected MoE model with custom Automodel implementation for architecture: {architecture}. "
                f"Adding MoE-specific configurations (num_experts={num_experts})."
            )

            # Validate MoE parallelism constraints.
            # Automodel's MoE parallelizer does not support tensor parallelism:
            #   assert tp_axis_name is None or world_mesh[tp_axis_name].size() == 1
            # See: nemo_automodel/components/moe/parallelizer.py
            p = customizer_config.parallelism
            total_gpus = p.num_nodes * p.num_gpus_per_node
            if total_gpus > 1:
                if p.tensor_parallel_size > 1:
                    raise ValueError(
                        f"Tensor parallelism (tensor_parallel_size={p.tensor_parallel_size}) is not supported for MoE models."
                    )
                ep = p.expert_parallel_size
                if ep is None or ep <= 1:
                    raise ValueError(
                        f"MoE model detected (num_experts={num_experts}) but expert_parallel_size "
                        f"is {ep or 'not set'}. Multi-GPU MoE training requires expert_parallel_size > 1."
                    )

            # Backend configuration for MoE models. DeepEP is disabled by default for
            # stability by routing tokens with the torch dispatcher; Automodel no longer
            # honors ``enable_deepep`` (it is ignored with a warning, and
            # ``enable_deepep=False`` used to mean ``dispatcher="torch"``). Anything the job
            # spec asked for explicitly wins -- this runs after _build_base_model, which
            # already wrote the requested settings.
            requested = cfg.setdefault("model", {}).get("backend", {})
            cfg["model"]["backend"] = {
                "_target_": _BACKEND_CONFIG_TARGET,
                "dispatcher": "torch",
                **{k: v for k, v in requested.items() if k != "_target_"},
            }

        else:
            logger.info(
                f"Detected custom Automodel implementation for architecture: {architecture}. "
                "Not an MoE model, skipping MoE-specific configurations."
            )
    else:
        logger.debug(
            "No custom Automodel implementation found for %s. Using standard HuggingFace model implementation.",
            architecture,
        )


def _config_value(config: Any, name: str) -> Any:
    return config.get(name) if isinstance(config, dict) else getattr(config, name, None)


def _expert_count_from_config(root: Any) -> int | None:
    """First positive expert count on the root config or a nested language config.

    Mirrors the model-spec checkpoint inspector: Nemotron Omni keeps
    ``n_routed_experts`` on a nested language config, which may be a dict or an object.
    """
    blocks = [root]
    seen = {id(root)}
    while blocks:
        block = blocks.pop(0)
        for key in ("num_local_experts", "num_experts", "n_routed_experts"):
            value = _config_value(block, key)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
        for key in ("text_config", "thinker_config", "language_config", "llm_config"):
            child = _config_value(block, key)
            if child is None or id(child) in seen or isinstance(child, (str, int, float, bool, list, tuple)):
                continue
            seen.add(id(child))
            blocks.append(child)
    return None


def _read_config_dict(model_path: str) -> dict[str, Any]:
    """The checkpoint's config file as written, without the config class's defaults.

    ``AutoConfig`` fills in class defaults: transformers' own ``NemotronHConfig`` reports
    ``n_routed_experts=8`` for a dense Nemotron-H checkpoint that sets no experts.
    """
    # Import here so test collection does not require transformers.
    from transformers import PretrainedConfig

    config, _ = PretrainedConfig.get_config_dict(model_path)
    return config


def _recorded_or_loaded_moe_traits(customizer_config: TrainingStepConfig) -> tuple[str | None, int | None]:
    """Architecture class and expert count. A class name plus an expert count skips the config read.

    A hub id or path contains ``/`` and is not a class, so the loaded architecture replaces it.
    A failed load leaves the recorded values in place.
    """
    architecture = customizer_config.model.checkpoint_model_name
    num_experts = customizer_config.model.num_experts
    # Hub ids and paths are not architecture classes.
    if architecture and "/" not in architecture and num_experts is not None:
        return architecture, num_experts

    try:
        hf_config = _read_config_dict(customizer_config.model.path)
    except Exception as exc:
        logger.warning(
            "Failed to check for custom model implementation: %s. Using standard HuggingFace model implementation.",
            exc,
        )
        return architecture, num_experts

    architectures = hf_config.get("architectures")
    loaded_architecture = architectures[0] if isinstance(architectures, (list, tuple)) and architectures else None
    if not isinstance(loaded_architecture, str):
        loaded_architecture = None
    loaded_experts = num_experts
    if loaded_experts is None:
        loaded_experts = _expert_count_from_config(hf_config)
    if loaded_architecture and (not architecture or "/" in architecture):
        architecture = loaded_architecture
    return architecture, loaded_experts


def _configure_datasets(
    cfg: dict[str, Any],
    customizer_config: TrainingStepConfig,
    prepared: PreparedDataset,
    seq_length: int,
    seed: int,
    recipe: TrainingRecipe = TrainingRecipe.SFT,
    retrieval_config: RetrievalConfig | None = None,
) -> None:
    """
    Configure dataset sections based on detected schema.

    Supports:
    - Chat format (OpenAI messages): Uses ChatDataset
    - SFT format (prompt/completion): Uses ColumnMappedTextInstructionDataset
    - Custom format (via prompt_template): Uses ColumnMappedTextInstructionDataset with custom columns
    - Embedding format (query/pos_doc/neg_doc): Uses inline retrieval dataset

    Args:
        cfg: Configuration dictionary to populate.
        customizer_config: Training step configuration.
        prepared: Prepared dataset with merged train/val files.
        seq_length: Effective sequence length for dataset configuration.
            When sequence packing is enabled, this is the pack size.
            Otherwise, this is the model's max_seq_length.
        seed: Random seed for reproducibility.
        recipe: Selected training recipe.
        retrieval_config: Retrieval model configuration (required for retrieval datasets).
    """
    train_file = prepared.train_file
    validation_file = prepared.validation_file

    # Detect schema from training data
    schema, column_keys = detect_dataset_schema(
        train_file,
        prompt_template=customizer_config.dataset.prompt_template,
    )

    is_retrieval = recipe in (TrainingRecipe.BI_ENCODER, TrainingRecipe.CROSS_ENCODER)

    # Validate the dataset against the selected recipe, not the checkpoint's original head.
    if is_retrieval and schema != DatasetSchema.EMBEDDING:
        raise ValueError(
            f"Recipe '{recipe.value}' requires a retrieval dataset, but the dataset "
            f"is in '{schema.value}' format. Retrieval recipes require 'query', 'pos_doc', "
            "and 'neg_doc' fields. Please provide a dataset in embedding format."
        )
    if schema == DatasetSchema.EMBEDDING and not is_retrieval:
        raise ValueError(
            "Dataset is in retrieval format (query/pos_doc/neg_doc), but the selected "
            f"recipe is '{recipe.value}'. Select 'bi_encoder' or 'cross_encoder'."
        )

    if schema == DatasetSchema.EMBEDDING:
        # Embedding/retrieval dataset - uses inline format directly
        if retrieval_config is None:
            raise ValueError("retrieval_config is required for retrieval dataset configuration")
        _configure_retrieval_dataset(
            cfg,
            customizer_config,
            train_file,
            validation_file,
            seed,
            retrieval_config,
            recipe,
        )
    elif schema == DatasetSchema.CHAT:
        # Chat dataset (OpenAI messages format)
        _configure_chat_dataset(cfg, customizer_config, train_file, validation_file, seq_length)
    else:
        # SFT/Custom dataset (prompt/completion or custom columns)
        assert column_keys is not None, "column_keys must be set for SFT/CUSTOM schema"
        question_col, answer_col = column_keys
        _configure_sft_dataset(
            cfg,
            customizer_config,
            train_file,
            validation_file,
            question_col,
            answer_col,
            seq_length,
        )


def _configure_chat_dataset(
    cfg: dict[str, Any],
    customizer_config: TrainingStepConfig,
    train_file: Path,
    val_file: Path,
    seq_length: int,
) -> None:
    """Configure ChatDataset for OpenAI messages format."""
    logger.info(f"Configuring ChatDataset for chat format data with seq_length={seq_length}")

    # Resolve chat template using priority-based selection:
    # 1. Fileset metadata chat_template (from model entity spec, highest priority)
    # 2. Custom template from DEFAULT_CHAT_TEMPLATES (if model.name matches)
    # 3. Model's built-in tokenizer template (fallback)
    chat_template = resolve_chat_template(
        model_path=customizer_config.model.path,
        model_name=customizer_config.model.name,
        user_template=customizer_config.model.chat_template,
    )
    pp_enabled = customizer_config.parallelism.pipeline_parallel_size > 1
    # Note: "split" is required by Automodel's pack_dataset() when sequence packing is enabled.
    # Without it, build_dataloader() raises AttributeError accessing cfg_ds.split.
    cfg["dataset"] = {
        "_target_": "nemo_automodel.components.datasets.llm.chat_dataset.ChatDataset",
        "path_or_dataset_id": str(train_file),
        "split": "train",
        "seq_length": seq_length,
        "padding": "do_not_pad" if not pp_enabled else "max_length",
    }
    cfg["validation_dataset"] = {
        "_target_": "nemo_automodel.components.datasets.llm.chat_dataset.ChatDataset",
        "path_or_dataset_id": str(val_file),
        "split": "validation",
        "seq_length": seq_length,
        "padding": "do_not_pad" if not pp_enabled else "max_length",
    }
    if customizer_config.dataset.mask_generation_prompt:
        cfg["dataset"]["mask_generation_prompt"] = True
        cfg["validation_dataset"]["mask_generation_prompt"] = True

    # Add chat template if available
    if chat_template:
        cfg["dataset"]["chat_template"] = chat_template
        cfg["validation_dataset"]["chat_template"] = chat_template
        logger.info("Added chat template to dataset config")
    else:
        logger.warning("No chat template found - ChatDataset may fail")

    # Store resolved template in config for checkpoint processing
    # This ensures the same template is used during training and applied to output
    cfg["_resolved_chat_template"] = chat_template


def _configure_sft_dataset(
    cfg: dict[str, Any],
    customizer_config: TrainingStepConfig,
    train_file: Path,
    val_file: Path,
    question_col: str,
    answer_col: str,
    seq_length: int,
) -> None:
    """Configure ColumnMappedTextInstructionDataset for SFT/custom format."""
    if customizer_config.dataset.mask_generation_prompt:
        raise ValueError(
            "mask_generation_prompt applies to chat-format (messages) data; this dataset has prompt/completion rows."
        )
    logger.info(
        f"Configuring SFT dataset with columns: question={question_col}, answer={answer_col}, seq_length={seq_length}"
    )
    pp_enabled = customizer_config.parallelism.pipeline_parallel_size > 1
    # Note: "split" is required by Automodel's pack_dataset() when sequence packing is enabled.
    # Without it, build_dataloader() raises AttributeError accessing cfg_ds.split.
    cfg["dataset"] = {
        "_target_": "nemo_automodel.components.datasets.llm.column_mapped_text_instruction_dataset.ColumnMappedTextInstructionDataset",
        "path_or_dataset_id": str(train_file),
        "split": "train",
        "column_mapping": {
            "question": question_col,
            "answer": answer_col,
        },
        "seq_length": seq_length,
        "answer_only_loss_mask": True,
        "padding": "do_not_pad" if not pp_enabled else "max_length",
        "truncation": "longest_first",
    }
    cfg["validation_dataset"] = {
        "_target_": "nemo_automodel.components.datasets.llm.column_mapped_text_instruction_dataset.ColumnMappedTextInstructionDataset",
        "path_or_dataset_id": str(val_file),
        "split": "validation",
        "column_mapping": {
            "question": question_col,
            "answer": answer_col,
        },
        "seq_length": seq_length,
        "answer_only_loss_mask": True,
        "padding": "do_not_pad" if not pp_enabled else "max_length",
        "truncation": "longest_first",
    }


def _configure_retrieval_dataset(
    cfg: dict[str, Any],
    customizer_config: TrainingStepConfig,
    train_file: Path,
    val_file: Path,
    seed: int,
    retrieval_config: RetrievalConfig,
    recipe: TrainingRecipe,
) -> None:
    """Configure inline retrieval data for bi-encoder or cross-encoder training.

    Uses Automodel's inline retrieval dataset format which directly accepts
    Customizer's embedding format without conversion:
        {"query": "...", "pos_doc": "...", "neg_doc": ["...", "..."]}

    This uses retrieval_dataset_inline.make_retrieval_dataset which handles:
        - Loading inline text directly from JSONL
        - BiEncoderCollator for tokenization and batching

    Args:
        cfg: Configuration dictionary to populate.
        customizer_config: Training step configuration.
        train_file: Path to training JSONL file.
        val_file: Path to validation JSONL file.
        seed: Random seed for reproducibility.
        retrieval_config: Retrieval dataset, collator, and export configuration.
    """

    model_type = "bi_encoder" if recipe == TrainingRecipe.BI_ENCODER else "cross_encoder"
    causal_reranker = (
        causal_reranker_class(customizer_config.model.path, trust_remote_code=customizer_config.model.trust_remote_code)
        if recipe == TrainingRecipe.CROSS_ENCODER
        else None
    )
    if recipe == TrainingRecipe.BI_ENCODER:
        collator_target = "nemo_automodel.components.datasets.llm.BiEncoderCollator"
    elif causal_reranker is not None:
        # The reranker's own prompt, so training reads the yes/no logits where the model and vLLM's
        # template for it expect them. Resolved here so an unknown reranker fails before data loads.
        collator_target = causal_reranker_collator(causal_reranker)
    else:
        collator_target = "nemo_automodel.components.datasets.llm.CrossEncoderCollator"
    logger.info(
        "Configuring %s dataset with train_n_passages=%s",
        model_type,
        retrieval_config.train_n_passages,
    )

    def collator_config(*, validation: bool = False) -> dict[str, Any]:
        if recipe == TrainingRecipe.CROSS_ENCODER:
            reranker: dict[str, Any] = {
                "_target_": collator_target,
                "rerank_max_length": retrieval_config.passage_max_length,
                "pad_to_multiple_of": 8,
            }
            if causal_reranker is None:
                # A causal reranker's collator writes its own prompt and takes no prompt_template.
                reranker["prompt_template"] = "question:{query} \n \n passage:{passage}"
            return reranker
        result: dict[str, Any] = {
            "_target_": collator_target,
            "q_max_len": retrieval_config.query_max_length,
            "p_max_len": retrieval_config.passage_max_length,
            "query_prefix": _collator_prefix(retrieval_config.query_prefix),
            "passage_prefix": _collator_prefix(retrieval_config.passage_prefix),
            "pad_to_multiple_of": 8,
        }
        if validation:
            result["padding"] = "longest"
        return result

    cfg["dataloader"] = {
        "_target_": "torchdata.stateful_dataloader.StatefulDataLoader",
        "dataset": {
            "_target_": "nemo_automodel.components.datasets.llm.retrieval_dataset_inline.make_retrieval_dataset",
            "model_type": model_type,
            "data_dir_list": [str(train_file)],
            "data_type": "train",
            "n_passages": retrieval_config.train_n_passages,
            "seed": seed,
            # Automodel's do_shuffle reorders the training examples once up front and the
            # dataloader reorders them every epoch; shuffle=false must turn off both.
            "do_shuffle": customizer_config.dataset.shuffle,
        },
        "collate_fn": collator_config(),
        "shuffle": customizer_config.dataset.shuffle,
        "num_workers": 0,
    }

    if val_file and val_file.exists():
        cfg["validation_dataloader"] = {
            "_target_": "torchdata.stateful_dataloader.StatefulDataLoader",
            "dataset": {
                "_target_": "nemo_automodel.components.datasets.llm.retrieval_dataset_inline.make_retrieval_dataset",
                "model_type": model_type,
                "data_dir_list": [str(val_file)],
                "data_type": "eval",
                "n_passages": retrieval_config.train_n_passages,
                "eval_negative_size": get_eval_negative_size(retrieval_config),
                "seed": seed,
                "do_shuffle": False,
            },
            "collate_fn": collator_config(validation=True),
            "batch_size": customizer_config.batch.micro_batch_size,
            "shuffle": False,
            "num_workers": 0,
        }


def _verify_tokenizer_compatibility(student_path: str, teacher_path: str, trust_remote_code: bool = False) -> None:
    """
    Verify that student and teacher models have compatible tokenizers.

    Knowledge distillation requires the student and teacher to have the same
    vocabulary so their logit spaces are aligned. This check prevents subtle
    bugs where training appears to work but produces garbage outputs.

    Raises:
        ValueError: If tokenizers are incompatible
    """
    # Import here to avoid ModuleNotFoundError in environments where
    # transformers is not installed (e.g., during test collection)
    from transformers import AutoTokenizer

    try:
        student_tokenizer = AutoTokenizer.from_pretrained(student_path, trust_remote_code=trust_remote_code)
        teacher_tokenizer = AutoTokenizer.from_pretrained(teacher_path, trust_remote_code=trust_remote_code)

        if student_tokenizer.vocab_size != teacher_tokenizer.vocab_size:
            raise ValueError(
                f"Tokenizer vocabulary size mismatch: student has {student_tokenizer.vocab_size} tokens, "
                f"teacher has {teacher_tokenizer.vocab_size} tokens. "
                "Knowledge distillation requires matching vocabularies."
            )

        # Optional: Could also check for specific token mismatches
        logger.info(f"Tokenizer compatibility verified: both models have vocab_size={student_tokenizer.vocab_size}")

    except Exception as e:
        if "vocabulary size mismatch" in str(e):
            raise
        # Log but don't fail for other tokenizer loading issues
        # (e.g., network issues, missing files) - the training will fail later with a clearer error
        logger.warning(f"Could not verify tokenizer compatibility: {e}")


def _module_selector_freeze_config(customizer_config: TrainingStepConfig) -> dict[str, list[dict[str, str]]]:
    """The job's freeze_modules / unfreeze_modules in Automodel's freeze_config form."""
    training = customizer_config.training
    freeze_config: dict[str, list[dict[str, str]]] = {}
    for key, selectors in (
        ("freeze_modules", training.freeze_modules),
        ("unfreeze_modules", training.unfreeze_modules),
    ):
        if selectors:
            freeze_config[key] = [selector.model_dump(exclude_none=True) for selector in selectors]
    return freeze_config


def _configure_kd(cfg: dict[str, Any], customizer_config: TrainingStepConfig, trust_remote_code: bool = False) -> None:
    """
    Configure Knowledge Distillation for Automodel's KD recipe.

    Automodel's KnowledgeDistillationRecipeForNextTokenPrediction requires:
    - teacher_model: Frozen teacher model for soft targets
    - kd_ratio: Balance between CE and KD loss (0=CE only, 1=KD only)
    - kd_loss_fn: KL-divergence loss with temperature scaling
    - offload_teacher_model: Optional CPU offloading for memory efficiency
    """
    kd_config = customizer_config.training.kd
    if not kd_config or not kd_config.teacher_model:
        raise ValueError(
            "Knowledge distillation requires training.kd.teacher to be set. "
            "Ensure the job input includes a teacher model."
        )

    # Verify tokenizer compatibility before proceeding
    _verify_tokenizer_compatibility(
        customizer_config.model.path,
        kd_config.teacher_model.path,
        trust_remote_code=trust_remote_code,
    )

    # Teacher model (frozen, same architecture loading as student)
    # Use teacher's precision if specified, otherwise fall back to student's precision
    teacher_precision = kd_config.teacher_model.precision or customizer_config.model.precision
    cfg["teacher_model"] = {
        "_target_": "nemo_automodel.NeMoAutoModelForCausalLM.from_pretrained",
        "pretrained_model_name_or_path": kd_config.teacher_model.path,
        "torch_dtype": teacher_precision.to_torch_dtype() if teacher_precision else "auto",
        "attn_implementation": kd_config.teacher_model.attn_implementation,
        "trust_remote_code": kd_config.teacher_model.trust_remote_code,
    }

    # KD loss function with temperature
    cfg["kd_loss_fn"] = {
        "_target_": "nemo_automodel.components.loss.kd_loss.KDLoss",
        "ignore_index": -100,
        "temperature": kd_config.temperature,
        "fp32_upcast": True,  # Recommended for numerical stability
    }

    # KD ratio (blend between CE and KD loss)
    cfg["kd_ratio"] = kd_config.ratio

    # Optional: Offload teacher to CPU for memory efficiency
    if kd_config.offload_teacher:
        cfg["offload_teacher_model"] = True
        logger.info("Teacher model will be offloaded to CPU between forward passes")


def get_eval_negative_size(retrieval_config: RetrievalConfig) -> int:
    """Get the effective eval_negative_size value from the retrieval config.

    Returns the user-specified eval_negative_size if set, otherwise defaults
    to train_n_passages - 1 for consistent train/eval behavior.

    The -1 relationship exists because:
    - train_n_passages = total passages = 1 positive + N negatives
    - eval_negative_size = just the negative count = N
    - So: eval_negative_size = train_n_passages - 1 (subtracting the positive)

    Example: train_n_passages=5 (1 pos + 4 neg) -> eval_negative_size=4
    """
    if retrieval_config.eval_negative_size is not None:
        return retrieval_config.eval_negative_size
    return retrieval_config.train_n_passages - 1
