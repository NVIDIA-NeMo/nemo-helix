# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Creating backends by name, so a runner configured with a name gets the backend an installed package registered."""

from __future__ import annotations

from collections.abc import Mapping
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any

import pytest
from nhx_sandbox.backends import registry
from nhx_sandbox.backends.local import LocalProcessBackend
from nhx_sandbox.backends.registry import ENTRY_POINT_GROUP, backend_names, create_backend
from nhx_sandbox.core.backend import SandboxSpec

_THIS_MODULE = __name__
#: The options each call to ``create_recording_backend`` received, in order.
RECEIVED_OPTIONS: list[Mapping[str, Any]] = []


async def create_recording_backend(options: Mapping[str, Any]) -> LocalProcessBackend:
    """A factory registered under a test name, which records the options it was given."""
    RECEIVED_OPTIONS.append(options)
    return LocalProcessBackend()


async def create_wrong_type(options: Mapping[str, Any]) -> object:
    """A broken factory, as a buggy third-party package might register."""
    return object()


NOT_A_FACTORY = "a registration that points at data, not a function"


def create_synchronously(options: Mapping[str, Any]) -> LocalProcessBackend:
    """A factory that forgot to be async, which would otherwise fail with an error that doesn't name it."""
    return LocalProcessBackend()


def _registering(monkeypatch: pytest.MonkeyPatch, *registrations: tuple[str, str]) -> None:
    """Make the group hold exactly ``registrations``, as (name, target) pairs, whatever is really installed."""
    found = [EntryPoint(name=name, value=value, group=ENTRY_POINT_GROUP) for name, value in registrations]
    monkeypatch.setattr(registry, "entry_points", lambda group: [ep for ep in found if ep.group == group])


LOCAL = ("local", "nhx_sandbox.backends.local:create_local_backend")


def test_nemo_helix_registers_no_backend_of_its_own() -> None:
    """Read from the real installed metadata: the local backend runs commands on the host, so no install of
    nemo-helix may let a job select it by name."""
    assert "local" not in backend_names()


async def test_a_registered_backend_is_created_by_name_with_its_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registering(monkeypatch, LOCAL)

    backend = await create_backend("local", {"base_dir": str(tmp_path)})
    try:
        assert isinstance(backend, LocalProcessBackend)
        await backend.create(SandboxSpec(image="local"))
        assert len(list(tmp_path.iterdir())) == 1, "the base_dir option didn't reach the backend"
    finally:
        await backend.aclose()


async def test_the_local_backend_refuses_an_unknown_option(monkeypatch: pytest.MonkeyPatch) -> None:
    """A misspelt option must fail, not leave the backend quietly using its default."""
    _registering(monkeypatch, LOCAL)

    with pytest.raises(ValueError, match="base_dirr"):
        await create_backend("local", {"base_dirr": "/tmp"})


async def test_options_reach_the_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    _registering(monkeypatch, ("recording", f"{_THIS_MODULE}:create_recording_backend"))
    RECEIVED_OPTIONS.clear()

    backend = await create_backend("recording", {"region": "test"})
    await backend.aclose()

    assert RECEIVED_OPTIONS == [{"region": "test"}]


async def test_an_unknown_name_lists_what_is_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    _registering(monkeypatch, ("recording", f"{_THIS_MODULE}:create_recording_backend"))

    with pytest.raises(ValueError, match=r"'missing'.*installed: recording"):
        await create_backend("missing")


async def test_the_same_registration_found_twice_counts_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two distributions can register the same target, such as a bundling wheel beside the package it bundles;
    that's one backend, not a conflict."""
    target = f"{_THIS_MODULE}:create_recording_backend"
    _registering(monkeypatch, ("recording", target), ("recording", target))

    assert backend_names() == ["recording"]


async def test_two_packages_claiming_one_name_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Which one won would depend on path order, so neither is opened."""
    _registering(
        monkeypatch,
        ("recording", f"{_THIS_MODULE}:create_recording_backend"),
        ("recording", f"{_THIS_MODULE}:create_wrong_type"),
    )

    with pytest.raises(ValueError, match="registered more than once"):
        await create_backend("recording")


async def test_a_conflict_on_another_name_doesnt_break_lookups(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two unrelated packages fighting over ``other`` must not stop anyone using ``recording``."""
    _registering(
        monkeypatch,
        ("recording", f"{_THIS_MODULE}:create_recording_backend"),
        ("other", f"{_THIS_MODULE}:create_recording_backend"),
        ("other", f"{_THIS_MODULE}:create_wrong_type"),
    )

    backend = await create_backend("recording")
    await backend.aclose()

    assert backend_names() == ["other", "recording"]


@pytest.mark.parametrize("target", ["create_wrong_type", "NOT_A_FACTORY", "create_synchronously"])
async def test_a_registration_that_does_not_produce_a_backend_is_refused(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    _registering(monkeypatch, ("broken", f"{_THIS_MODULE}:{target}"))

    with pytest.raises(TypeError, match="broken"):
        await create_backend("broken")


@pytest.mark.parametrize("target", ["nhx_sandbox_missing_sdk.backend:create", f"{_THIS_MODULE}:no_such_factory"])
async def test_a_backend_that_cant_be_loaded_is_named_in_the_error(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """A missing SDK otherwise surfaces as a bare import error that doesn't say which backend needed it."""
    _registering(monkeypatch, ("remote", target))

    with pytest.raises(ImportError, match=r"'remote'.*could not be loaded") as raised:
        await create_backend("remote")

    assert raised.value.__cause__ is not None, "the original error was dropped"
