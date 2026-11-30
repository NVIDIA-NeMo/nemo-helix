# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Periodic retained size inventory for platform-managed Files data."""

import asyncio
import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass

from nhx.core.files.app.backends.base import StorageImpl
from opentelemetry.metrics import CallbackOptions, Meter, Observation

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _InventorySnapshot:
    size: int
    timestamp: float


class RetainedBytesInventory:
    def __init__(self, storage: StorageImpl, *, meter: Meter) -> None:
        self._storage = storage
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
        size = 0
        try:
            async for file in self._storage.iter_files():
                size += file.size
        except Exception as error:
            logger.warning(
                "Files retained-byte inventory refresh failed",
                extra={"error_type": type(error).__name__},
            )
            return
        # Publish a complete snapshot at once. A failed refresh preserves its previous timestamp.
        self._snapshot = _InventorySnapshot(size, time.time())

    async def run(self, interval: float) -> None:
        while True:
            await self.refresh()
            await asyncio.sleep(interval)
