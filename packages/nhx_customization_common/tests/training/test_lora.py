# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import sys
import types
from pathlib import Path
from typing import Self

import pytest
from nhx.customization_common.training import lora
from nhx.customization_common.training.lora import (
    TRAINED_WEIGHTS_FILE,
    apply_trained_weights,
    split_trained_modules,
)


class _Model:
    path: str
    kwargs: dict[str, object]

    @classmethod
    def from_pretrained(cls, path: str, **kwargs: object) -> Self:
        model = cls()
        model.path = path
        model.kwargs = kwargs
        return model

    def save_pretrained(self, path: Path, safe_serialization: bool = False) -> None:
        Path(path).mkdir(parents=True, exist_ok=True)
        (Path(path) / "config.json").write_text(json.dumps({"auto_map": {"AutoConfig": "configuration.Config"}}))

    def merge_and_unload(self) -> Self:
        return self


class _Causal(_Model):
    pass


class _ImageText(_Model):
    pass


class _Tokenizer:
    @staticmethod
    def from_pretrained(path: str, trust_remote_code: bool = False) -> "_Tokenizer":
        del path, trust_remote_code
        return _Tokenizer()

    def save_pretrained(self, path: Path) -> None:
        (Path(path) / "tokenizer_config.json").write_text("{}")
        (Path(path) / "chat_template.jinja").write_text("tokenizer")


class _Processor:
    @staticmethod
    def from_pretrained(path: str, trust_remote_code: bool = False) -> "_Processor":
        del path, trust_remote_code
        return _Processor()

    def save_pretrained(self, path: Path) -> None:
        (Path(path) / "preprocessor_config.json").write_text("{}")
        (Path(path) / "chat_template.jinja").write_text("processor")


class _Peft:
    loaded: _Model | None = None
    adapter: str | None = None

    @staticmethod
    def from_pretrained(model: _Model, adapter: str) -> _Model:
        _Peft.loaded = model
        _Peft.adapter = adapter
        return model


def _module(name: str, **attrs: object) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


def _install_ml_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "torch", _module("torch", bfloat16="bf16"))
    monkeypatch.setitem(sys.modules, "peft", _module("peft", PeftModel=_Peft))
    monkeypatch.setitem(
        sys.modules,
        "transformers",
        _module(
            "transformers",
            AutoModelForCausalLM=_Causal,
            AutoModelForImageTextToText=_ImageText,
            AutoTokenizer=_Tokenizer,
            AutoProcessor=_Processor,
        ),
    )


@pytest.mark.parametrize(
    ("has_vision_tower", "model_cls"),
    [(False, _Causal), (True, _ImageText)],
)
def test_merge_loads_the_model_class_for_the_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_vision_tower: bool,
    model_cls: type[_Model],
) -> None:
    _Peft.loaded = None
    _Peft.adapter = None
    _install_ml_stubs(monkeypatch)
    monkeypatch.setattr(lora, "_merge_parent", lambda: tmp_path)
    adapter = tmp_path / "adapter"
    output = tmp_path / "output"

    lora.merge_lora_adapter_with_peft(
        adapter,
        "/models/base",
        output,
        True,
        has_vision_tower=has_vision_tower,
    )

    assert isinstance(_Peft.loaded, model_cls)
    assert _Peft.loaded.path == "/models/base"
    assert _Peft.loaded.kwargs["torch_dtype"] == "bf16"
    assert _Peft.loaded.kwargs["trust_remote_code"] is True
    assert _Peft.adapter == str(adapter)
    assert (output / "config.json").is_file()
    assert (output / "tokenizer_config.json").is_file()
    assert (output / "preprocessor_config.json").is_file() is has_vision_tower
    assert (output / "chat_template.jinja").read_text() == ("processor" if has_vision_tower else "tokenizer")
    assert not list(tmp_path.glob("merged_lora-*"))


@pytest.mark.parametrize(
    ("builtin_model_class", "has_builtin_class", "model_trust_remote_code"),
    [(True, True, False), (True, False, True), (False, True, True)],
    ids=["adapter-uses-builtin-names", "no-builtin-class-for-the-type", "adapter-uses-remote-code-names"],
)
def test_merge_loads_the_class_whose_module_names_the_adapter_uses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    builtin_model_class: bool,
    has_builtin_class: bool,
    model_trust_remote_code: bool,
) -> None:
    """Automodel's Nemotron-H saves adapters as ``model.*``; its remote code names those modules ``backbone.*``."""
    _install_ml_stubs(monkeypatch)
    monkeypatch.setattr(lora, "_merge_parent", lambda: tmp_path)
    monkeypatch.setattr(lora, "_has_builtin_model_class", lambda path: has_builtin_class)
    output = tmp_path / "output"

    lora.merge_lora_adapter_with_peft(
        tmp_path / "adapter", "/models/base", output, True, builtin_model_class=builtin_model_class
    )

    assert _Peft.loaded is not None
    assert _Peft.loaded.kwargs["trust_remote_code"] is model_trust_remote_code
    # Saved from transformers' own class, the checkpoint ships no remote code for auto_map to name.
    assert ("auto_map" in json.loads((output / "config.json").read_text())) is model_trust_remote_code


def save_trained_weights(weights, adapter):
    from safetensors.torch import save_file

    save_file(weights, str(Path(adapter) / TRAINED_WEIGHTS_FILE), metadata={"format": "pt"})


def _write_shards(path, shards):
    from safetensors.torch import save_file

    for name, tensors in shards.items():
        save_file(tensors, str(path / name), metadata={"format": "pt"})
    weight_map = {tensor: shard for shard, tensors in shards.items() for tensor in tensors}
    (path / "model.safetensors.index.json").write_text(json.dumps({"weight_map": weight_map}))


def test_trained_weights_replace_merged_tensors_in_their_shard(tmp_path):
    torch = pytest.importorskip("torch")
    from safetensors.torch import load_file

    adapter, merged = tmp_path / "adapter", tmp_path / "merged"
    adapter.mkdir()
    merged.mkdir()
    _write_shards(
        merged,
        {
            "a.safetensors": {"embed.weight": torch.zeros(2, 2, dtype=torch.bfloat16)},
            "b.safetensors": {"proj.weight": torch.ones(2, 2, dtype=torch.bfloat16)},
        },
    )
    save_trained_weights({"embed.weight": torch.full((2, 2), 3.0)}, adapter)

    apply_trained_weights(adapter, merged)

    embed = load_file(str(merged / "a.safetensors"))["embed.weight"]
    assert embed.dtype == torch.bfloat16 and embed.eq(3).all()
    assert load_file(str(merged / "b.safetensors"))["proj.weight"].eq(1).all()


def test_a_trained_weight_the_merged_checkpoint_lacks_fails_the_merge(tmp_path):
    torch = pytest.importorskip("torch")

    adapter, merged = tmp_path / "adapter", tmp_path / "merged"
    adapter.mkdir()
    merged.mkdir()
    _write_shards(merged, {"a.safetensors": {"embed.weight": torch.zeros(2, 2)}})
    save_trained_weights({"other.weight": torch.ones(2, 2)}, adapter)

    with pytest.raises(ValueError, match="other.weight"):
        apply_trained_weights(adapter, merged)


def test_a_saved_adapter_splits_into_lora_tensors_and_trained_modules_that_can_be_new_to_the_base(tmp_path):
    torch = pytest.importorskip("torch")
    from safetensors.torch import load_file, save_file

    adapter, merged = tmp_path / "adapter", tmp_path / "merged"
    adapter.mkdir()
    merged.mkdir()
    save_file(
        {
            "base_model.model.q.lora_A.weight": torch.zeros(1, 2),
            "base_model.model.lm_head.weight": torch.full((2, 2), 3.0),
        },
        str(adapter / "adapter_model.safetensors"),
    )
    (adapter / "adapter_config.json").write_text(json.dumps({"r": 1, "modules_to_save": ["lm_head"]}))
    _write_shards(merged, {"a.safetensors": {"embed.weight": torch.zeros(2, 2, dtype=torch.bfloat16)}})

    split_trained_modules(adapter)
    with pytest.raises(ValueError, match="lm_head.weight"):
        apply_trained_weights(adapter, merged)
    apply_trained_weights(adapter, merged, allow_new=True)

    assert list(load_file(str(adapter / "adapter_model.safetensors"))) == ["base_model.model.q.lora_A.weight"]
    assert "modules_to_save" not in json.loads((adapter / "adapter_config.json").read_text())
    head = load_file(str(merged / "a.safetensors"))["lm_head.weight"]
    assert head.dtype == torch.bfloat16 and head.eq(3).all()
    assert (
        json.loads((merged / "model.safetensors.index.json").read_text())["weight_map"]["lm_head.weight"]
        == "a.safetensors"
    )


def _tied_adapter(adapter, *, ensure_weight_tying):
    torch = pytest.importorskip("torch")
    from safetensors.torch import save_file

    adapter.mkdir()
    embedding = torch.full((2, 2), 3.0)
    save_file(
        {
            "base_model.model.q.lora_A.weight": torch.zeros(1, 2),
            "base_model.model.model.embed_tokens.weight": embedding,
            "base_model.model.lm_head.weight": embedding.clone(),
        },
        str(adapter / "adapter_model.safetensors"),
    )
    config = {"r": 1, "modules_to_save": ["lm_head", "model.embed_tokens"]}
    if ensure_weight_tying:
        config["ensure_weight_tying"] = True
    (adapter / "adapter_config.json").write_text(json.dumps(config))


def test_the_second_copy_of_a_tied_weight_is_not_added_to_a_checkpoint_that_stores_it_once(tmp_path):
    torch = pytest.importorskip("torch")
    from safetensors.torch import load_file

    adapter, merged = tmp_path / "adapter", tmp_path / "merged"
    merged.mkdir()
    _tied_adapter(adapter, ensure_weight_tying=True)
    _write_shards(merged, {"a.safetensors": {"model.embed_tokens.weight": torch.zeros(2, 2)}})
    split_trained_modules(adapter)

    apply_trained_weights(adapter, merged)

    tensors = load_file(str(merged / "a.safetensors"))
    assert list(tensors) == ["model.embed_tokens.weight"]
    assert tensors["model.embed_tokens.weight"].eq(3).all()


def test_a_head_that_differs_from_the_embedding_is_not_taken_for_a_tied_copy(tmp_path):
    torch = pytest.importorskip("torch")
    from safetensors.torch import load_file, save_file

    adapter, merged = tmp_path / "adapter", tmp_path / "merged"
    merged.mkdir()
    _tied_adapter(adapter, ensure_weight_tying=True)
    save_file(
        {
            "base_model.model.q.lora_A.weight": torch.zeros(1, 2),
            "base_model.model.model.embed_tokens.weight": torch.full((2, 2), 3.0),
            "base_model.model.lm_head.weight": torch.full((2, 2), 5.0),
        },
        str(adapter / "adapter_model.safetensors"),
    )
    _write_shards(merged, {"a.safetensors": {"model.embed_tokens.weight": torch.zeros(2, 2)}})
    split_trained_modules(adapter)

    with pytest.raises(ValueError, match="lm_head.weight"):
        apply_trained_weights(adapter, merged)
    assert load_file(str(merged / "a.safetensors"))["model.embed_tokens.weight"].eq(0).all()


def test_without_ensure_weight_tying_a_missing_head_still_fails_the_merge(tmp_path):
    torch = pytest.importorskip("torch")

    adapter, merged = tmp_path / "adapter", tmp_path / "merged"
    merged.mkdir()
    _tied_adapter(adapter, ensure_weight_tying=False)
    _write_shards(merged, {"a.safetensors": {"model.embed_tokens.weight": torch.zeros(2, 2)}})
    split_trained_modules(adapter)

    with pytest.raises(ValueError, match="lm_head.weight"):
        apply_trained_weights(adapter, merged)


def test_merging_an_adapter_with_modules_to_save_splits_a_copy_and_leaves_the_saved_adapter_alone(
    tmp_path, monkeypatch
):
    torch = pytest.importorskip("torch")
    from safetensors.torch import load_file

    adapter, base, output = tmp_path / "adapter", tmp_path / "base", tmp_path / "out"
    base.mkdir()
    output.mkdir()
    _tied_adapter(adapter, ensure_weight_tying=True)
    saved = (adapter / "adapter_model.safetensors").read_bytes()
    saved_config = (adapter / "adapter_config.json").read_text()
    seen = {}

    def plan(adapter_path, *_):
        seen["tensors"] = sorted(load_file(str(adapter_path / "adapter_model.safetensors")))
        seen["config"] = json.loads((adapter_path / "adapter_config.json").read_text())
        return types.SimpleNamespace(modules=1, shards=["a.safetensors"])

    def merge_into_shards(_plan, output_path):
        _write_shards(output_path, {"a.safetensors": {"model.embed_tokens.weight": torch.zeros(2, 2)}})

    monkeypatch.setattr(lora, "plan_shard_merge", plan)
    monkeypatch.setattr(lora, "merge_into_shards", merge_into_shards)

    lora.merge_lora_adapter(adapter, str(base), output, False)

    assert seen["tensors"] == ["base_model.model.q.lora_A.weight"]
    assert "modules_to_save" not in seen["config"]
    assert (adapter / "adapter_model.safetensors").read_bytes() == saved
    assert (adapter / "adapter_config.json").read_text() == saved_config
    assert not (adapter / TRAINED_WEIGHTS_FILE).exists()
    merged = load_file(str(output / "a.safetensors"))
    assert list(merged) == ["model.embed_tokens.weight"]
    assert merged["model.embed_tokens.weight"].eq(3).all()


def test_a_trained_weight_is_written_under_the_name_the_checkpoint_stores(tmp_path, monkeypatch):
    torch = pytest.importorskip("torch")
    from safetensors.torch import load_file

    adapter, merged = tmp_path / "adapter", tmp_path / "merged"
    adapter.mkdir()
    merged.mkdir()
    _write_shards(merged, {"a.safetensors": {"backbone.embed.weight": torch.zeros(2, 2)}})
    save_trained_weights({"model.embed.weight": torch.full((2, 2), 3.0)}, adapter)
    monkeypatch.setattr(lora, "_checkpoint_renamer", lambda *_: lambda name: name.replace("backbone.", "model."))

    apply_trained_weights(adapter, merged)

    assert load_file(str(merged / "a.safetensors"))["backbone.embed.weight"].eq(3).all()
