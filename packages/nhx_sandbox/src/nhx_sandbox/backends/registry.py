# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Create a ``SandboxBackend`` by name, from whichever installed package provides it.

A runner such as a Harbor environment is told which backend to use in configuration, as a name and a
set of options. Looking the name up in an entry-point group, rather than in a list kept here, lets a
backend live in a package nemo-helix doesn't know about: installing it is enough. Each backend's module
is imported only when it's chosen, so a process never needs the SDKs of backends it doesn't use.

The module is imported once per process, like any other; each ``create_backend`` call then makes a new
backend instance with its own clients. A runner that serves many trials should create one and share it.

A package registers a backend under ``[project.entry-points."nhx_sandbox.backends"]`` as
``<name> = "<module>:<factory>"``. The factory is an async function that takes the options and returns
a ready backend. Options come from configuration that other people can read, such as a job spec, so
they never hold secrets; a backend that needs credentials reads them itself, from files.

nemo-helix registers no backend in this group itself. The local test backend runs commands as plain
processes on the host, so it must never be selectable by name from a job; tests register it themselves.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from importlib.metadata import EntryPoint, entry_points
from typing import Any, Protocol, cast

from nhx_sandbox.core.backend import SandboxBackend

__all__ = ["ENTRY_POINT_GROUP", "BackendFactory", "backend_names", "create_backend"]

ENTRY_POINT_GROUP = "nhx_sandbox.backends"


class BackendFactory(Protocol):
    """What a ``nhx_sandbox.backends`` entry point must name.

    It's async because creating a backend can need the network, such as reading a managed service's
    catalog of sandbox sizes, and callers are already in an event loop.
    """

    async def __call__(self, options: Mapping[str, Any]) -> SandboxBackend:
        """Validate ``options``, and return a backend ready for ``check`` and ``create``.

        Raises:
            ValueError: An option is missing, unknown or invalid.
        """
        ...


def _registered() -> dict[str, list[EntryPoint]]:
    """Every backend entry point installed, by name, with each distinct target once.

    Two distributions can register the same target under one name, such as a bundling wheel installed
    beside the package it bundles; that's one backend, so identical targets count once. Different
    targets under one name are kept, and refused only when that name is asked for, so a conflict
    between two other packages never breaks lookups of a backend that has none.
    """
    found: dict[str, list[EntryPoint]] = {}
    for entry_point in entry_points(group=ENTRY_POINT_GROUP):
        targets = found.setdefault(entry_point.name, [])
        if all(known.value != entry_point.value for known in targets):
            targets.append(entry_point)
    return found


def backend_names() -> list[str]:
    """The names of the installed backends, sorted, for configuration checks and error messages. Never raises."""
    return sorted(_registered())


def _load_factory(name: str, entry_point: EntryPoint) -> BackendFactory:
    """Import the factory ``entry_point`` names, failing with the backend's name rather than the import's own words.

    A missing SDK or a mistyped target otherwise surfaces as a bare ``ModuleNotFoundError`` or
    ``AttributeError`` that doesn't say which backend needed it.
    """
    try:
        loaded = entry_point.load()
    except Exception as err:
        raise ImportError(f"sandbox backend {name!r} ({entry_point.value}) could not be loaded: {err}") from err

    if not inspect.iscoroutinefunction(loaded):
        raise TypeError(f"sandbox backend {name!r} is registered as {entry_point.value}, which isn't an async function")
    return cast(BackendFactory, loaded)


async def create_backend(name: str, options: Mapping[str, Any] | None = None) -> SandboxBackend:
    """Create an instance of the backend registered as ``name``, configured with ``options``.

    The caller owns the backend and must ``aclose`` it.

    Raises:
        ValueError: No installed package provides ``name``, two packages register it with different
            targets, or the backend rejects ``options``.
        ImportError: The backend's module, or something it needs such as its SDK, can't be imported.
        TypeError: The entry point isn't an async function or doesn't produce a ``SandboxBackend``,
            which is a bug in the package that registered it.
    """
    registered = _registered()
    targets = registered.get(name)
    if not targets:
        installed = ", ".join(sorted(registered)) or "none"
        raise ValueError(f"no sandbox backend named {name!r} is installed (installed: {installed})")
    if len(targets) > 1:
        # Which one would win depends on path order, so neither is used.
        raise ValueError(
            f"sandbox backend {name!r} is registered more than once, as "
            f"{' and '.join(target.value for target in targets)}; uninstall one of the packages providing it"
        )

    entry_point = targets[0]
    factory = _load_factory(name, entry_point)
    backend = await factory(dict(options or {}))
    # Checked here rather than left to fail on first use, so a broken registration names its package.
    if not isinstance(backend, SandboxBackend):
        raise TypeError(f"sandbox backend {name!r} ({entry_point.value}) returned {type(backend).__name__}")
    return backend
