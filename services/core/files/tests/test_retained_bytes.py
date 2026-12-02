# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from nhx.common.observability import structured_logging
from nhx.common.observability.otel import settings
from nhx.core.files import service as files_service
from nhx.core.files.app import retained_bytes
from nhx.core.files.app.backends.base import FileInfo
from nhx.core.files.app.backends.local import LocalStorageConfig, LocalStorageImpl
from nhx.core.files.app.job_artifact_inventory import JobArtifactInventory
from nhx.core.files.app.retained_bytes import JobRetainedBytesReporter, RetainedBytesInventory
from nhx.core.files.config import FilesConfig
from opentelemetry._logs import SeverityNumber
from opentelemetry.exporter.otlp.proto.common._log_encoder import encode_logs
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import Gauge, InMemoryMetricReader
from opentelemetry.sdk.resources import Resource

RETAINED = "nhx.files.retained"
SNAPSHOT_TIMESTAMP = "nhx.files.retained.snapshot_timestamp"
JOB_SNAPSHOT_EVENT = "nhx.files.job.retained_bytes"
POD_ATTRIBUTES = {"k8s.namespace.name": "helix-test", "k8s.pod.name": "helix-api", "k8s.pod.uid": "test-pod-uid"}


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


@pytest.fixture
def job_log_exporter(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[InMemoryLogRecordExporter, list[LoggerProvider]]]:
    exporter_name, auto_instrumentation = getattr(request, "param", ("otlp", True))
    monkeypatch.setattr(settings, "otel_logs_exporter", exporter_name)
    monkeypatch.setattr(settings, "otel_python_log_auto_instrumentation", auto_instrumentation)
    monkeypatch.setattr(settings, "otel_sdk_disabled", False)
    monkeypatch.setattr(settings, "extra_log_config", "")
    monkeypatch.setattr(settings, "log_level", "INFO")
    monkeypatch.setattr(settings, "log_format", "json")
    monkeypatch.setattr(settings, "otel_exporter_otlp_protocol", "grpc")
    monkeypatch.setattr(settings, "otel_exporter_otlp_logs_protocol", None)
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda _protocol: lambda **_kwargs: exporter)
    providers: list[LoggerProvider] = []
    create_provider = structured_logging._new_logger_provider

    def capture_provider(resource: Resource) -> LoggerProvider:
        provider = create_provider(resource)
        providers.append(provider)
        return provider

    monkeypatch.setattr(structured_logging, "_new_logger_provider", capture_provider)
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    root.handlers = []
    try:
        structured_logging.initialize_logging(Resource.create(POD_ATTRIBUTES))
        yield exporter, providers
    finally:
        structured_logging.clear_loggers()
        root.handlers = saved_handlers
        root.setLevel(saved_level)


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
    capsys: pytest.CaptureFixture[str],
    job_log_exporter: tuple[InMemoryLogRecordExporter, list[LoggerProvider]],
) -> None:
    storage = LocalStorageImpl(LocalStorageConfig(path=str(tmp_path)))
    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    exporter, (logger_provider,) = job_log_exporter

    now = 100.0
    metadata_available = True
    monkeypatch.setattr(retained_bytes, "time", SimpleNamespace(monotonic=lambda: now, time_ns=time.time_ns))

    async def load_jobs() -> JobArtifactInventory:
        if not metadata_available:
            raise OSError("Entities temporarily unavailable")
        return JobArtifactInventory({("workspace", "job-output"): ("workspace", "job-1")}, {})

    reporter = JobRetainedBytesReporter(load_jobs, 30)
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
        assert await asyncio.to_thread(logger_provider.force_flush)
        assert len(exporter.get_finished_logs()) == 1

        now += 20
        await snapshot.refresh()

        now += 30
        metadata_available = False
        await storage.delete(artifact)
        await snapshot.refresh()
        assert observations(reader)[RETAINED] == 8
        assert await asyncio.to_thread(logger_provider.force_flush)
        assert sum(log.log_record.event_name == JOB_SNAPSHOT_EVENT for log in exporter.get_finished_logs()) == 2

        now += 30
        metadata_available = True
        await snapshot.refresh()
        assert await asyncio.to_thread(logger_provider.force_flush)
        (resource_logs,) = encode_logs(exporter.get_finished_logs()).resource_logs
        attributes = {attribute.key: attribute.value.string_value for attribute in resource_logs.resource.attributes}
        assert POD_ATTRIBUTES.items() <= attributes.items()
        records = [
            record
            for scope in resource_logs.scope_logs
            for record in scope.log_records
            if record.event_name == JOB_SNAPSHOT_EVENT
        ]
        assert len(records) == 3
        for record, expected in zip(records, [4, 2, 0], strict=True):
            assert record.severity_number == SeverityNumber.INFO.value
            assert json.loads(record.body.string_value) == {
                "event": JOB_SNAPSHOT_EVENT,
                "workspace": "workspace",
                "job_id": "job-1",
                "retained_bytes": expected,
                "snapshot_timestamp_unix_nano": record.time_unix_nano,
            }
        assert JOB_SNAPSHOT_EVENT not in capsys.readouterr().err
    finally:
        meter_provider.shutdown()


@pytest.mark.parametrize("job_log_exporter", [("none", True), ("otlp", False)], indirect=True)
@pytest.mark.asyncio
async def test_aggregate_inventory_continues_when_job_snapshot_export_is_disabled(
    tmp_path: Path, job_log_exporter: tuple[InMemoryLogRecordExporter, list[LoggerProvider]]
) -> None:
    exporter, _ = job_log_exporter
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    storage = LocalStorageImpl(LocalStorageConfig(path=str(tmp_path)))
    looked_up_jobs = False

    async def load_jobs() -> JobArtifactInventory:
        nonlocal looked_up_jobs
        looked_up_jobs = True
        return JobArtifactInventory({("workspace", "job-output"): ("workspace", "job-1")}, {})

    snapshot = RetainedBytesInventory(
        storage, meter=provider.get_meter(__name__), job_reporter=JobRetainedBytesReporter(load_jobs, 30)
    )
    try:
        await _upload(storage, "workspace/job-output/result.bin", b"data")
        await snapshot.refresh()
        assert observations(reader)[RETAINED] == 4
        assert not looked_up_jobs
        assert not exporter.get_finished_logs()
    finally:
        provider.shutdown()
