# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tar archives of directories, the format ``SandboxBackend.upload_archive`` and ``download_archive`` use.

A tar keeps what a file-by-file copy loses: permission bits, symlinks and empty directories. A script
that loses its execute bit on upload fails only later, when something runs it.

Extraction on the caller's side uses tarfile's ``data`` filter. An archive downloaded from a sandbox
was produced by untrusted code, so it may contain absolute paths, ``..`` members or links pointing
outside the target, and none of those may land outside it. The filter also rewrites permission bits,
so they're put back afterwards, without setuid, setgid or sticky.

``upload_dir`` and ``download_dir`` move a local directory to and from a sandbox through those two
methods, so a backend implements only the archive side.
"""

from __future__ import annotations

import asyncio
import io
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path

from nhx_sandbox.core.backend import SandboxBackend, SandboxRef


def pack_dir(source: Path) -> bytes:
    """Return the contents of ``source`` as a gzipped tar, with members relative to ``source``.

    Raises:
        NotADirectoryError: ``source`` is missing or isn't a directory. Packing it anyway would give an
            empty archive, and the copy would look like it succeeded.
    """
    if not source.is_dir():
        raise NotADirectoryError(f"{source} is not a directory")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in sorted(source.rglob("*")):
            archive.add(path, arcname=path.relative_to(source).as_posix(), recursive=False)
    return buffer.getvalue()


def _safe_keeping_modes(member: tarfile.TarInfo, dest_path: str) -> tarfile.TarInfo:
    """The ``data`` filter's checks, with the member's own permission bits instead of the filter's."""
    filtered = tarfile.data_filter(member, dest_path)
    if member.issym() or member.islnk():
        return filtered
    return filtered.replace(mode=member.mode & 0o777, deep=False)


def unpack_into(archive: bytes, target: Path) -> None:
    """Extract a plain or gzipped tar into ``target``, refusing members that would land outside it.

    Raises:
        tarfile.TarError: The archive is malformed, or has a member the ``data`` filter refuses, such
            as an absolute path, a device file or a link out of ``target``.
    """
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
        tar.extractall(target, filter=_safe_keeping_modes)


async def archive_bytes(archive: bytes | AsyncIterator[bytes]) -> bytes:
    """Return an archive passed to ``upload_archive`` as one buffer, for backends whose API takes one body."""
    if isinstance(archive, bytes):
        return archive
    return b"".join([chunk async for chunk in archive])


async def upload_dir(backend: SandboxBackend, ref: SandboxRef, source: Path, target: str) -> None:
    """Copy the local directory ``source`` into the sandbox at ``target``."""
    await backend.upload_archive(ref, target, await asyncio.to_thread(pack_dir, source))


async def download_dir(backend: SandboxBackend, ref: SandboxRef, source: str, target: Path) -> None:
    """Copy the sandbox's directory ``source`` to the local directory ``target``."""
    archive = await backend.download_archive(ref, source)
    await asyncio.to_thread(unpack_into, archive, target)
