# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Merge a LoRA adapter into a base checkpoint one safetensors shard at a time.

Only the adapted ``<module>.weight`` tensors change, so peak memory is about twice the largest shard that holds
one, not the whole model. No model class is built; the output keeps the base's tensor names, index and files.

Each adapted tensor is merged by PEFT itself, on a one-layer stand-in module. A merge that cannot be done as PEFT
would is refused with ``ShardMergeUnsupported`` before anything is written, so the caller can fall back to PEFT.
``plan_shard_merge`` needs no torch or peft; ``merge_into_shards`` needs both.
"""

import json
import logging
import os
import shutil
import struct
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

ADAPTER_WEIGHTS = "adapter_model.safetensors"
ADAPTER_CONFIG = "adapter_config.json"
# safetensors dtypes that can take a LoRA delta.
MERGEABLE_DTYPES = frozenset({"BF16", "F16", "F32"})
# Adapter config fields that make a merge impossible on a one-layer stand-in.
UNSUPPORTED_ADAPTER_FIELDS = (
    "lora_bias",
    "modules_to_save",
    "target_parameters",
    "trainable_token_indices",
    "use_qalora",
    "alora_invocation_tokens",
    "arrow_config",
    "use_bdlora",
    "velora_config",
    "monteclora_config",
    "mica",
    "kasa_config",
    "megatron_config",
    # PEFT maps adapter layer i onto an original layer through this list, so the planner would put the
    # deltas on the wrong layers.
    "layer_replication",
)
PEFT_KEY_PREFIX = "base_model.model."
# Named chat templates, such as tool_use.jinja, that transformers selects by name when tools are passed.
ADDITIONAL_CHAT_TEMPLATES_DIR = "additional_chat_templates"
PICKLED_WEIGHT_SUFFIXES = (".pt", ".bin")


class ShardMergeUnsupported(Exception):  # noqa: N818 - a refusal, not an error
    """The adapter cannot be merged shard by shard with PEFT's exact result."""


@dataclass(frozen=True)
class AdapterTensors:
    """Names of one adapted module's tensors in the adapter file."""

    module: str
    lora_a: str
    lora_b: str
    magnitude: str | None = None  # DoRA's ``lora_magnitude_vector``


@dataclass(frozen=True)
class ShardMergePlan:
    base: Path
    adapter_weights: Path
    adapter_config: dict
    # shard file name -> {tensor name: adapter tensors that change it}
    targets: dict[str, dict[str, AdapterTensors]]
    shards: tuple[str, ...]

    @property
    def modules(self) -> int:
        return sum(len(tensors) for tensors in self.targets.values())


def read_safetensors_header(path: Path) -> dict[str, dict]:
    """Tensor name -> ``{"dtype", "shape", ...}`` from a safetensors header."""
    with open(path, "rb") as handle:
        (length,) = struct.unpack("<Q", handle.read(8))
        header = json.loads(handle.read(length))
    header.pop("__metadata__", None)
    return header


def parse_adapter_key(key: str) -> tuple[str, str] | None:
    """``(module, side)`` for a ``lora_A.weight`` ("A"), ``lora_B.weight`` ("B") or DoRA ``lora_magnitude_vector``
    ("M", with or without ``.weight``) key, else None.

    Parses as PEFT does: drop ``base_model.model.``, then split at the last ``lora_``.
    """
    module, separator, tail = key.removeprefix(PEFT_KEY_PREFIX).rpartition(".lora_")
    side = {"A.weight": "A", "B.weight": "B", "magnitude_vector": "M", "magnitude_vector.weight": "M"}.get(tail)
    if not separator or not module or side is None:
        return None
    return module, side


def check_adapter_config(config: dict) -> None:
    """Raise ``ShardMergeUnsupported`` unless this is a LoRA config the stand-in merge handles."""
    if str(config.get("peft_type", "LORA")).upper() != "LORA":
        raise ShardMergeUnsupported(f"adapter type {config.get('peft_type')!r} is not LoRA")
    for field in UNSUPPORTED_ADAPTER_FIELDS:
        if config.get(field):
            raise ShardMergeUnsupported(f"adapter_config sets {field}")
    rank, alpha = config.get("r"), config.get("lora_alpha")
    if not isinstance(rank, int) or rank <= 0 or not isinstance(alpha, (int, float)):
        raise ShardMergeUnsupported("adapter_config has no usable r and lora_alpha")


def _checkpoint_renamer(base: Path, has_vision_tower: bool):
    """Checkpoint tensor name -> the name transformers' class gives it on load, which is what the adapter uses
    (Nemotron-H: ``model.*`` for ``backbone.*``; Mistral 3: ``model.language_model.*`` for ``language_model.model.*``).

    Uses transformers' own renaming on a ``meta``-device model. A tensor transformers fuses or splits on load maps
    to None. Returns None when there is no transformers class (e.g. remote code).
    """
    try:
        import torch  # ty: ignore[unresolved-import]
        from transformers import AutoConfig, AutoModelForCausalLM, AutoModelForImageTextToText
        from transformers.conversion_mapping import get_model_conversion_mapping
        from transformers.core_model_loading import WeightConverter, WeightRenaming, rename_source_key
    except ImportError:
        return None
    try:
        config = AutoConfig.from_pretrained(str(base), trust_remote_code=False)
        with torch.device("meta"):
            model = (AutoModelForImageTextToText if has_vision_tower else AutoModelForCausalLM).from_config(
                config, trust_remote_code=False
            )
        conversions = get_model_conversion_mapping(model)
    except Exception as error:  # noqa: BLE001 - whatever stops transformers building the class means no mapping
        logger.info("No transformers class to map checkpoint names with: %s", error)
        return None
    renamings = [entry for entry in conversions if isinstance(entry, WeightRenaming)]
    converters = [entry for entry in conversions if isinstance(entry, WeightConverter)]
    parameters = model.state_dict()
    prefix = model.base_model_prefix

    def rename(name: str) -> str | None:
        renamed, converted_by = rename_source_key(name, renamings, converters, prefix, parameters)
        if renamed not in parameters and name in parameters:
            renamed, converted_by = rename_source_key(name, [], [], prefix, parameters)
        return None if converted_by is not None else renamed

    return rename


def _checkpoint_shards(base: Path) -> list[Path]:
    """The safetensors files transformers loads: those the index lists, else ``model.safetensors``, else all.

    Any other root-level safetensors file (Mistral's ``consolidated.safetensors``) is left out of the plan, so
    the output has no unmerged copy of the weights.
    """
    on_disk = sorted(path for path in base.glob("*.safetensors") if path.is_file())
    index = base / "model.safetensors.index.json"
    if index.is_file():
        try:
            listed = set(json.loads(index.read_text(encoding="utf-8"))["weight_map"].values())
        except (ValueError, KeyError, AttributeError) as error:
            raise ShardMergeUnsupported(f"unreadable {index.name}: {error}") from error
        loaded = [path for path in on_disk if path.name in listed]
    else:
        loaded = [path for path in on_disk if path.name == "model.safetensors"] or on_disk
    if not loaded:
        raise ShardMergeUnsupported("the base has no safetensors files")
    for path in set(on_disk) - set(loaded):
        logger.warning("Leaving %s out of the merged checkpoint: transformers does not load it", path.name)
    return loaded


def plan_shard_merge(adapter_path: Path, base_model_path: Path, has_vision_tower: bool = False) -> ShardMergePlan:
    """Which base tensor each adapter module changes, from safetensors headers alone.

    Raises ``ShardMergeUnsupported`` unless every module resolves to exactly one floating-point ``.weight`` tensor
    of the shape ``B @ A`` has (transposed for ``fan_in_fan_out``).
    """
    adapter_path, base = Path(adapter_path), Path(base_model_path)
    try:
        config = json.loads((adapter_path / ADAPTER_CONFIG).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ShardMergeUnsupported(f"no readable {ADAPTER_CONFIG}: {error}") from error
    check_adapter_config(config)
    use_dora, transposed = bool(config.get("use_dora")), bool(config.get("fan_in_fan_out"))
    adapter_weights = adapter_path / ADAPTER_WEIGHTS
    if not adapter_weights.is_file():
        raise ShardMergeUnsupported(f"no {ADAPTER_WEIGHTS}")
    adapter_header = read_safetensors_header(adapter_weights)

    sides: dict[str, dict[str, str]] = defaultdict(dict)
    for key in adapter_header:
        parsed = parse_adapter_key(key)
        if parsed is None:
            raise ShardMergeUnsupported(f"adapter tensor {key!r} is not a lora_A/lora_B weight")
        sides[parsed[0]][parsed[1]] = key
    if not sides:
        raise ShardMergeUnsupported("the adapter has no tensors")

    tensors: dict[str, tuple[str, dict]] = {}
    shard_files = _checkpoint_shards(base)
    for shard in shard_files:
        for name, entry in read_safetensors_header(shard).items():
            if name in tensors:
                raise ShardMergeUnsupported(f"tensor {name!r} is in more than one base shard")
            tensors[name] = (shard.name, entry)

    renamed_index: dict[str, list[str]] | None = None

    def via_rename(target: str) -> list[str]:
        nonlocal renamed_index
        if renamed_index is None:
            renamed_index = defaultdict(list)
            rename = _checkpoint_renamer(base, has_vision_tower)
            if rename is not None:
                for name in tensors:
                    renamed = rename(name)
                    if renamed is not None and renamed != name:
                        renamed_index[renamed].append(name)
        return renamed_index.get(target, [])

    expected_sides = {"A", "B", "M"} if use_dora else {"A", "B"}
    targets: dict[str, dict[str, AdapterTensors]] = defaultdict(dict)
    claimed: dict[str, str] = {}
    for module, pair in sorted(sides.items()):
        if set(pair) != expected_sides:
            raise ShardMergeUnsupported(
                f"adapter module {module!r} has {sorted(pair)} tensors, a {'DoRA' if use_dora else 'LoRA'} "
                f"adapter has {sorted(expected_sides)}"
            )
        target = f"{module}.weight"
        candidates = {target} if target in tensors else set()
        if not candidates:
            candidates = set(via_rename(target))
        if len(candidates) != 1:
            raise ShardMergeUnsupported(
                f"adapter module {module!r} matches {len(candidates)} base tensors (looked for {target!r})"
            )
        (name,) = candidates
        if name in claimed:
            raise ShardMergeUnsupported(f"adapter modules {claimed[name]!r} and {module!r} both resolve to {name!r}")
        claimed[name] = module
        shard, entry = tensors[name]
        a_shape, b_shape = adapter_header[pair["A"]]["shape"], adapter_header[pair["B"]]["shape"]
        if len(a_shape) != 2 or len(b_shape) != 2 or a_shape[0] != b_shape[1]:
            raise ShardMergeUnsupported(f"adapter module {module!r} has shapes A{a_shape} B{b_shape}")
        if not config.get("rank_pattern") and a_shape[0] != config["r"]:
            raise ShardMergeUnsupported(f"adapter module {module!r} has rank {a_shape[0]}, config says {config['r']}")
        if entry["dtype"] not in MERGEABLE_DTYPES:
            raise ShardMergeUnsupported(f"base tensor {name!r} has dtype {entry['dtype']}")
        expected = [a_shape[1], b_shape[0]] if transposed else [b_shape[0], a_shape[1]]
        if list(entry["shape"]) != expected:
            raise ShardMergeUnsupported(f"base tensor {name!r} has shape {entry['shape']}, the adapter's is {expected}")
        targets[shard][name] = AdapterTensors(module, pair["A"], pair["B"], pair.get("M"))
    return ShardMergePlan(
        base=base,
        adapter_weights=adapter_weights,
        adapter_config=config,
        targets=dict(targets),
        shards=tuple(path.name for path in shard_files),
    )


def _merge_with_peft(weight, tensors: AdapterTensors, adapter: dict, config: dict):
    """*weight* with one module's adapter merged in by PEFT on a stand-in layer."""
    import torch  # ty: ignore[unresolved-import]
    from peft import LoraConfig, get_peft_model, set_peft_model_state_dict  # ty: ignore[unresolved-import]
    from peft.utils.other import get_pattern_key  # ty: ignore[unresolved-import]

    module = tensors.module
    transposed = bool(config.get("fan_in_fan_out"))
    alpha_pattern = config.get("alpha_pattern") or {}
    alpha = alpha_pattern.get(get_pattern_key(list(alpha_pattern), module), config["lora_alpha"])
    if transposed:
        from transformers.pytorch_utils import Conv1D

        with torch.device("meta"):
            layer = Conv1D(adapter["B"].shape[0], adapter["A"].shape[1])
        layer.bias = torch.nn.Parameter(torch.zeros(layer.nf, dtype=weight.dtype), requires_grad=False)
    else:
        with torch.device("meta"):
            layer = torch.nn.Linear(weight.shape[1], weight.shape[0], bias=False)
    layer.weight = torch.nn.Parameter(weight, requires_grad=False)  # no copy

    class Holder(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.layer = layer

    peft_config = LoraConfig(
        r=adapter["A"].shape[0],
        lora_alpha=alpha,
        lora_dropout=0.0,
        use_rslora=bool(config.get("use_rslora")),
        use_dora=bool(config.get("use_dora")),
        fan_in_fan_out=transposed,
        target_modules=["layer"],
    )
    holder = get_peft_model(Holder(), peft_config)
    prefix = "base_model.model.layer."
    state = {f"{prefix}lora_A.weight": adapter["A"], f"{prefix}lora_B.weight": adapter["B"]}
    if tensors.magnitude is not None:
        # keep the adapter's own suffix: older PEFT saves ``.weight``, newer a bare parameter
        suffix = tensors.magnitude.rpartition("lora_magnitude_vector")[2]
        state[f"{prefix}lora_magnitude_vector{suffix}"] = adapter["M"]
    result = set_peft_model_state_dict(holder, state)
    if getattr(result, "unexpected_keys", None):
        raise RuntimeError(f"PEFT did not take the adapter tensors of {module!r}: {result.unexpected_keys}")
    return holder.merge_and_unload().layer.weight.data


def copy_checkpoint_files(base: Path, output_path: Path) -> None:
    """Copy what a merged checkpoint keeps of *base* besides the shards: its root files and named chat templates.

    Hidden entries, safetensors files (the shards are rewritten from the plan), pickled weights (``.pt``, ``.bin``;
    they would be stale unmerged copies) and any other directory are left out.
    """
    for entry in base.iterdir():
        if entry.name.startswith("."):
            continue
        if entry.is_dir() and entry.name == ADDITIONAL_CHAT_TEMPLATES_DIR:
            shutil.copytree(entry, output_path / entry.name, dirs_exist_ok=True)
        elif entry.is_file() and entry.suffix not in {".safetensors", *PICKLED_WEIGHT_SUFFIXES}:
            shutil.copyfile(entry, output_path / entry.name)


def merge_into_shards(plan: ShardMergePlan, output_path: Path) -> None:
    """Write the base checkpoint to *output_path* with the adapter merged in; shards without adapted tensors are copied."""
    import torch  # ty: ignore[unresolved-import]
    from safetensors import safe_open
    from safetensors.torch import save_file

    output_path = Path(output_path)
    output_path.mkdir(parents=True, exist_ok=True)
    copy_checkpoint_files(plan.base, output_path)

    with safe_open(plan.adapter_weights, framework="pt") as handle:
        adapters = {
            name: {
                side: handle.get_tensor(key)
                for side, key in (("A", t.lora_a), ("B", t.lora_b), ("M", t.magnitude))
                if key is not None
            }
            for pairs in plan.targets.values()
            for name, t in pairs.items()
        }
    for index, shard in enumerate(plan.shards, start=1):
        source, destination = plan.base / shard, output_path / shard
        pairs = plan.targets.get(shard)
        if not pairs:
            shutil.copyfile(source, destination)
            continue
        partial = destination.with_name(destination.name + ".partial")
        merged: dict[str, torch.Tensor] = {}
        with safe_open(source, framework="pt") as handle:
            metadata = handle.metadata()
            for name in handle.keys():  # noqa: SIM118 - safe_open is not a mapping
                weight = handle.get_tensor(name)
                if name in pairs:
                    weight = _merge_with_peft(weight, pairs[name], adapters[name], plan.adapter_config)
                merged[name] = weight
        save_file(merged, str(partial), metadata=metadata or {"format": "pt"})
        os.replace(partial, destination)
        logger.info("Merged %d adapted tensors into %s (%d of %d shards)", len(pairs), shard, index, len(plan.shards))
