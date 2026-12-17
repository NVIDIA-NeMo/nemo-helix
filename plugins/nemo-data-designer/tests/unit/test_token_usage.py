# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for Data Designer job token-usage aggregation."""

from __future__ import annotations

import pytest
from data_designer.engine.models.usage_events import TokenUsageEvent, emit_token_usage_event
from data_designer.engine.observability import RuntimeCorrelation, runtime_correlation_provider
from data_designer.integrations.opentelemetry import OpenTelemetryRuntime
from data_designer_nemo.token_usage import capture_data_designer_token_usage
from nemo_helix_plugin.job_usage import LocalJobUsageReporter


def _event(*, input_tokens: int, output_tokens: int, correlation: RuntimeCorrelation | None = None) -> TokenUsageEvent:
    return TokenUsageEvent(
        model_alias="model",
        model_name="provider/model",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        correlation=correlation,
    )


def test_capture_data_designer_token_usage_reports_cumulative_totals() -> None:
    reporter = LocalJobUsageReporter()

    with capture_data_designer_token_usage(reporter):
        emit_token_usage_event(_event(input_tokens=10, output_tokens=4))
        emit_token_usage_event(_event(input_tokens=7, output_tokens=3))

    assert reporter.latest is not None
    assert reporter.latest.input_tokens == 17
    assert reporter.latest.output_tokens == 7


def test_capture_data_designer_token_usage_counts_events_from_data_designer_create_run() -> None:
    """``DataDesigner.create`` wraps generation in ``observe_create``, which sets its own run id."""
    reporter = LocalJobUsageReporter()

    with capture_data_designer_token_usage(reporter):
        with OpenTelemetryRuntime().observe_create(None):
            correlation = runtime_correlation_provider.current()
            assert correlation is not None
            emit_token_usage_event(_event(input_tokens=22, output_tokens=48, correlation=correlation))
            emit_token_usage_event(_event(input_tokens=23, output_tokens=38, correlation=correlation))

    assert reporter.latest is not None
    assert reporter.latest.input_tokens == 45
    assert reporter.latest.output_tokens == 86


def test_capture_data_designer_token_usage_leaves_no_report_without_events() -> None:
    reporter = LocalJobUsageReporter()

    with capture_data_designer_token_usage(reporter):
        pass

    assert reporter.latest is None


def test_capture_data_designer_token_usage_ignores_events_outside_the_context() -> None:
    reporter = LocalJobUsageReporter()
    emit_token_usage_event(_event(input_tokens=100, output_tokens=100))

    with capture_data_designer_token_usage(reporter):
        emit_token_usage_event(_event(input_tokens=2, output_tokens=1))

    emit_token_usage_event(_event(input_tokens=100, output_tokens=100))

    assert reporter.latest is not None
    assert reporter.latest.input_tokens == 2
    assert reporter.latest.output_tokens == 1


def test_capture_data_designer_token_usage_reports_before_propagating_failure() -> None:
    reporter = LocalJobUsageReporter()

    with pytest.raises(RuntimeError, match="generation failed"):
        with capture_data_designer_token_usage(reporter):
            emit_token_usage_event(_event(input_tokens=5, output_tokens=2))
            raise RuntimeError("generation failed")

    assert reporter.latest is not None
    assert reporter.latest.input_tokens == 5
    assert reporter.latest.output_tokens == 2
