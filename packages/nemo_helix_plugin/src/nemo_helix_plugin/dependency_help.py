# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Turn missing optional dependencies into installation instructions for CLI errors."""

from __future__ import annotations

import json
import re
from importlib import metadata
from pathlib import Path
from sys import prefix as sys_prefix

# Match the module name in common missing-dependency errors: Python's standard
# import error (including re-raised ImportErrors without ``name``) and the
# Fabric adapter preflight message ("the '<package>' package is required ...").
_NO_MODULE_PATTERNS = (
    re.compile(r"No module named ['\"]([^'\"]+)['\"]"),
    re.compile(r"the ['\"]([^'\"]+)['\"] package is required"),
)
_REQ_PATTERN = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[([^\]]+)\])?")
_EXTRA_PATTERN = re.compile(r"""\bextra\s*==\s*['"]([^'"]+)['"]""")


def _normalize(name: str) -> str:
    """Fold separators so import names (e.g. ``minisweagent``) match distribution names (``mini-swe-agent``)."""
    return re.sub(r"[-_.]+", "", name).lower()


def _extra_requirements(dist_name: str) -> dict[str, list[tuple[str, tuple[str, ...]]]]:
    """Return ``{extra: [(req_pkg, req_sub_extras), ...]}`` from a distribution's metadata."""
    try:
        dist_meta = metadata.metadata(dist_name)
    except metadata.PackageNotFoundError:
        return {}
    by_extra: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
    for line in dist_meta.get_all("Requires-Dist") or ():
        req_part, _, marker = line.partition(";")
        extra_match = _EXTRA_PATTERN.search(marker)
        if not extra_match:
            continue
        req_match = _REQ_PATTERN.match(req_part)
        if not req_match:
            continue
        sub_extras = tuple(item.strip() for item in (req_match.group(2) or "").split(",") if item.strip())
        by_extra.setdefault(extra_match.group(1), []).append((req_match.group(1), sub_extras))
    return by_extra


def _matching_extras(dist_name: str, module: str) -> list[str]:
    """Find extras on *dist_name* that declare *module* directly or one hop through an installed sub-extra."""
    target = _normalize(module)
    matches: list[str] = []
    for extra, reqs in _extra_requirements(dist_name).items():
        if extra == "test":
            continue
        for pkg, sub_extras in reqs:
            if _normalize(pkg) == target:
                matches.append(extra)
                break
            if any(
                _normalize(sub_pkg) == target
                for sub in sub_extras
                for sub_pkg, _ in _extra_requirements(pkg).get(sub, ())
            ):
                matches.append(extra)
                break
    return sorted(matches)


def _is_editable_dist(dist: metadata.Distribution) -> bool:
    raw = dist.read_text("direct_url.json")
    if not raw:
        return False
    try:
        info = json.loads(raw)
    except ValueError:
        return False
    return bool(info.get("dir_info", {}).get("editable"))


def is_source_checkout() -> bool:
    """Return whether this environment runs from an editable workspace checkout."""
    try:
        return _is_editable_dist(metadata.distribution("nemo-helix-plugin"))
    except metadata.PackageNotFoundError:
        return False


def _source_checkout_extras(module: str) -> list[str]:
    """Find optional extras on editable workspace packages that provide *module*."""
    found: set[str] = set()
    for dist in metadata.distributions():
        name = dist.metadata.get("Name")
        if not name or _normalize(name) == "nemohelix" or not _is_editable_dist(dist):
            continue
        found.update(_matching_extras(name, module))
    return sorted(found)


def is_uv_tool_environment() -> bool:
    """Return whether this Python environment was installed with ``uv tool``."""
    return (Path(sys_prefix) / "uv-receipt.toml").is_file()


def is_uv_venv() -> bool:
    """Return whether this Python environment is a virtual environment created by ``uv``."""
    cfg = Path(sys_prefix) / "pyvenv.cfg"
    if not cfg.is_file():
        return False
    try:
        return any(
            "=" in line and line.partition("=")[0].strip() == "uv"
            for line in cfg.read_text(encoding="utf-8").splitlines()
        )
    except OSError:
        return False


def install_command(extras: str = "") -> str:
    """Return the command that installs ``nemo-helix`` with *extras* in this environment."""
    package = f"nemo-helix[{extras}]" if extras else "nemo-helix"
    if is_uv_tool_environment():
        return f"uv tool install '{package}'"
    if is_uv_venv():
        return f"uv pip install '{package}'"
    return f"pip install '{package}'"


def _module_from_message(message: str) -> str | None:
    for pattern in _NO_MODULE_PATTERNS:
        match = pattern.search(message)
        if match:
            return match.group(1).split(".", 1)[0]
    return None


def missing_module_name(error: BaseException) -> str | None:
    """Return the top-level module an import failure could not find."""
    missing_module = getattr(error, "missing_module", None)
    if isinstance(missing_module, str) and missing_module:
        return missing_module.split(".", 1)[0]
    if isinstance(error, ModuleNotFoundError) and error.name:
        return error.name.split(".", 1)[0]
    return _module_from_message(str(error))


def dependency_install_hint(module: str | None) -> str:
    """Return how to install a missing optional module into this environment."""
    matches = _matching_extras("nemo-helix", module) if module else []

    if is_source_checkout():
        if "all" in matches:
            return "Install it with: uv sync --frozen --all-packages"
        workspace_extras = _source_checkout_extras(module) if module else []
        if workspace_extras:
            commands = " or ".join(
                f"uv sync --frozen --all-packages --extra {extra} --inexact" for extra in workspace_extras
            )
            return f"Install it with: {commands}"
        label = f"'{module}'" if module else "the dependency"
        return (
            f"Install the optional extra that provides {label} "
            "(from a source checkout: uv sync --frozen --all-packages)."
        )

    if "all" in matches:
        return f"Install it with: {install_command('all')}"
    if matches:
        commands = " or ".join(install_command(f"all,{extra}") for extra in matches)
        return f"Install it with: {commands}"
    label = f"'{module}'" if module else "the dependency"
    return f"Install the optional extra that provides {label}; for example: {install_command('all')}."


def missing_dependency_message(error: BaseException) -> str:
    """Return a one-message explanation of a missing dependency and its install command."""
    module = missing_module_name(error)
    label = f"'{module}'" if module else str(error)
    return f"Missing dependency {label}. {dependency_install_hint(module)}"
