# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A chat checkpoint exported from a base model stops at its chat template's end-of-turn token."""

import json
from pathlib import Path

from nhx.customization_common.training.chat_export_metadata import apply_chat_export_metadata

CHATML = (
    "{% for m in messages %}<|im_start|>{{ m.role }}\n{{ m.content }}<|im_end|>\n{% endfor %}"
    "{% if add_generation_prompt %}<|im_start|>assistant\n{% endif %}"
)
SPECIAL = {"<|endoftext|>": 151643, "<|im_start|>": 151644, "<|im_end|>": 151645, "<|eom_id|>": 151646}


def _checkpoint(path: Path, *, template: str = CHATML, eos: object = 151643) -> Path:
    files = {
        "generation_config.json": {"eos_token_id": eos, "do_sample": False, "max_new_tokens": 2048, "top_p": 0.9},
        "config.json": {"eos_token_id": eos, "text_config": {"eos_token_id": eos}},
        "tokenizer_config.json": {
            "eos_token": "<|endoftext|>",
            "chat_template": template,
            "added_tokens_decoder": {str(i): {"content": t, "special": True} for t, i in SPECIAL.items()},
        },
    }
    for name, content in files.items():
        (path / name).write_text(json.dumps(content))
    return path


def _read(path: Path) -> dict[str, dict]:
    names = ("generation_config.json", "config.json", "tokenizer_config.json")
    return {name: json.loads((path / name).read_text()) for name in names}


def test_base_checkpoint_stops_at_the_end_of_turn_and_loses_the_base_output_caps(tmp_path: Path) -> None:
    apply_chat_export_metadata(_checkpoint(tmp_path))

    files = _read(tmp_path)
    assert files["generation_config.json"] == {"eos_token_id": [151645, 151643], "top_p": 0.9}
    assert files["config.json"] == {"eos_token_id": 151645, "text_config": {"eos_token_id": 151645}}
    assert files["tokenizer_config.json"]["eos_token"] == "<|im_end|>"


def test_a_checkpoint_that_already_stops_at_the_end_of_turn_is_left_alone(tmp_path: Path) -> None:
    _checkpoint(tmp_path, eos=[151645, 151643])
    before = _read(tmp_path)

    apply_chat_export_metadata(tmp_path)

    assert _read(tmp_path) == before


def test_a_template_with_no_end_of_turn_special_token_leaves_the_checkpoint_alone(tmp_path: Path) -> None:
    _checkpoint(tmp_path, template="{% for m in messages %}{{ m.role }}: {{ m.content }}\n{% endfor %}")
    before = _read(tmp_path)

    apply_chat_export_metadata(tmp_path)

    assert _read(tmp_path) == before


def test_end_of_message_token_is_added_when_the_template_uses_it(tmp_path: Path) -> None:
    apply_chat_export_metadata(_checkpoint(tmp_path, template=CHATML + "{# <|eom_id|> #}"))

    assert _read(tmp_path)["generation_config.json"]["eos_token_id"] == [151645, 151646, 151643]


def test_a_template_that_ends_the_turn_inside_a_generation_block_is_read(tmp_path: Path) -> None:
    template = (
        "{% for m in messages %}{% if m.role == 'assistant' %}{%- generation %}{{ m.content }}<|im_end|>{%- endgeneration %}"
        "{% else %}<|im_start|>{{ m.role }}\n{{ m.content }}<|im_end|>\n{% endif %}{% endfor %}"
    )
    apply_chat_export_metadata(_checkpoint(tmp_path, template=template))

    assert _read(tmp_path)["generation_config.json"]["eos_token_id"] == [151645, 151643]


def test_a_checkpoint_that_stops_at_only_some_of_the_end_of_turn_tokens_gets_the_rest(tmp_path: Path) -> None:
    apply_chat_export_metadata(_checkpoint(tmp_path, template=CHATML + "{# <|eom_id|> #}", eos=[151645, 151643]))

    assert _read(tmp_path)["generation_config.json"]["eos_token_id"] == [151645, 151646, 151643]
