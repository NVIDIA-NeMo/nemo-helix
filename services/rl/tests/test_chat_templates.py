# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The RL export writes the chat template where serving reads it."""

import json
from pathlib import Path

import pytest
from nhx.customization_common.training.chat_export_metadata import end_of_turn_tokens
from nhx.rl.tasks.training.chat_templates import TEMPLATES_DIR, apply_chat_template_to_checkpoint

NEW = "{% for m in messages %}{{ m.content }}{% endfor %}"


def _checkpoint(path: Path, *, with_template_file: bool) -> Path:
    (path / "tokenizer_config.json").write_text(json.dumps({"chat_template": "old", "eos_token": "<eos>"}))
    if with_template_file:
        (path / "chat_template.jinja").write_text("old")
    return path


def test_a_checkpoint_with_a_template_file_has_it_rewritten_along_with_the_config_entry(tmp_path: Path) -> None:
    _checkpoint(tmp_path, with_template_file=True)

    apply_chat_template_to_checkpoint(tmp_path, NEW)

    assert (tmp_path / "chat_template.jinja").read_text() == NEW
    assert json.loads((tmp_path / "tokenizer_config.json").read_text())["chat_template"] == NEW


def test_a_checkpoint_without_a_template_file_does_not_gain_one(tmp_path: Path) -> None:
    _checkpoint(tmp_path, with_template_file=False)

    apply_chat_template_to_checkpoint(tmp_path, NEW)

    assert not (tmp_path / "chat_template.jinja").exists()
    assert json.loads((tmp_path / "tokenizer_config.json").read_text())["chat_template"] == NEW


def test_a_checkpoint_without_a_tokenizer_config_keeps_its_template_file(tmp_path: Path) -> None:
    (tmp_path / "chat_template.jinja").write_text("old")

    apply_chat_template_to_checkpoint(tmp_path, NEW)

    assert (tmp_path / "chat_template.jinja").read_text() == "old"


#: The special tokens a checkpoint's tokenizer would register for the shipped templates.
_SPECIAL = ["<|im_end|>", "<|im_start|>", "<|eot_id|>", "<|eom_id|>", "<|end_of_text|>", "<|start_header_id|>"]
_END_OF_TURN = {"phi-4.jinja": "<|im_end|>"}  # every other shipped template ends the turn with <|eot_id|>


@pytest.mark.parametrize("template_file", sorted(TEMPLATES_DIR.glob("*.jinja")), ids=lambda path: path.name)
def test_every_shipped_template_ends_the_turn_with_a_token_the_export_can_read(
    tmp_path: Path, template_file: Path
) -> None:
    """The shipped templates wrap assistant turns in generation blocks; the reader must still find the token."""
    decoder = {str(1000 + i): {"content": token, "special": True} for i, token in enumerate(_SPECIAL)}
    (tmp_path / "tokenizer_config.json").write_text(
        json.dumps({"chat_template": template_file.read_text(), "added_tokens_decoder": decoder})
    )

    found = [token for token, _ in end_of_turn_tokens(tmp_path)]

    assert found == [_END_OF_TURN.get(template_file.name, "<|eot_id|>")]
