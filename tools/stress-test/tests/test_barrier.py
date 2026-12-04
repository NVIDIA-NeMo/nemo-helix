# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import importlib.util
from pathlib import Path

import httpx
import pytest
from bundle import barrier_exit_path, barrier_ready_path, barrier_release_path
from names import workspace_names
from nemo_helix_plugin.client.errors import NemoHTTPError
from worker.barrier import LiveFileset

WORKER = Path(__file__).resolve().parents[1] / "worker" / "barrier.py"


def _worker_barrier():
    spec = importlib.util.spec_from_file_location("stress_worker_barrier", WORKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Files:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def write(self, path: str, data: bytes) -> None:
        self.objects[path] = data

    def read(self, path: str) -> bytes | None:
        return self.objects.get(path)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.objects_release()

    def objects_release(self) -> None:
        return None


def test_workspace_names_keep_the_single_workspace_unsuffixed() -> None:
    assert workspace_names("stress", 1) == ["stressr-stress"]
    assert workspace_names("stress", 2) == ["stressw-stress-1", "stressw-stress-2"]
    assert set(workspace_names("stress", 2)).isdisjoint(workspace_names("stress-1", 1))
    assert set(workspace_names("stress", 2)).isdisjoint(workspace_names("stress-1", 2))


def test_barrier_files_tolerate_transient_reads_and_retry_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    class Files:
        writes = 0

        def download_file(self, **_kwargs: object) -> None:
            raise NemoHTTPError(httpx.Response(503))

        def upload_file(self, **_kwargs: object) -> Files:
            self.writes += 1
            if self.writes == 1:
                raise NemoHTTPError(httpx.Response(429))
            return self

        def data(self) -> None:
            return None

    live = LiveFileset.__new__(LiveFileset)
    live.workspace = live.fileset = "stress"
    files = Files()
    monkeypatch.setattr(live, "_files", files, raising=False)
    assert live.read("release") is None
    live.write("ready", b"ready")
    assert files.writes == 2


def test_release_is_exit_zero_and_timeout_is_exit_one() -> None:
    barrier = _worker_barrier()
    assert barrier.ready_path("barrier-10", "job") == barrier_ready_path("barrier-10", "job")
    assert barrier.release_path("barrier-10") == barrier_release_path("barrier-10")
    assert barrier.exit_path("barrier-10", "job") == barrier_exit_path("barrier-10", "job")
    files = _Files()
    clock = _Clock()

    def release_on_sleep(seconds: float) -> None:
        del seconds
        clock.now += 1
        files.objects[barrier.release_path("barrier-10")] = b"release\n"

    reason = barrier.wait_for_barrier(
        step="barrier-10",
        job="job",
        timeout=10,
        clock=clock,
        sleep=release_on_sleep,
        files=files,
        poll=1,
    )
    assert reason == "barrier"
    assert files.objects[barrier.exit_path("barrier-10", "job")] == b"barrier\n"

    files = _Files()
    clock = _Clock()

    def expire(seconds: float) -> None:
        del seconds
        clock.now += 10

    reason = barrier.wait_for_barrier(
        step="barrier-10",
        job="job",
        timeout=5,
        clock=clock,
        sleep=expire,
        files=files,
        poll=1,
    )
    assert reason == "timeout"
    assert files.objects[barrier.exit_path("barrier-10", "job")] == b"timeout\n"
