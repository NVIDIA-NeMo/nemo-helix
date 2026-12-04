# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Merged export of an adapter that trained whole modules."""

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
from nhx.unsloth.tasks.training.backends import unsloth_sft


def test_a_trained_lm_head_unties_the_embeddings_in_the_output_config(tmp_path):
    (tmp_path / "config.json").write_text(
        json.dumps({"tie_word_embeddings": True, "text_config": {"tie_word_embeddings": True}})
    )

    unsloth_sft._untie_word_embeddings(tmp_path)

    config = json.loads((tmp_path / "config.json").read_text())
    assert config["tie_word_embeddings"] is False
    assert config["text_config"]["tie_word_embeddings"] is False


def test_a_config_that_omits_the_tie_field_is_still_untied(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"model_type": "gemma", "text_config": {"hidden_size": 8}}))

    unsloth_sft._untie_word_embeddings(tmp_path)

    config = json.loads((tmp_path / "config.json").read_text())
    assert config["tie_word_embeddings"] is False
    assert config["text_config"]["tie_word_embeddings"] is False
    assert config["text_config"]["hidden_size"] == 8


@pytest.mark.parametrize("modules_to_save", [["lm_head"], None])
def test_only_an_adapter_with_modules_to_save_takes_the_shard_merge(tmp_path, monkeypatch, modules_to_save):
    calls = []
    monkeypatch.setattr(unsloth_sft, "_merge_with_trained_modules", lambda *args: calls.append("shard merge"))
    monkeypatch.setattr(unsloth_sft, "apply_chat_export_metadata", lambda path: None)
    model = SimpleNamespace(
        peft_config={"default": SimpleNamespace(modules_to_save=modules_to_save)},
        save_pretrained_merged=lambda *args, **kwargs: calls.append("unsloth merge"),
    )
    spec = cast(Any, SimpleNamespace(output=SimpleNamespace(save_method="merged_16bit")))

    unsloth_sft._save_model(model, object(), tmp_path / "out", spec, str(tmp_path))

    assert calls == (["shard merge"] if modules_to_save else ["unsloth merge"])
