# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
from pathlib import Path

import pytest
from nhx.rl.tasks.environment import server_locks
from nhx.rl.tasks.environment.server_locks import (
    SERVER_LOCKS_MARKER,
    ServerLockError,
    export_locked_pins,
    parse_exported_pins,
    unvendored_pins,
    vendor_server_wheels,
)

EXPORT = """\
-e ../../
aiohttp==3.14.5
colorama==0.4.6 ; sys_platform == 'win32'
nvidia-nccl==2.0 ; platform_machine == 'x86_64'
armonly==1.0 ; platform_machine == 'aarch64'
nemo-gym @ file:///opt/Gym
"""


def _touch(directory: Path, *names: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_bytes(b"")


def _server(root: Path, name: str, *, lock: bool = True) -> Path:
    (root / name).mkdir(parents=True)
    if lock:
        (root / name / "uv.lock").write_text("", encoding="utf-8")
    return root / name


def test_pins_follow_the_cluster_node_and_unvendorable_ones_are_errors() -> None:
    assert parse_exported_pins(EXPORT, "x86_64") == {"aiohttp": "3.14.5", "nvidia-nccl": "2.0"}
    assert parse_exported_pins(EXPORT, "aarch64") == {"aiohttp": "3.14.5", "armonly": "1.0"}
    for exported, message in (
        ("mylib @ file:///opt/mylib\n", "locked to a URL or path"),
        ("mylib>=1.0\n", "not an exact pin"),
        ("dep==1.0\ndep==2.0\n", "both 1.0 and 2.0"),
    ):
        with pytest.raises(ServerLockError, match=message):
            parse_exported_pins(exported, "x86_64")


def test_pins_already_carried_are_not_repeated(tmp_path: Path) -> None:
    wheels, pool = tmp_path / "wheels", tmp_path / "server-wheels"
    _touch(wheels, "aiohttp-3.14.5-cp313-cp313-manylinux_2_17_x86_64.whl", "Virtualenv-21.9.0-py3-none-any.whl")
    _touch(pool, "antlr4_python3_runtime-4.9.3.tar.gz", "dep-1.0-py3-none-any.whl", "notes.txt")
    pins = {
        "aiohttp": {"3.14.5"},
        "virtualenv": {"20.34.0", "21.9.0"},
        "antlr4-python3-runtime": {"4.9.3"},
        "dep": {"1.0.0"},  # another spelling of the same version
    }

    assert unvendored_pins(pins, wheels, pool) == {"virtualenv": {"20.34.0"}}


def test_vendoring_downloads_only_what_wheels_lacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gym, out, wheels = tmp_path / "Gym", tmp_path / "pkg", tmp_path / "pkg" / "wheels"
    servers = [_server(gym, "simple_agent"), _server(gym, "legacy_agent"), _server(gym, "no_lock", lock=False)]
    _touch(wheels, "aiohttp-3.14.5-cp313-cp313-manylinux_2_17_x86_64.whl", "virtualenv-21.9.0-py3-none-any.whl")
    _touch(out / "server-wheels", "old-1.0-py3-none-any.whl")  # an earlier run's leftovers
    exported = {
        "simple_agent": {"aiohttp": "3.14.5", "virtualenv": "20.34.0"},
        "legacy_agent": {"virtualenv": "21.9.0", "datasets": "4.4.1"},
    }
    monkeypatch.setattr(server_locks, "export_locked_pins", lambda server, arch: exported[server.name])
    downloaded: list[list[str]] = []

    def fake_download(requirements: list[str], dest: Path, arch: str) -> None:
        downloaded.append(requirements)
        _touch(dest, *(f"{r.replace('==', '-')}-py3-none-any.whl" for r in requirements))

    monkeypatch.setattr(server_locks, "_download", fake_download)

    pool = vendor_server_wheels(out, wheels, [*servers, servers[0]], "x86_64")

    assert pool is not None
    assert downloaded == [["datasets==4.4.1", "virtualenv==20.34.0"]]
    assert sorted(p.name for p in pool.iterdir()) == [
        SERVER_LOCKS_MARKER,
        "datasets-4.4.1-py3-none-any.whl",
        "virtualenv-20.34.0-py3-none-any.whl",
    ]
    assert "legacy_agent" in (pool / SERVER_LOCKS_MARKER).read_text(encoding="utf-8")
    # With nothing missing the pool is still created, holding only the marker the host keys off.
    exported["simple_agent"], exported["legacy_agent"] = {"aiohttp": "3.14.5"}, {}
    marker_only = vendor_server_wheels(out, wheels, servers, "x86_64")
    assert marker_only is not None and [p.name for p in marker_only.iterdir()] == [SERVER_LOCKS_MARKER]
    assert vendor_server_wheels(out, wheels, [servers[2]], "x86_64") is None
    assert not (out / "server-wheels").exists()


@pytest.mark.parametrize("has_built_wheel", [True, False])
def test_source_only_lock_always_vendors_the_original_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_built_wheel: bool
) -> None:
    server = _server(tmp_path, "policy_model")
    digest = "sha256:" + "ab" * 32
    (server / "uv.lock").write_text(
        f'[[package]]\nname="antlr4-python3-runtime"\nversion="4.9.3"\nsdist={{hash="{digest}"}}\n'
    )
    wheel = "antlr4_python3_runtime-4.9.3-py3-none-any.whl"
    wheels = tmp_path / "wheels"
    if has_built_wheel:
        _touch(wheels, wheel)
    monkeypatch.setattr(server_locks, "export_locked_pins", lambda *args: {"antlr4-python3-runtime": "4.9.3"})

    def download(cmd, **kwargs):
        assert "--require-hashes" in cmd and "--no-binary=:all:" in cmd
        assert Path(cmd[-1]).read_text().strip() == f"antlr4-python3-runtime==4.9.3 --hash={digest}"
        _touch(Path(cmd[cmd.index("--dest") + 1]), "antlr4-python3-runtime-4.9.3.tar.gz")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(server_locks, "run", download)
    pool = vendor_server_wheels(tmp_path / "pkg", wheels, [server], "x86_64")
    assert pool is not None
    assert (pool / "antlr4-python3-runtime-4.9.3.tar.gz").is_file()
    assert (f"exclude-wheel {wheel}" in (pool / SERVER_LOCKS_MARKER).read_text().splitlines()) == has_built_wheel
    assert (wheels / wheel).is_file() == has_built_wheel


def test_failures_are_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server(tmp_path, "simple_agent")
    monkeypatch.setattr(server_locks, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 2, "", "lock is stale"))
    with pytest.raises(ServerLockError, match="lock is stale"):
        export_locked_pins(server, "x86_64")
    with pytest.raises(ServerLockError, match="has no uv.lock"):
        export_locked_pins(tmp_path / "missing", "x86_64")

    monkeypatch.setattr(server_locks, "export_locked_pins", lambda *args: {"dep": "1.0"})
    monkeypatch.setattr(server_locks, "_download", lambda *args: None)
    with pytest.raises(ServerLockError, match=r"nothing provides: dep \(1.0\)"):
        vendor_server_wheels(tmp_path / "pkg", tmp_path / "wheels", [server], "x86_64")


def test_download_falls_back_to_the_source_archive_and_stops_when_nothing_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "--only-binary" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "ERROR: No matching distribution found for sdist-only==1.0")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(server_locks, "run", fake_run)

    server_locks._download(["sdist-only==1.0"], tmp_path, "x86_64")

    assert [("--no-binary" in c) for c in calls] == [False, True]  # no third call with an empty requirement list
