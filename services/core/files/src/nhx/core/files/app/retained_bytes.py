# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Periodic retained size inventory for platform-managed Files data."""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass

from nhx.common.observability.structured_logging import get_otel_event_logger
from nhx.core.files.app.backends.base import StorageImpl
from nhx.core.files.app.job_artifact_inventory import JobArtifactInventory
from opentelemetry._logs import SeverityNumber
from opentelemetry.metrics import CallbackOptions, Meter, Observation

logger = logging.getLogger(__name__)
_JOB_BYTES_EVENT = "nhx.files.job.retained_bytes"
_INVENTORY_INTERVAL_SECONDS = 60
_JOB_SNAPSHOT_INTERVAL_SECONDS = 300


@dataclass(frozen=True)
class _InventorySnapshot:
    size: int
    timestamp: float


class JobRetainedBytesReporter:
    """Emit periodic per-Job snapshots through the configured OTel log provider."""

    def __init__(self, load_inventory: Callable[[], Awaitable[JobArtifactInventory]]) -> None:
        self._load_inventory = load_inventory
        self._next_snapshot = 0.0

    async def prepare(self) -> JobArtifactInventory | None:
        now = time.monotonic()
        if now < self._next_snapshot or get_otel_event_logger(__name__) is None:
            return None
        try:
            return await self._load_inventory()
        except Exception as error:
            self._next_snapshot = now + _JOB_SNAPSHOT_INTERVAL_SECONDS
            logger.warning("Files Job inventory lookup failed", extra={"error_type": type(error).__name__})
            return None

    async def publish(self, inventory: JobArtifactInventory, timestamp: int) -> None:
        if inventory.has_shared_scopes:
            # Shared prefixes are keyed by Job name. Verify that no replacement
            # took ownership while the storage listing was in progress.
            current = None
            try:
                current = await self._load_inventory()
            except Exception as error:
                self._next_snapshot = time.monotonic() + _JOB_SNAPSHOT_INTERVAL_SECONDS
                logger.warning("Files Job inventory verification failed", extra={"error_type": type(error).__name__})
            inventory.discard_unverified_shared_samples(current)

        otel_logger = get_otel_event_logger(__name__)
        if otel_logger is None:
            return
        for sample in inventory.samples():
            otel_logger.emit(
                timestamp=timestamp,
                severity_number=SeverityNumber.INFO,
                severity_text="INFO",
                event_name=_JOB_BYTES_EVENT,
                body=json.dumps(
                    {
                        "event": _JOB_BYTES_EVENT,
                        "workspace": sample.workspace,
                        "job_id": sample.job_id,
                        "retained_bytes": sample.retained_bytes,
                        "snapshot_timestamp_unix_nano": timestamp,
                    },
                    separators=(",", ":"),
                ),
            )
        # Measure the interval from publication to account for time spent scanning storage.
        self._next_snapshot = time.monotonic() + _JOB_SNAPSHOT_INTERVAL_SECONDS


class RetainedBytesInventory:
    def __init__(
        self, storage: StorageImpl, *, meter: Meter, job_reporter: JobRetainedBytesReporter | None = None
    ) -> None:
        self._storage = storage
        self._job_reporter = job_reporter
        self._attributes = {"storage_backend": str(storage.config.type)}
        self._snapshot: _InventorySnapshot | None = None
        meter.create_observable_gauge(
            "nhx.files.retained",
            callbacks=[self._observe_size],
            unit="By",
            description="Logical bytes visible in the platform-managed Files namespace at the last successful inventory",
        )
        meter.create_observable_gauge(
            "nhx.files.retained.snapshot_timestamp",
            callbacks=[self._observe_timestamp],
            unit="s",
            description="Unix timestamp of the last successful platform-managed Files inventory",
        )

    def _observe_size(self, options: CallbackOptions) -> Iterator[Observation]:
        if (snapshot := self._snapshot) is not None:
            yield Observation(snapshot.size, self._attributes)

    def _observe_timestamp(self, options: CallbackOptions) -> Iterator[Observation]:
        if (snapshot := self._snapshot) is not None:
            yield Observation(snapshot.timestamp, self._attributes)

    async def refresh(self) -> None:
        reporter = self._job_reporter
        jobs = await reporter.prepare() if reporter is not None else None
        size = 0
        try:
            async for file in self._storage.iter_files():
                size += file.size
                if jobs is not None:
                    jobs.add_file(file)
        except Exception as error:
            logger.warning(
                "Files retained-byte inventory refresh failed",
                extra={"error_type": type(error).__name__},
            )
            return
        # Publish a complete snapshot at once. A failed refresh preserves its previous timestamp.
        timestamp = time.time_ns()
        self._snapshot = _InventorySnapshot(size, timestamp / 1_000_000_000)
        if reporter is not None and jobs is not None:
            await reporter.publish(jobs, timestamp)

    async def run(self) -> None:
        while True:
            await self.refresh()
            await asyncio.sleep(_INVENTORY_INTERVAL_SECONDS)
