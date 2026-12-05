# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Merge an HF PEFT adapter into a base HuggingFace model.

Automodel and NeMo-RL both call this at ``lora_merged`` export. It merges shard by shard
(``lora_shard_merge``) and falls back to PEFT, which loads the whole model, for adapters that cannot.
``peft`` and ``transformers`` are imported inside the functions so the compiler and plugins can import this
package without them.

Automodel's adapter checkpoint keeps only ``lora_`` tensors. A job that also trains other weights, such as an
unfrozen embedding, saves them beside the adapter as ``trained_weights.safetensors``, and the merge writes them
over the merged checkpoint's tensors. Unsloth's adapter also holds them (``modules_to_save``), and
``split_trained_modules`` moves them out the same way.
"""

import json
import logging
import os
import shutil
import tempfile
from collections import defaultdict
from pathlib import Path

from nhx.customization_common.training.lora_shard_merge import (
    ADAPTER_CONFIG,
    ADAPTER_WEIGHTS,
    PEFT_KEY_PREFIX,
    ShardMergeUnsupported,
    _checkpoint_renamer,
    merge_into_shards,
    plan_shard_merge,
    read_safetensors_header,
)

logger = logging.getLogger(__name__)

TRAINED_WEIGHTS_FILE = "trained_weights.safetensors"
_WRAPPER_PREFIXES = ("_checkpoint_wrapped_module.", "_orig_mod.")


def _trained_non_lora_params(model_parts):
    """``(name, parameter)`` for every trainable parameter that is not a LoRA tensor, wrapper prefixes removed."""
    for part in model_parts:
        for name, param in part.named_parameters():
            if param.requires_grad and "lora_" not in name:
                for prefix in _WRAPPER_PREFIXES:
                    name = name.replace(prefix, "")
                yield name, param


def trained_non_lora_weights(model_parts) -> dict:
    """Every trainable parameter that is not a LoRA tensor, whole on every rank (the gather is collective)."""
    weights = {}
    for name, param in _trained_non_lora_params(model_parts):
        full = param.full_tensor() if hasattr(param, "full_tensor") else param
        weights[name] = full.detach().cpu().contiguous()
    return weights


def restore_trained_non_lora_weights(model_parts, adapter_path: Path) -> None:
    """Load ``trained_weights.safetensors`` back into the trainable non-LoRA parameters, for a resumed run.

    Automodel's adapter checkpoint restores only the LoRA tensors. A saved weight no parameter takes raises.
    """
    source = Path(adapter_path) / TRAINED_WEIGHTS_FILE
    if not source.is_file():
        return
    import torch  # ty: ignore[unresolved-import]
    from safetensors import safe_open

    with safe_open(source, framework="pt") as handle:
        saved = {name: handle.get_tensor(name) for name in handle.keys()}  # noqa: SIM118
    with torch.no_grad():
        for name, param in _trained_non_lora_params(model_parts):
            tensor = saved.pop(name, None)
            if tensor is None:
                continue
            tensor = tensor.to(param.device, param.dtype)
            if hasattr(param, "device_mesh"):  # a sharded parameter takes its own slice
                from torch.distributed.tensor import distribute_tensor  # ty: ignore[unresolved-import]

                tensor = distribute_tensor(tensor, param.device_mesh, param.placements)
            param.copy_(tensor)
    if saved:
        raise ValueError(f"saved trained weights match no trainable parameter: {sorted(saved)}")
    logger.info("Restored trained non-LoRA weights from %s", source)


def save_trained_weights(weights: dict, adapter_path: Path) -> None:
    from safetensors.torch import save_file

    destination = Path(adapter_path) / TRAINED_WEIGHTS_FILE
    partial = destination.with_name(destination.name + ".partial")
    save_file(weights, str(partial), metadata={"format": "pt"})
    os.replace(partial, destination)


def split_trained_modules(adapter_path: Path) -> None:
    """Move the non-LoRA tensors of a saved PEFT adapter (its ``modules_to_save``) into ``trained_weights.safetensors``.

    The adapter is then LoRA tensors only, which the shard merge accepts. Names lose PEFT's ``base_model.model.``
    prefix, so they are the merged checkpoint's tensor names.
    """
    from safetensors import safe_open
    from safetensors.torch import save_file

    adapter_path = Path(adapter_path)
    weights_path = adapter_path / ADAPTER_WEIGHTS
    with safe_open(weights_path, framework="pt") as handle:
        tensors = {name: handle.get_tensor(name) for name in handle.keys()}  # noqa: SIM118
    trained = {name.removeprefix(PEFT_KEY_PREFIX): t for name, t in tensors.items() if "lora_" not in name}
    if trained:
        save_file(trained, str(adapter_path / TRAINED_WEIGHTS_FILE), metadata={"format": "pt"})
    save_file({name: t for name, t in tensors.items() if "lora_" in name}, str(weights_path), metadata={"format": "pt"})
    config_path = adapter_path / ADAPTER_CONFIG
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config.pop("modules_to_save", None)
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def _stored_names(trained: dict, stored: set[str], checkpoint: Path, has_vision_tower: bool) -> dict:
    """*trained* keyed by the names the checkpoint stores, for names transformers renames on load (Nemotron-H:
    ``model.*`` for ``backbone.*``). A name with no single match keeps its own."""
    rename = _checkpoint_renamer(checkpoint, has_vision_tower)
    if rename is None:
        return trained
    by_model_name: dict[str, list[str]] = defaultdict(list)
    for name in stored:
        renamed = rename(name)
        if renamed is not None:
            by_model_name[renamed].append(name)
    resolved = {}
    for name, tensor in trained.items():
        candidates = [name] if name in stored else by_model_name.get(name, [])
        resolved[candidates[0] if len(candidates) == 1 else name] = tensor
    return resolved


def apply_trained_weights(
    adapter_path: Path, merged_path: Path, allow_new: bool = False, has_vision_tower: bool = False
) -> None:
    """Write the adapter's trained weights over the same-named tensors of the merged checkpoint, if it has any.

    A name or shape the merged checkpoint does not have raises, so a trained weight is never dropped silently.
    ``allow_new`` adds a tensor the checkpoint lacks, such as an untied ``lm_head.weight`` on a model that
    ships only its embedding, to the last shard and the index.
    """
    source = Path(adapter_path) / TRAINED_WEIGHTS_FILE
    if not source.is_file():
        return
    from safetensors import safe_open
    from safetensors.torch import save_file

    merged_path = Path(merged_path)
    index = merged_path / "model.safetensors.index.json"
    index_data = json.loads(index.read_text(encoding="utf-8")) if index.is_file() else None
    weight_map = index_data["weight_map"] if index_data is not None else None
    with safe_open(source, framework="pt") as handle:
        trained = {name: handle.get_tensor(name) for name in handle.keys()}  # noqa: SIM118
    stored = (
        set(weight_map) if weight_map is not None else set(read_safetensors_header(merged_path / "model.safetensors"))
    )
    if not stored.issuperset(trained):
        trained = _stored_names(trained, stored, merged_path, has_vision_tower)
    by_shard: dict[str, dict] = defaultdict(dict)
    last_shard = sorted(set(weight_map.values()))[-1] if weight_map else "model.safetensors"
    for name, tensor in trained.items():
        shard = weight_map.get(name) if weight_map is not None else "model.safetensors"
        if shard is None:
            if not allow_new:
                raise ValueError(f"trained weight {name!r} is not a tensor of the merged checkpoint")
            shard = last_shard
        by_shard[shard][name] = tensor
    added = 0
    for shard, tensors in by_shard.items():
        path = merged_path / shard
        with safe_open(path, framework="pt") as handle:
            metadata = handle.metadata()
            current = {name: handle.get_tensor(name) for name in handle.keys()}  # noqa: SIM118
        dtype = next(iter(current.values())).dtype
        for name, tensor in tensors.items():
            if name in current:
                if current[name].shape != tensor.shape:
                    raise ValueError(f"trained weight {name!r} does not match a tensor of {shard}")
                current[name] = tensor.to(current[name].dtype)
            elif allow_new and name not in (weight_map or {}):
                current[name] = tensor.to(dtype)
                added += tensor.numel() * current[name].element_size()
                if weight_map is not None:
                    weight_map[name] = shard
            else:
                raise ValueError(f"trained weight {name!r} does not match a tensor of {shard}")
        partial = path.with_name(path.name + ".partial")
        save_file(current, str(partial), metadata=metadata or {"format": "pt"})
        os.replace(partial, path)
    if index_data is not None and added:
        meta = index_data.setdefault("metadata", {})
        meta["total_size"] = meta.get("total_size", 0) + added
        index.write_text(json.dumps(index_data, indent=2) + "\n", encoding="utf-8")
    logger.info("Wrote %d trained non-LoRA weights into the merged checkpoint", len(trained))


def _has_builtin_model_class(base_model_path: str) -> bool:
    """Whether transformers ships its own class for the checkpoint's model type."""
    from transformers.models.auto.configuration_auto import CONFIG_MAPPING

    try:
        model_type = json.loads((Path(base_model_path) / "config.json").read_text(encoding="utf-8")).get("model_type")
    except (OSError, ValueError, AttributeError):
        return False
    return isinstance(model_type, str) and model_type in CONFIG_MAPPING


def _drop_auto_map(config_path: Path) -> None:
    """A checkpoint saved from transformers' own class ships no remote code to point at."""
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if config.pop("auto_map", None) is not None:
        config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def _merge_parent() -> Path:
    """Directory that holds one staging folder per merge.

    Prefer the task's ephemeral storage so concurrent jobs on one host do not
    share a directory. Otherwise use node scratch, then /tmp.
    """
    ephemeral = os.environ.get("NEMO_JOB_EPHEMERAL_TASK_STORAGE_PATH")
    if ephemeral:
        return Path(ephemeral)
    if Path("/scratch").is_dir():
        return Path("/scratch")
    return Path("/tmp")


def merge_lora_adapter(
    adapter_path: Path,
    base_model_path: str,
    output_path: Path,
    trust_remote_code: bool,
    has_vision_tower: bool = False,
    builtin_model_class: bool = False,
    device_map: str = "auto",
    allow_new_weights: bool = False,
) -> None:
    """Merge LoRA adapter weights into the base model one shard at a time, or through
    ``merge_lora_adapter_with_peft`` (same arguments) when the adapter cannot be merged that way.
    Weights the job trained besides the adapter (``trained_weights.safetensors``) are then written over the result;
    ``allow_new_weights`` lets them add tensors the base lacks (see ``apply_trained_weights``)."""
    try:
        plan = plan_shard_merge(adapter_path, Path(base_model_path), has_vision_tower)
    except ShardMergeUnsupported as reason:
        logger.warning(
            "Merging shard by shard is not possible (%s). Loading the whole model through PEFT instead, "
            "which needs memory for all of its weights.",
            reason,
        )
    else:
        logger.info(
            "Merging %d adapter modules into %s one shard at a time (%d shards)",
            plan.modules,
            base_model_path,
            len(plan.shards),
        )
        merge_into_shards(plan, output_path)
        logger.info("Successfully merged LoRA adapter to %s", output_path)
        apply_trained_weights(adapter_path, output_path, allow_new_weights, has_vision_tower)
        return
    merge_lora_adapter_with_peft(
        adapter_path,
        base_model_path,
        output_path,
        trust_remote_code,
        has_vision_tower=has_vision_tower,
        builtin_model_class=builtin_model_class,
        device_map=device_map,
    )
    apply_trained_weights(adapter_path, output_path, allow_new_weights, has_vision_tower)


def merge_lora_adapter_with_peft(
    adapter_path: Path,
    base_model_path: str,
    output_path: Path,
    trust_remote_code: bool,
    has_vision_tower: bool = False,
    builtin_model_class: bool = False,
    device_map: str = "auto",
) -> None:
    """Merge LoRA adapter weights into the base model by loading all of it.

    Uses HuggingFace's PEFT library to:
    1. Load the base model
    2. Attach the LoRA adapter
    3. Merge weights using merge_and_unload()
    4. Save as a standard HuggingFace checkpoint

    A causal language model loads through ``AutoModelForCausalLM``. A vision
    checkpoint loads through ``AutoModelForImageTextToText``. For embedding
    models, use ``merge_lora_embedding_adapter()`` instead.

    Args:
        adapter_path: Path to the LoRA adapter checkpoint
        base_model_path: Path to the base model (for loading weights)
        output_path: Where to save the merged model
        trust_remote_code: Job flag for loading the *base* fileset.
        has_vision_tower: Load the image-text model class when the base has a vision tower.
        builtin_model_class: The adapter uses the module names of transformers' own class for
            this model type. When transformers has that class, load it instead of the
            checkpoint's remote code, whose names can differ (Nemotron-H: ``backbone.*``
            rather than ``model.*``) so that PEFT would not find the adapter's targets.
        device_map: Where the base model is loaded. ``"auto"`` spreads it over the visible GPUs and then
            the CPU; ``"cpu"`` keeps the merge off the GPU.
    """
    try:
        import torch  # ty: ignore[unresolved-import]
        from peft import PeftModel  # ty: ignore[unresolved-import]
        from transformers import AutoModelForCausalLM, AutoTokenizer
    except ImportError as e:
        raise ImportError(
            "LoRA merge requires 'peft' and 'transformers'. They are installed in the training image."
        ) from e

    if has_vision_tower:
        from transformers import AutoModelForImageTextToText

        model_cls = AutoModelForImageTextToText
    else:
        model_cls = AutoModelForCausalLM

    model_trust_remote_code = trust_remote_code
    if builtin_model_class and trust_remote_code and _has_builtin_model_class(base_model_path):
        model_trust_remote_code = False
        logger.info("Loading the base with transformers' own class, whose module names the adapter uses")

    logger.info("Merging LoRA adapter from %s into base model %s", adapter_path, base_model_path)
    parent = _merge_parent()
    parent.mkdir(parents=True, exist_ok=True)
    tmp_path = Path(tempfile.mkdtemp(prefix="merged_lora-", dir=parent))
    try:
        logger.info("Loading base model...")
        model = model_cls.from_pretrained(
            base_model_path,
            torch_dtype=torch.bfloat16,
            device_map=device_map,
            trust_remote_code=model_trust_remote_code,
        )
        logger.info("Loading LoRA adapter...")
        model = PeftModel.from_pretrained(model, str(adapter_path))
        logger.info("Merging LoRA weights...")
        model = model.merge_and_unload()
        logger.info("Saving merged model to %s...", tmp_path)
        model.save_pretrained(tmp_path, safe_serialization=True)
        if model_trust_remote_code != trust_remote_code:
            _drop_auto_map(tmp_path / "config.json")
        tokenizer = AutoTokenizer.from_pretrained(base_model_path, trust_remote_code=trust_remote_code)
        if tokenizer is None:
            raise RuntimeError(f"AutoTokenizer.from_pretrained returned no tokenizer for {base_model_path}")
        tokenizer.save_pretrained(tmp_path)
        if has_vision_tower:
            from transformers import AutoProcessor

            processor = AutoProcessor.from_pretrained(base_model_path, trust_remote_code=trust_remote_code)
            if processor is None:
                raise RuntimeError(f"AutoProcessor.from_pretrained returned no processor for {base_model_path}")
            processor.save_pretrained(tmp_path)
        output_path.mkdir(parents=True, exist_ok=True)
        shutil.copytree(tmp_path, output_path, dirs_exist_ok=True)
        logger.info("Successfully merged LoRA adapter to %s", output_path)
    finally:
        shutil.rmtree(tmp_path, ignore_errors=True)
