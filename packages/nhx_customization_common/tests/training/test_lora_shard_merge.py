# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The shard-by-shard LoRA merge against ``PeftModel.merge_and_unload()`` on tiny models of every documented
architecture. Planning tests need no ML libraries; the merge tests skip without torch, transformers and peft."""

from __future__ import annotations

import json
import re
import struct
from pathlib import Path
from typing import Any

import pytest
from nhx.customization_common.training import lora
from nhx.customization_common.training.lora_shard_merge import (
    AdapterTensors,
    ShardMergeUnsupported,
    copy_checkpoint_files,
    merge_into_shards,
    parse_adapter_key,
    plan_shard_merge,
)

DOCS_MODELS = Path(__file__).parents[4] / "docs" / "customizer" / "models"


def _write_safetensors_header(path: Path, tensors: dict[str, tuple[str, list[int]]]) -> None:
    """A safetensors file with a real header and no data."""
    header = {
        name: {"dtype": dtype, "shape": shape, "data_offsets": [0, 0]} for name, (dtype, shape) in tensors.items()
    }
    raw = json.dumps(header).encode()
    path.write_bytes(struct.pack("<Q", len(raw)) + raw)


def _write_config(base: Path, model_type: str) -> None:
    """config.json of a tiny model of this architecture."""
    pytest.importorskip("torch")
    from transformers import AutoConfig

    AutoConfig.for_model(model_type, **ARCHITECTURES[model_type][0]).save_pretrained(base)


def _adapter(
    path: Path,
    modules: dict[str, tuple[int, int]],
    *,
    rank: int = 4,
    alpha: int = 8,
    prefix: str = "base_model.model.",
    tensors: dict[str, tuple[str, list[int]]] | None = None,
    **config: object,
) -> Path:
    """An adapter directory with a ``lora_A``/``lora_B`` pair per (out, in) module, or exactly *tensors*."""
    path.mkdir(parents=True, exist_ok=True)
    if tensors is None:
        tensors = {}
        for module, (out_features, in_features) in modules.items():
            tensors[f"{prefix}{module}.lora_A.weight"] = ("F32", [rank, in_features])
            tensors[f"{prefix}{module}.lora_B.weight"] = ("F32", [out_features, rank])
    _write_safetensors_header(path / "adapter_model.safetensors", tensors)
    (path / "adapter_config.json").write_text(
        json.dumps({"peft_type": "LORA", "r": rank, "lora_alpha": alpha, **config})
    )
    return path


def _base(path: Path, shards: list[dict[str, tuple[str, list[int]]]]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for index, tensors in enumerate(shards):
        _write_safetensors_header(path / f"model-{index:05d}.safetensors", tensors)
    return path


# --- planning: which base tensor each adapter module changes, and what is refused -----------------------


@pytest.mark.parametrize(
    ("key", "parsed"),
    [
        ("base_model.model.model.layers.0.q_proj.lora_A.weight", ("model.layers.0.q_proj", "A")),
        ("base_model.model.language_model.backbone.layers.1.mixer.in_proj.lora_B.weight", (
            "language_model.backbone.layers.1.mixer.in_proj", "B")),
        ("model.layers.0.q_proj.lora_A.weight", ("model.layers.0.q_proj", "A")),  # saved without the PEFT prefix
        ("base_model.model.encoder.lora_proj.q.lora_B.weight", ("encoder.lora_proj.q", "B")),  # "lora_" in a name
        ("base_model.model.q.lora_A.default.weight", None),  # adapter name in the key
        ("base_model.model.q.lora_embedding_A", None),
        ("base_model.model.q.lora_magnitude_vector", ("q", "M")),  # DoRA
        ("base_model.model.q.lora_magnitude_vector.weight", ("q", "M")),  # DoRA saved by older PEFT
        ("base_model.model.q.lora_magnitude_vector.default", None),
        ("base_model.model.q.lora_A.bias", None),
        ("base_model.model.q.weight", None),
        ("lora_A.weight", None),  # no module
    ],
)  # fmt: skip
def test_adapter_keys_parse_as_peft_reads_them(key: str, parsed: tuple[str, str] | None) -> None:
    assert parse_adapter_key(key) == parsed


def test_each_adapter_module_resolves_to_its_tensor_in_whichever_shard_holds_it(tmp_path: Path) -> None:
    base = _base(
        tmp_path / "base",
        [
            {"model.layers.0.q_proj.weight": ("BF16", [8, 16]), "model.embed.weight": ("BF16", [32, 16])},
            {"model.layers.1.q_proj.weight": ("BF16", [8, 16])},
            {"model.layers.2.norm.weight": ("BF16", [16])},
        ],
    )
    adapter = _adapter(
        tmp_path / "adapter", {"model.layers.0.q_proj": (8, 16), "model.layers.1.q_proj": (8, 16)}, rank=4, alpha=8
    )

    plan = plan_shard_merge(adapter, base)

    assert plan.modules == 2
    assert {shard: sorted(tensors) for shard, tensors in plan.targets.items()} == {
        "model-00000.safetensors": ["model.layers.0.q_proj.weight"],
        "model-00001.safetensors": ["model.layers.1.q_proj.weight"],
    }
    assert plan.shards == ("model-00000.safetensors", "model-00001.safetensors", "model-00002.safetensors")


def test_an_adapter_saved_without_the_peft_prefix_resolves_the_same(tmp_path: Path) -> None:
    base = _base(tmp_path / "base", [{"model.q_proj.weight": ("F32", [8, 16])}])
    adapter = _adapter(tmp_path / "adapter", {"model.q_proj": (8, 16)}, prefix="")

    assert plan_shard_merge(adapter, base).modules == 1


@pytest.mark.parametrize("indexed", [True, False], ids=["index-lists-shards", "model-safetensors"])
def test_a_root_safetensors_file_transformers_does_not_load_is_left_out_of_the_plan(
    tmp_path: Path, indexed: bool
) -> None:
    """Mistral's ``consolidated.safetensors`` holds the same weights under other names; copying it would ship them unmerged."""
    weight = {"model.q_proj.weight": ("BF16", [8, 16])}
    base = _base(tmp_path / "base", [])
    name = "model-00000.safetensors" if indexed else "model.safetensors"
    _write_safetensors_header(base / name, weight)
    _write_safetensors_header(base / "consolidated.safetensors", weight)  # even where it repeats a tensor name
    if indexed:
        (base / "model.safetensors.index.json").write_text(json.dumps({"weight_map": {"model.q_proj.weight": name}}))
    adapter = _adapter(tmp_path / "adapter", {"model.q_proj": (8, 16)})

    plan = plan_shard_merge(adapter, base)

    assert plan.shards == (name,)
    assert plan.modules == 1


def test_an_unreadable_index_is_refused(tmp_path: Path) -> None:
    base = _base(tmp_path / "base", [{"m.weight": ("BF16", [8, 16])}])
    (base / "model.safetensors.index.json").write_text("not json")
    adapter = _adapter(tmp_path / "adapter", {"m": (8, 16)})

    with pytest.raises(ShardMergeUnsupported, match="model.safetensors.index.json"):
        plan_shard_merge(adapter, base)


def test_modules_named_as_transformers_class_do_when_the_checkpoint_uses_the_remote_code_names(tmp_path: Path) -> None:
    """Nemotron-H: checkpoint ``backbone.*``, adapter ``model.*``."""
    base = _base(
        tmp_path / "base",
        [{"backbone.layers.0.mixer.in_proj.weight": ("BF16", [8, 16]), "lm_head.weight": ("BF16", [32, 16])}],
    )
    _write_config(base, "nemotron_h")
    adapter = _adapter(tmp_path / "adapter", {"model.layers.0.mixer.in_proj": (8, 16)})

    plan = plan_shard_merge(adapter, base)

    assert plan.targets == {
        "model-00000.safetensors": {
            "backbone.layers.0.mixer.in_proj.weight": AdapterTensors(
                "model.layers.0.mixer.in_proj",
                "base_model.model.model.layers.0.mixer.in_proj.lora_A.weight",
                "base_model.model.model.layers.0.mixer.in_proj.lora_B.weight",
            )
        }
    }


def test_a_checkpoint_tensor_transformers_fuses_on_load_cannot_be_merged_on_its_own(tmp_path: Path) -> None:
    """Nemotron-H stores one tensor per expert and transformers fuses them on load."""
    base = _base(tmp_path / "base", [{"backbone.layers.3.mixer.experts.0.up_proj.weight": ("BF16", [8, 16])}])
    _write_config(base, "nemotron_h")
    adapter = _adapter(tmp_path / "adapter", {"model.layers.3.mixer.experts.0.up_proj": (8, 16)})

    with pytest.raises(ShardMergeUnsupported, match="matches 0 base tensors"):
        plan_shard_merge(adapter, base)


_M = {"m.weight": ("BF16", [8, 16])}
_LORA_A = {"base_model.model.m.lora_A.weight": ("F32", [4, 16])}
_LORA_B = {"base_model.model.m.lora_B.weight": ("F32", [8, 4])}
_EXTRA = {"base_model.model.m.lora_embedding_A": ("F32", [8])}


@pytest.mark.parametrize(
    ("reason", "shards", "adapter"),
    [
        ("matches 0 base tensors", [_M], {"modules": {"other": (8, 16)}}),
        ("has shape", [{"m.weight": ("BF16", [16, 16])}], {}),
        ("has dtype", [{"m.weight": ("I8", [8, 16])}], {}),
        ("more than one base shard", [_M, _M], {}),
        ("no safetensors files", [], {}),
        (r"has \[.A.\] tensors", [_M], {"tensors": _LORA_A}),  # lora_B missing
        ("a DoRA adapter has", [_M], {"use_dora": True}),  # no magnitude vector
        ("sets modules_to_save", [_M], {"modules_to_save": ["lm_head"]}),
        # PEFT maps adapter layers onto original layers through it: the deltas would land on the wrong ones.
        ("sets layer_replication", [_M], {"layer_replication": [[1, 3]]}),
        ("config says", [_M], {"r": 8}),
        ("is not LoRA", [_M], {"peft_type": "IA3"}),
        ("is not a lora_A/lora_B weight", [_M], {"tensors": _LORA_A | _LORA_B | _EXTRA}),
        ("no readable adapter_config.json", [_M], {"config": False}),
    ],
)
def test_a_merge_it_cannot_reproduce_exactly_is_refused_before_anything_is_written(
    tmp_path: Path, reason: str, shards: list[dict[str, tuple[str, list[int]]]], adapter: dict[str, Any]
) -> None:
    base = _base(tmp_path / "base", shards)
    options: dict[str, Any] = {"modules": {"m": (8, 16)}, **adapter}
    has_config = options.pop("config", True)
    adapter_path = _adapter(tmp_path / "adapter", **options)
    if not has_config:
        (adapter_path / "adapter_config.json").unlink()

    with pytest.raises(ShardMergeUnsupported, match=reason):
        plan_shard_merge(adapter_path, base)


def test_an_adapter_the_shard_merge_refuses_is_merged_through_peft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    base = _base(tmp_path / "base", [{"m.weight": ("BF16", [8, 16])}])
    adapter = _adapter(tmp_path / "adapter", {"not.in.base": (8, 16)})
    calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(lora, "merge_lora_adapter_with_peft", lambda *args, **kwargs: calls.append((args, kwargs)))

    lora.merge_lora_adapter(adapter, str(base), tmp_path / "out", True, has_vision_tower=True, device_map="cpu")

    assert calls == [
        (
            (adapter, str(base), tmp_path / "out", True),
            {"has_vision_tower": True, "builtin_model_class": False, "device_map": "cpu"},
        )
    ]
    assert "Merging shard by shard is not possible (adapter module 'not.in.base' matches 0 base tensors" in caplog.text
    assert not (tmp_path / "out").exists()


# --- the merge itself, against PEFT, on a tiny model of every documented architecture --------------------


def _text_config(**extra: object) -> dict[str, object]:
    return {
        "hidden_size": 32,
        "intermediate_size": 64,
        "num_hidden_layers": 2,
        "num_attention_heads": 4,
        "num_key_value_heads": 2,
        "vocab_size": 96,
        "max_position_embeddings": 64,
        **extra,
    }


# model_type -> (config kwargs, is an image-text model). Nemotron-H "M*-E": one Mamba, attention, MLP, MoE layer.
ARCHITECTURES: dict[str, tuple[dict[str, object], bool]] = {
    "llama": (_text_config(), False),
    "qwen2": (_text_config(), False),
    "qwen3": (_text_config(head_dim=8), False),
    "mistral": (_text_config(), False),
    "phi3": (_text_config(pad_token_id=0, original_max_position_embeddings=64), False),
    "gpt_oss": (
        _text_config(
            head_dim=8,
            intermediate_size=32,
            num_local_experts=2,
            num_experts_per_tok=1,
            layer_types=["sliding_attention", "full_attention"],
        ),
        False,
    ),
    "nemotron_h": (
        _text_config(
            num_hidden_layers=4,
            head_dim=8,
            hybrid_override_pattern="M*-E",
            mamba_num_heads=4,
            mamba_head_dim=8,
            mamba_n_groups=1,
            ssm_state_size=8,
            n_routed_experts=2,
            num_experts_per_tok=1,
            moe_intermediate_size=16,
            moe_shared_expert_intermediate_size=16,
        ),
        False,
    ),
    "mistral3": (
        {
            "text_config": {"model_type": "ministral3", **_text_config(head_dim=8)},
            "vision_config": {
                "model_type": "pixtral",
                "hidden_size": 32,
                "intermediate_size": 64,
                "num_hidden_layers": 1,
                "num_attention_heads": 4,
                "head_dim": 8,
                "image_size": 32,
                "patch_size": 16,
            },
        },
        True,
    ),
    "qwen3_vl": (
        {
            "text_config": {
                "model_type": "qwen3_vl_text",
                "rope_scaling": {"rope_type": "default", "mrope_section": [1, 1, 2]},
                **_text_config(head_dim=8),
            },
            "vision_config": {
                "depth": 1,
                "hidden_size": 32,
                "intermediate_size": 64,
                "num_heads": 4,
                "out_hidden_size": 32,
                "patch_size": 16,
                "deepstack_visual_indexes": [0],
                "num_position_embeddings": 16,
            },
        },
        True,
    ),
    # Bolt E4B keeps Gemma 4's vision and audio towers; per-layer inputs and shared KV layers as in its config.
    "gemma4": (
        {
            "text_config": {
                "model_type": "gemma4_text",
                **_text_config(
                    head_dim=8,
                    global_head_dim=16,
                    hidden_size_per_layer_input=8,
                    vocab_size_per_layer_input=96,
                    num_kv_shared_layers=1,
                    layer_types=["sliding_attention", "full_attention"],
                    sliding_window=16,
                ),
            },
            "vision_config": {
                "model_type": "gemma4_vision",
                "hidden_size": 32,
                "intermediate_size": 64,
                "num_hidden_layers": 1,
                "num_attention_heads": 4,
                "num_key_value_heads": 4,
                "head_dim": 8,
                "global_head_dim": 8,
                "position_embedding_size": 64,
                "use_clipped_linears": True,
            },
            "audio_config": {
                "model_type": "gemma4_audio",
                "hidden_size": 32,
                "num_hidden_layers": 1,
                "num_attention_heads": 4,
                "output_proj_dims": 32,
            },
        },
        True,
    ),
}

# Not documented: GPT-2's Conv1D layers store weights transposed (``fan_in_fan_out``).
EXTRA_ARCHITECTURES: dict[str, tuple[dict[str, object], bool]] = {
    "gpt2": ({"n_embd": 32, "n_layer": 2, "n_head": 4, "vocab_size": 64, "n_positions": 64}, False),
}

# The docs' Nemotron-H recipes exclude the Mamba ``out_proj`` from LoRA.
LORA_CONFIG: dict[str, dict[str, object]] = {"nemotron_h": {"exclude_modules": r".*\.out_proj"}}

# Architectures whose checkpoint tensor names differ from the adapter's module names.
RENAMED_BY_TRANSFORMERS = {"nemotron_h", "mistral3"}

# Training models on docs/customizer/models -> architecture. Super VL (remote code) has its own test.
DOCUMENTED_MODELS: dict[str, str] = {
    "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-BF16": "nemotron_h",
    "nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-BF16": "nemotron_h",
    "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16": "nemotron_h",
    "nvidia/NVIDIA-Nemotron-Nano-9B-v2": "nemotron_h",
    "nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-BF16": "gemma4",
    "Qwen/Qwen2.5-1.5B-Instruct": "qwen2",
    "Qwen/Qwen3-0.6B": "qwen3",
    "Qwen/Qwen3-VL-8B-Instruct": "qwen3_vl",
}
REMOTE_CODE_MODELS = {"nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-BF16"}


def _documented_training_models() -> set[str]:
    """Hugging Face ids on the model pages, except NVFP4 (inference only) and embedding models."""
    pages = [path for path in DOCS_MODELS.glob("*.mdx") if path.stem not in {"index", "embedding", "data-format"}]
    return {
        model
        for page in pages
        for model in re.findall(r"https://huggingface\.co/([\w.-]+/[\w.-]+)", page.read_text(encoding="utf-8"))
        if not model.endswith("NVFP4")
    }


@pytest.mark.skipif(not DOCS_MODELS.is_dir(), reason="docs are not in the tree")
def test_every_model_the_docs_list_is_covered_below() -> None:
    """Fails when a model is added to the docs without a matching architecture here."""
    assert _documented_training_models() == set(DOCUMENTED_MODELS) | REMOTE_CODE_MODELS


def _tensors(directory: Path) -> dict[str, object]:
    from safetensors import safe_open

    tensors: dict[str, object] = {}
    for shard in sorted(directory.glob("*.safetensors")):
        with safe_open(shard, framework="pt") as handle:
            tensors.update({name: handle.get_tensor(name) for name in handle.keys()})  # noqa: SIM118
    return tensors


def _build_checkpoint_and_adapter(
    model_type: str, root: Path, adapter_dtype: str, **lora: Any
) -> tuple[Path, Path, int]:
    """A tiny sharded checkpoint and a random LoRA adapter on every linear layer. Returns both paths and the
    adapter's module count."""
    import torch  # ty: ignore[unresolved-import]
    from peft import LoraConfig, get_peft_model  # ty: ignore[unresolved-import]
    from safetensors.torch import load_file, save_file
    from transformers import AutoConfig, AutoModelForCausalLM, AutoModelForImageTextToText

    kwargs, image_text = {**ARCHITECTURES, **EXTRA_ARCHITECTURES}[model_type]
    auto_model = AutoModelForImageTextToText if image_text else AutoModelForCausalLM
    torch.manual_seed(0)
    model = auto_model.from_config(AutoConfig.for_model(model_type, **kwargs)).to(torch.bfloat16)
    base = root / "base"
    model.save_pretrained(base, max_shard_size="40KB")

    settings = {"r": 4, "lora_alpha": 8, "target_modules": "all-linear", **LORA_CONFIG.get(model_type, {}), **lora}
    peft_model = get_peft_model(model, LoraConfig(**settings))
    for name, parameter in peft_model.named_parameters():
        if "lora_B" in name:
            parameter.data.normal_(0, 0.05)
        elif "lora_magnitude_vector" in name:  # DoRA starts at the weight norm; move it so the merge is not a no-op
            parameter.data.mul_(1 + 0.1 * torch.randn_like(parameter))
    adapter = root / "adapter"
    peft_model.save_pretrained(adapter)
    weights = load_file(adapter / "adapter_model.safetensors")
    if adapter_dtype == "bf16":
        save_file(
            {key: value.to(torch.bfloat16) for key, value in weights.items()}, adapter / "adapter_model.safetensors"
        )
    return base, adapter, sum(".lora_A." in key for key in weights)


def _merge_both_ways(model_type: str, root: Path, adapter_dtype: str = "fp32", **lora: Any):
    """Merge a tiny *model_type* shard by shard and through PEFT, requiring identical tensors. Returns the plan
    and the adapter's tensors."""
    torch = pytest.importorskip("torch")
    pytest.importorskip("peft")
    pytest.importorskip("transformers")
    from peft import PeftModel  # ty: ignore[unresolved-import]
    from transformers import AutoModelForCausalLM, AutoModelForImageTextToText

    base, adapter, modules = _build_checkpoint_and_adapter(model_type, root, adapter_dtype, **lora)
    has_vision_tower = {**ARCHITECTURES, **EXTRA_ARCHITECTURES}[model_type][1]
    plan = plan_shard_merge(adapter, base, has_vision_tower=has_vision_tower)
    merge_into_shards(plan, root / "shard-merged")
    auto_model = AutoModelForImageTextToText if has_vision_tower else AutoModelForCausalLM
    PeftModel.from_pretrained(
        auto_model.from_pretrained(base, dtype=torch.bfloat16), str(adapter)
    ).merge_and_unload().save_pretrained(root / "peft-merged", safe_serialization=True)

    original, by_shards, by_peft = _tensors(base), _tensors(root / "shard-merged"), _tensors(root / "peft-merged")
    assert plan.modules == modules, "an adapter module was left out of the plan"
    assert set(by_shards) == set(original), "the shard merge changed which tensors the checkpoint has"
    assert set(by_peft) <= set(by_shards)
    changed = {name for name in original if not torch.equal(original[name], by_shards[name])}
    assert len(changed) == modules
    assert changed <= set(by_peft)
    assert all(torch.equal(by_peft[name], by_shards[name]) for name in by_peft), (
        "shard merge and PEFT disagree on: "
        + ", ".join(name for name in by_peft if not torch.equal(by_peft[name], by_shards[name]))
    )
    return plan, _tensors(adapter)


@pytest.mark.parametrize("model_type", sorted(ARCHITECTURES))
def test_the_shard_merge_writes_the_tensors_peft_merges_for_every_documented_architecture(
    tmp_path: Path, model_type: str
) -> None:
    plan, adapter_tensors = _merge_both_ways(model_type, tmp_path)

    adapter_names = {key.removeprefix("base_model.model.").split(".lora_")[0] + ".weight" for key in adapter_tensors}
    planned = {name for tensors in plan.targets.values() for name in tensors}
    assert (planned != adapter_names) is (model_type in RENAMED_BY_TRANSFORMERS), (
        "the adapter's module names and the checkpoint's tensor names differ exactly for the renamed architectures"
    )


def test_a_bf16_adapter_merges_to_the_same_weights_as_peft(tmp_path: Path) -> None:
    """PEFT casts a bf16 adapter to fp32 on load."""
    _merge_both_ways("llama", tmp_path, "bf16")


def test_the_merged_checkpoint_is_the_base_checkpoint_with_its_files_and_index(tmp_path: Path) -> None:
    pytest.importorskip("torch")
    pytest.importorskip("peft")
    pytest.importorskip("transformers")
    base, adapter, _ = _build_checkpoint_and_adapter("llama", tmp_path, "fp32")
    (base / "tokenizer_config.json").write_text("{}")
    (base / "modeling_custom.py").write_text("# remote code")
    (base / ".cache").mkdir()
    _write_safetensors_header(base / "consolidated.safetensors", {"layers.0.wq.weight": ("BF16", [8, 16])})
    merged = tmp_path / "merged"

    merge_into_shards(plan_shard_merge(adapter, base), merged)

    assert sorted(path.name for path in merged.iterdir()) == sorted(
        path.name
        for path in base.iterdir()
        if not path.name.startswith(".") and path.name != "consolidated.safetensors"
    )
    assert (merged / "model.safetensors.index.json").read_bytes() == (
        base / "model.safetensors.index.json"
    ).read_bytes()
    assert not list(merged.glob("*.partial"))


def test_the_named_chat_templates_of_the_base_checkpoint_are_kept(tmp_path: Path) -> None:
    """transformers picks tool_use.jinja from this directory when tools are passed, so a merge cannot drop it."""
    base, merged = tmp_path / "base", tmp_path / "merged"
    (base / "additional_chat_templates").mkdir(parents=True)
    (base / "additional_chat_templates" / "tool_use.jinja").write_text("{{ tools }}")
    (base / "other_dir").mkdir()
    (base / "other_dir" / "ignored.txt").write_text("not a checkpoint file")
    (base / ".cache").mkdir()
    (base / "config.json").write_text("{}")
    (base / "model-00001.safetensors").write_bytes(b"shard")
    merged.mkdir()

    copy_checkpoint_files(base, merged)

    assert sorted(path.name for path in merged.iterdir()) == ["additional_chat_templates", "config.json"]
    assert (merged / "additional_chat_templates" / "tool_use.jinja").read_text() == "{{ tools }}"


def test_pickled_weight_files_of_the_base_checkpoint_are_not_copied(tmp_path: Path) -> None:
    """Stale pickled weights (``.pt``, ``.bin``) would sit next to the merged shards."""
    base, merged = tmp_path / "base", tmp_path / "merged"
    base.mkdir()
    (base / "config.json").write_text("{}")
    (base / "input_embeddings.pt").write_bytes(b"offload")
    (base / "pytorch_model.bin").write_bytes(b"pickle")
    (base / "model-00001.safetensors").write_bytes(b"shard")
    merged.mkdir()

    copy_checkpoint_files(base, merged)

    assert [path.name for path in merged.iterdir()] == ["config.json"]


# Variants are architecture-independent, so llama carries them.
LORA_VARIANTS: dict[str, dict[str, Any]] = {
    "rslora": {"use_rslora": True},
    "dora": {"use_dora": True},
    "rank-and-alpha-per-module": {
        "rank_pattern": {"q_proj": 2, "down_proj": 8},
        "alpha_pattern": {"v_proj": 16, "down_proj": 4},
    },
    "dora-with-rslora-and-patterns": {
        "use_dora": True,
        "use_rslora": True,
        "rank_pattern": {"q_proj": 2},
        "alpha_pattern": {"q_proj": 3},
    },
}


@pytest.mark.parametrize("variant", sorted(LORA_VARIANTS))
def test_a_lora_variant_merges_shard_by_shard_to_the_weights_peft_merges(tmp_path: Path, variant: str) -> None:
    _merge_both_ways("llama", tmp_path, **LORA_VARIANTS[variant])


@pytest.mark.parametrize("lora", [{}, {"use_dora": True}], ids=["plain", "dora"])
def test_transposed_conv1d_weights_merge_as_peft_merges_them(tmp_path: Path, lora: dict[str, Any]) -> None:
    _merge_both_ways("gpt2", tmp_path, target_modules=["c_attn", "c_proj", "c_fc"], fan_in_fan_out=True, **lora)


# --- Nemotron 3.5 Super VL: remote code, so no transformers class to build a tiny model from -------------

# One of each module kind (out, in) from an adapter trained on the real checkpoint.
SUPER_VL_ADAPTER_MODULES = {
    "language_model.backbone.layers.0.mixer.in_proj": (18560, 4096),  # Mamba
    "language_model.backbone.layers.1.mixer.fc1_latent_proj": (1024, 4096),  # MoE
    "language_model.backbone.layers.1.mixer.fc2_latent_proj": (4096, 1024),
    "language_model.backbone.layers.1.mixer.shared_experts.up_proj": (5376, 4096),
    "language_model.backbone.layers.2.mixer.q_proj": (4096, 4096),  # attention
}


def test_the_super_vl_adapter_resolves_every_module_to_the_remote_code_checkpoint_names(tmp_path: Path) -> None:
    """With no transformers class, names resolve against the checkpoint's own ``language_model.backbone.*``."""
    modules = SUPER_VL_ADAPTER_MODULES
    shards = [
        {f"{name}.weight": ("BF16", list(shape)) for name, shape in list(modules.items())[start::2]} for start in (0, 1)
    ]
    shards[0] |= {"language_model.lm_head.weight": ("BF16", [32, 16])}
    shards[1] |= {"vision_model.radio_model.model.blocks.0.attn.qkv.weight": ("BF16", [24, 8])}
    base = _base(tmp_path / "base", shards)
    (base / "config.json").write_text(json.dumps({"model_type": "NemotronH_Omni_Reasoning_V3", "auto_map": {}}))

    plan = plan_shard_merge(_adapter(tmp_path / "adapter", modules, rank=64, alpha=128), base)

    assert plan.modules == len(modules)
    assert {name for tensors in plan.targets.values() for name in tensors} == {f"{name}.weight" for name in modules}
