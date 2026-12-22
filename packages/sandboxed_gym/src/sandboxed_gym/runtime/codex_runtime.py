# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


"""Deterministic Linux Codex runtime. Only the packaged binaries and their launch metadata cross into a task."""

import asyncio
import contextlib
import gzip
import hashlib
import re
import tarfile
import tempfile
import time
import zlib
from pathlib import Path

MODULE = "codex/node_modules/@openai/codex"
VENDOR = f"{MODULE}-linux-x64/vendor/x86_64-unknown-linux-musl"
LINK = f"{VENDOR}/codex-path/apply_patch"
TARGET = "../bin/codex"
FILES = (
    "node/bin/node",
    f"{MODULE}/bin/codex.js",
    f"{MODULE}/package.json",
    f"{MODULE}-linux-x64/package.json",
    f"{VENDOR}/bin/codex",
    f"{VENDOR}/bin/codex-code-mode-host",
    f"{VENDOR}/codex-path/rg",
    f"{VENDOR}/codex-resources/bwrap",
    f"{VENDOR}/codex-resources/zsh/bin/zsh",
    f"{VENDOR}/codex-package.json",
)
ARCHIVE = "runtime/codex.tar.gz"
MAX_ARCHIVE_BYTES = 256 << 20


def _member(name: str, size: int = 0) -> tarfile.TarInfo:
    member = tarfile.TarInfo(name)
    member.size = size
    member.mode = 0o644 if name.endswith(".json") else 0o755
    if name == LINK:
        member.type = tarfile.SYMTYPE
        member.linkname = TARGET
    return member


def pack(root: Path, archive: Path) -> str:
    if (root / LINK).readlink() != Path(TARGET):
        raise ValueError("Unexpected Codex link")
    with (
        archive.open("xb") as output,
        gzip.GzipFile(filename="", mode="wb", compresslevel=1, mtime=0, fileobj=output) as compressed,
        tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as tar,
    ):
        for name in FILES:
            src = root / name
            if src.resolve() != root.resolve() / name or not src.is_file():
                raise ValueError("Unexpected Codex runtime input")
            with src.open("rb") as stream:
                tar.addfile(_member(name, src.stat().st_size), stream)
        tar.addfile(_member(LINK))
    with archive.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def install(
    archive: Path,
    dest: Path,
    sha: str,
    *,
    max_archive: int = MAX_ARCHIVE_BYTES,
    max_bytes: int = 640 << 20,
    max_files: int = 32,
    seconds: float = 120,
) -> None:
    """Publish a complete runtime or nothing. Only accept the fixed USTAR layout produced above."""
    deadline = time.monotonic() + seconds
    if dest.exists() or dest.is_symlink() or archive.stat().st_size > max_archive or len(FILES) + 1 > max_files:
        raise ValueError("Invalid runtime destination or size")
    with archive.open("rb") as raw, tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        if hashlib.file_digest(raw, "sha256").hexdigest() != sha:
            raise ValueError("Runtime digest mismatch")
        raw.seek(0)
        root = Path(tmp)
        try:
            with gzip.GzipFile(fileobj=raw, mode="rb") as stream:
                # Compare the exact headers before consuming data. No PAX overrides, sparse
                # maps, hardlinks or paths supplied by the archive are interpreted.
                for name in (*FILES, LINK):
                    header = stream.read(512)
                    size = int(header[124:135], 8)
                    max_bytes -= size + 512 + (-size % 512)
                    member = _member(name, size)
                    if (
                        size < 0
                        or max_bytes < 0
                        or (name == LINK and size)
                        or header != member.tobuf(tarfile.USTAR_FORMAT)
                    ):
                        raise ValueError("Invalid runtime member")
                    if name == LINK:
                        break
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as target:
                        remaining = size
                        while remaining:
                            chunk = stream.read(min(remaining, 1 << 20))
                            if not chunk or time.monotonic() >= deadline:
                                raise ValueError("Incomplete runtime or time limit exceeded")
                            target.write(chunk)
                            remaining -= len(chunk)
                    path.chmod(member.mode)
                    if stream.read(-size % 512) != bytes(-size % 512):
                        raise ValueError("Invalid runtime padding")
                tail = stream.read(11265)
                if not 1024 <= len(tail) <= min(max_bytes, 11264) or any(tail) or time.monotonic() >= deadline:
                    raise ValueError("Invalid runtime trailer or time limit exceeded")
        except (EOFError, gzip.BadGzipFile, zlib.error) as exc:
            raise ValueError("Invalid runtime compression") from exc
        (root / LINK).symlink_to(TARGET)
        for directory in root.rglob("*"):
            if directory.is_dir():
                directory.chmod(0o755)
        root.chmod(0o755)
        root.rename(dest)


# Gym repacks the installed directory once. Stage that archive through ordinary
# broker PUTs so neither the host nor the broker buffers a whole encoded runtime.
PART_BYTES = 8 << 20


async def transfer(source: Path, target: str, *, put, execute) -> None:
    """Assemble only the pinned DeepSWE agent's temporary archive inside the episode."""
    if not re.fullmatch(r"/tmp/nemo-gym-deepswe/\.runtime-[0-9a-f]{32}", target):
        raise ValueError("Invalid DeepSWE runtime destination")
    size = source.stat().st_size
    if not 0 < size <= MAX_ARCHIVE_BYTES:
        raise ValueError("Invalid repacked runtime size")

    async def run(command: str) -> None:
        result = await execute(command, timeout_s=60)
        if result.return_code != 0 or result.error_type is not None:
            raise RuntimeError("DeepSWE runtime staging failed")

    directory = f"{target}.parts"
    await run(f"mkdir -m 700 -- {directory}")
    try:
        digest = hashlib.sha256()
        parts = []
        with source.open("rb", buffering=0) as stream:
            for offset in range(0, size, PART_BYTES):
                count = min(PART_BYTES, size - offset)
                chunk = await asyncio.to_thread(stream.read, count)
                if len(chunk) != count:
                    raise ValueError("Truncated DeepSWE runtime")
                digest.update(chunk)
                parts.append(f"{directory}/{offset}")
                await put(parts[-1], chunk)
            if stream.read(1):
                raise ValueError("DeepSWE runtime grew during transfer")

        # Explicit offsets keep the order independent of directory listing and locale.
        archive = f"{directory}/archive"
        await run(
            f"cat -- {' '.join(parts)} > {archive} && "
            f"printf '%s\\n' '{digest.hexdigest()}  {archive}' | sha256sum -c - && "
            f"mv -- {archive} {target}"
        )
    finally:
        # Episode deletion also reclaims interrupted uploads if transport is lost.
        with contextlib.suppress(Exception):
            await run(f"rm -rf -- {directory}")
