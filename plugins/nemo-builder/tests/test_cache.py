# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nhx-build cache-prune``: base images leave the cache once no build reads them."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from nemo_builder_plugin.run import cache
from nemo_builder_plugin.run.cache import prune

NOW = 1_800_000_000.0
HOUR = 3600
TTL_HOURS = 24
BASE_A = "sha256:" + "a" * 64
BASE_B = "sha256:" + "b" * 64


def _base(bases: Path, name: str, *, age_hours: float) -> Path:
    base = bases / name
    base.mkdir(parents=True)
    (base / "manifest.json").write_text("{}")
    when = NOW - age_hours * HOUR
    os.utime(base, (when, when))
    return base


class TestPrune:
    def test_a_base_past_its_ttl_and_the_grace_hour_is_evicted(self, tmp_path: Path) -> None:
        old = _base(tmp_path, BASE_A, age_hours=TTL_HOURS + 1.5)
        assert prune(tmp_path, ttl_hours=TTL_HOURS, now=NOW) == 1
        assert not old.exists()
        assert list(tmp_path.iterdir()) == []

    def test_a_base_a_build_may_still_read_is_kept(self, tmp_path: Path) -> None:
        # Past its TTL kaniko no longer picks it, but a build that picked it just before may still be reading it.
        fresh = _base(tmp_path, BASE_A, age_hours=1)
        just_expired = _base(tmp_path, BASE_B, age_hours=TTL_HOURS + 0.5)
        assert prune(tmp_path, ttl_hours=TTL_HOURS, now=NOW) == 0
        assert fresh.exists() and just_expired.exists()

    def test_names_that_are_not_bases_are_left_alone(self, tmp_path: Path) -> None:
        locks = tmp_path / ".warmer-locks"
        locks.mkdir()
        os.utime(locks, (0, 0))
        assert prune(tmp_path, ttl_hours=TTL_HOURS, now=NOW) == 0
        assert locks.exists()

    def test_what_a_pruner_that_died_mid_delete_left_is_cleared(self, tmp_path: Path) -> None:
        leftover = tmp_path / ".evict-0123"
        (leftover / "blobs").mkdir(parents=True)
        prune(tmp_path, ttl_hours=TTL_HOURS, now=NOW)
        assert not leftover.exists()

    def test_a_base_another_pruner_took_first_is_not_counted(self, tmp_path: Path) -> None:
        old = _base(tmp_path, BASE_A, age_hours=TTL_HOURS + 2)
        old.rename(tmp_path / "gone")
        assert cache._remove(old) is False

    def test_no_cache_yet_is_nothing_to_prune(self, tmp_path: Path) -> None:
        assert prune(tmp_path / "bases", ttl_hours=TTL_HOURS, now=NOW) == 0


class TestMain:
    def test_it_prunes_and_exits_0(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cache.time, "time", lambda: NOW)
        old = _base(tmp_path, BASE_A, age_hours=TTL_HOURS + 2)
        assert cache.main([f"--bases={tmp_path}", f"--ttl-hours={TTL_HOURS}"]) == 0
        assert not old.exists()

    def test_a_failure_never_fails_the_sandbox(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(*_: object, **__: object) -> int:
            raise OSError("volume gone")

        monkeypatch.setattr(cache, "prune", boom)
        assert cache.main([f"--bases={tmp_path}", "--ttl-hours=1"]) == 0
