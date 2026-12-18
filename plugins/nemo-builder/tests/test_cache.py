# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nhx-build cache-prune``: base images leave the cache once no build reads them."""

from __future__ import annotations

import fcntl
import os
import threading
from pathlib import Path

import pytest
from nemo_builder_plugin.run import cache
from nemo_builder_plugin.run.cache import prune

NOW = 1_800_000_000.0
HOUR = 3600
TTL_HOURS = 24
READER_SECONDS = 2 * HOUR
BASE_A = "sha256:" + "a" * 64
BASE_B = "sha256:" + "b" * 64


def _age(path: Path, hours: float) -> Path:
    when = NOW - hours * HOUR
    os.utime(path, (when, when))
    return path


def _base(bases: Path, name: str, *, age_hours: float) -> Path:
    base = bases / name
    base.mkdir(parents=True)
    (base / "manifest.json").write_text("{}")
    return _age(base, age_hours)


def _reader(bases: Path, *, age_hours: float) -> Path:
    readers = bases / ".readers"
    readers.mkdir(parents=True, exist_ok=True)
    marker = readers / f"r{age_hours}"
    marker.touch()
    return _age(marker, age_hours)


def _prune(bases: Path) -> int:
    return prune(bases, ttl_hours=TTL_HOURS, reader_seconds=READER_SECONDS, now=NOW)


def _entries(bases: Path) -> set[str]:
    return {path.name for path in bases.iterdir()} - {".readers", ".prune.lock"}


class TestEviction:
    def test_a_base_past_its_ttl_is_evicted(self, tmp_path: Path) -> None:
        old = _base(tmp_path, BASE_A, age_hours=TTL_HOURS + 0.1)
        fresh = _base(tmp_path, BASE_B, age_hours=TTL_HOURS - 0.1)
        assert _prune(tmp_path) == 1
        assert not old.exists() and fresh.exists()
        assert _entries(tmp_path) == {BASE_B}

    def test_an_image_index_past_its_ttl_is_evicted_too(self, tmp_path: Path) -> None:
        index = tmp_path / f"{BASE_A}.index"
        index.write_text("{}")
        _age(index, TTL_HOURS + 1)
        assert _prune(tmp_path) == 1
        assert not index.exists()

    def test_what_a_killed_warmer_left_is_cleared(self, tmp_path: Path) -> None:
        # kaniko's warmer writes into a temporary directory in the cache, which only its own exit removes.
        partial = tmp_path / "2843990121"
        (partial / "blobs").mkdir(parents=True)
        _age(partial, 0.1)
        assert _prune(tmp_path) == 0
        assert not partial.exists()

    def test_the_warmers_locks_are_left_alone(self, tmp_path: Path) -> None:
        locks = tmp_path / ".warmer-locks"
        locks.mkdir()
        _age(locks, 1000)
        _prune(tmp_path)
        assert locks.exists()

    def test_what_a_pruner_that_died_mid_delete_left_is_cleared(self, tmp_path: Path) -> None:
        leftover = tmp_path / ".evict-0123"
        (leftover / "blobs").mkdir(parents=True)
        _prune(tmp_path)
        assert not leftover.exists()

    def test_a_cache_the_volume_has_not_made_yet_is_made(self, tmp_path: Path) -> None:
        assert _prune(tmp_path / "bases") == 0
        assert len(list((tmp_path / "bases" / ".readers").iterdir())) == 1


class TestNoBuildLosesABaseItIsReading:
    def test_nothing_is_evicted_while_another_sandbox_may_be_reading(self, tmp_path: Path) -> None:
        old = _base(tmp_path, BASE_A, age_hours=TTL_HOURS + 100)
        partial = tmp_path / "2843990121"
        partial.mkdir()
        _reader(tmp_path, age_hours=1)
        assert _prune(tmp_path) == 0
        assert old.exists() and partial.exists()

    def test_a_sandbox_past_its_deadline_no_longer_holds_the_cache(self, tmp_path: Path) -> None:
        old = _base(tmp_path, BASE_A, age_hours=TTL_HOURS + 100)
        gone = _reader(tmp_path, age_hours=READER_SECONDS / HOUR + 0.1)
        assert _prune(tmp_path) == 1
        assert not old.exists() and not gone.exists()

    def test_each_pruner_marks_its_own_sandbox_a_reader_after_it_evicts(self, tmp_path: Path) -> None:
        old = _base(tmp_path, BASE_A, age_hours=TTL_HOURS + 100)
        assert _prune(tmp_path) == 1
        assert not old.exists()
        # The next sandbox finds this one reading, so evicts nothing.
        older = _base(tmp_path, BASE_B, age_hours=TTL_HOURS + 100)
        assert _prune(tmp_path) == 0
        assert older.exists()
        assert len(list((tmp_path / ".readers").iterdir())) == 2

    def test_pruners_take_turns(self, tmp_path: Path) -> None:
        _base(tmp_path, BASE_A, age_hours=TTL_HOURS + 100)
        lock = tmp_path / ".prune.lock"
        with lock.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            pruner = threading.Thread(target=_prune, args=(tmp_path,))
            pruner.start()
            pruner.join(0.3)
            assert pruner.is_alive()
            assert (tmp_path / BASE_A).exists()
            fcntl.flock(held, fcntl.LOCK_UN)
        pruner.join(5)
        assert not pruner.is_alive()
        assert not (tmp_path / BASE_A).exists()


class TestMain:
    def test_it_prunes_and_exits_0(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cache, "time", lambda: NOW)
        old = _base(tmp_path, BASE_A, age_hours=TTL_HOURS + 2)
        args = [f"--bases={tmp_path}", f"--ttl-hours={TTL_HOURS}", f"--reader-seconds={READER_SECONDS}"]
        assert cache.main(args) == 0
        assert not old.exists()

    def test_a_failure_never_fails_the_sandbox(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(*_: object, **__: object) -> int:
            raise OSError("volume gone")

        monkeypatch.setattr(cache, "prune", boom)
        assert cache.main([f"--bases={tmp_path}", "--ttl-hours=1", "--reader-seconds=60"]) == 0
