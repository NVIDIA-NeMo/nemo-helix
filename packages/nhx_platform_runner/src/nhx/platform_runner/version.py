# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Platform version and revision helpers."""

from __future__ import annotations

import os
import re
from importlib.metadata import PackageNotFoundError, version
from platform import machine

_UNSTAMPED_VERSION = "0.0.0"
_RELEASE_VERSION_PATTERN = re.compile(r"v?\d+(\.\d+)+\S*")
_LOCAL_COMMIT_PATTERN = re.compile(r"\+([0-9a-f]{7,40})\b")
_DOCKER_PLATFORMS = {
    "x86_64": "linux/amd64",
    "amd64": "linux/amd64",
    "aarch64": "linux/arm64",
    "arm64": "linux/arm64",
}


def _package_version() -> str:
    try:
        return version("nemo-helix").strip()
    except PackageNotFoundError:
        return ""


def _resolve_version() -> str:
    env_version = os.environ.get("NHX_PLATFORM_VERSION", "").strip()
    if _RELEASE_VERSION_PATTERN.fullmatch(env_version) and env_version != _UNSTAMPED_VERSION:
        return env_version
    package_version = _package_version()
    if package_version and package_version != _UNSTAMPED_VERSION:
        return package_version
    return "dev"


__version__ = _resolve_version()


def get_platform_version() -> str:
    return __version__


def get_revision() -> str:
    env_revision = os.environ.get("NHX_CODE_REVISION", "").strip()
    if env_revision and env_revision != "dev":
        return env_revision
    local_commit = _LOCAL_COMMIT_PATTERN.search(_package_version())
    if local_commit is None:
        return "dev"
    return local_commit.group(1)


def get_architecture() -> str | None:
    """The Docker platform of the host serving the API, e.g. ``linux/amd64``; ``None`` when unrecognized."""
    return _DOCKER_PLATFORMS.get(machine().lower())
