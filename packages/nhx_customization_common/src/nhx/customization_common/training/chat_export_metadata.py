# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Make an exported chat checkpoint stop at its chat template's end-of-turn token.

A base model's metadata lists only its pre-training eos token, so a chat model exported from it runs past its end of turn
to the token limit. Reads the checkpoint's JSON files and renders its template with plain Jinja2 (no tokenizer load).
"""

import json
import logging
from pathlib import Path
from typing import Any

from jinja2 import nodes
from jinja2.ext import Extension
from jinja2.sandbox import ImmutableSandboxedEnvironment

logger = logging.getLogger(__name__)

# Distinct enough not to appear in a template's own text.
_SENTINEL = "ZQXENDOFASSISTANTCONTENTXQZ"
# Llama 3.1 ends a tool-call message with this instead of <|eot_id|>.
_END_OF_MESSAGE = "<|eom_id|>"


class _GenerationExtension(Extension):
    """``{% generation %}...{% endgeneration %}``, the loss-mask marker of training templates, renders as its body.

    The end-of-turn token sits inside the block, so the body is what the sentinel render has to read.
    """

    tags = {"generation"}

    def parse(self, parser):
        lineno = next(parser.stream).lineno
        body = parser.parse_statements(["name:endgeneration"], drop_needle=True)
        return nodes.CallBlock(self.call_method("_body"), [], [], body).set_lineno(lineno)

    def _body(self, caller):
        return caller()


def _raise_exception(message: str) -> None:
    """The ``raise_exception`` helper chat templates call to reject an input."""
    raise ValueError(message)


def _read(path: Path) -> dict[str, Any] | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _write(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _as_list(value: Any) -> list[int]:
    if value is None:
        return []
    return [value] if isinstance(value, int) else [int(item) for item in value]


def _token_text(value: Any) -> str:
    """A tokenizer_config token is a string or ``{"content": ...}``."""
    return value.get("content", "") if isinstance(value, dict) else value or ""


def _chat_template(checkpoint: Path, tokenizer_config: dict[str, Any]) -> str | None:
    template_file = checkpoint / "chat_template.jinja"  # transformers prefers this file to the config entry
    if template_file.exists():
        return template_file.read_text(encoding="utf-8")
    template = tokenizer_config.get("chat_template")
    if isinstance(template, list):  # named templates: [{"name": "default", "template": ...}, ...]
        template = next((t["template"] for t in template if t.get("name") == "default"), None)
    return template if isinstance(template, str) else None


def _special_token_ids(checkpoint: Path, tokenizer_config: dict[str, Any]) -> dict[str, int]:
    """``{token: id}`` of the special tokens the checkpoint declares."""
    tokens = {
        entry["content"]: int(token_id)
        for token_id, entry in (tokenizer_config.get("added_tokens_decoder") or {}).items()
        if entry.get("special")
    }
    for entry in (_read(checkpoint / "tokenizer.json") or {}).get("added_tokens", []):
        if entry.get("special"):
            tokens[entry["content"]] = int(entry["id"])
    return tokens


def end_of_turn_tokens(checkpoint: Path) -> list[tuple[str, int]]:
    """The ``(token, id)`` special tokens the checkpoint's chat template writes after an assistant message.

    Renders a short conversation whose assistant content is a sentinel and reads what follows it (``<|im_end|>\\n``,
    ``<|eot_id|>``, ``<end_of_turn>\\n``); plain text such as the newline does not count. A template that also uses
    ``<|eom_id|>`` adds it last. Empty when there is no template, it cannot be rendered, or it ends the message with
    no special token.
    """
    tokenizer_config = _read(checkpoint / "tokenizer_config.json") or {}
    template = _chat_template(checkpoint, tokenizer_config)
    if not template:
        return []

    environment = ImmutableSandboxedEnvironment(
        trim_blocks=True, lstrip_blocks=True, extensions=["jinja2.ext.loopcontrols", _GenerationExtension]
    )

    try:
        rendered = environment.from_string(template).render(
            messages=[{"role": "user", "content": "hello"}, {"role": "assistant", "content": _SENTINEL}],
            bos_token=_token_text(tokenizer_config.get("bos_token")),
            eos_token=_token_text(tokenizer_config.get("eos_token")),
            add_generation_prompt=False,
            raise_exception=_raise_exception,
            strftime_now=lambda fmt: "2026-01-01",
        )
    except Exception as exc:  # a template that cannot render a plain exchange has nothing to read
        logger.warning("Could not render the chat template to find its end-of-turn token: %s", exc)
        return []
    if _SENTINEL not in rendered:
        return []
    suffix = rendered.rsplit(_SENTINEL, 1)[1]

    special = _special_token_ids(checkpoint, tokenizer_config)
    found: list[tuple[int, str]] = []  # (position in the suffix, token)
    remaining = suffix
    # Longest first, so "<|im_end|>" is matched whole before any shorter special token inside it.
    for token in sorted(special, key=len, reverse=True):
        position = remaining.find(token) if token else -1
        if position >= 0:
            remaining = remaining.replace(token, "\0" * len(token))
            found.append((position, token))
    tokens = [token for _, token in sorted(found)]
    if tokens and _END_OF_MESSAGE in special and _END_OF_MESSAGE in template and _END_OF_MESSAGE not in tokens:
        tokens.append(_END_OF_MESSAGE)
    return [(token, special[token]) for token in tokens]


def apply_chat_export_metadata(checkpoint: Path) -> None:
    """Set the chat template's end-of-turn token as the checkpoint's stop token; a failure is logged, never raised,
    so an export still completes."""
    try:
        _apply_chat_export_metadata(checkpoint)
    except Exception as exc:
        logger.warning("Could not set the end-of-turn stop metadata in %s: %s", checkpoint, exc)


def _apply_chat_export_metadata(checkpoint: Path) -> None:
    """Unless ``generation_config.json`` already stops at the end of turn, set the end-of-turn token as the stop token.

    Writes it first in ``eos_token_id`` (dropping the base's ``max_new_tokens`` and ``do_sample``), and as ``eos_token_id``
    in ``config.json`` and ``eos_token`` in ``tokenizer_config.json``.
    """
    tokens = end_of_turn_tokens(checkpoint)
    if not tokens:
        logger.info("The chat template writes no end-of-turn special token; the checkpoint metadata is left as it is")
        return
    first_token, first_id = tokens[0]
    ids = [token_id for _, token_id in tokens]

    generation_path = checkpoint / "generation_config.json"
    generation = _read(generation_path) or {}
    existing = _as_list(generation.get("eos_token_id"))
    if all(token_id in existing for token_id in ids):
        return  # already stops at every end-of-turn token, as an instruct model's metadata does

    generation["eos_token_id"] = ids + [i for i in existing if i not in ids]
    for field in ("max_new_tokens", "do_sample"):
        generation.pop(field, None)
    _write(generation_path, generation)
    logger.info("Set eos_token_id %s in %s (was %s)", generation["eos_token_id"], generation_path, existing or "unset")

    config_path = checkpoint / "config.json"
    config = _read(config_path)
    if config is not None:
        # A multimodal config keeps the language model's settings in text_config.
        for section in (config, config.get("text_config")):
            if isinstance(section, dict) and "eos_token_id" in section:
                section["eos_token_id"] = first_id
        _write(config_path, config)

    tokenizer_path = checkpoint / "tokenizer_config.json"
    tokenizer_config = _read(tokenizer_path)
    if tokenizer_config is not None:
        if isinstance(tokenizer_config.get("eos_token"), dict):
            tokenizer_config["eos_token"]["content"] = first_token
        else:
            tokenizer_config["eos_token"] = first_token
        _write(tokenizer_path, tokenizer_config)
