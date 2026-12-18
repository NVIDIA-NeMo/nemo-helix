# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nhx-build cache-promote``: fill a workspace's layer cache with the layers earlier builds staged.

It runs as a sandbox's first init container, before any Dockerfile does, and is the only writer of the cache's
``layers``. A build writes the layers it made to its own staging directory, from a container that also runs the
Dockerfile's ``RUN`` steps, so a staged entry is read as hostile: it is added only if it is a well-formed OCI layout
of regular files whose every blob matches its digest, and never in place of an entry the cache holds already.

That keeps a build from altering what is cached, or leaving an entry a reader would find broken. It can't tell a
layer a ``RUN`` tampered with from an honest one, since kaniko computed both in the build's own container: the cache
is the workspace's own, so such a layer reaches only that workspace's later builds, which share its Dockerfiles.

kaniko keeps each entry as an OCI layout of its own, ``k:<cache key>``, and looks one up by its name. So an entry
is added by copying it where no sandbox can reach, verifying the copy, and renaming it into place: nothing else in
the cache changes, and no reader sees it half written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import time
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from nemo_builder_plugin.steps import CACHE_ENTRY_PREFIX, CacheLayout

logger = logging.getLogger(__name__)

_ENTRY = re.compile(rf"{CACHE_ENTRY_PREFIX}:[0-9a-f]{{64}}")
#: A base image kaniko's warmer cached, by its manifest digest.
_BASE = re.compile(r"sha256:[0-9a-f]{64}")
_DIGEST = re.compile(r"sha256:([0-9a-f]{64})")
_MANIFEST_MEDIA_TYPES = frozenset(
    {
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    }
)

#: Larger than any index or manifest kaniko writes; read whole, so capped.
_MAX_JSON_BYTES = 4 * 1024 * 1024
#: Longer than a sandbox can live (its pod deadline is 65 minutes). Each sandbox claims its staging directory as it
#: starts, so one unclaimed this long is no running build's.
STALE_SECONDS = 2 * 60 * 60
#: A promotion holding the lock longer than this died holding it.
_LOCK_STALE_SECONDS = 30 * 60
#: Past its TTL, kaniko no longer uses an entry; it is evicted this much later, so no build is reading it.
_EVICT_GRACE_SECONDS = 60 * 60
_EVICTING = ".evict-"
#: Where a staged entry is copied to be verified: in the cache's root, which no sandbox mounts.
_COPYING = ".promote-"
_LOCK = ".promote.lock"
_CHUNK = 1 << 20
#: Far above any layer a build makes: a bound on what a junk entry can make each promotion copy.
_MAX_ENTRY_BYTES = 64 << 30
_MAX_ENTRY_FILES = 1024


class EntryRejected(Exception):
    """A staged entry is not a complete, well-formed OCI layout of regular files."""


@dataclass
class Report:
    promoted: int = 0
    duplicates: int = 0
    rejected: int = 0
    evicted: int = 0
    skipped: bool = False
    reasons: list[str] = field(default_factory=list)


def _read_json(path: Path) -> object:
    if path.stat().st_size > _MAX_JSON_BYTES:
        raise EntryRejected(f"{path.name} is larger than {_MAX_JSON_BYTES} bytes")
    try:
        return json.loads(path.read_bytes())
    except ValueError as exc:
        raise EntryRejected(f"{path.name} is not JSON") from exc


def _files(entry: Path) -> dict[str, int]:
    """Each file's path inside ``entry`` and its size. Refuses anything but directories and single-link regular files."""
    files: dict[str, int] = {}
    for directory, dirnames, filenames in os.walk(entry, followlinks=False):
        for name in [*dirnames, *filenames]:
            path = Path(directory) / name
            info = path.lstat()
            relative = path.relative_to(entry).as_posix()
            if stat.S_ISDIR(info.st_mode):
                continue
            # One link only: a hard link could share an inode with a file that a later write changes.
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise EntryRejected(f"{relative} is not a regular file")
            files[relative] = info.st_size
    return files


def _check_blob(entry: Path, files: dict[str, int], descriptor: object, referenced: set[str]) -> str:
    """The blob's path, once its size and digest match ``descriptor``."""
    if not isinstance(descriptor, dict):
        raise EntryRejected("a descriptor is not an object")
    digest, size = descriptor.get("digest"), descriptor.get("size")
    match = _DIGEST.fullmatch(digest) if isinstance(digest, str) else None
    if match is None or not isinstance(size, int):
        raise EntryRejected(f"descriptor {digest!r} has no sha256 digest or size")
    relative = f"blobs/sha256/{match.group(1)}"
    if files.get(relative) != size:
        raise EntryRejected(f"{relative} is missing or not {size} bytes")
    if relative not in referenced:
        sha = hashlib.sha256()
        with (entry / relative).open("rb") as handle:
            for chunk in iter(lambda: handle.read(_CHUNK), b""):
                sha.update(chunk)
        if sha.hexdigest() != match.group(1):
            raise EntryRejected(f"{relative} does not match its digest")
        referenced.add(relative)
    return relative


def verify_entry(entry: Path) -> int:
    """The entry's size in bytes, once it is shown complete: every file is one the layout names, and matches."""
    files = _files(entry)
    if "oci-layout" not in files or "index.json" not in files:
        raise EntryRejected("not an OCI layout")
    marker = _read_json(entry / "oci-layout")
    if not isinstance(marker, dict) or marker.get("imageLayoutVersion") != "1.0.0":
        raise EntryRejected("oci-layout names no image layout version 1.0.0")
    index = _read_json(entry / "index.json")
    manifests = index.get("manifests") if isinstance(index, dict) else None
    if not isinstance(manifests, list) or not manifests:
        raise EntryRejected("index.json names no manifest")
    referenced: set[str] = set()
    for descriptor in manifests:
        path = _check_blob(entry, files, descriptor, referenced)
        if descriptor.get("mediaType") not in _MANIFEST_MEDIA_TYPES:
            raise EntryRejected(f"{path} is not an image manifest")
        manifest = _read_json(entry / path)
        if not isinstance(manifest, dict) or not isinstance(manifest.get("layers"), list):
            raise EntryRejected(f"{path} is not an image manifest")
        for child in [manifest.get("config"), *manifest["layers"]]:
            _check_blob(entry, files, child, referenced)
    extra = set(files) - referenced - {"oci-layout", "index.json"}
    if extra:
        raise EntryRejected(f"{sorted(extra)[0]} is not part of the layout")
    return sum(files.values())


def _copy(entry: Path, destination: Path) -> None:
    """Copy ``entry``'s directories and regular files to ``destination``, which this process alone can see.

    A build that is still running can change its staging directory at any moment, so the copy is what gets verified
    and promoted. It walks by file descriptor, opening each name relative to its directory without following a link
    and without blocking, so a name swapped for a link mid-walk, or a FIFO, refuses the entry rather than leading the
    copy elsewhere or hanging it. It stops at ``_MAX_ENTRY_BYTES`` and ``_MAX_ENTRY_FILES``.
    """
    budget = [_MAX_ENTRY_BYTES, _MAX_ENTRY_FILES]
    try:
        top = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise EntryRejected("not a directory") from exc
    try:
        _copy_directory(top, destination, budget)
    finally:
        os.close(top)


def _copy_directory(directory: int, destination: Path, budget: list[int]) -> None:
    destination.mkdir()
    for name in os.listdir(directory):
        budget[1] -= 1
        if budget[1] < 0:
            raise EntryRejected(f"more than {_MAX_ENTRY_FILES} files")
        try:
            child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except OSError as exc:
            # ELOOP: the name is a link.
            raise EntryRejected(f"{name} can't be read without following a link") from exc
        try:
            mode = os.fstat(child).st_mode
            if stat.S_ISDIR(mode):
                _copy_directory(child, destination / name, budget)
            elif stat.S_ISREG(mode):
                _copy_file(child, destination / name, budget)
            else:
                raise EntryRejected(f"{name} is not a regular file")
        finally:
            os.close(child)


def _copy_file(source: int, target: Path, budget: list[int]) -> None:
    with open(source, "rb", closefd=False) as reader, target.open("xb") as writer:
        while chunk := reader.read(_CHUNK):
            budget[0] -= len(chunk)
            if budget[0] < 0:
                raise EntryRejected(f"larger than {_MAX_ENTRY_BYTES} bytes")
            writer.write(chunk)


def _remove(path: Path) -> None:
    """Take ``path`` out of sight in one rename, then delete it, so no reader finds it half deleted."""
    hidden = path.with_name(f"{_EVICTING}{uuid.uuid4().hex}")
    try:
        path.rename(hidden)
    except FileNotFoundError:
        return
    _delete(hidden)


def _delete(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def _staged(incoming: Path) -> Iterator[tuple[Path, list[Path]]]:
    """Each sandbox's staging directory and the entries in it, ``<sandbox>/<image index>/k:<key>``."""
    if not incoming.is_dir():
        return
    for sandbox in sorted(incoming.iterdir()):
        if not sandbox.is_dir() or sandbox.is_symlink():
            _delete(sandbox)
            continue
        entries = [
            entry
            for image in sorted(sandbox.iterdir())
            if image.is_dir() and not image.is_symlink()
            for entry in sorted(image.iterdir())
            if _ENTRY.fullmatch(entry.name)
        ]
        yield sandbox, entries


def _promote_staged(layout: CacheLayout, report: Report, now: float) -> None:
    layers = Path(layout.layers)
    for sandbox, entries in _staged(Path(layout.incoming)):
        for entry in entries:
            target = layers / entry.name
            if target.exists():
                # The first build to cache a step wins: an entry is never replaced, so a build can't change one.
                report.duplicates += 1
                _delete(entry)
                continue
            copy = Path(layout.root) / f"{_COPYING}{uuid.uuid4().hex}"
            try:
                _copy(entry, copy)
                verify_entry(copy)
            except (EntryRejected, OSError) as exc:
                # It may be one a running build is still writing: left for a later promotion until it goes stale.
                _delete(copy)
                report.rejected += 1
                report.reasons.append(f"{entry.parent.name}/{entry.name}: {exc}")
                continue
            copy.rename(target)
            # Its age counts from here: kaniko dates an entry from when it was built, which is no later.
            os.utime(target, (now, now))
            _delete(entry)
            report.promoted += 1
        # Either way: a build can set its directory's time to one in the future, but not keep it from going stale.
        if abs(now - sandbox.lstat().st_mtime) > STALE_SECONDS:
            _delete(sandbox)


def _size(entry: Path) -> int:
    return sum((Path(directory) / name).lstat().st_size for directory, _, names in os.walk(entry) for name in names)


def _evict(layers: Path, report: Report, *, now: float, ttl_seconds: int, max_bytes: int | None) -> None:
    for leftover in layers.glob(f"{_EVICTING}*"):
        _delete(leftover)
    live: list[tuple[float, Path]] = []
    for entry in layers.iterdir():
        if not _ENTRY.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        modified = entry.lstat().st_mtime
        if now - modified > ttl_seconds + _EVICT_GRACE_SECONDS:
            _remove(entry)
            report.evicted += 1
        else:
            live.append((modified, entry))
    if max_bytes is None:
        return
    sized = [(modified, entry, _size(entry)) for modified, entry in sorted(live)]
    total = sum(size for _, _, size in sized)
    for _, entry, size in sized:
        if total <= max_bytes:
            break
        _remove(entry)
        report.evicted += 1
        total -= size


def _evict_bases(bases: Path, report: Report, *, now: float, ttl_seconds: int) -> None:
    """Evict base images past their TTL. kaniko stops using one then, and the warmer, which never replaces one it
    holds, fetches it afresh."""
    if not bases.is_dir():
        return
    for leftover in bases.glob(f"{_EVICTING}*"):
        _delete(leftover)
    for base in bases.iterdir():
        if _BASE.fullmatch(base.name) and now - base.lstat().st_mtime > ttl_seconds + _EVICT_GRACE_SECONDS:
            _remove(base)
            report.evicted += 1


def _acquire(lock: Path, now: float) -> bool:
    for _ in range(2):
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            return True
        except FileExistsError:
            try:
                if now - lock.stat().st_mtime <= _LOCK_STALE_SECONDS:
                    return False
            except FileNotFoundError:
                continue
            lock.unlink(missing_ok=True)
    return False


def promote(
    root: Path, *, ttl_hours: int, max_bytes: int | None, sandbox: str | None = None, now: float | None = None
) -> Report:
    """Verify and add each staged entry to the layer cache, then evict what is past its TTL or over ``max_bytes``.

    ``sandbox`` names the pod this promotion runs in. Its staging directory is dated now, so no promotion deletes it as
    stale while its build runs: a group's retries reuse the pod's name, and with it a directory older than its build.
    One promotion at a time per workspace: one that finds another running skips, and a later one does the work.
    """
    now = time.time() if now is None else now
    report = Report()
    layout = CacheLayout(PurePosixPath(root))
    if sandbox is not None:
        _claim(Path(layout.staging(sandbox)), now)
    lock = root / _LOCK
    if not _acquire(lock, now):
        report.skipped = True
        return report
    try:
        for leftover in Path(layout.root).glob(f"{_COPYING}*"):
            _delete(leftover)
        layers = Path(layout.layers)
        layers.mkdir(exist_ok=True)
        _promote_staged(layout, report, now)
        _evict(layers, report, now=now, ttl_seconds=ttl_hours * 3600, max_bytes=max_bytes)
        _evict_bases(Path(layout.bases), report, now=now, ttl_seconds=ttl_hours * 3600)
    finally:
        lock.unlink(missing_ok=True)
    return report


def _claim(staging: Path, now: float) -> None:
    staging.mkdir(parents=True, exist_ok=True)
    os.utime(staging, (now, now), follow_symlinks=False)


def main(argv: Sequence[str]) -> int:
    """Always 0: a cache that can't be filled is a slower build, not a failed one."""
    parser = argparse.ArgumentParser(prog="nhx-build cache-promote")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--ttl-hours", type=int, required=True)
    parser.add_argument("--max-bytes", type=int, default=None)
    parser.add_argument("--sandbox", default=None)
    args = parser.parse_args(list(argv))
    try:
        report = promote(args.root, ttl_hours=args.ttl_hours, max_bytes=args.max_bytes, sandbox=args.sandbox)
    except Exception:
        logger.exception("cache promotion failed; builds go on without the layers it would have added")
        return 0
    if report.skipped:
        logger.info("another sandbox is filling the cache; leaving the staged layers to a later one")
        return 0
    for reason in report.reasons:
        logger.info("staged entry not added: %s", reason)
    logger.info(
        "layer cache: %d added, %d already cached, %d not added, %d evicted",
        report.promoted,
        report.duplicates,
        report.rejected,
        report.evicted,
    )
    return 0
