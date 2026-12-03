# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pytest
from nhx_sandbox.backends.local import LocalProcessBackend
from nhx_sandbox.core.archive import download_dir, pack_dir, unpack_into, upload_dir
from nhx_sandbox.core.backend import SandboxSpec


def _tree(root: Path) -> Path:
    (root / "private").mkdir(parents=True)
    (root / "private").chmod(0o700)
    (root / "readonly.txt").write_text("r\n")
    (root / "readonly.txt").chmod(0o444)
    (root / "run.sh").write_text("#!/bin/sh\n")
    (root / "run.sh").chmod(0o755)
    return root


def _modes(root: Path) -> dict[str, int]:
    return {path.relative_to(root).as_posix(): path.stat().st_mode & 0o7777 for path in root.rglob("*")}


def test_extraction_keeps_permission_bits(tmp_path: Path) -> None:
    source = _tree(tmp_path / "src")

    unpack_into(pack_dir(source), tmp_path / "out")

    assert _modes(tmp_path / "out") == {"private": 0o700, "readonly.txt": 0o444, "run.sh": 0o755}


def test_extraction_drops_setuid_and_refuses_members_outside_the_target(tmp_path: Path) -> None:
    def archive(name: str, mode: int) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            info = tarfile.TarInfo(name)
            info.mode = mode
            tar.addfile(info, io.BytesIO(b""))
        return buffer.getvalue()

    unpack_into(archive("tool", 0o4755), tmp_path / "out")
    assert (tmp_path / "out" / "tool").stat().st_mode & 0o7777 == 0o755
    with pytest.raises(tarfile.TarError):
        unpack_into(archive("../escape", 0o644), tmp_path / "out")


async def test_directories_round_trip_through_a_backend(tmp_path: Path) -> None:
    backend = LocalProcessBackend(base_dir=tmp_path / "sandboxes")
    (tmp_path / "sandboxes").mkdir()
    ref = await backend.create(SandboxSpec(image="local"))
    try:
        await upload_dir(backend, ref, _tree(tmp_path / "src"), str(tmp_path / "remote"))
        await download_dir(backend, ref, str(tmp_path / "remote"), tmp_path / "back")
    finally:
        await backend.aclose()

    assert _modes(tmp_path / "back") == _modes(tmp_path / "src")


def test_packing_refuses_a_path_that_is_not_a_directory(tmp_path: Path) -> None:
    """Packing a missing path or a file would give an empty archive and a copy that looks like it worked."""
    (tmp_path / "file.txt").write_text("x")
    for source in (tmp_path / "missing", tmp_path / "file.txt"):
        with pytest.raises(NotADirectoryError):
            pack_dir(source)
    (tmp_path / "empty").mkdir()
    with tarfile.open(fileobj=io.BytesIO(pack_dir(tmp_path / "empty")), mode="r:gz") as tar:
        assert tar.getmembers() == []
