# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The RL export writes the chat template where serving reads it."""

import json
from pathlib import Path

from nhx.rl.tasks.training.chat_templates import apply_chat_template_to_checkpoint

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
