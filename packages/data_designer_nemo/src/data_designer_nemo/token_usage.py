# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Data Designer token-usage aggregation for NeMo Helix jobs."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from threading import Lock

from data_designer.engine.models.usage_events import TokenUsageEvent, subscribe_token_usage
from nemo_helix_plugin.job_usage import JobUsageReporter


class _TokenUsageAccumulator:
    """Thread-safe totals for the Data Designer token-usage events seen while subscribed."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._input_tokens = 0
        self._output_tokens = 0
        self._event_count = 0

    def record(self, event: TokenUsageEvent) -> None:
        """Add one token-usage event to the running totals."""
        with self._lock:
            self._input_tokens += event.input_tokens
            self._output_tokens += event.output_tokens
            self._event_count += 1

    def report(self, reporter: JobUsageReporter) -> None:
        """Publish accumulated totals when at least one event was captured."""
        with self._lock:
            if self._event_count == 0:
                return
            input_tokens = self._input_tokens
            output_tokens = self._output_tokens
        reporter.report_totals(input_tokens=input_tokens, output_tokens=output_tokens)


@contextmanager
def capture_data_designer_token_usage(reporter: JobUsageReporter) -> Generator[None, None, None]:
    """Capture Data Designer model-token events and report them on exit.

    This token-usage subscription is process-wide, so every event
    emitted while this context is open is counted, whichever Data Designer run
    emitted it. Do not nest this context or run it beside
    another Data Designer workload in the same process.

    Events are not matched to a run id because as of DD 1.2.0 ``DataDesigner.create``
    replaces the ambient runtime correlation with its own run id, so an id set here
    never reaches the events. This MAY change in a future upstream release.
    """
    accumulator = _TokenUsageAccumulator()
    unsubscribe = subscribe_token_usage(accumulator.record)
    try:
        yield
    finally:
        unsubscribe()
        accumulator.report(reporter)


__all__ = ["capture_data_designer_token_usage"]
