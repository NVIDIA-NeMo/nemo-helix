# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


"""The host only materializes the approved runtime inventory and executable modes."""

import asyncio
import hashlib
import io
import tarfile
from pathlib import Path

import pytest
from sandboxed_gym.runtime import codex_runtime as rt
from sandboxed_gym.sandbox_types import SandboxExecResult


def fixture(directory):
    for name in rt.FILES:
        f = directory / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"code")
    (directory / rt.LINK).symlink_to(rt.TARGET)
    (directory / "solution.patch").write_bytes(b"forbidden")


def test_reproducible_runtime_without_unapproved_files(tmp_path):
    root = tmp_path / "src"
    fixture(root)
    a, b = tmp_path / "one", tmp_path / "two"
    sha = rt.pack(root, a)
    for f in root.rglob("*"):
        if f.is_file() and not f.is_symlink():
            f.touch()
    assert rt.pack(root, b) == sha == hashlib.sha256(a.read_bytes()).hexdigest()
    dest = tmp_path / "dest"
    rt.install(a, dest, sha)
    assert (dest / rt.LINK).readlink() == Path(rt.TARGET)
    assert (dest / rt.LINK).is_file()
    assert (dest / "node/bin/node").stat().st_mode & 0o111
    assert not (dest / "solution.patch").exists()
    with pytest.raises(ValueError):
        rt.install(a, dest, sha)


@pytest.mark.parametrize(
    "name,kind",
    [
        ("../escaped", tarfile.REGTYPE),
        ("/absolute", tarfile.REGTYPE),
        ("node/bin/node", tarfile.LNKTYPE),
        ("node/bin/node", tarfile.FIFOTYPE),
        (rt.LINK, tarfile.SYMTYPE),
        ("node/bin/node", tarfile.SYMTYPE),
        ("tasks/solution.patch", tarfile.REGTYPE),
        ("node/bin/node", tarfile.REGTYPE),
    ],
)
def test_bad_member_cannot_publish_even_a_partial_tree(tmp_path, name, kind):
    src = tmp_path / "bundle"
    with tarfile.open(src, "w:gz") as out:
        member = tarfile.TarInfo(name)
        member.type = kind
        member.linkname = "../../outside"
        out.addfile(member, io.BytesIO())
    with pytest.raises(ValueError):
        rt.install(src, tmp_path / "dest", hashlib.sha256(src.read_bytes()).hexdigest())
    assert not (tmp_path / "dest").exists() and not (tmp_path / "escaped").exists()


def test_wrong_hash_and_bounds_do_not_publish(tmp_path):
    fixture(tmp_path / "src")
    bundle = tmp_path / "bundle"
    sha = rt.pack(tmp_path / "src", bundle)
    for option in ({"max_archive": 1}, {"max_bytes": 1}, {"max_files": 2}, {"seconds": 0}, {}):
        with pytest.raises(ValueError):
            rt.install(bundle, tmp_path / "dest", sha if option else "0" * 64, **option)
        assert not (tmp_path / "dest").exists()


TARGET = "/tmp/nemo-gym-deepswe/.runtime-" + "a" * 32


@pytest.mark.parametrize("size", [1, 8, 9, 24, 25])
async def test_transfer_publishes_verified_parts_in_order(size, tmp_path, monkeypatch):
    source = tmp_path / "runtime.tar.gz"
    source.write_bytes(bytes(range(size)))
    monkeypatch.setattr(rt, "PART_BYTES", 8)
    monkeypatch.setattr(rt, "MAX_ARCHIVE_BYTES", 25)
    parts = []

    async def put(path, data):
        assert len(data) <= 8
        assert not (tmp_path / Path(TARGET).name).exists()
        parts.append(int(Path(path).name))
        (tmp_path / Path(path).parent.name / Path(path).name).write_bytes(data)

    await rt.transfer(source, TARGET, put=put, execute=local_agent(tmp_path))
    assert parts == list(range(0, size, 8))
    assert (tmp_path / Path(TARGET).name).read_bytes() == source.read_bytes()
    assert not list(tmp_path.glob("*.parts"))


def local_agent(directory):
    """Run the same assembly and cleanup commands in the test directory."""

    async def execute(command, timeout_s):
        assert timeout_s == 60
        local = command.replace("/tmp/nemo-gym-deepswe/", "./")
        process = await asyncio.create_subprocess_exec("sh", "-c", local, cwd=directory)
        return SandboxExecResult(stdout=None, stderr=None, return_code=await process.wait())

    return execute


@pytest.mark.parametrize("failure", ["corruption", "timeout", "cancel", "short", "grew"])
async def test_failed_transfer_leaves_no_archive_or_parts(failure, tmp_path, monkeypatch):
    source = tmp_path / "runtime.tar.gz"
    source.write_bytes(b"123456")
    monkeypatch.setattr(rt, "PART_BYTES", 4)
    calls = []

    async def put(path, data):
        calls.append(path)
        payload = data[::-1] if failure == "corruption" else data
        (tmp_path / Path(path).parent.name / Path(path).name).write_bytes(payload)
        if failure == "timeout":
            raise TimeoutError
        if failure == "cancel":
            raise asyncio.CancelledError
        if failure in ("short", "grew"):
            source.write_bytes(b"" if failure == "short" else b"1234567")

    error = {"timeout": TimeoutError, "cancel": asyncio.CancelledError, "corruption": RuntimeError}.get(
        failure, ValueError
    )
    with pytest.raises(error):
        await rt.transfer(source, TARGET, put=put, execute=local_agent(tmp_path))
    assert len(set(calls)) == len(calls)
    assert len(calls) == (2 if failure in ("corruption", "grew") else 1)
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("target,size", [(TARGET + "; false", 1), ("/tmp/other", 1), (TARGET, 0), (TARGET, 26)])
async def test_invalid_runtime_rejected_before_staging(target, size, tmp_path, monkeypatch):
    source = tmp_path / "runtime.tar.gz"
    source.write_bytes(bytes(size))
    monkeypatch.setattr(rt, "MAX_ARCHIVE_BYTES", 25)
    with pytest.raises(ValueError):
        await rt.transfer(source, target, put=None, execute=None)
