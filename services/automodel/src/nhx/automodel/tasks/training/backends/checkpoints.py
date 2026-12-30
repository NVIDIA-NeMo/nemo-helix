# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Checkpoint processing for Automodel backend.

This module handles:
- Finding the best checkpoint after training
- LoRA adapter merging
- Chat template preservation
- FSDP2 architecture fix
- HF export and format conversion
- ONNX export for embedding and cross-encoder models

Supports LLM, embedding (biencoder), and cross-encoder models through unified functions.
"""

import json
import logging
import re
import shutil
import sys
from collections.abc import Mapping
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from shutil import copytree
from typing import Any

from nhx.automodel.tasks.training.backends.registry import (
    is_causal_reranker_checkpoint,
    uses_custom_automodel_impl,
)
from nhx.automodel.tasks.training.chat_templates import (
    apply_chat_template_to_checkpoint,
    resolve_chat_template,
)
from nhx.automodel.tasks.training.schemas import (
    CheckpointFormat,
    CheckpointInfo,
    CheckpointSelection,
    ExportConfig,
    FinetuningType,
    Precision,
    RetrievalConfig,
    TrainingStepConfig,
)
from nhx.customization_common.training.lora import merge_lora_adapter

logger = logging.getLogger(__name__)

CHECKPOINT_STATS_FILENAME = "checkpoint_stats.json"


class ModelType(StrEnum):
    """Type of model for checkpoint processing."""

    LLM = "llm"
    EMBEDDING = "embedding"
    CROSS_ENCODER = "cross_encoder"


def extract_precision_from_model_config(model_path: str | Path) -> Precision | None:
    """
    Extract precision from a HuggingFace model's config.json.

    HuggingFace models store their dtype in config.json (e.g., "bfloat16"): transformers v5
    writes it as ``dtype``, v4 as ``torch_dtype``. This function reads that value and maps it
    to our Precision enum.

    This is used to determine the actual training precision when "auto" was used
    for torch_dtype. The precision comes from the base model's config, not from
    the output checkpoint (which may only contain adapter weights for LoRA).

    Args:
        model_path: Path to the model directory containing config.json

    Returns:
        Precision enum value if found, None otherwise
    """
    config_path = Path(model_path) / "config.json"
    if not config_path.exists():
        logger.warning(f"config.json not found at {config_path}, cannot extract precision")
        return None

    try:
        with open(config_path, "r") as f:
            config = json.load(f)

        torch_dtype = config.get("dtype") or config.get("torch_dtype")
        if torch_dtype is None:
            logger.warning("Neither dtype nor torch_dtype is set in config.json")
            return None

        try:
            precision = Precision.from_hf_dtype(torch_dtype)
            logger.info(f"Extracted precision from model config: {torch_dtype} -> {precision.value}")
            return precision
        except ValueError:
            logger.warning(f"Unknown torch_dtype '{torch_dtype}' in config.json, cannot map to Precision")
            return None

    except (json.JSONDecodeError, IOError) as e:
        logger.warning(f"Failed to read config.json: {e}")
        return None


_SAFETENSORS_FLOAT_DTYPES = {"BF16": "bfloat16", "F16": "float16", "F32": "float32"}


def auto_torch_dtype(model_path: str | Path) -> str:
    """The dtype that ``torch_dtype: "auto"`` resolves to for a checkpoint.

    Like transformers: the dtype config.json declares, else that of the stored weights.
    """
    declared = extract_precision_from_model_config(model_path)
    if declared is not None and declared != Precision.FP8:
        return declared.to_torch_dtype()
    for shard in sorted(Path(model_path).glob("*.safetensors")):
        with shard.open("rb") as f:
            header = json.loads(f.read(int.from_bytes(f.read(8), "little")))
        for entry in header.values():
            if isinstance(entry, dict) and entry.get("dtype") in _SAFETENSORS_FLOAT_DTYPES:
                return _SAFETENSORS_FLOAT_DTYPES[entry["dtype"]]
    return "float32"


# config.json keys of causal LMs that rescale the logits after the LM head (Granite ``logits_scaling``,
# Cohere ``logit_scale``). A loss that takes hidden states and the raw head weight skips that step.
_LOGIT_RESCALING_KEYS = ("logits_scaling", "logit_scale", "output_multiplier")


# Poolings the ONNX export and the Sentence Transformers files can express. Automodel also
# accepts others (weighted_avg, colbert, multi_vector) from a base config.json.
_DECLARABLE_POOLINGS = ("avg", "cls", "last")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def logit_post_processing(model_path: str | Path) -> tuple[float | None, tuple[str, ...]]:
    """The ``final_logit_softcapping`` cap and the logit-rescaling keys a checkpoint's ``config.json`` sets.

    A multimodal config keeps them under ``text_config``. Neutral rescaling values (1) are not reported.
    """
    config = _read_json(Path(model_path) / "config.json") or {}
    text = config.get("text_config") or config
    rescaling = tuple(key for key in _LOGIT_RESCALING_KEYS if text.get(key) not in (None, 1, 1.0))
    return text.get("final_logit_softcapping") or None, rescaling


def _automodel_bi_encoder_pooling(model_path: str, pooling: str | None, normalize: bool | None) -> tuple[str, bool]:
    """The pooling and L2 normalization Automodel's bi-encoder uses for this base and these job values.

    The same functions ``BiEncoderModel.build`` calls: the job's values win, then the base's
    Sentence Transformers files, then its ``config.json`` ``pooling``, then avg with normalization.
    They also reject Sentence Transformers files Automodel can't train with. Helix always passes a
    downloaded checkpoint, so the lookup never reaches the Hub.

    Training image only: it imports ``nemo_automodel`` and ``transformers``.
    """
    from nemo_automodel._transformers.retrieval import _resolve_bi_encoder_options
    from nemo_automodel._transformers.sentence_transformer_export import _load_sentence_transformer_wrapper_options
    from transformers import PretrainedConfig

    config = PretrainedConfig.from_dict(_read_json(Path(model_path) / "config.json") or {})
    saved = _load_sentence_transformer_wrapper_options(model_path, {"local_files_only": True})
    return _resolve_bi_encoder_options(config, saved, pooling, normalize)


def embedding_pooling(customizer_config: TrainingStepConfig) -> tuple[str, bool]:
    """The pooling and L2 normalization a bi_encoder job trains with, as Automodel decides them.

    Unset ``retrieval.pooling`` and ``retrieval.normalize`` keep what the base was pretrained with,
    because training with another pooling starts from embeddings the model never learned. Training,
    the ONNX export, and the Sentence Transformers files all use this, so the served model pools
    the way it trained.
    """
    retrieval = customizer_config.retrieval or RetrievalConfig()
    pooling, normalize = _automodel_bi_encoder_pooling(
        customizer_config.model.path, retrieval.pooling, retrieval.normalize
    )
    if pooling not in _DECLARABLE_POOLINGS:
        raise ValueError(
            f"The base checkpoint pools with {pooling!r}; Helix trains embedders with "
            f"{', '.join(_DECLARABLE_POOLINGS)}. Set training.retrieval.pooling."
        )
    return pooling, normalize


def trained_automodel_model_class(customizer_config: TrainingStepConfig) -> bool:
    """Whether Automodel trained its own implementation rather than the HF class.

    Its implementations save adapters under the module names of transformers' own class
    for the model type. With ``override_custom_impl`` it trains the HF class the job
    loads, remote code included, and the adapter follows that class's names.
    """
    if customizer_config.model.override_custom_impl:
        return False
    try:
        config = json.loads((Path(customizer_config.model.path) / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    architectures = config.get("architectures") if isinstance(config, dict) else None
    return bool(architectures) and uses_custom_automodel_impl(architectures[0])


def extract_step_number(path: Path) -> int:
    """Extract step number from directory name like 'epoch_0_step_99'"""
    match = re.search(r"step_(\d+)", path.name)
    return int(match.group(1)) if match else -1


def get_model_dir_from_checkpoint(checkpoint_dir: Path, is_peft: bool) -> Path:
    """
    Extract model directory from checkpoint directory.
    """
    if is_peft:
        # For LoRA, checkpoint is saved directly under model/ directory
        model_dir = checkpoint_dir / "model"
        if model_dir.exists() and model_dir.is_dir():
            logger.info(f"Found LoRA checkpoint at: {model_dir}")
            return model_dir.resolve()
    else:
        # For full-sft, check for consolidated directory first
        consolidated_dir = checkpoint_dir / "model" / "consolidated"
        if consolidated_dir.exists() and consolidated_dir.is_dir():
            logger.info(f"Found consolidated checkpoint at: {consolidated_dir}")
            return consolidated_dir.resolve()

        # Fallback to model/ directory if consolidated doesn't exist
        model_dir = checkpoint_dir / "model"
        if model_dir.exists() and model_dir.is_dir():
            logger.info(f"Found sharded checkpoint at: {model_dir}")
            return model_dir.resolve()

    raise FileNotFoundError(f"Model directory not found in checkpoint {checkpoint_dir}")


def _resolve_checkpoint_link(
    workspace_dir: Path,
    config: TrainingStepConfig,
    link_names: tuple[str, ...],
    model_type: ModelType = ModelType.LLM,
) -> Path:
    """Resolve Automodel checkpoint symlinks in order, then fall back to the highest step."""
    base_dir = workspace_dir / "checkpoints"
    is_peft = config.training.finetuning_type in (FinetuningType.LORA, FinetuningType.LORA_MERGED)
    type_label = "" if model_type == ModelType.LLM else model_type.value

    for link_name in link_names:
        link = base_dir / link_name
        if link.exists() and link.is_symlink():
            try:
                target = link.resolve()
                if target.exists():
                    logger.info(f"Using {link_name} {type_label} checkpoint: {target.name}".replace("  ", " "))
                    return get_model_dir_from_checkpoint(target, is_peft)
            except Exception as e:
                logger.warning(f"Failed to resolve {link_name} symlink: {e}")

    # Fallback: scan directories
    epoch_step_dirs = list(base_dir.glob("epoch_*_step_*"))
    if not epoch_step_dirs:
        raise FileNotFoundError(f"No {type_label} checkpoint directories found in {base_dir}".replace("  ", " "))

    latest_checkpoint = max(epoch_step_dirs, key=extract_step_number)
    logger.info(f"Using latest {type_label} checkpoint by step number: {latest_checkpoint.name}".replace("  ", " "))
    return get_model_dir_from_checkpoint(latest_checkpoint, is_peft)


def find_selected_checkpoints(
    workspace_dir: Path,
    config: TrainingStepConfig,
    model_type: ModelType = ModelType.LLM,
) -> dict[str, Path]:
    """Resolve the configured checkpoint selection in publication order."""
    selection = config.schedule.checkpoint_selection
    if selection == CheckpointSelection.BEST:
        return {"best": _resolve_checkpoint_link(workspace_dir, config, ("LOWEST_VAL", "LATEST"), model_type)}
    if selection == CheckpointSelection.LAST:
        return {"last": _resolve_checkpoint_link(workspace_dir, config, ("LATEST",), model_type)}
    return {
        "best": _resolve_checkpoint_link(workspace_dir, config, ("LOWEST_VAL", "LATEST"), model_type),
        "last": _resolve_checkpoint_link(workspace_dir, config, ("LATEST",), model_type),
    }


def fix_fsdp2_architecture(model_path: Path) -> None:
    """
    Fix FSDP2 architecture naming issue in HuggingFace config.

    FSDP2 adds "FSDP" prefix to architecture names (e.g., "FSDPLlamaForCausalLM"
    instead of "LlamaForCausalLM"). This function removes that prefix to ensure
    the checkpoint is compatible with standard HuggingFace/vLLM loading.

    Reference: https://github.com/huggingface/transformers/commit/dc262ee6f57f2154f5233e53482da14dbe3be834
    """
    config_path = model_path / "config.json"
    if not config_path.exists():
        logger.warning(f"config.json not found at {config_path}, skipping FSDP2 fix")
        return

    with open(config_path, "r") as f:
        config = json.load(f)

    if "architectures" not in config:
        return

    original_archs = config["architectures"]
    fixed_archs = [arch.removeprefix("FSDP") for arch in original_archs]

    if original_archs != fixed_archs:
        config["architectures"] = fixed_archs
        with open(config_path, "w") as f:
            json.dump(config, f, indent=2)
        logger.info(f"Fixed FSDP2 architecture names: {original_archs} -> {fixed_archs}")


_ENCODER_KEEP_KEYS = ("is_causal", "pooling", "temperature")


def sanitize_encoder_hf(output_path: Path, base_model_path: Path) -> None:
    """Rewrite a published encoder HF tree to the base architecture.

    Restores ``model_type`` and ``architectures`` from the base checkpoint, drops
    ``auto_map``, and deletes Python files in *output_path* that the base tree
    does not ship. Encoder serving fields (``is_causal``, ``pooling``,
    ``temperature``) already on the trained config are preserved.

    Callers must skip this when the job has ``trust_remote_code=true``. This
    helper does not read that flag. Custom files remain required to *trace* ONNX
    from a training checkpoint; sanitize only the published HF directory.

    Args:
        output_path: HuggingFace checkpoint directory to rewrite (fileset root
            before restructure, or ``alternates/hf`` for an ONNX-primary fileset).
        base_model_path: Base HuggingFace directory whose architecture identity
            is restored.
    """
    output_path = Path(output_path)
    base_model_path = Path(base_model_path)
    output_config_path = output_path / "config.json"
    base_config_path = base_model_path / "config.json"
    if not output_config_path.exists() or not base_config_path.exists():
        logger.warning(
            "Skipping encoder HF sanitize: missing config.json (output=%s exists=%s, base=%s exists=%s)",
            output_config_path,
            output_config_path.exists(),
            base_config_path,
            base_config_path.exists(),
        )
        return

    with open(output_config_path) as f:
        config = json.load(f)
    with open(base_config_path) as f:
        base_config = json.load(f)

    kept = {key: config[key] for key in _ENCODER_KEEP_KEYS if key in config}
    if "model_type" in base_config:
        config["model_type"] = base_config["model_type"]
    if "architectures" in base_config:
        config["architectures"] = base_config["architectures"]
    config.pop("auto_map", None)
    config.update(kept)

    with open(output_config_path, "w") as f:
        json.dump(config, f, indent=2)
        f.write("\n")

    base_py = {path.relative_to(base_model_path) for path in base_model_path.rglob("*.py") if path.is_file()}
    for py_file in output_path.rglob("*.py"):
        if not py_file.is_file():
            continue
        relative = py_file.relative_to(output_path)
        if relative not in base_py:
            py_file.unlink()
            logger.info("Removed encoder custom code not present in the base checkpoint: %s", relative)

    logger.info(
        "Sanitized encoder HF checkpoint at %s to model_type=%s architectures=%s",
        output_path,
        config.get("model_type"),
        config.get("architectures"),
    )


def _trained_prompt(prefix: str) -> str:
    """The text training put before each query or passage: Automodel's collator adds a space after the prefix."""
    prefix = prefix.rstrip(" ")
    return f"{prefix} " if prefix else ""


def declare_embedding_pooling(output_path: Path, customizer_config: TrainingStepConfig) -> None:
    """Record the embedder's trained pooling where servers read it.

    vLLM, Sentence Transformers, and TEI read an embedder's pooling from the Sentence Transformers
    files (``modules.json``, ``1_Pooling/config.json``). For Llama bidirectional models vLLM uses
    ``config.json``'s ``pooling`` instead. Without either, vLLM pools the last token, which a
    mean-pooled model wasn't trained for, and retrieval quality collapses. Automodel writes both on
    full-weight saves, so this does nothing when ``modules.json`` exists; Helix's LoRA merge saves
    the base's ``config.json`` and no Sentence Transformers files.

    The files describe the trained model: its pooling and normalization (``embedding_pooling``) and
    the job's query and passage prefixes as prompts. Only ``max_seq_length`` comes from the base,
    because fine-tuning doesn't change it. The layout matches the supported base checkpoints.
    """
    output_path = Path(output_path)
    if (output_path / "modules.json").exists():
        return
    retrieval = customizer_config.retrieval or RetrievalConfig()
    pooling, normalize = embedding_pooling(customizer_config)
    config = _read_json(output_path / "config.json") or {}
    hidden_size = config.get("hidden_size") or (config.get("text_config") or {}).get("hidden_size")
    if not isinstance(hidden_size, int):
        raise ValueError(f"Cannot declare embedding pooling: no hidden_size in {output_path / 'config.json'}.")

    modules = [
        {"idx": 0, "name": "0", "path": "", "type": "sentence_transformers.models.Transformer"},
        {"idx": 1, "name": "1", "path": "1_Pooling", "type": "sentence_transformers.models.Pooling"},
    ]
    if normalize:
        modules.append({"idx": 2, "name": "2", "path": "2_Normalize", "type": "sentence_transformers.models.Normalize"})
    files: dict[str, Any] = {
        "modules.json": modules,
        "1_Pooling/config.json": {
            "word_embedding_dimension": hidden_size,
            "pooling_mode_cls_token": pooling == "cls",
            "pooling_mode_mean_tokens": pooling == "avg",
            "pooling_mode_max_tokens": False,
            "pooling_mode_mean_sqrt_len_tokens": False,
            "pooling_mode_weightedmean_tokens": False,
            "pooling_mode_lasttoken": pooling == "last",
            "include_prompt": True,
        },
        "config_sentence_transformers.json": {
            "prompts": {
                "query": _trained_prompt(retrieval.query_prefix),
                "document": _trained_prompt(retrieval.passage_prefix),
            },
            "default_prompt_name": None,
            "similarity_fn_name": "cosine" if normalize else "dot",
        },
    }
    base_settings = _read_json(Path(customizer_config.model.path) / "sentence_bert_config.json")
    if isinstance(base_settings, dict) and base_settings.get("max_seq_length"):
        files["sentence_bert_config.json"] = {"max_seq_length": base_settings["max_seq_length"], "do_lower_case": False}
    files["config.json"] = {**config, "pooling": pooling}
    for name, content in files.items():
        (output_path / name).parent.mkdir(parents=True, exist_ok=True)
        (output_path / name).write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")
    logger.info("Declared %s pooling, normalize=%s in %s", pooling, normalize, output_path)


def copy_auto_map_code(output_path: Path, base_model_path: Path) -> None:
    """Copy the code files a published checkpoint's ``auto_map`` relies on from the base checkpoint.

    A checkpoint that loads through remote code, such as a ``llama_bidirec`` reranker, keeps the
    base's ``auto_map``, but neither Automodel's save nor a merge writes the code files. Without them
    ``AutoConfig`` cannot load the published checkpoint. When ``auto_map`` names a module in this
    checkpoint, every base Python file the output lacks is copied, so the module's relative imports
    come too. A reference into another repository (``repo--module.Class``) needs no local file.

    Args:
        output_path: HuggingFace checkpoint directory being published.
        base_model_path: Base HuggingFace directory the job trained from.
    """
    output_path = Path(output_path)
    base_model_path = Path(base_model_path)
    config_path = output_path / "config.json"
    if not config_path.is_file():
        return
    with open(config_path) as f:
        auto_map = json.load(f).get("auto_map") or {}

    references = [ref for value in auto_map.values() for ref in (value if isinstance(value, list) else [value])]
    modules = {ref.rsplit(".", 1)[0] for ref in references if isinstance(ref, str) and "--" not in ref}
    if not modules:
        return

    for source in sorted(base_model_path.rglob("*.py")):
        target = output_path / source.relative_to(base_model_path)
        if source.is_file() and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            logger.info("Copied custom code referenced by auto_map from the base checkpoint: %s", target.name)
    for module in sorted(modules):
        if not (output_path / Path(*module.split("."))).with_suffix(".py").is_file():
            logger.warning("auto_map names module %s, which neither the checkpoint nor its base ships", module)


def merge_lora_embedding_adapter(
    adapter_path: Path,
    base_model_path: str,
    output_path: Path,
    trust_remote_code: bool,
) -> None:
    """Merge a LoRA adapter into a base embedding model.

    This intentionally mirrors the logic in Automodel's `tools/merge_lora.py`,
    but is implemented locally because the customizer container may not have
    that module on `PYTHONPATH`.

    Args:
        adapter_path: Path to the PEFT adapter directory.
        base_model_path: HuggingFace model name or path for the base encoder.
        output_path: Where to write the merged model.
        trust_remote_code: Job flag for loading the *base* fileset.
    """
    try:
        import gc

        import torch
        from peft import PeftModel
        from transformers import AutoModel, AutoTokenizer
    except ImportError as e:
        raise ImportError(
            "LoRA merge requires 'peft' and 'transformers' packages. Ensure they are installed in the container."
        ) from e

    logger.info("Merging embedding LoRA adapter from %s with base model %s", adapter_path, base_model_path)

    # Use scratch directory if available for better I/O performance
    tmp_path = Path("/scratch/merged_lora") if Path("/scratch").is_dir() else Path("/tmp/merged_lora")
    shutil.rmtree(tmp_path, ignore_errors=True)
    tmp_path.mkdir(parents=True, exist_ok=True)
    model = None
    try:
        logger.info("Loading base model (AutoModel): %s", base_model_path)
        model = AutoModel.from_pretrained(
            base_model_path,
            torch_dtype=torch.float16,
            device_map="auto",
            trust_remote_code=trust_remote_code,
        )

        logger.info("Loading adapter from %s", adapter_path)
        model = PeftModel.from_pretrained(model, str(adapter_path))

        logger.info("Merging adapter into base model")
        model = model.merge_and_unload()

        logger.info("Saving merged model to %s", tmp_path)
        model.save_pretrained(tmp_path, safe_serialization=True)

        try:
            tokenizer = AutoTokenizer.from_pretrained(base_model_path, trust_remote_code=trust_remote_code)
            tokenizer.save_pretrained(tmp_path)
            logger.info("Tokenizer saved to %s", tmp_path)
        except Exception as e:
            logger.warning("Could not save tokenizer: %s", e)

        output_path.mkdir(parents=True, exist_ok=True)
        copytree(tmp_path, output_path, dirs_exist_ok=True)
        logger.info("Successfully merged embedding LoRA adapter to %s", output_path)

    finally:
        shutil.rmtree(tmp_path, ignore_errors=True)
        torch.cuda.empty_cache()
        gc.collect()


def merge_lora_cross_encoder_adapter(
    adapter_path: Path,
    base_model_path: str,
    output_path: Path,
    trust_remote_code: bool,
) -> None:
    """Merge a LoRA adapter into a cross-encoder (sequence-classification) base model."""
    try:
        import gc

        import torch
        from peft import PeftConfig, PeftModel
        from transformers import AutoModelForSequenceClassification, AutoTokenizer
    except ImportError as e:
        raise ImportError(
            "LoRA merge requires 'peft' and 'transformers' packages. Ensure they are installed in the container."
        ) from e

    logger.info("Merging cross-encoder LoRA adapter from %s with base model %s", adapter_path, base_model_path)

    tmp_path = Path("/scratch/merged_lora") if Path("/scratch").is_dir() else Path("/tmp/merged_lora")
    shutil.rmtree(tmp_path, ignore_errors=True)
    tmp_path.mkdir(parents=True, exist_ok=True)
    model = None
    try:
        logger.info("Loading base model (AutoModelForSequenceClassification): %s", base_model_path)
        model = AutoModelForSequenceClassification.from_pretrained(
            base_model_path,
            torch_dtype=torch.float16,
            device_map="auto",
            trust_remote_code=trust_remote_code,
        )

        logger.info("Loading adapter from %s", adapter_path)
        # Automodel writes task_type SEQ_CLS but freezes the score head, so the adapter holds
        # LoRA weights only. PEFT's SEQ_CLS loader would expect a saved score head and raise
        # KeyError; loading as plain LoRA keeps the base model's head. Any modules_to_save the
        # adapter does list are still loaded.
        peft_config = PeftConfig.from_pretrained(str(adapter_path))
        peft_config.task_type = None
        model = PeftModel.from_pretrained(model, str(adapter_path), config=peft_config)

        logger.info("Merging adapter into base model")
        model = model.merge_and_unload()

        logger.info("Saving merged model to %s", tmp_path)
        model.save_pretrained(tmp_path, safe_serialization=True)

        try:
            tokenizer = AutoTokenizer.from_pretrained(base_model_path, trust_remote_code=trust_remote_code)
            tokenizer.save_pretrained(tmp_path)
            logger.info("Tokenizer saved to %s", tmp_path)
        except Exception as e:
            logger.warning("Could not save tokenizer: %s", e)

        output_path.mkdir(parents=True, exist_ok=True)
        copytree(tmp_path, output_path, dirs_exist_ok=True)
        logger.info("Successfully merged cross-encoder LoRA adapter to %s", output_path)

    finally:
        shutil.rmtree(tmp_path, ignore_errors=True)
        torch.cuda.empty_cache()
        gc.collect()


_EXPORT_SAMPLES = {
    ModelType.EMBEDDING: ["query:hello world", "passage:an example sentence for tracing"],
    ModelType.CROSS_ENCODER: [
        "question:hello \n \n passage:world",
        "question:example \n \n passage:sentence for tracing",
    ],
}

_TORCH_DTYPES = {
    "fp32": "float32",
    "fp16": "float16",
}

# Allowed ONNX-vs-PyTorch drift as (atol, rtol); rtol scales with the largest reference value.
# Drift tracks activation size, so a score near zero carries the error of the larger logits it is
# computed from: fp16 Qwen3 rerankers drift 1-2e-2 on scores of 2-10. A tracing bug (mask, pooling,
# last token) is off by the order of the score itself.
_ONNX_TOLERANCES = {
    "fp32": (1e-3, 1e-3),
    "fp16": (1e-2, 1e-2),
}


def _probe_bidirectional_mask(mod):
    """Read ``create_bidirectional_mask`` off *mod*, or ``None`` if it has none.

    ``getattr(mod, name, None)`` is not enough here. This sweeps every entry in
    ``sys.modules``, and a package using PEP 562 lazy submodule loading decides
    for itself what a miss raises -- ``nemo_automodel.components.models`` raises
    ``ModuleNotFoundError``, which is an ``ImportError`` and so passes straight
    through the ``getattr`` default. Any exception from a foreign ``__getattr__``
    means the same thing for our purposes: this module does not have the mask.
    """
    try:
        return getattr(mod, "create_bidirectional_mask", None)
    except Exception:
        return None


@contextmanager
def _onnx_safe_bidirectional_mask():
    """Replace transformers' SDPA bidirectional mask with an ONNX-traceable additive mask."""
    import torch

    def _mask(config=None, inputs_embeds=None, attention_mask=None, input_embeds=None, **kwargs):
        embeds = inputs_embeds if inputs_embeds is not None else input_embeds
        dtype = embeds.dtype
        batch_size, seq_length, _ = embeds.shape
        mask = attention_mask[:, None, None, :].expand(batch_size, 1, seq_length, seq_length)
        return (1.0 - mask.to(dtype)) * torch.finfo(dtype).min

    patched: dict[str, object] = {}
    for mod_name, mod in list(sys.modules.items()):
        fn = _probe_bidirectional_mask(mod)
        if callable(fn):
            patched[mod_name] = fn
            setattr(mod, "create_bidirectional_mask", _mask)
    try:
        yield
    finally:
        for mod_name, orig in patched.items():
            if mod_name in sys.modules:
                setattr(sys.modules[mod_name], "create_bidirectional_mask", orig)


def _build_export_module(
    inner,
    model_type: ModelType,
    score_token_ids: tuple[int, int] | None = None,
    pooling: str | None = None,
    normalize: bool = True,
):
    """Pool embeddings or emit logits, matching the NIM graph contract.

    ``score_token_ids`` (yes, no) selects a causal reranker, whose ``inner`` is a causal LM.
    ``pooling`` and ``normalize`` are the embedding's training values (``embedding_pooling``).
    """
    import torch
    import torch.nn.functional as F
    from torch import nn

    class _CausalRerankerForExport(nn.Module):
        """``logit("yes") - logit("no")`` at the last attended token, as Automodel trains it.

        For Qwen3 cross-encoders on a ``Qwen3ForCausalLM`` base (``is_causal_reranker_checkpoint``).
        Automodel trains these as ``Qwen3RerankerForCausalReranking``, which has no score head
        (``nemo_automodel/components/models/qwen3_reranker/model.py``, ``forward``). The output
        keeps the score-head graph's ``logits`` shape, ``[batch, 1]``.
        """

        def __init__(self, model, yes_token_id: int, no_token_id: int):
            super().__init__()
            self.model = model
            self.yes_token_id = yes_token_id
            self.no_token_id = no_token_id

        def forward(self, input_ids, attention_mask):
            hidden = self.model.model(input_ids=input_ids, attention_mask=attention_mask).last_hidden_state
            # The highest attended position per row, for either padding side.
            positions = torch.arange(hidden.shape[1], device=hidden.device).expand_as(attention_mask)
            last = positions.masked_fill(~attention_mask.bool(), -1).argmax(dim=1)
            logits = self.model.lm_head(hidden[torch.arange(hidden.shape[0], device=hidden.device), last])
            return (logits[:, self.yes_token_id] - logits[:, self.no_token_id]).unsqueeze(-1)

    class _CrossEncoderForExport(nn.Module):
        def __init__(self, model):
            super().__init__()
            self.model = model

        def forward(self, input_ids, attention_mask, token_type_ids=None):
            kwargs = {"input_ids": input_ids, "attention_mask": attention_mask}
            if token_type_ids is not None:
                kwargs["token_type_ids"] = token_type_ids
            return self.model(**kwargs).logits

    class _EmbeddingForExport(nn.Module):
        def __init__(self, model, pooling: str, normalize: bool):
            super().__init__()
            self.model = model
            self.pooling = pooling
            self.normalize = normalize

        def _pool(self, hidden, attention_mask):
            valid_tokens = attention_mask.bool()
            masked = hidden.masked_fill(~valid_tokens[..., None], 0.0)
            if self.pooling == "avg":
                return masked.sum(dim=1) / (attention_mask.sum(dim=1)[..., None] + 1e-9)

            # Define cls as the first valid token and last as the final valid
            # token. Position reductions work for either tokenizer padding side
            # and avoid data-dependent nonzero indices in the ONNX graph.
            positions = torch.arange(hidden.shape[1], device=hidden.device).expand_as(attention_mask)
            if self.pooling == "cls":
                token_index = valid_tokens.to(torch.int64).argmax(dim=1)
            else:
                token_index = positions.masked_fill(~valid_tokens, -1).argmax(dim=1)
            return hidden[torch.arange(hidden.shape[0], device=hidden.device), token_index]

        def forward(self, input_ids, attention_mask, dimensions=None):
            outputs = self.model(input_ids=input_ids, attention_mask=attention_mask)
            hidden = outputs["last_hidden_state"]
            embeddings = self._pool(hidden, attention_mask)
            if dimensions is not None:
                # Truncate to `dimensions`, then L2-renormalize.
                keep = torch.arange(embeddings.shape[1], device=embeddings.device)[None, :] < dimensions[:, None]
                embeddings = embeddings * keep.to(embeddings.dtype)
            if dimensions is not None or self.normalize:
                embeddings = F.normalize(embeddings, p=2, dim=1)
            return embeddings

    if model_type == ModelType.CROSS_ENCODER:
        if score_token_ids is not None:
            return _CausalRerankerForExport(inner, *score_token_ids)
        return _CrossEncoderForExport(inner)
    if pooling is None:
        raise ValueError("An embedding export needs the pooling the model trained with.")
    return _EmbeddingForExport(inner, pooling=pooling, normalize=normalize)


def _reranker_token_ids(config, tokenizer) -> tuple[int, int]:
    """The (yes, no) ids a causal reranker scores with: its config's, else the tokenizer's."""
    yes_token_id = getattr(config, "yes_token_id", None)
    no_token_id = getattr(config, "no_token_id", None)
    if yes_token_id is None:
        yes_token_id = tokenizer.convert_tokens_to_ids("yes")
    if no_token_id is None:
        no_token_id = tokenizer.convert_tokens_to_ids("no")
    return int(yes_token_id), int(no_token_id)


def export_onnx(
    model_path: Path,
    output_path: Path,
    tokenizer_path: str,
    model_type: ModelType = ModelType.EMBEDDING,
    cfg: ExportConfig | None = None,
    trust_remote_code: bool = False,
    load_trust_remote_code: bool = False,
    causal_reranker: bool = False,
    pooling: str | None = None,
    normalize: bool = True,
) -> Path:
    """Write ``model.onnx`` and ``tokenizer/``. Optionally verify against the traced module.

    ``causal_reranker`` exports a cross-encoder that scores with a causal LM's yes/no
    next-token logits (see ``is_causal_reranker_checkpoint``) rather than a score head.
    An embedding graph pools with ``pooling`` and ``normalize``, the values the model trained with.
    """
    import torch
    from transformers import AutoModel, AutoModelForCausalLM, AutoModelForSequenceClassification, AutoTokenizer

    cfg = cfg or ExportConfig()
    is_cross_encoder = model_type == ModelType.CROSS_ENCODER
    causal_reranker = causal_reranker and is_cross_encoder
    logger.info("Exporting %s at %s to ONNX at %s", model_type.value, model_path, output_path)
    output_path.mkdir(parents=True, exist_ok=True)

    torch_dtype = getattr(torch, _TORCH_DTYPES[cfg.precision])

    if causal_reranker:
        loader = AutoModelForCausalLM
    else:
        loader = AutoModelForSequenceClassification if is_cross_encoder else AutoModel
    tokenizer = AutoTokenizer.from_pretrained(tokenizer_path, trust_remote_code=trust_remote_code)
    inner = loader.from_pretrained(
        str(model_path),
        torch_dtype=torch_dtype,
        attn_implementation=cfg.attn_implementation,
        trust_remote_code=load_trust_remote_code,
    ).eval()

    score_token_ids = _reranker_token_ids(inner.config, tokenizer) if causal_reranker else None
    export_model = _build_export_module(inner, model_type, score_token_ids, pooling=pooling, normalize=normalize)
    device = torch.device("cuda")
    export_model = export_model.to(device=device, dtype=torch_dtype).eval()

    tokenized = tokenizer(_EXPORT_SAMPLES[model_type], return_tensors="pt", padding=True, truncation=True)
    args = [tokenized["input_ids"].to(device), tokenized["attention_mask"].to(device)]
    input_names = ["input_ids", "attention_mask"]
    output_name = "logits" if is_cross_encoder else "embeddings"
    dynamic_axes = {
        "input_ids": {0: "batch_size", 1: "seq_length"},
        "attention_mask": {0: "batch_size", 1: "seq_length"},
        output_name: {0: "batch_size", 1: "num_labels" if is_cross_encoder else "embedding_dim"},
    }

    if is_cross_encoder and not causal_reranker and "token_type_ids" in getattr(tokenizer, "model_input_names", []):
        token_type_ids = tokenized.get("token_type_ids")
        if token_type_ids is None:
            token_type_ids = torch.zeros_like(tokenized["input_ids"])
        args.append(token_type_ids.to(device))
        input_names.append("token_type_ids")
        dynamic_axes["token_type_ids"] = {0: "batch_size", 1: "seq_length"}
    elif not is_cross_encoder and cfg.dimensions:
        hidden_size = int(getattr(inner.config, "hidden_size"))
        args.append(torch.full((len(args[0]),), hidden_size, dtype=torch.int64, device=device))
        input_names.append("dimensions")
        dynamic_axes["dimensions"] = {0: "batch_size"}

    onnx_path = output_path / "model.onnx"
    export_kwargs = {
        "model": export_model,
        "args": tuple(args),
        "f": str(onnx_path),
        "input_names": input_names,
        "output_names": [output_name],
        "dynamic_axes": dynamic_axes,
        "opset_version": cfg.opset,
    }

    try:
        with torch.no_grad(), _onnx_safe_bidirectional_mask():
            try:
                torch.onnx.export(**export_kwargs, dynamo=False)
            except TypeError:
                # Older torch has no `dynamo` kwarg.
                torch.onnx.export(**export_kwargs)
    except Exception:
        logger.exception("ONNX export failed for %s at %s", model_type.value, model_path)
        raise

    tokenizer_dir = output_path / "tokenizer"
    tokenizer_dir.mkdir(parents=True, exist_ok=True)
    tokenizer.save_pretrained(tokenizer_dir)

    with torch.no_grad():
        reference = export_model.eval()(*args)
    feed_args = [tensor.detach().cpu() for tensor in args]
    atol, rtol = _ONNX_TOLERANCES[cfg.precision]
    verify_onnx_matches_reference(
        onnx_path=onnx_path,
        feed={name: tensor.numpy() for name, tensor in zip(input_names, feed_args)},
        reference=reference.float().cpu().numpy(),
        atol=atol,
        rtol=rtol,
    )

    logger.info("ONNX %s exported to %s", model_type.value, onnx_path)
    return onnx_path


def verify_onnx_matches_reference(
    onnx_path: Path,
    feed: dict,
    reference,
    atol: float,
    rtol: float = 0.0,
    providers: list[str] | None = None,
) -> float:
    """Return max abs diff. Raise ``ValueError`` on a shape mismatch, a NaN or infinite output, or
    diff > ``atol + rtol * max|reference|``."""
    import numpy as np
    import onnxruntime

    session = onnxruntime.InferenceSession(
        str(onnx_path),
        providers=providers or ["CUDAExecutionProvider"],
    )
    expected_inputs = {inp.name for inp in session.get_inputs()}
    missing = expected_inputs - feed.keys()
    if missing:
        raise ValueError(f"ONNX graph at {onnx_path} expects inputs not provided: {sorted(missing)}")

    output_names = [out.name for out in session.get_outputs()]
    actual = np.asarray(session.run(output_names, {k: v for k, v in feed.items() if k in expected_inputs})[0])
    expected = np.asarray(reference)

    if actual.shape != expected.shape:
        raise ValueError(f"ONNX output shape {actual.shape} does not match HuggingFace output shape {expected.shape}.")
    # A NaN or infinite value makes the diff or the tolerance non-finite, and the comparison below then passes.
    for source, values in (("ONNX", actual), ("HuggingFace", expected)):
        if not np.isfinite(values).all():
            raise ValueError(f"The {source} output has NaN or infinite values; the ONNX export cannot be verified.")

    max_diff = float(np.max(np.abs(actual.astype("float64") - expected.astype("float64"))))
    scale = float(np.max(np.abs(expected)))
    tolerance = atol + rtol * scale
    if max_diff > tolerance:
        raise ValueError(
            f"ONNX output diverges from the HuggingFace checkpoint: max abs diff {max_diff:.3e} > tolerance "
            f"{tolerance:.3e} (atol {atol:.0e} + rtol {rtol:.0e} x max |reference| {scale:.3e})."
        )
    logger.info("ONNX verification passed (max abs diff %.3e <= tolerance %.3e)", max_diff, tolerance)
    return max_diff


def _resolve_export_config(customizer_config: TrainingStepConfig) -> ExportConfig:
    """``retrieval.export``, or defaults if unset."""
    retrieval = getattr(customizer_config, "retrieval", None)
    export = getattr(retrieval, "export", None) if retrieval is not None else None
    return export if isinstance(export, ExportConfig) else ExportConfig()


def _restructure_encoder_output(output_path: Path, primary: str) -> None:
    """Put *primary* at the fileset root; nest the other under ``alternates/``.

    After export, HF is already at the root and ONNX is in ``alternates/onnx``.
    ``primary="hf"`` is therefore a no-op; ``primary="onnx"`` swaps them.
    """
    onnx_dir = output_path / "alternates" / "onnx"
    if primary != "onnx":
        logger.info("Encoder output: hf at top level, onnx in %s", onnx_dir.relative_to(output_path))
        return

    hf_dir = output_path / "alternates" / "hf"
    hf_dir.mkdir(parents=True, exist_ok=True)
    for entry in list(output_path.iterdir()):
        if entry.name == "alternates":
            continue
        shutil.move(str(entry), str(hf_dir / entry.name))
    for entry in list(onnx_dir.iterdir()):
        shutil.move(str(entry), str(output_path / entry.name))
    onnx_dir.rmdir()

    logger.info("Encoder output: onnx at top level, hf in %s", hf_dir.relative_to(output_path))


def process_checkpoint(
    checkpoint_path: Path,
    output_path: Path,
    customizer_config: TrainingStepConfig,
    model_type: ModelType = ModelType.LLM,
    resolved_chat_template: str | None = None,
) -> CheckpointInfo:
    """
    Process checkpoint to standard output format.

    Works for LLM, embedding (biencoder), and cross-encoder models.

    Handles three scenarios:
    1. Full weights training: Copy checkpoint, fix FSDP2 arch, preserve chat template (LLM only)
    2. LoRA (unmerged): Copy adapter, preserve format as hf-peft
    3. LoRA merged: Merge adapter with base model, output as standard HF

    Args:
        checkpoint_path: Path to the checkpoint directory (model files)
        output_path: Where to write the processed checkpoint
        customizer_config: Training configuration with model paths and settings
        model_type: Type of model ("llm", "embedding", or "cross_encoder")
        resolved_chat_template: Pre-resolved chat template from training config (LLM only).
            If provided, this template is used. Otherwise, falls back to
            priority-based resolution using model.name and model.path.

    Returns:
        CheckpointInfo with output path, format, and precision
    """
    output_path.mkdir(parents=True, exist_ok=True)

    finetuning_type = customizer_config.training.finetuning_type
    base_model_path = customizer_config.model.path
    job_trust_remote_code = customizer_config.model.trust_remote_code
    is_embedding = model_type == ModelType.EMBEDDING
    is_cross_encoder = model_type == ModelType.CROSS_ENCODER
    is_llm = model_type == ModelType.LLM
    # A cross-encoder that scores with a causal LM's yes/no logits saves a plain causal LM.
    causal_reranker = is_cross_encoder and is_causal_reranker_checkpoint(
        base_model_path, trust_remote_code=job_trust_remote_code
    )
    type_label = "" if is_llm else model_type.value

    # Resolve chat template using the same priority logic as training:
    # 1. Use pre-resolved template if provided (ensures consistency with training)
    # 2. Otherwise, resolve using priority-based selection
    chat_template: str | None = None
    if is_llm:
        if resolved_chat_template is not None:
            chat_template = resolved_chat_template
            logger.info("Using pre-resolved chat template from training config")
        else:
            # Fall back to priority-based resolution (user_template from fileset metadata takes priority)
            chat_template = resolve_chat_template(
                model_path=base_model_path,
                model_name=customizer_config.model.name,
                user_template=customizer_config.model.chat_template,
            )

    if finetuning_type == FinetuningType.LORA_MERGED:
        # LoRA merged: merge adapter weights into base model
        # Full-weight merge is required for ONNX export and embedding/ranking NIM serving.
        if is_embedding:
            merge_lora_embedding_adapter(
                adapter_path=checkpoint_path,
                base_model_path=base_model_path,
                output_path=output_path,
                trust_remote_code=job_trust_remote_code,
            )
        elif is_cross_encoder and not causal_reranker:
            merge_lora_cross_encoder_adapter(
                adapter_path=checkpoint_path,
                base_model_path=base_model_path,
                output_path=output_path,
                trust_remote_code=job_trust_remote_code,
            )
        else:
            # Causal LMs, and rerankers that score with a causal LM's yes/no logits.
            merge_lora_adapter(
                adapter_path=checkpoint_path,
                base_model_path=base_model_path,
                output_path=output_path,
                trust_remote_code=job_trust_remote_code,
                has_vision_tower=customizer_config.model.has_vision_tower,
                builtin_model_class=trained_automodel_model_class(customizer_config),
            )
        checkpoint_format = CheckpointFormat.HF

        # Fix FSDP2 architecture naming
        fix_fsdp2_architecture(output_path)
        # Apply chat template for LLM models only
        if chat_template:
            apply_chat_template_to_checkpoint(output_path, chat_template)

    elif finetuning_type == FinetuningType.LORA:
        # LoRA unmerged: just copy the adapter files
        logger.info(f"Copying {type_label} LoRA adapter from {checkpoint_path} to {output_path}".replace("  ", " "))
        copytree(checkpoint_path, output_path, dirs_exist_ok=True)
        checkpoint_format = CheckpointFormat.HF_PEFT
        # Note: For hf-peft, chat template is inherited from base model at inference time

    else:
        # Full weights: copy Automodel's consolidated dir, then (for untrusted
        # encoders) strip training-class metadata after ONNX export.
        logger.info(
            f"Copying {type_label} full weights checkpoint from {checkpoint_path} to {output_path}".replace("  ", " ")
        )
        copytree(checkpoint_path, output_path, dirs_exist_ok=True)
        checkpoint_format = CheckpointFormat.HF

        # Fix FSDP2 architecture naming
        fix_fsdp2_architecture(output_path)
        # Apply chat template for LLM models only
        if chat_template:
            apply_chat_template_to_checkpoint(output_path, chat_template)

    if checkpoint_format == CheckpointFormat.HF:
        # Before the ONNX export, which loads this tree with remote code.
        copy_auto_map_code(output_path, Path(base_model_path))

    if (is_embedding or is_cross_encoder) and checkpoint_format != CheckpointFormat.HF_PEFT:
        export_cfg = _resolve_export_config(customizer_config)
        # An embedding graph pools the way the model trained; a reranker pools inside its own head.
        pooling, normalize = embedding_pooling(customizer_config) if is_embedding else (None, False)
        # Full-SFT copy still has Automodel auto_map until sanitize runs.
        load_trust_remote_code = True if finetuning_type == FinetuningType.ALL_WEIGHTS else job_trust_remote_code
        export_onnx(
            model_path=output_path,
            output_path=output_path / "alternates" / "onnx",
            tokenizer_path=base_model_path,
            model_type=model_type,
            cfg=export_cfg,
            trust_remote_code=job_trust_remote_code,
            load_trust_remote_code=load_trust_remote_code,
            causal_reranker=causal_reranker,
            pooling=pooling,
            normalize=normalize,
        )
        if not job_trust_remote_code:
            sanitize_encoder_hf(output_path, Path(base_model_path))
        if is_embedding:
            declare_embedding_pooling(output_path, customizer_config)
        _restructure_encoder_output(output_path, export_cfg.primary)

    # Determine precision: use explicit config value, or extract from base model
    precision = customizer_config.model.precision
    if precision is None:
        precision = extract_precision_from_model_config(customizer_config.model.path)

    return CheckpointInfo(
        path=str(output_path),
        format=checkpoint_format,
        precision=precision,
    )


def _move_contents(source: Path, destination: Path) -> None:
    """Move everything in *source* into *destination* and drop the empty *source*."""
    destination.mkdir(parents=True, exist_ok=True)
    for entry in list(source.iterdir()):
        shutil.move(str(entry), str(destination / entry.name))
    source.rmdir()


def copy_checkpoint_stats(workspace_dir: Path, output_path: Path) -> None:
    """Copy per-checkpoint validation statistics into the output fileset."""
    source = workspace_dir / "checkpoints" / CHECKPOINT_STATS_FILENAME
    if not source.is_file():
        logger.warning("Checkpoint statistics were not found at %s", source)
        return
    shutil.copy2(source, output_path / CHECKPOINT_STATS_FILENAME)


def process_selected_checkpoints(
    checkpoints: Mapping[str, Path],
    output_path: Path,
    workspace_dir: Path,
    customizer_config: TrainingStepConfig,
    model_type: ModelType = ModelType.LLM,
    resolved_chat_template: str | None = None,
) -> CheckpointInfo:
    """Process the selected checkpoint(s) into one fileset.

    Every checkpoint is staged into ``{output_path}/{label}``, so ONNX
    conversion and sanitizing happen identically for each. The published
    checkpoint is then moved up to the root, and a ``last`` that was not the
    published one moves under ``alternates/``.
    """
    infos: dict[str, CheckpointInfo] = {}
    for label, checkpoint_path in checkpoints.items():
        infos[label] = process_checkpoint(
            checkpoint_path,
            output_path / label,
            customizer_config,
            model_type=model_type,
            resolved_chat_template=resolved_chat_template,
        )

    root_label = "best" if "best" in infos else "last"
    logger.info("Publishing the %s checkpoint at the fileset root", root_label)
    _move_contents(output_path / root_label, output_path)

    staged_last = output_path / "last"
    if staged_last.exists():
        alternates_path = output_path / "alternates"
        alternates_path.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staged_last), str(alternates_path / "last"))
        logger.info("Published the last checkpoint under alternates/last")

    copy_checkpoint_stats(workspace_dir, output_path)
    return infos[root_label].model_copy(update={"path": str(output_path)})
