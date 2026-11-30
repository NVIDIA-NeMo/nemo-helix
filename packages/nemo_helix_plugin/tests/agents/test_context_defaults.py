# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace
from typing import Any

import pytest
from nemo_helix_plugin.agents import context_defaults
from nemo_helix_plugin.agents.context_defaults import ContextDefault

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "target": {"type": "string"},
        "model": {"type": "string", "x-helix-default": "configured_default_model"},
        "fast_model": {"type": "string", "x-helix-default": "configured_fast_model"},
        "other": {"type": "string", "x-helix-default": "not_a_known_hint"},
    },
}


def _configure(monkeypatch: pytest.MonkeyPatch, *, default_model: str | None, fast_model: str | None) -> None:
    configured = SimpleNamespace(default_model=default_model, fast_model=fast_model)
    monkeypatch.setattr(context_defaults, "get_context", lambda: configured)


def test_fills_every_hinted_key_the_context_leaves_out(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, default_model="default/big", fast_model="default/small")

    filled = context_defaults.context_defaults(_SCHEMA, {"target": "bot"})

    assert filled == [
        ContextDefault(key="model", hint="configured_default_model", value="default/big"),
        ContextDefault(key="fast_model", hint="configured_fast_model", value="default/small"),
    ]
    assert filled[0].notice == "Using the configured default model for context.model: default/big"


def test_an_explicit_value_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, default_model="default/big", fast_model="default/small")

    filled = context_defaults.context_defaults(_SCHEMA, {"model": "default/mine"})

    assert [default.key for default in filled] == ["fast_model"]


def test_the_fast_model_falls_back_to_the_default_model(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, default_model="default/big", fast_model=None)

    filled = context_defaults.context_defaults(_SCHEMA, {})

    assert {default.key: default.value for default in filled} == {"model": "default/big", "fast_model": "default/big"}


def test_nothing_configured_fills_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, default_model=None, fast_model=None)

    assert context_defaults.context_defaults(_SCHEMA, {}) == []


def test_an_unreadable_cli_context_fills_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> Any:
        raise RuntimeError("no config")

    monkeypatch.setattr(context_defaults, "get_context", broken)

    assert context_defaults.context_defaults(_SCHEMA, {}) == []


@pytest.mark.parametrize("schema", [None, {}, {"properties": "not a mapping"}])
def test_a_schema_without_properties_fills_nothing(schema: Any) -> None:
    assert context_defaults.context_defaults(schema, {}) == []
