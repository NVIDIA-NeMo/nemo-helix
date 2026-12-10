# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise Intake record dispositions through the real ingest routes."""

from collections.abc import Iterator
from concurrent.futures import Future
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nhx.common.entities.client import EntityNotFoundError
from nhx.common.service.dependencies import get_entity_client, service_instance_dependency
from nhx.intake.config import IntakeConfig
from nhx.intake.dependencies import get_denormalizer, get_intake_config
from nhx.intake.service import IntakeService
from nhx.intake.spans.api.dependencies import get_spans_service, require_workspace_access
from nhx.intake.spans.ingest import atif, metrics, otlp
from nhx.intake.spans.service import IntakeSpansService
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, Sum

INGEST_PATH = "/apis/intake/v2/workspaces/test-workspace/ingest"
OTLP_HEADERS = {"content-type": "application/x-protobuf"}
INGEST_METRIC_NAME = "nhx.intake.ingest.records.total"


class InlineExecutor:
    """Run the actual ATIF mapper without a subprocess or ClickHouse."""

    def submit(self, prepare, *args):
        future = Future()
        try:
            future.set_result(prepare(*args))
        except Exception as exc:
            future.set_exception(exc)
        return future


@dataclass
class IngestHarness:
    client: TestClient
    spans: Mock
    evaluator_results: Mock
    entity_client: Mock
    intake: SimpleNamespace


@pytest.fixture
def harness() -> Iterator[IngestHarness]:
    spans = Mock(save_spans=AsyncMock(), insert_span_rows=AsyncMock())
    evaluator_results = Mock(insert_evaluator_result_rows=AsyncMock())
    spans_service = IntakeSpansService(spans, Mock(), Mock(), evaluator_results, Mock())
    entity_client = Mock(get=AsyncMock())
    intake = SimpleNamespace(atif_ingest_pending=0, atif_ingest_executor=InlineExecutor())
    config = IntakeConfig(atif_ingest_max_pending=1)
    app = FastAPI()
    app.include_router(otlp.router, prefix="/apis/intake")
    app.include_router(atif.router, prefix="/apis/intake")
    app.dependency_overrides.update(
        {
            require_workspace_access: lambda: None,
            service_instance_dependency("intake", IntakeService): lambda: intake,
            get_intake_config: lambda: config,
            get_entity_client: lambda: entity_client,
            get_denormalizer: lambda: None,
            get_spans_service: lambda: spans_service,
        }
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        yield IngestHarness(client, spans, evaluator_results, entity_client, intake)


@pytest.fixture
def metric_reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    counter = provider.get_meter(metrics.__name__).create_counter(INGEST_METRIC_NAME)
    monkeypatch.setattr(metrics, "ingest_records", counter)
    try:
        yield reader
    finally:
        provider.shutdown()


def dispositions(reader: InMemoryMetricReader) -> dict[tuple[str, str, str], int | float]:
    data = reader.get_metrics_data()
    if data is None:
        return {}
    counts = {}
    for resource in data.resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name == INGEST_METRIC_NAME and isinstance(metric.data, Sum):
                    for point in metric.data.data_points:
                        attributes = point.attributes
                        assert attributes is not None and set(attributes) == {"format", "outcome", "reason"}
                        key = (str(attributes["format"]), str(attributes["outcome"]), str(attributes["reason"]))
                        counts[key] = point.value
    return counts


def otlp_batch(*, valid: int, missing_evaluation: int = 0, malformed: int = 0) -> bytes:
    request = ExportTraceServiceRequest()
    scope = request.resource_spans.add().scope_spans.add()
    for index in range(1, valid + missing_evaluation + malformed + 1):
        span = scope.spans.add(trace_id=b"\x11" * 16, span_id=index.to_bytes(8, "big"), name=f"span-{index}")
        if valid < index <= valid + missing_evaluation:
            span.attributes.add(key="nemo.evaluation.name").value.string_value = "missing-evaluation"
        if index > valid + missing_evaluation:
            span.span_id = bytes(8)
    return request.SerializeToString()


def atif_trajectory() -> dict:
    return {
        "schema_version": "ATIF-v1.6",
        "session_id": "test-session",
        "agent": {"name": "test-agent", "version": "1.0"},
        "steps": [
            {"step_id": 1, "source": "user", "message": "hello"},
            {"step_id": 2, "source": "agent", "message": "world"},
        ],
        "extra": {"verifier_result": {"rewards": {"reward": 0.5}}},
    }


def test_otlp_partial_200_counts_each_rejected_span(harness: IngestHarness, metric_reader: InMemoryMetricReader):
    harness.entity_client.get.side_effect = EntityNotFoundError("evaluation missing")
    response = harness.client.post(
        f"{INGEST_PATH}/otlp/v1/traces",
        content=otlp_batch(valid=1, missing_evaluation=2, malformed=1),
        headers=OTLP_HEADERS,
    )

    assert response.status_code == 200
    errors = response.json()["errors"]
    assert len(errors) == 2
    assert sum("missing-evaluation" in error for error in errors) == 1
    harness.entity_client.get.assert_awaited_once()
    harness.spans.save_spans.assert_awaited_once()
    assert [span.name for span in harness.spans.save_spans.await_args.args[0]] == ["span-1"]
    assert dispositions(metric_reader) == {
        ("otlp", "accepted", "none"): 1,
        ("otlp", "rejected", "span_validation"): 1,
        ("otlp", "rejected", "evaluation_context"): 2,
    }


def test_otlp_failed_write_reports_no_accepted_spans(harness: IngestHarness, metric_reader: InMemoryMetricReader):
    harness.spans.save_spans.side_effect = RuntimeError("write failed")
    response = harness.client.post(
        f"{INGEST_PATH}/otlp/v1/traces",
        content=otlp_batch(valid=2, malformed=1),
        headers=OTLP_HEADERS,
    )

    assert response.status_code == 500
    harness.spans.save_spans.assert_awaited_once()
    assert dispositions(metric_reader) == {
        ("otlp", "failed", "storage_write"): 2,
        ("otlp", "rejected", "span_validation"): 1,
    }


@pytest.mark.parametrize("write_fails", [False, True], ids=["complete", "evaluator-result-write-fails"])
def test_atif_counts_one_trajectory_only_after_both_writes(
    harness: IngestHarness, metric_reader: InMemoryMetricReader, write_fails: bool
):
    if write_fails:
        harness.evaluator_results.insert_evaluator_result_rows.side_effect = RuntimeError("write failed")

    response = harness.client.post(f"{INGEST_PATH}/atif", json=atif_trajectory())

    assert response.status_code == (500 if write_fails else 201)
    harness.spans.insert_span_rows.assert_awaited_once()
    assert len(harness.spans.insert_span_rows.await_args.args[0]) > 1
    harness.evaluator_results.insert_evaluator_result_rows.assert_awaited_once()
    assert harness.intake.atif_ingest_pending == 0
    expected = ("atif", "failed", "storage_write") if write_fails else ("atif", "accepted", "none")
    assert dispositions(metric_reader) == {expected: 1}


def test_atif_capacity_rejection_keeps_503_and_retry_after(harness: IngestHarness, metric_reader: InMemoryMetricReader):
    harness.intake.atif_ingest_pending = 1
    response = harness.client.post(f"{INGEST_PATH}/atif", json=atif_trajectory())

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    harness.spans.insert_span_rows.assert_not_called()
    assert dispositions(metric_reader) == {("atif", "rejected", "capacity"): 1}


def test_atif_rejects_missing_evaluation_before_writes(harness: IngestHarness, metric_reader: InMemoryMetricReader):
    harness.entity_client.get.side_effect = EntityNotFoundError("evaluation missing")
    body = {**atif_trajectory(), "evaluation_context": {"evaluation_name": "missing-evaluation"}}
    response = harness.client.post(f"{INGEST_PATH}/atif", json=body)

    assert response.status_code == 400
    harness.spans.insert_span_rows.assert_not_called()
    assert dispositions(metric_reader) == {("atif", "rejected", "evaluation_context"): 1}
