# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from nhx.core.files import service as files_service
from nhx.core.files.app import retained_bytes
from nhx.core.files.app.backends.base import FileInfo
from nhx.core.files.app.backends.local import LocalStorageConfig, LocalStorageImpl
from nhx.core.files.app.job_artifact_inventory import JobArtifactInventory
from nhx.core.files.app.retained_bytes import JobRetainedBytesReporter, RetainedBytesInventory
from nhx.core.files.config import FilesConfig
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import Gauge, InMemoryMetricReader

RETAINED = "nhx.files.retained"
SNAPSHOT_TIMESTAMP = "nhx.files.retained.snapshot_timestamp"


@pytest.fixture
def inventory(
    tmp_path: Path,
) -> Iterator[tuple[LocalStorageImpl, RetainedBytesInventory, InMemoryMetricReader]]:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    storage = LocalStorageImpl(LocalStorageConfig(path=str(tmp_path)))
    try:
        yield storage, RetainedBytesInventory(storage, meter=provider.get_meter(__name__)), reader
    finally:
        provider.shutdown()


def observations(reader: InMemoryMetricReader) -> dict[str, int | float]:
    data = reader.get_metrics_data()
    if data is None:
        return {}
    results: dict[str, int | float] = {}
    for resource in data.resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                assert isinstance(metric.data, Gauge)
                assert metric.unit == {RETAINED: "By", SNAPSHOT_TIMESTAMP: "s"}[metric.name]
                (point,) = metric.data.data_points
                assert dict(point.attributes or {}) == {"storage_backend": "local"}
                results[metric.name] = point.value
    return results


async def _upload(storage: LocalStorageImpl, path: str, contents: bytes) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield contents

    await storage.upload(path, chunks(), content_length=len(contents))


@pytest.mark.asyncio
async def test_retained_bytes_tracks_current_content(
    inventory: tuple[LocalStorageImpl, RetainedBytesInventory, InMemoryMetricReader],
) -> None:
    storage, snapshot, reader = inventory
    assert observations(reader) == {}

    before = time.time()
    await snapshot.refresh()
    empty = observations(reader)
    assert empty[RETAINED] == 0
    assert before <= empty[SNAPSHOT_TIMESTAMP] <= time.time()

    await _upload(storage, "jobs/first/results.bin", b"a" * 7)
    await _upload(storage, "jobs/second/results.bin", b"b" * 11)
    assert observations(reader) == empty
    await snapshot.refresh()
    populated = observations(reader)
    assert populated[RETAINED] == 18
    assert populated[SNAPSHOT_TIMESTAMP] >= empty[SNAPSHOT_TIMESTAMP]

    await _upload(storage, "jobs/first/results.bin", b"c" * 3)
    await snapshot.refresh()
    assert observations(reader)[RETAINED] == 14

    await storage.delete("jobs/second/results.bin")
    await snapshot.refresh()
    assert observations(reader)[RETAINED] == 3

    await storage.delete("jobs/first/results.bin")
    await snapshot.refresh()
    assert observations(reader)[RETAINED] == 0


@pytest.mark.asyncio
async def test_incomplete_inventory_preserves_the_last_successful_snapshot(
    inventory: tuple[LocalStorageImpl, RetainedBytesInventory, InMemoryMetricReader],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, snapshot, reader = inventory

    async def incomplete_listing() -> AsyncIterator[FileInfo]:
        yield FileInfo(path="partially-listed.bin", size=57)
        raise OSError("Storage temporarily unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "iter_files", incomplete_listing)
        await snapshot.refresh()
        assert observations(reader) == {}

    await _upload(storage, "result.bin", b"a" * 7)
    await snapshot.refresh()
    previous = observations(reader)
    assert previous[RETAINED] == 7

    with monkeypatch.context() as patch:
        patch.setattr(storage, "iter_files", incomplete_listing)
        await snapshot.refresh()
        assert observations(reader) == previous

    await _upload(storage, "result.bin", b"b" * 17)
    await snapshot.refresh()
    recovered = observations(reader)
    assert recovered[RETAINED] == 17
    assert recovered[SNAPSHOT_TIMESTAMP] >= previous[SNAPSHOT_TIMESTAMP]


@pytest.mark.asyncio
async def test_files_service_refreshes_managed_fileset_bytes_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage_config = LocalStorageConfig(path=str(tmp_path))
    storage = LocalStorageImpl(storage_config)
    await _upload(storage, "filesets/workspace/dedicated/results.bin", b"a" * 7)
    await _upload(storage, "filesets/workspace/shared/jobs/archived/results.bin", b"b" * 11)
    await _upload(storage, "cache/backend/example.bin", b"c" * 29)

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    monkeypatch.setattr(files_service, "metrics", SimpleNamespace(get_meter=provider.get_meter))
    service = files_service.FilesService().with_config(
        FilesConfig(default_storage_config=storage_config, retained_bytes_refresh_seconds=60)
    )
    try:
        await service.on_startup()
        async with asyncio.timeout(5):
            while not (sample := observations(reader)):
                await asyncio.sleep(0.01)
        assert sample[RETAINED] == 18
    finally:
        await service.on_shutdown()
        provider.shutdown()


@pytest.mark.asyncio
async def test_job_snapshots_follow_file_changes_without_affecting_the_aggregate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = LocalStorageImpl(LocalStorageConfig(path=str(tmp_path)))
    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    exporter = InMemoryLogRecordExporter()
    logger_provider = LoggerProvider(shutdown_on_exit=False)
    logger_provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))

    now = 100.0
    metadata_available = True
    monkeypatch.setattr(retained_bytes, "time", SimpleNamespace(monotonic=lambda: now, time_ns=time.time_ns))

    async def load_jobs() -> JobArtifactInventory:
        if not metadata_available:
            raise OSError("Entities temporarily unavailable")
        return JobArtifactInventory({("workspace", "job-output"): ("workspace", "job-1")}, {})

    reporter = JobRetainedBytesReporter(load_jobs, 30, otel_logger=logger_provider.get_logger(__name__))
    snapshot = RetainedBytesInventory(storage, meter=meter_provider.get_meter(__name__), job_reporter=reporter)
    artifact = "workspace/job-output/result.bin"
    try:
        await _upload(storage, artifact, b"x" * 4)
        await _upload(storage, "workspace/unrelated/result.bin", b"y" * 8)
        await snapshot.refresh()
        assert observations(reader)[RETAINED] == 12

        now += 10
        await _upload(storage, artifact, b"x" * 2)
        await snapshot.refresh()
        assert observations(reader)[RETAINED] == 10
        assert len(exporter.get_finished_logs()) == 1

        now += 20
        await snapshot.refresh()

        now += 30
        metadata_available = False
        await storage.delete(artifact)
        await snapshot.refresh()
        assert observations(reader)[RETAINED] == 8
        assert len(exporter.get_finished_logs()) == 2

        now += 30
        metadata_available = True
        await snapshot.refresh()
        records = [log.log_record for log in exporter.get_finished_logs()]
        expected_sizes = [4, 2, 0]
        assert len(records) == len(expected_sizes)
        for record, expected in zip(records, expected_sizes, strict=True):
            assert record.event_name == "nhx.files.job.retained_bytes"
            assert isinstance(record.body, str)
            assert json.loads(record.body) == {
                "event": "nhx.files.job.retained_bytes",
                "workspace": "workspace",
                "job_id": "job-1",
                "retained_bytes": expected,
                "snapshot_timestamp_unix_nano": record.timestamp,
            }
    finally:
        logger_provider.shutdown()
        meter_provider.shutdown()
