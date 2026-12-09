# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import pytest
from nhx.common.config import Configuration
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
from pydantic import ValidationError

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


@pytest.mark.parametrize("refresh_seconds", [0, -1])
def test_files_inventory_requires_a_positive_refresh_interval(refresh_seconds: int) -> None:
    with pytest.raises(ValidationError, match="retained_bytes_refresh_seconds"):
        FilesConfig(retained_bytes_refresh_seconds=refresh_seconds)


@pytest.mark.parametrize(
    ("mode", "refresh_seconds"),
    [
        pytest.param(None, None, id="default-off"),
        pytest.param("aggregate", None, id="aggregate"),
        pytest.param("aggregate", 120, id="aggregate-custom-interval"),
        pytest.param("per-job", None, id="per-job"),
    ],
)
@pytest.mark.asyncio
async def test_files_service_reports_retained_bytes_for_the_configured_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    job_log_exporter: tuple[InMemoryLogRecordExporter, list[LoggerProvider]],
    mode: Literal["aggregate", "per-job"] | None,
    refresh_seconds: int | None,
) -> None:
    storage_config = LocalStorageConfig(path=str(tmp_path))
    storage = LocalStorageImpl(storage_config)
    artifact = "filesets/workspace/dedicated/results.bin"
    await _upload(storage, artifact, b"a" * 7)
    await _upload(storage, "filesets/workspace/shared/jobs/archived/results.bin", b"b" * 11)
    await _upload(storage, "cache/backend/example.bin", b"c" * 29)

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    monkeypatch.setattr(files_service, "metrics", SimpleNamespace(get_meter=provider.get_meter))
    monkeypatch.delenv("NHX_FILES_RETAINED_BYTES_MODE", raising=False)
    monkeypatch.delenv("NHX_FILES_RETAINED_BYTES_REFRESH_SECONDS", raising=False)
    files_settings: dict[str, object] = {"default_storage_config": storage_config.model_dump()}
    if mode is not None:
        files_settings["retained_bytes_mode"] = mode
    if refresh_seconds is not None:
        files_settings["retained_bytes_refresh_seconds"] = refresh_seconds
    config = Configuration.global_settings_to_service_config({"files": files_settings}, FilesConfig)
    service = files_service.FilesService().with_config(config)
    scans = 0
    job_lookups = 0
    iter_files = LocalStorageImpl.iter_files

    async def count_listing(backend: LocalStorageImpl, path: str | None = None) -> AsyncIterator[FileInfo]:
        nonlocal scans
        scans += 1
        async for file in iter_files(backend, path):
            yield file

    async def load_jobs(_entities: object, _storage: LocalStorageConfig) -> JobArtifactInventory:
        nonlocal job_lookups
        job_lookups += 1
        return JobArtifactInventory({("workspace", "dedicated"): ("workspace", "job-1")}, {})

    next_scan = asyncio.Semaphore(0)
    delays: asyncio.Queue[float] = asyncio.Queue()

    async def wait_for_next_scan(delay: float) -> None:
        delays.put_nowait(delay)
        await next_scan.acquire()

    monkeypatch.setattr(LocalStorageImpl, "iter_files", count_listing)
    monkeypatch.setattr(files_service, "build_job_artifact_inventory", load_jobs)
    monkeypatch.setattr(service.dependency_provider, "get_service_entity_client", lambda _name: object())
    monkeypatch.setattr(retained_bytes, "asyncio", SimpleNamespace(sleep=wait_for_next_scan))
    exporter, (logger_provider,) = job_log_exporter
    try:
        await service.on_startup()
        if mode is None:
            await asyncio.sleep(0)
            assert scans == 0
            assert observations(reader) == {}
        else:
            expected_delay = refresh_seconds if refresh_seconds is not None else 60
            assert await asyncio.wait_for(delays.get(), 5) == expected_delay
            assert observations(reader)[RETAINED] == 18
            await _upload(storage, artifact, b"d" * 5)
            assert observations(reader)[RETAINED] == 18
            next_scan.release()
            assert await asyncio.wait_for(delays.get(), 5) == expected_delay
            assert scans == 2
            assert observations(reader)[RETAINED] == 16
        assert await asyncio.to_thread(logger_provider.force_flush)
        events = [
            record.log_record
            for record in exporter.get_finished_logs()
            if record.log_record.event_name == JOB_SNAPSHOT_EVENT
        ]
        if mode == "per-job":
            assert job_lookups == 1
            (event,) = events
            assert isinstance(event.body, str)
            assert json.loads(event.body)["retained_bytes"] == 7
        else:
            assert job_lookups == 0
            assert events == []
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

    reporter = JobRetainedBytesReporter(load_jobs)
    snapshot = RetainedBytesInventory(storage, meter=meter_provider.get_meter(__name__), job_reporter=reporter)
    artifact = "workspace/job-output/result.bin"

    iter_files = storage.iter_files

    async def slow_listing(path: str | None = None) -> AsyncIterator[FileInfo]:
        nonlocal now
        async for file in iter_files(path):
            yield file
        now += 40

    async def failed_listing() -> AsyncIterator[FileInfo]:
        yield FileInfo(path=artifact, size=200)
        raise OSError("Storage temporarily unavailable")

    try:
        await _upload(storage, artifact, b"x" * 4)
        await _upload(storage, "workspace/unrelated/result.bin", b"y" * 8)
        with monkeypatch.context() as patch:
            patch.setattr(storage, "iter_files", slow_listing)
            await snapshot.refresh()
        assert observations(reader)[RETAINED] == 12

        now += 299
        await _upload(storage, artifact, b"x" * 2)
        await snapshot.refresh()
        assert observations(reader)[RETAINED] == 10
        assert await asyncio.to_thread(logger_provider.force_flush)
        assert len(exporter.get_finished_logs()) == 1

        now += 1
        previous = observations(reader)
        with monkeypatch.context() as patch:
            patch.setattr(storage, "iter_files", failed_listing)
            await snapshot.refresh()
        assert observations(reader) == previous
        assert await asyncio.to_thread(logger_provider.force_flush)
        assert sum(log.log_record.event_name == JOB_SNAPSHOT_EVENT for log in exporter.get_finished_logs()) == 1

        # The first successful scan after the failure emits the due Job snapshot.
        now += 60
        await snapshot.refresh()
        assert await asyncio.to_thread(logger_provider.force_flush)
        assert sum(log.log_record.event_name == JOB_SNAPSHOT_EVENT for log in exporter.get_finished_logs()) == 2

        now += 300
        metadata_available = False
        await storage.delete(artifact)
        await snapshot.refresh()
        assert observations(reader)[RETAINED] == 8
        assert await asyncio.to_thread(logger_provider.force_flush)
        assert sum(log.log_record.event_name == JOB_SNAPSHOT_EVENT for log in exporter.get_finished_logs()) == 2

        now += 299
        metadata_available = True
        await snapshot.refresh()
        assert await asyncio.to_thread(logger_provider.force_flush)
        assert sum(log.log_record.event_name == JOB_SNAPSHOT_EVENT for log in exporter.get_finished_logs()) == 2

        now += 1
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


@pytest.mark.parametrize("verification_unavailable", [False, True], ids=["replacement", "lookup-failure"])
@pytest.mark.asyncio
async def test_job_snapshot_skips_shared_bytes_when_ownership_changes_during_the_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    job_log_exporter: tuple[InMemoryLogRecordExporter, list[LoggerProvider]],
    verification_unavailable: bool,
) -> None:
    storage = LocalStorageImpl(LocalStorageConfig(path=str(tmp_path)))
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    exporter, (logger_provider,) = job_log_exporter
    shared_file = "workspace/shared/jobs/reused/result.bin"
    await _upload(storage, shared_file, b"x" * 5)
    await _upload(storage, "workspace/dedicated/result.bin", b"d" * 7)

    now = 100.0
    shared_owner = "retired"
    metadata_available = True
    monkeypatch.setattr(retained_bytes, "time", SimpleNamespace(monotonic=lambda: now, time_ns=time.time_ns))

    async def load_jobs() -> JobArtifactInventory:
        if not metadata_available:
            raise OSError("Entities temporarily unavailable")
        return JobArtifactInventory(
            {("workspace", "dedicated"): ("workspace", "dedicated")},
            {("workspace", "shared", "jobs/reused"): ("workspace", shared_owner)},
        )

    iter_files = storage.iter_files

    async def listing_with_replacement() -> AsyncIterator[FileInfo]:
        nonlocal shared_owner, metadata_available
        shared_owner = "replacement"
        metadata_available = not verification_unavailable
        await _upload(storage, shared_file, b"y" * 19)
        async for file in iter_files():
            yield file

    def exported_sizes() -> list[tuple[str, int]]:
        sizes = []
        for finished in exporter.get_finished_logs():
            record = finished.log_record
            if record.event_name == JOB_SNAPSHOT_EVENT:
                assert isinstance(record.body, str)
                body = json.loads(record.body)
                sizes.append((body["job_id"], body["retained_bytes"]))
        return sizes

    snapshot = RetainedBytesInventory(
        storage, meter=provider.get_meter(__name__), job_reporter=JobRetainedBytesReporter(load_jobs)
    )
    try:
        with monkeypatch.context() as patch:
            patch.setattr(storage, "iter_files", listing_with_replacement)
            await snapshot.refresh()
        assert observations(reader)[RETAINED] == 26
        assert await asyncio.to_thread(logger_provider.force_flush)
        assert exported_sizes() == [("dedicated", 7)]

        metadata_available = True
        now += 299
        await snapshot.refresh()
        assert await asyncio.to_thread(logger_provider.force_flush)
        assert exported_sizes() == [("dedicated", 7)]

        now += 1
        await snapshot.refresh()
        assert await asyncio.to_thread(logger_provider.force_flush)
        assert exported_sizes() == [("dedicated", 7), ("dedicated", 7), ("replacement", 19)]
    finally:
        provider.shutdown()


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
        storage, meter=provider.get_meter(__name__), job_reporter=JobRetainedBytesReporter(load_jobs)
    )
    try:
        await _upload(storage, "workspace/job-output/result.bin", b"data")
        await snapshot.refresh()
        assert observations(reader)[RETAINED] == 4
        assert not looked_up_jobs
        assert not exporter.get_finished_logs()
    finally:
        provider.shutdown()
