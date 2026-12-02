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
"""

from __future__ import annotations

from collections.abc import Mapping
from importlib.metadata import EntryPoint, entry_points
from typing import Any, Protocol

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


def _registered() -> dict[str, EntryPoint]:
    """Every backend entry point installed, by name.

    The same distribution can be found twice on the path, such as an editable install beside a built
    one, so identical registrations count once. Two different targets under one name would make the
    choice depend on path order, so that's refused instead of picking one.
    """
    found: dict[str, EntryPoint] = {}
    for entry_point in entry_points(group=ENTRY_POINT_GROUP):
        known = found.setdefault(entry_point.name, entry_point)
        if known.value != entry_point.value:
            raise ValueError(
                f"sandbox backend {entry_point.name!r} is registered twice, as {known.value} and "
                f"{entry_point.value}; uninstall one of the packages providing it"
            )
    return found


def backend_names() -> list[str]:
    """The names of the installed backends, sorted, for configuration checks and error messages."""
    return sorted(_registered())


async def create_backend(name: str, options: Mapping[str, Any] | None = None) -> SandboxBackend:
    """Create an instance of the backend registered as ``name``, configured with ``options``.

    The caller owns the backend and must ``aclose`` it.

    Raises:
        ValueError: No installed package provides ``name``, or the backend rejects ``options``.
        TypeError: The entry point doesn't produce a ``SandboxBackend``, which is a bug in the package
            that registered it.
    """
    registered = _registered()
    entry_point = registered.get(name)
    if entry_point is None:
        installed = ", ".join(sorted(registered)) or "none"
        raise ValueError(f"no sandbox backend named {name!r} is installed (installed: {installed})")

    factory = entry_point.load()
    if not callable(factory):
        raise TypeError(f"sandbox backend {name!r} is registered as {entry_point.value}, which isn't callable")

    backend = await factory(dict(options or {}))
    # Checked here rather than left to fail on first use, so a broken registration names its package.
    if not isinstance(backend, SandboxBackend):
        raise TypeError(f"sandbox backend {name!r} ({entry_point.value}) returned {type(backend).__name__}")
    return backend
