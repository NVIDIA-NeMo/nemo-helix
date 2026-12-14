# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Disposition metrics for submitted Intake records."""

from typing import Literal

from nhx.common.observability import create_counter
from opentelemetry import metrics

ingest_records = create_counter(
    meter=metrics.get_meter(__name__),
    subsystem="intake.ingest",
    name="records.total",
    description=(
        "Intake record attempts by disposition. One record is an OTLP span or an ATIF trajectory. "
        "Acceptance requires successful writes and does not measure uniqueness or queryability."
    ),
)


def record_ingest_records(
    *,
    format: Literal["otlp", "atif"],
    outcome: Literal["accepted", "rejected", "failed"],
    reason: Literal[
        "none",
        "span_validation",
        "evaluation_context",
        "trajectory_validation",
        "capacity",
        "worker_unavailable",
        "worker_failure",
        "storage_write",
    ],
    count: int = 1,
) -> None:
    if count:
        ingest_records.add(count, attributes={"format": format, "outcome": outcome, "reason": reason})
