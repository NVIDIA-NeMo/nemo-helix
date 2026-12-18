# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""OpenTelemetry histogram for SQL statement duration in the Entity Store."""

from opentelemetry import metrics


def create_operation_duration_histogram(meter: metrics.Meter) -> metrics.Histogram:
    """Create the histogram used to time SQL cursor executions."""
    return meter.create_histogram(
        "db.client.operation.duration",
        unit="s",
        description="Duration of database client operations",
        explicit_bucket_boundaries_advisory=(0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1, 5, 10),
    )
