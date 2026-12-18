# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nhx-build cache-prune``: evict base images past their TTL from a workspace's base-image cache.

It runs as a sandbox's first init container, before the warmer and any Dockerfile. kaniko stops using a base image
once its TTL has passed and pulls the image again; this deletes the image an hour after that, when no build is still
reading it.
"""

from __future__ import annotations

import argparse
import logging
import re
import shutil
import uuid
from collections.abc import Sequence
from pathlib import Path
from time import time

logger = logging.getLogger(__name__)

#: A base image kaniko's warmer cached, by its manifest digest.
_BASE = re.compile(r"sha256:[0-9a-f]{64}")
_EVICT_GRACE_SECONDS = 60 * 60
_EVICTING = ".evict-"


def _remove(path: Path) -> bool:
    """Take ``path`` out of sight in one rename, then delete it, so no reader finds it half deleted.

    False if another pruner took it first.
    """
    hidden = path.with_name(f"{_EVICTING}{uuid.uuid4().hex}")
    try:
        path.rename(hidden)
    except FileNotFoundError:
        return False
    _delete(hidden)
    return True


def _delete(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def prune(bases: Path, *, ttl_hours: int, now: float | None = None) -> int:
    """Evict each base image fetched more than ``ttl_hours`` and an hour ago; the number evicted."""
    now = time() if now is None else now
    if not bases.is_dir():
        return 0
    # Left by a pruner that died mid-delete.
    for leftover in bases.glob(f"{_EVICTING}*"):
        _delete(leftover)
    evicted = 0
    for base in bases.iterdir():
        if _BASE.fullmatch(base.name) and now - base.lstat().st_mtime > ttl_hours * 3600 + _EVICT_GRACE_SECONDS:
            evicted += _remove(base)
    return evicted


def main(argv: Sequence[str]) -> int:
    """Always 0: a cache that can't be pruned is a fuller volume, not a failed build."""
    parser = argparse.ArgumentParser(prog="nhx-build cache-prune")
    parser.add_argument("--bases", type=Path, required=True)
    parser.add_argument("--ttl-hours", type=int, required=True)
    args = parser.parse_args(list(argv))
    try:
        evicted = prune(args.bases, ttl_hours=args.ttl_hours)
    except Exception:
        logger.exception("base-image cache not pruned")
        return 0
    logger.info("base-image cache: %d evicted", evicted)
    return 0
