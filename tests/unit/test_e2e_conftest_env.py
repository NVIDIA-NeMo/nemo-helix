# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""The e2e fixtures' explicit endpoint and credential: set together, never mixed with inherited ones."""

import os

import pytest

from e2e.conftest import _pin_env


def test_pin_env_sets_an_explicit_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NHX_BASE_URL", "")  # recorded, so monkeypatch restores the original afterwards
    monkeypatch.delenv("NHX_BASE_URL")

    _pin_env("NHX_BASE_URL", "https://b.test", "--cluster-url")

    assert os.environ["NHX_BASE_URL"] == "https://b.test"


def test_pin_env_accepts_the_same_inherited_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NHX_ACCESS_TOKEN", "token-b")

    _pin_env("NHX_ACCESS_TOKEN", "token-b", "--access-token")

    assert os.environ["NHX_ACCESS_TOKEN"] == "token-b"


@pytest.mark.parametrize(
    ("name", "inherited", "explicit", "source"),
    [
        ("NHX_BASE_URL", "https://a.test", "https://b.test", "--cluster-url"),
        ("NHX_ACCESS_TOKEN", "token-a", "token-b", "--access-token"),
    ],
)
def test_pin_env_stops_on_a_different_inherited_value(
    monkeypatch: pytest.MonkeyPatch, name: str, inherited: str, explicit: str, source: str
) -> None:
    """Overriding only one of the endpoint and the token would send B's token to A, or A's to B."""
    monkeypatch.setenv(name, inherited)

    with pytest.raises(pytest.UsageError, match=rf"{source} .* differs from the inherited {name}; unset {name}"):
        _pin_env(name, explicit, source)
    assert os.environ[name] == inherited
