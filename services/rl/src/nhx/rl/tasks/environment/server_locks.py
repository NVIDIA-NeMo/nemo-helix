# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Vendor the wheels that each image-resident Gym server's own ``uv.lock`` pins.

Gym builds every server venv with ``uv sync --locked`` against *that server's* lock. Offline that
reads only the uv cache and ignores ``--find-links``, so a wheelhouse resolved against another lock
(the training image's) cannot satisfy it. Gym's alternative, used when a package index is configured,
exports the same lock and runs ``uv pip install --no-deps``, which does honor ``--find-links``. This
module supplies that path: the exact versions each server's lock pins, in a flat ``server-wheels/``
pool next to ``wheels/``. The pool is only searched, never installed, so unlike ``wheels/`` it may hold
several versions of one distribution. Anything ``wheels/`` already carries is not repeated.
"""

from __future__ import annotations

import logging
import re
import shutil
import sys
import tempfile
import tomllib
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from subprocess import run

from packaging.markers import default_environment
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import (
    InvalidSdistFilename,
    InvalidWheelFilename,
    canonicalize_name,
    parse_sdist_filename,
    parse_wheel_filename,
)
from packaging.version import Version

logger = logging.getLogger(__name__)

SERVER_WHEELS_SUBDIR = "server-wheels"
#: Written whenever the package covers server locks, even if ``wheels/`` already has every pin. Its
#: presence is what tells the Gym host to install locked servers from the pool, not the uv cache.
SERVER_LOCKS_MARKER = "VENDORED_SERVER_LOCKS.txt"
#: A pin that publishes no wheel is vendored as its source archive: Gym installs the lock's own hashes,
#: which a wheel built here would never match.
SDIST_SUFFIXES = (".tar.gz", ".zip")
#: Gym fronts every agent no environment server names with this generated relay, so no config names it.
LEGACY_AGENT_SERVER = Path("environment_servers") / "legacy_agent"
# Gym 0.7 requires Python>=3.13.14; kept in step with gym_to_env_package.py and convert.py.
TARGET_PYTHON_VERSION = "3.13.14"

_NO_WHEEL_RE = re.compile(r"No matching distribution found for (\S+)")


class ServerLockError(RuntimeError):
    """A server lock cannot be turned into a complete, installable set of wheels."""


def parse_exported_pins(exported: str, arch: str) -> dict[str, str]:
    """``{canonical name: version}`` for what a ``uv export`` installs on the Linux CPython target node.

    Markers are evaluated for the cluster node, not the build host. The editable Gym checkout is skipped
    (the image supplies it); any other line that is not a plain ``name==version`` pin has no wheel to
    vendor, so it is an error rather than a gap.
    """
    environment = {
        **default_environment(),
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
        "os_name": "posix",
        "sys_platform": "linux",
        "platform_system": "Linux",
        "platform_machine": arch,
        "python_full_version": TARGET_PYTHON_VERSION,
        "python_version": ".".join(TARGET_PYTHON_VERSION.split(".")[:2]),
        "extra": "",
    }
    pins: dict[str, str] = {}
    for line in (raw.strip() for raw in exported.splitlines()):
        if not line or line.startswith(("#", "-")):  # ``-e ../../`` and index options are not pins
            continue
        try:
            requirement = Requirement(line)
        except InvalidRequirement as exc:
            raise ServerLockError(f"cannot parse exported requirement {line!r}: {exc}") from exc
        name = canonicalize_name(requirement.name)
        if requirement.marker is not None and not requirement.marker.evaluate(environment):
            continue
        if requirement.url:
            if name == "nemo-gym":
                continue
            raise ServerLockError(f"{requirement.name} is locked to a URL or path ({requirement.url}); it has no wheel")
        specifiers = list(requirement.specifier)
        if len(specifiers) != 1 or specifiers[0].operator != "==":
            raise ServerLockError(f"exported requirement {line!r} is not an exact pin")
        version = specifiers[0].version
        if pins.setdefault(name, version) != version:
            raise ServerLockError(f"the lock pins {name} to both {pins[name]} and {version} on the target platform")
    return pins


def export_locked_pins(server_dir: Path, arch: str, *, uv: str = "uv") -> dict[str, str]:
    """Exact pins of ``server_dir``'s ``uv.lock`` for the target node, without touching an index."""
    server_dir = Path(server_dir)
    if not (server_dir / "uv.lock").is_file():
        raise ServerLockError(f"{server_dir} has no uv.lock")
    result = run(
        [uv, "export", "--frozen", "--no-dev", "--no-emit-project", "--no-hashes", "--no-header", "--no-annotate"]
        + ["--project", str(server_dir)],
        cwd=server_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ServerLockError(f"uv export failed for {server_dir}:\n{result.stderr.strip()}")
    return parse_exported_pins(result.stdout, arch)


def unvendored_pins(pins: Mapping[str, set[str]], *dirs: Path) -> dict[str, set[str]]:
    """Pins that no wheel or source archive in ``dirs`` carries at exactly the locked version."""
    available: set[tuple[str, Version]] = set()
    for path in (p for directory in dirs if directory.is_dir() for p in directory.iterdir()):
        try:
            name, version = (
                parse_wheel_filename(path.name)[:2] if path.name.endswith(".whl") else parse_sdist_filename(path.name)
            )
        except (InvalidWheelFilename, InvalidSdistFilename):
            continue  # the marker file and anything else that is not a distribution
        available.add((canonicalize_name(name), version))
    missing = {name: {v for v in versions if (name, Version(v)) not in available} for name, versions in pins.items()}
    return {name: versions for name, versions in missing.items() if versions}


def _download(requirements: list[str], dest: Path, arch: str) -> None:
    """Fetch wheels for the Linux target; a pin that publishes none is fetched as its source archive."""
    pip = [sys.executable, "-m", "pip", "download", "--no-deps", "--no-cache-dir", "--dest", str(dest)]
    wheels = ["--only-binary", ":all:", "--python-version", TARGET_PYTHON_VERSION, "--implementation", "cp"]
    for tag in ("manylinux_2_39", "manylinux_2_28", "manylinux_2_17", "manylinux2014"):
        wheels += ["--platform", f"{tag}_{arch}"]
    while requirements:
        result = run([*pip, *wheels, *requirements], capture_output=True, text=True, check=False)
        if result.returncode == 0:
            return
        match = _NO_WHEEL_RE.search(result.stderr)
        if match is None or match.group(1) not in requirements:
            raise ServerLockError(f"pip download failed for the server locks:\n{result.stderr.strip()}")
        sdist = run([*pip, "--no-binary", ":all:", match.group(1)], capture_output=True, text=True, check=False)
        if sdist.returncode != 0:
            raise ServerLockError(f"{match.group(1)} has no wheel and no source archive:\n{sdist.stderr.strip()}")
        requirements.remove(match.group(1))


def _locked_source_archives(server: Path, selected: Mapping[str, str]) -> dict[tuple[str, Version], str]:
    """Source-only registry pins must be supplied as the archive whose hash Gym exports."""
    with (server / "uv.lock").open("rb") as lock:
        packages = tomllib.load(lock).get("package", [])
    result = {}
    for package in packages:
        name = canonicalize_name(package["name"])
        if selected.get(name) != package.get("version") or package.get("wheels") or not package.get("sdist"):
            continue
        digest = package["sdist"]["hash"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ServerLockError(f"{name} has an invalid locked sdist hash in {server}")
        result[name, Version(selected[name])] = digest
    return result


def _download_source(name: str, version: Version, digest: str, dest: Path) -> None:
    # Let pip verify the original bytes, before using them even to prepare package metadata.
    with tempfile.TemporaryDirectory() as tmp:
        requirements = Path(tmp) / "requirements.txt"
        requirements.write_text(f"{name}=={version} --hash={digest}\n", encoding="utf-8")
        pip = [sys.executable, "-m", "pip", "download", "--no-deps", "--no-binary=:all:", "--require-hashes"]
        run([*pip, "--dest", str(dest), "-r", str(requirements)], check=True)


def vendor_server_wheels(out_dir: Path, wheels_dir: Path, server_dirs: Iterable[Path], arch: str) -> Path | None:
    """Fill ``out_dir/server-wheels`` with what the servers' locks pin and ``wheels_dir`` lacks.

    Servers without a ``uv.lock`` install through ``wheels/`` and are skipped. Returns None when no
    server has a lock; otherwise the directory, holding at least ``SERVER_LOCKS_MARKER``.
    """
    destination = out_dir / SERVER_WHEELS_SUBDIR
    shutil.rmtree(destination, ignore_errors=True)
    locked = [s for s in dict.fromkeys(map(Path, server_dirs)) if (s / "uv.lock").is_file()]
    if not locked:
        return None
    pins: dict[str, set[str]] = defaultdict(set)
    sources: dict[tuple[str, Version], str] = {}
    for server in locked:
        selected = export_locked_pins(server, arch)
        for pin, digest in _locked_source_archives(server, selected).items():
            if sources.setdefault(pin, digest) != digest:
                raise ServerLockError(f"Conflicting source hashes for {pin[0]}=={pin[1]}")
        for name, version in selected.items():
            pins[name].add(version)

    destination.mkdir(parents=True)
    for (name, version), digest in sources.items():
        _download_source(name, version, digest, destination)
    # wheels/ is installed into the host as-is. Gym's separate hash-checked installs
    # must not prefer a locally built wheel over the locked archive of the same version.
    exclusions = [
        f"exclude-wheel {p.name}"
        for p in sorted(wheels_dir.glob("*.whl"))
        if parse_wheel_filename(p.name)[:2] in sources
    ]
    names = [server.name for server in locked]
    (destination / SERVER_LOCKS_MARKER).write_text(
        "\n".join(
            ["Locked servers install from wheels/ and this directory, not the uv cache:", *names, *exclusions, ""]
        ),
        encoding="utf-8",
    )
    missing = unvendored_pins(pins, wheels_dir, destination)
    # One version per distribution per pip call; a distribution pinned twice takes a second call.
    for depth in range(max(map(len, missing.values()), default=0)):
        _download(
            [f"{n}=={sorted(v, key=Version)[depth]}" for n, v in sorted(missing.items()) if depth < len(v)],
            destination,
            arch,
        )
    if still_missing := unvendored_pins(pins, wheels_dir, destination):
        details = ", ".join(f"{name} ({', '.join(sorted(v))})" for name, v in sorted(still_missing.items()))
        raise ServerLockError(f"server locks pin versions that nothing provides: {details}")
    return destination
