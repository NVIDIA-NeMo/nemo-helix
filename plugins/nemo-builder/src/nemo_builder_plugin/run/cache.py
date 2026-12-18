# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nhx-build cache-prune``: evict base images past their TTL from a workspace's base-image cache.

It runs as a sandbox's first init container, before the warmer and any Dockerfile. kaniko reads a base image's files
from the cache for as long as its build runs, so nothing is evicted while another sandbox may still be reading: each
pruner marks its sandbox a reader, and a mark counts until that sandbox's deadline has passed. A workspace that never
goes that long without a build keeps its base images until it does.
"""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import re
import shutil
import uuid
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from time import time

logger = logging.getLogger(__name__)

#: A base image kaniko's warmer cached, by its manifest digest, and the image index it was picked from.
_ENTRY = re.compile(r"sha256:[0-9a-f]{64}(\.index)?")
_EVICTING = ".evict-"
_LOCK = ".prune.lock"
_READERS = ".readers"


@contextmanager
def _locked(path: Path) -> Generator[None]:
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _age(path: Path, now: float) -> float | None:
    try:
        return now - path.lstat().st_mtime
    except FileNotFoundError:
        return None


def _hide(path: Path) -> Path | None:
    """Take ``path`` out of sight in one rename, so no reader finds it half deleted."""
    hidden = path.with_name(f"{_EVICTING}{uuid.uuid4().hex}")
    try:
        path.rename(hidden)
    except FileNotFoundError:
        return None
    return hidden


def _delete(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def prune(bases: Path, *, ttl_hours: int, reader_seconds: int, now: float | None = None) -> int:
    """Evict each base image fetched more than ``ttl_hours`` ago, unless a sandbox may be reading; the number evicted.

    A sandbox may be reading if its pruner ran less than ``reader_seconds`` ago. With none, no warmer is running
    either, so whatever else is in the cache is a write a killed warmer left, and goes too.
    """
    now = time() if now is None else now
    readers = bases / _READERS
    readers.mkdir(parents=True, exist_ok=True)
    hidden: list[Path] = []
    evicted = 0
    with _locked(bases / _LOCK):
        reading = 0
        for marker in readers.iterdir():
            age = _age(marker, now)
            if age is not None and age > reader_seconds:
                marker.unlink(missing_ok=True)
            elif age is not None:
                reading += 1
        mark = readers / uuid.uuid4().hex
        mark.touch()
        os.utime(mark, (now, now))
        if reading:
            logger.info("base-image cache: %d other sandboxes may be reading it, so nothing is evicted", reading)
        else:
            for entry in bases.iterdir():
                if entry.name.startswith(_EVICTING):
                    hidden.append(entry)
                elif entry.name.startswith("."):
                    continue
                elif not _ENTRY.fullmatch(entry.name) or (_age(entry, now) or 0) > ttl_hours * 3600:
                    if (moved := _hide(entry)) is not None:
                        hidden.append(moved)
                        evicted += bool(_ENTRY.fullmatch(entry.name))
    # Out of sight already, so deleted after the next pruner may go ahead.
    for path in hidden:
        _delete(path)
    return evicted


def main(argv: Sequence[str]) -> int:
    """Always 0: a cache that can't be pruned is a fuller volume, not a failed build."""
    parser = argparse.ArgumentParser(prog="nhx-build cache-prune")
    parser.add_argument("--bases", type=Path, required=True)
    parser.add_argument("--ttl-hours", type=int, required=True)
    parser.add_argument("--reader-seconds", type=int, required=True)
    args = parser.parse_args(list(argv))
    try:
        evicted = prune(args.bases, ttl_hours=args.ttl_hours, reader_seconds=args.reader_seconds)
    except Exception:
        logger.exception("base-image cache not pruned, and this sandbox not marked as reading it")
        return 0
    logger.info("base-image cache: %d evicted", evicted)
    return 0
