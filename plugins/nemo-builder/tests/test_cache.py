# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nhx-build cache-promote``: what a build staged reaches the workspace's layer cache only verified."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from nemo_builder_plugin.run import cache
from nemo_builder_plugin.run.cache import STALE_SECONDS, EntryRejected, promote, verify_entry

NOW = 1_800_000_000.0
DAY = 24 * 60 * 60
KEY_A, KEY_B, KEY_C = ("a" * 64, "b" * 64, "c" * 64)


def _blob(entry: Path, content: bytes) -> dict[str, object]:
    digest = hashlib.sha256(content).hexdigest()
    path = entry / "blobs" / "sha256" / digest
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return {"digest": f"sha256:{digest}", "size": len(content)}


def _entry(parent: Path, key: str, layer: bytes = b"layer", *, mtime: float = NOW) -> Path:
    """A cache entry as kaniko writes one: an OCI layout of one single-layer image, at ``k:<key>``."""
    entry = parent / f"k:{key}"
    entry.mkdir(parents=True)
    (entry / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": _blob(entry, b'{"created":"2026-12-18T00:00:00Z"}'),
        "layers": [_blob(entry, layer)],
    }
    descriptor = _blob(entry, json.dumps(manifest).encode())
    index = {"schemaVersion": 2, "manifests": [{**descriptor, "mediaType": manifest["mediaType"]}]}
    (entry / "index.json").write_text(json.dumps(index))
    os.utime(entry, (mtime, mtime))
    return entry


def _stage(root: Path, sandbox: str, key: str, *, image: int = 0, layer: bytes = b"layer") -> Path:
    return _entry(root / "incoming" / sandbox / str(image), key, layer)


def _cached(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "layers").iterdir())


def _promote(root: Path, *, now: float = NOW, ttl_hours: int = 336, max_bytes: int | None = None) -> cache.Report:
    return promote(root, ttl_hours=ttl_hours, max_bytes=max_bytes, now=now)


class TestAStagedLayerReachesTheCache:
    def test_a_verified_entry_is_moved_into_the_cache_whole(self, tmp_path: Path) -> None:
        staged = _stage(tmp_path, "sbx-g0", KEY_A)
        report = _promote(tmp_path)
        assert report.promoted == 1
        assert _cached(tmp_path) == [f"k:{KEY_A}"]
        assert not staged.exists()
        assert verify_entry(tmp_path / "layers" / f"k:{KEY_A}") > 0

    def test_every_staging_directory_and_image_is_read(self, tmp_path: Path) -> None:
        _stage(tmp_path, "sbx-g0", KEY_A, image=0)
        _stage(tmp_path, "sbx-g0", KEY_B, image=1)
        _stage(tmp_path, "other-g0", KEY_C)
        assert _promote(tmp_path).promoted == 3
        assert _cached(tmp_path) == [f"k:{KEY_A}", f"k:{KEY_B}", f"k:{KEY_C}"]

    def test_the_first_entry_for_a_key_is_never_replaced(self, tmp_path: Path) -> None:
        _entry(tmp_path / "layers", KEY_A, b"first")
        staged = _stage(tmp_path, "sbx-g0", KEY_A, layer=b"second")
        report = _promote(tmp_path)
        assert (report.promoted, report.duplicates) == (0, 1)
        assert not staged.exists()
        layers = {p.read_bytes() for p in (tmp_path / "layers" / f"k:{KEY_A}" / "blobs" / "sha256").iterdir()}
        assert b"first" in layers and b"second" not in layers

    def test_a_promoted_entry_counts_its_age_from_its_promotion(self, tmp_path: Path) -> None:
        staged = _stage(tmp_path, "sbx-g0", KEY_A)
        os.utime(staged, (NOW - 30 * DAY, NOW - 30 * DAY))
        _promote(tmp_path)
        assert (tmp_path / "layers" / f"k:{KEY_A}").stat().st_mtime == NOW

    def test_names_that_are_not_cache_entries_are_left_alone(self, tmp_path: Path) -> None:
        stray = tmp_path / "incoming" / "sbx-g0" / "0" / "k:not-a-key"
        stray.mkdir(parents=True)
        os.utime(stray.parent.parent, (NOW, NOW))
        assert _promote(tmp_path).promoted == 0
        assert stray.exists()


def _break(entry: Path, how: str) -> None:
    blobs = entry / "blobs" / "sha256"
    blob = next(p for p in blobs.iterdir() if p.read_bytes() == b"layer")
    if how == "tampered":
        blob.write_bytes(b"LAYER")
    elif how == "missing":
        blob.unlink()
    elif how == "extra":
        (blobs / ("0" * 64)).write_bytes(b"smuggled")
    elif how == "symlink":
        blob.unlink()
        blob.symlink_to("/etc/passwd")
    elif how == "fifo":
        blob.unlink()
        os.mkfifo(blob)
    elif how == "no-index":
        (entry / "index.json").unlink()
    elif how == "bad-json":
        (entry / "index.json").write_text("{")


class TestAStagedLayerIsReadAsHostile:
    @pytest.mark.parametrize("how", ["tampered", "missing", "extra", "symlink", "fifo", "no-index", "bad-json"])
    def test_an_entry_that_does_not_verify_is_not_added(self, tmp_path: Path, how: str) -> None:
        _break(_stage(tmp_path, "sbx-g0", KEY_A), how)
        report = _promote(tmp_path)
        assert (report.promoted, report.rejected) == (0, 1)
        assert _cached(tmp_path) == []

    def test_an_entry_that_is_a_link_is_not_followed(self, tmp_path: Path) -> None:
        real = _entry(tmp_path / "elsewhere", KEY_A)
        image = tmp_path / "incoming" / "sbx-g0" / "0"
        image.mkdir(parents=True)
        (image / f"k:{KEY_A}").symlink_to(real)
        assert _promote(tmp_path).rejected == 1
        assert _cached(tmp_path) == []

    def test_what_is_cached_is_a_copy_the_build_can_no_longer_reach(self, tmp_path: Path) -> None:
        """A build still running can rewrite its staging at any time, through a hard link too: the cache keeps
        the bytes that were verified."""
        staged = _stage(tmp_path, "sbx-g0", KEY_A)
        blob = next(p for p in (staged / "blobs" / "sha256").iterdir() if p.read_bytes() == b"layer")
        link = tmp_path / "held-by-the-build"
        os.link(blob, link)
        _promote(tmp_path)
        link.write_bytes(b"LAYER")
        assert verify_entry(tmp_path / "layers" / f"k:{KEY_A}") > 0
        assert not [p for p in tmp_path.iterdir() if p.name.startswith(".promote-")]

    def test_verify_names_what_is_wrong(self, tmp_path: Path) -> None:
        entry = _entry(tmp_path, KEY_A)
        _break(entry, "tampered")
        with pytest.raises(EntryRejected, match="does not match its digest"):
            verify_entry(entry)

    def test_an_entry_a_build_may_still_be_writing_waits_until_its_staging_goes_stale(self, tmp_path: Path) -> None:
        staged = _stage(tmp_path, "sbx-g0", KEY_A)
        _break(staged, "missing")
        sandbox = tmp_path / "incoming" / "sbx-g0"
        os.utime(sandbox, (NOW, NOW))
        _promote(tmp_path)
        assert staged.exists()

        _promote(tmp_path, now=NOW + STALE_SECONDS + 1)
        assert not sandbox.exists()

    def test_a_retried_build_keeps_its_staging_whatever_its_age(self, tmp_path: Path) -> None:
        staged = _stage(tmp_path, "sbx-g0", KEY_A)
        _break(staged, "missing")
        sandbox = tmp_path / "incoming" / "sbx-g0"
        os.utime(sandbox, (NOW - 3 * STALE_SECONDS, NOW - 3 * STALE_SECONDS))
        promote(tmp_path, ttl_hours=336, max_bytes=None, sandbox="sbx-g0", now=NOW)
        assert staged.exists()
        assert sandbox.lstat().st_mtime == NOW

    def test_a_build_claims_its_staging_before_it_exists(self, tmp_path: Path) -> None:
        promote(tmp_path, ttl_hours=336, max_bytes=None, sandbox="sbx-g0", now=NOW)
        assert (tmp_path / "incoming" / "sbx-g0").is_dir()

    def test_a_staging_directory_dated_in_the_future_still_goes_stale(self, tmp_path: Path) -> None:
        _stage(tmp_path, "sbx-g0", KEY_A)
        _break(tmp_path / "incoming" / "sbx-g0" / "0" / f"k:{KEY_A}", "missing")
        sandbox = tmp_path / "incoming" / "sbx-g0"
        future = NOW + 100 * DAY
        os.utime(sandbox, (future, future))
        _promote(tmp_path)
        assert not sandbox.exists()

    def test_an_entry_larger_than_the_cap_is_not_copied(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _stage(tmp_path, "sbx-g0", KEY_A, layer=b"x" * 4096)
        monkeypatch.setattr(cache, "_MAX_ENTRY_BYTES", 1024)
        report = _promote(tmp_path)
        assert report.rejected == 1
        assert "larger than" in report.reasons[0]
        assert _cached(tmp_path) == []
        assert list(tmp_path.glob(".promote-*")) == []

    def test_an_entry_with_too_many_files_is_not_copied(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _stage(tmp_path, "sbx-g0", KEY_A)
        monkeypatch.setattr(cache, "_MAX_ENTRY_FILES", 2)
        report = _promote(tmp_path)
        assert "more than 2 files" in report.reasons[0]

    def test_a_layout_of_another_version_is_rejected(self, tmp_path: Path) -> None:
        entry = _stage(tmp_path, "sbx-g0", KEY_A)
        (entry / "oci-layout").write_text('{"imageLayoutVersion": "2.0.0"}')
        with pytest.raises(EntryRejected, match="layout version"):
            verify_entry(entry)

    def test_a_symlink_where_a_staging_directory_belongs_is_removed_not_followed(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        _entry(outside, KEY_A)
        (tmp_path / "incoming").mkdir()
        (tmp_path / "incoming" / "sbx-g0").symlink_to(outside)
        _promote(tmp_path)
        assert _cached(tmp_path) == []
        assert (outside / f"k:{KEY_A}").exists()
        assert not (tmp_path / "incoming" / "sbx-g0").exists()


class TestOnePromotionAtATime:
    def test_a_promotion_that_finds_another_running_leaves_the_work_to_a_later_one(self, tmp_path: Path) -> None:
        _stage(tmp_path, "sbx-g0", KEY_A)
        lock = tmp_path / ".promote.lock"
        lock.touch()
        os.utime(lock, (NOW, NOW))
        assert _promote(tmp_path).skipped
        assert not (tmp_path / "layers").exists()
        assert lock.exists()

    def test_a_lock_its_promotion_died_holding_is_taken_over(self, tmp_path: Path) -> None:
        _stage(tmp_path, "sbx-g0", KEY_A)
        lock = tmp_path / ".promote.lock"
        lock.touch()
        os.utime(lock, (NOW - DAY, NOW - DAY))
        assert _promote(tmp_path).promoted == 1
        assert not lock.exists()


class TestTheCacheIsBounded:
    def test_an_entry_past_its_ttl_is_evicted(self, tmp_path: Path) -> None:
        _entry(tmp_path / "layers", KEY_A, mtime=NOW - 3 * DAY)
        _entry(tmp_path / "layers", KEY_B, mtime=NOW - 12 * 60 * 60)
        report = _promote(tmp_path, ttl_hours=48)
        assert report.evicted == 1
        assert _cached(tmp_path) == [f"k:{KEY_B}"]

    def test_over_its_size_the_oldest_entries_go_first(self, tmp_path: Path) -> None:
        for age, key in ((3, KEY_A), (2, KEY_B), (1, KEY_C)):
            _entry(tmp_path / "layers", key, b"x" * 1000, mtime=NOW - age * 60)
        size = verify_entry(tmp_path / "layers" / f"k:{KEY_A}")
        _promote(tmp_path, max_bytes=2 * size)
        assert _cached(tmp_path) == [f"k:{KEY_B}", f"k:{KEY_C}"]

    def test_a_base_image_past_its_ttl_is_evicted_for_the_warmer_to_fetch_again(self, tmp_path: Path) -> None:
        bases = tmp_path / "bases"
        old, fresh = bases / f"sha256:{KEY_A}", bases / f"sha256:{KEY_B}"
        for path, age in ((old, 3 * DAY), (fresh, 60)):
            path.mkdir(parents=True)
            os.utime(path, (NOW - age, NOW - age))
        (bases / ".warmer-locks").mkdir()
        _promote(tmp_path, ttl_hours=48)
        assert sorted(p.name for p in bases.iterdir()) == [".warmer-locks", fresh.name]

    def test_an_eviction_cut_short_is_finished_by_the_next_promotion(self, tmp_path: Path) -> None:
        (tmp_path / "layers" / ".evict-123").mkdir(parents=True)
        (tmp_path / "bases" / ".evict-456").mkdir(parents=True)
        _promote(tmp_path)
        assert _cached(tmp_path) == []
        assert list((tmp_path / "bases").iterdir()) == []


def test_a_failed_promotion_never_fails_the_sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom(*args: object, **kwargs: object) -> cache.Report:
        raise PermissionError("read-only file system")

    monkeypatch.setattr(cache, "promote", boom)
    assert cache.main([f"--root={tmp_path}", "--ttl-hours=1"]) == 0


def test_the_command_reaches_the_promotion(tmp_path: Path) -> None:
    _stage(tmp_path, "sbx-g0", KEY_A)
    assert cache.main([f"--root={tmp_path}", "--ttl-hours=336", "--max-bytes=1000000"]) == 0
    assert _cached(tmp_path) == [f"k:{KEY_A}"]
