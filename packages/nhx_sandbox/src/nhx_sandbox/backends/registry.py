# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Create a ``SandboxBackend`` by name, from whichever installed package registered it.

Runners pick a backend from configuration (a name plus options). Names are looked up in the
``nhx_sandbox.backends`` entry-point group, so a backend can live in a package nemo-helix doesn't know
about. A package registers one as ``<name> = "<module>:<factory>"``, where the factory is an async
function that takes the options and returns a ready backend.

A backend's module is imported only when it's chosen, and only once per process. Each
``create_backend`` call returns a new instance, so a runner serving many trials should share one.

Options are the operator's configuration, and three rules keep them safe:

* The runner builds them from its operator's settings. A job author may choose among options the
  operator set up, such as a sandbox profile by name, but never supplies option values directly,
  since options can decide where credentials are sent.
* Options never hold secrets, because they end up in plans and trial configs that other people can
  read. The platform gives secrets to the runner's process, as an environment variable or a mounted
  file, and an option may only say where to find one.
* A credential and the endpoint it's sent to both come from the operator, so that changing the
  options can never send a credential somewhere else.

nemo-helix registers no backends itself. In particular, the local test backend runs commands directly
on the host, so it is never selectable by name.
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
    """The function a ``nhx_sandbox.backends`` entry point points at.

    Async because setting up a backend may call its service, such as to read the available sandbox sizes.
    """

    async def __call__(self, options: Mapping[str, Any]) -> SandboxBackend:
        """Validate ``options`` and return a ready backend.

        ``options`` come from the runner, built from operator config (see the module docstring). They
        may name the backend's endpoint and where to find its credentials, never the credentials
        themselves.

        Raises:
            ValueError: An option is missing, unknown or invalid.
        """
        ...


def _registered() -> dict[str, list[EntryPoint]]:
    """The installed entry points, by name, each distinct target listed once.

    A bundling wheel installed beside the package it bundles registers the same target twice; that's
    still one backend. Different targets under one name are kept and only refused when that name is
    requested, so a conflict between other packages never breaks an unrelated lookup.
    """
    found: dict[str, list[EntryPoint]] = {}
    for entry_point in entry_points(group=ENTRY_POINT_GROUP):
        targets = found.setdefault(entry_point.name, [])
        if all(known.value != entry_point.value for known in targets):
            targets.append(entry_point)
    return found


def backend_names() -> list[str]:
    """The installed backend names, sorted. Never raises, since callers use it to build error messages."""
    return sorted(_registered())


def _load_factory(name: str, entry_point: EntryPoint) -> BackendFactory:
    """Import the backend's factory, naming the backend if that fails.

    Otherwise a missing SDK shows up as a bare ``ModuleNotFoundError`` that doesn't say which backend needed it.
    """
    try:
        loaded = entry_point.load()
    except Exception as err:
        raise ImportError(f"sandbox backend {name!r} ({entry_point.value}) could not be loaded: {err}") from err

    if not inspect.iscoroutinefunction(loaded):
        raise TypeError(f"sandbox backend {name!r} is registered as {entry_point.value}, which isn't an async function")
    return cast(BackendFactory, loaded)


async def create_backend(name: str, options: Mapping[str, Any] | None = None) -> SandboxBackend:
    """Create a new instance of the backend registered as ``name``. The caller must ``aclose`` it.

    Raises:
        ValueError: ``name`` isn't installed, is registered with conflicting targets, or rejects ``options``.
        ImportError: The backend's module or one of its dependencies can't be imported.
        TypeError: The registered factory isn't async or doesn't return a ``SandboxBackend``.
    """
    registered = _registered()
    targets = registered.get(name)
    if not targets:
        installed = ", ".join(sorted(registered)) or "none"
        raise ValueError(f"no sandbox backend named {name!r} is installed (installed: {installed})")
    if len(targets) > 1:
        # Picking one would depend on install order, so refuse instead.
        raise ValueError(
            f"sandbox backend {name!r} is registered more than once, as "
            f"{' and '.join(target.value for target in targets)}; uninstall one of the packages providing it"
        )

    entry_point = targets[0]
    factory = _load_factory(name, entry_point)
    backend = await factory(dict(options or {}))
    # Checked now so a broken package fails with its own name, not on first use.
    if not isinstance(backend, SandboxBackend):
        raise TypeError(f"sandbox backend {name!r} ({entry_point.value}) returned {type(backend).__name__}")
    return backend
