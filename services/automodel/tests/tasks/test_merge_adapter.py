# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Merge task. ``merge_lora_adapter`` needs torch and real weights, so ``run_merge`` gets a stand-in that
writes the checkpoint a merge would; the tests check what the step does around it."""

import json
from pathlib import Path

import pytest
from nhx.automodel.tasks.merge_adapter import MergeAdapterStepConfig, run_merge, uses_builtin_model_class
from nhx.automodel.tasks.training.backends.registry import MODEL_ARCH_MAPPING
from nhx.automodel.tasks.training.chat_templates import apply_chat_template_to_checkpoint

REGISTERED = next(iter(MODEL_ARCH_MAPPING))


def _base(path: Path, architecture: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "config.json").write_text(json.dumps({"architectures": [architecture]}))
    return path


@pytest.mark.parametrize(
    ("architecture", "override", "expected"),
    [(REGISTERED, False, True), (REGISTERED, True, False), ("NotRegistered", False, False)],
)
def test_builtin_class_is_used_for_architectures_automodel_implements(
    tmp_path: Path, architecture: str, override: bool, expected: bool
) -> None:
    assert uses_builtin_model_class(_base(tmp_path, architecture), override_custom_impl=override) is expected


@pytest.mark.parametrize("template", ["{{ m }}", None])
def test_run_merge_gives_the_merge_its_flags_and_applies_the_chat_template(
    tmp_path: Path, template: str | None
) -> None:
    base, adapter, output = _base(tmp_path / "base", REGISTERED), tmp_path / "adapter", tmp_path / "out"
    calls: list[dict] = []

    def merge(**kwargs) -> None:
        calls.append(kwargs)
        kwargs["output_path"].mkdir()
        (kwargs["output_path"] / "tokenizer_config.json").write_text('{"eos_token": "</s>"}')

    run_merge(
        MergeAdapterStepConfig(has_vision_tower=True, trust_remote_code=True, chat_template=template),
        base=base, adapter=adapter, output=output, merge=merge,
    )  # fmt: skip

    assert calls == [
        dict(adapter_path=adapter, base_model_path=str(base), output_path=output, trust_remote_code=True,
             has_vision_tower=True, builtin_model_class=True, device_map="cpu")
    ]  # fmt: skip
    tokenizer = json.loads((output / "tokenizer_config.json").read_text())
    assert tokenizer.get("chat_template") == template and tokenizer["eos_token"] == "</s>"


def test_run_merge_updates_the_chat_template_file_transformers_prefers(tmp_path: Path) -> None:
    output = tmp_path / "out"

    def merge(**kwargs) -> None:
        kwargs["output_path"].mkdir()
        (kwargs["output_path"] / "tokenizer_config.json").write_text("{}")
        (kwargs["output_path"] / "chat_template.jinja").write_text("{{ old }}")

    run_merge(
        MergeAdapterStepConfig(chat_template="{{ new }}"),
        base=_base(tmp_path / "base", REGISTERED), adapter=tmp_path / "adapter", output=output, merge=merge,
    )  # fmt: skip

    assert (output / "chat_template.jinja").read_text() == "{{ new }}"
    assert json.loads((output / "tokenizer_config.json").read_text())["chat_template"] == "{{ new }}"


def _chatml_checkpoint(path: Path) -> Path:
    """What a merge writes for a Qwen base: its template and special tokens, and a generation config that ignores <|im_end|>."""
    path.mkdir()
    (path / "tokenizer_config.json").write_text(
        json.dumps({"added_tokens_decoder": {"151645": {"content": "<|im_end|>", "special": True}}})
    )
    (path / "generation_config.json").write_text(json.dumps({"eos_token_id": 151643}))
    return path


def test_run_merge_makes_the_merged_chat_model_stop_at_the_end_of_turn(tmp_path: Path) -> None:
    output = tmp_path / "out"

    run_merge(
        MergeAdapterStepConfig(chat_template="{% for m in messages %}{{ m.content }}<|im_end|>\n{% endfor %}"),
        base=_base(tmp_path / "base", REGISTERED), adapter=tmp_path / "adapter", output=output,
        merge=lambda **kwargs: _chatml_checkpoint(kwargs["output_path"]),
    )  # fmt: skip

    assert json.loads((output / "generation_config.json").read_text())["eos_token_id"] == [151645, 151643]


def test_a_template_that_cannot_render_does_not_fail_the_export(tmp_path: Path) -> None:
    output = _chatml_checkpoint(tmp_path / "out")

    apply_chat_template_to_checkpoint(output, "{{ messages[5].content }}")

    assert json.loads((output / "generation_config.json").read_text())["eos_token_id"] == 151643
