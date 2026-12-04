# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures for the ``nemo compass`` CLI tests; the harness is in ``nemo_compass_plugin.testing.cli``."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import typer
from nemo_compass_plugin.testing.cli import (
    CONFIGURED_DEFAULT,
    CONFIGURED_FAST,
    FakeCompassAPI,
    WireState,
    app_with_state,
)
from nemo_helix_plugin.agents import context_defaults


@pytest.fixture
def api() -> FakeCompassAPI:
    return FakeCompassAPI()


@pytest.fixture
def state(api: FakeCompassAPI) -> WireState:
    return WireState(api)


@pytest.fixture
def app(state: WireState) -> typer.Typer:
    return app_with_state(state)


def _cli_config(monkeypatch: pytest.MonkeyPatch, *, default_model: str | None, fast_model: str | None) -> None:
    configured = SimpleNamespace(default_model=default_model, fast_model=fast_model)
    monkeypatch.setattr(context_defaults, "get_context", lambda: configured)


@pytest.fixture
def configured_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """The models chosen at ``nemo setup``, read from the active CLI context."""
    _cli_config(monkeypatch, default_model=CONFIGURED_DEFAULT, fast_model=CONFIGURED_FAST)


@pytest.fixture
def unconfigured_models(monkeypatch: pytest.MonkeyPatch) -> None:
    _cli_config(monkeypatch, default_model=None, fast_model=None)


@pytest.fixture(autouse=True)
def _no_ambient_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    """``$NHX_WORKSPACE`` is a real resolver input; keep the developer's out of these tests."""
    monkeypatch.delenv("NHX_WORKSPACE", raising=False)
