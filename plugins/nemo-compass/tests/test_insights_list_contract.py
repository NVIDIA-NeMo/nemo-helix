# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_compass_plugin.entities import Insight
from nemo_compass_plugin.evidence import TraceEvidence
from nemo_compass_plugin.service import _MAX_CONCURRENT_COUNT_REQUESTS, CompassService, _count_experiments_by_insight
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NemoHTTPError
from nemo_helix_plugin.dependencies import get_nemo_client
from nemo_helix_plugin.entity_client import NemoPaginationInfo, get_entity_client
from nhx.intake.spans.api.dependencies import get_spans_service


def _insight(name: str, entity_id: str) -> Insight:
    insight = Insight(
        name=name,
        workspace="default",
        title=f"Title for {name}",
        agent="test-agent",
        description=f"Description for {name}",
    )
    insight._id = entity_id
    return insight


def _app(entity_client: AsyncMock, spans_service: AsyncMock) -> FastAPI:
    app = FastAPI()
    for spec in CompassService().get_routers():
        app.include_router(spec.router, prefix=spec.prefix)
    app.dependency_overrides[get_entity_client] = lambda: entity_client
    app.dependency_overrides[get_nemo_client] = lambda: None  # unrelated writes must not call Intake
    app.dependency_overrides[get_spans_service] = lambda: spans_service
    return app


def test_service_exposes_no_run_or_job_routes() -> None:
    # Compass runs are agents.execute jobs on the compass.analyst agent.
    paths = _app(AsyncMock(), AsyncMock()).openapi()["paths"]
    assert not any({"analysis-runs", "jobs"} & set(path.split("/")) for path in paths)


def test_api_returns_converted_evidence_and_persists_span_updates() -> None:
    entity_client = AsyncMock()
    insight = Insight.model_validate(
        {
            "name": "stable-name",
            "workspace": "default",
            "title": "Original title",
            "description": "Original description",
            "agent": "test-agent",
            "status": "resolved",  # A legacy resolution need not have a note or a resolving evaluation.
            "trace_refs": ["trace-a"],
            "trace_links": {"trace-a": "https://provider/trace-a"},
        }
    )
    insight._id = "insight-a"
    entity_client.find_one.return_value = insight
    entity_client.update.side_effect = lambda item: item
    client = TestClient(_app(entity_client, AsyncMock()))
    response = client.get("/v2/workspaces/default/insights/insight-a")
    assert response.status_code == 200
    for key in ("resolved_by_evaluation", "resolved_by_evaluation_id", "resolution_note"):
        assert response.json()[key] is None
    assert "trace_refs" not in response.json()
    assert response.json()["evidence"][0]["url"] == "https://provider/trace-a"
    response = client.patch(
        "/v2/workspaces/default/insights/insight-a",
        json={
            "evidence": [{"trace_id": "trace-a", "spans": [{"span_id": "child"}]}],
            "updated_date": "2026-10-07T12:00:00Z",
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["evidence"][0]["spans"][0]["span_id"] == "child"
    assert data["updated_date"] == "2026-10-07T12:00:00Z"
    assert (data["id"], data["name"], data["title"], data["description"]) == (
        "insight-a",
        "stable-name",
        "Original title",
        "Original description",
    )


@pytest.mark.parametrize("severity,confidence", [(None, None), ("high", "med")])
def test_api_preserves_optional_ratings_through_create_and_evidence_update(severity, confidence):
    entity_client = AsyncMock()
    entity_client.create.side_effect = lambda item: item
    entity_client.update.side_effect = lambda item: item
    client = TestClient(_app(entity_client, AsyncMock()))
    response = client.post(
        "/v2/workspaces/default/insights",
        json={
            "title": "Issue",
            "description": "Details",
            "agent": "test-agent",
            "severity": severity,
            "confidence": confidence,
        },
    )
    assert response.status_code == 201
    assert response.json()["severity"] == severity
    assert response.json()["confidence"] == confidence
    entity_client.find_one.return_value = entity_client.create.await_args.args[0]
    response = client.patch("/v2/workspaces/default/insights/insight-a", json={"evidence": [{"trace_id": "a"}]})
    assert response.status_code == 200
    assert response.json()["severity"] == severity
    assert response.json()["confidence"] == confidence
    response = client.patch("/v2/workspaces/default/insights/insight-a", json={"severity": None})
    assert response.status_code == 200
    assert response.json()["severity"] is None


@pytest.mark.parametrize(
    "upstream_status, status, detail",
    [
        (403, 403, "You cannot read the resolving evaluation."),
        (404, 404, "Resolving evaluation not found in this workspace."),
        (401, 502, "Intake could not read the resolving evaluation."),
        (429, 502, "Intake could not read the resolving evaluation."),
        (500, 502, "Intake could not read the resolving evaluation."),
        (200, 502, "Intake returned an invalid evaluation response."),
        (None, 503, "Intake is unavailable."),
    ],
)
def test_unreadable_or_missing_evaluation_does_not_resolve(upstream_status, status, detail, caplog):
    entities = AsyncMock()
    entities.find_one.return_value = _insight("problem", "insight-a")
    app = _app(entities, AsyncMock())

    def intake(request: httpx.Request):
        assert request.url.path == "/apis/intake/v2/workspaces/default/evaluations/other"
        assert request.headers["Authorization"] == "Bearer caller"
        if upstream_status is None:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(upstream_status, json={})

    app.dependency_overrides[get_nemo_client] = lambda: AsyncNemoClient(
        base_url="https://test",
        default_headers={"Authorization": "Bearer caller"},
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(intake)),
    )
    client = TestClient(app)
    response = client.patch(
        "/v2/workspaces/default/insights/insight-a", json={"status": "resolved", "resolved_by_evaluation": "other"}
    )
    assert response.status_code == status
    assert response.json()["detail"] == detail
    entities.update.assert_not_awaited()
    if status >= 500:
        assert any("resolution evidence" in record.message for record in caplog.records)


def _intake_client(handler) -> AsyncNemoClient:
    return AsyncNemoClient(
        base_url="https://test",
        default_headers={"Authorization": "Bearer caller"},
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _insight_id_filter(request: httpx.Request) -> str:
    return json.loads(request.url.params["filter"])["insight_id"]


def _experiments_page(total_results: int) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "data": [],
            "pagination": {
                "page": 1,
                "page_size": 1,
                "current_page_size": 0,
                "total_pages": total_results,
                "total_results": total_results,
            },
        },
    )


def _insights_page(insights: list[Insight]) -> SimpleNamespace:
    return SimpleNamespace(
        data=insights,
        pagination=NemoPaginationInfo(
            page=1,
            page_size=20,
            current_page_size=len(insights),
            total_pages=1,
            total_results=len(insights),
        ),
    )


def test_list_insights_enriches_the_page_with_counts_and_last_seen_at() -> None:
    entity_client = AsyncMock()
    spans_service = AsyncMock()
    insights = [
        _insight("first", "insight-a"),
        _insight("second", "insight-b"),
        _insight("third", "insight-c"),
    ]
    insights[0].evidence = [TraceEvidence(trace_id=ref) for ref in ["trace-old", "trace-new"]]
    insights[1].evidence = [TraceEvidence(trace_id="trace-missing")]
    entity_client.list.return_value = _insights_page(insights)
    latest = datetime(2026, 1, 2, tzinfo=timezone.utc)
    spans_service.latest_trace_started_at_by_group.return_value = {"insight-a": latest}
    requests: list[httpx.Request] = []

    def intake(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == "/apis/intake/v2/workspaces/default/experiments"
        assert request.headers["Authorization"] == "Bearer caller"
        assert request.url.params["page_size"] == "1"
        # Only the total is read, so Intake must not read every evaluation to fill in evaluation_count.
        assert request.url.params["include_evaluation_count"] == "false"
        return _experiments_page({"insight-a": 3}.get(_insight_id_filter(request), 0))

    app = _app(entity_client, spans_service)
    app.dependency_overrides[get_nemo_client] = lambda: _intake_client(intake)

    response = TestClient(app).get("/v2/workspaces/default/insights")

    assert response.status_code == 200
    assert [(item["id"], item["experiment_count"], item["last_seen_at"]) for item in response.json()["data"]] == [
        ("insight-a", 3, "2026-01-02T00:00:00Z"),
        ("insight-b", 0, None),
        ("insight-c", 0, None),
    ]
    # The pre-rename field name stays in the response, mirroring experiment_count, for older clients.
    assert [(item["id"], item["experiment_group_count"]) for item in response.json()["data"]] == [
        ("insight-a", 3),
        ("insight-b", 0),
        ("insight-c", 0),
    ]
    # Intake's insight_id filter is exact-match, so each insight on the page gets its own request.
    assert sorted(_insight_id_filter(request) for request in requests) == [
        "insight-a",
        "insight-b",
        "insight-c",
    ]
    spans_service.latest_trace_started_at_by_group.assert_awaited_once_with(
        workspace="default",
        trace_refs_by_group={
            "insight-a": ["trace-old", "trace-new"],
            "insight-b": ["trace-missing"],
            "insight-c": [],
        },
    )


def test_list_insights_can_skip_the_experiment_counts() -> None:
    entity_client = AsyncMock()
    entity_client.list.return_value = _insights_page([_insight("first", "insight-a")])
    spans_service = AsyncMock()
    latest = datetime(2026, 1, 2, tzinfo=timezone.utc)
    spans_service.latest_trace_started_at_by_group.return_value = {"insight-a": latest}

    requests: list[httpx.Request] = []

    def intake(request: httpx.Request) -> httpx.Response:
        # Record instead of raising: the route logs and swallows count failures, so an assertion error here
        # would be hidden and the test would pass even if the flag were ignored.
        requests.append(request)
        return _experiments_page(0)

    app = _app(entity_client, spans_service)
    app.dependency_overrides[get_nemo_client] = lambda: _intake_client(intake)

    response = TestClient(app).get("/v2/workspaces/default/insights", params={"include_experiment_count": "false"})

    assert response.status_code == 200
    [item] = response.json()["data"]
    assert item["experiment_count"] is None
    assert item["experiment_group_count"] is None
    assert item["last_seen_at"] == "2026-01-02T00:00:00Z"  # the rest of the enrichment still runs
    assert requests == []


@pytest.mark.parametrize(
    "upstream_status, expect_error_log",
    [
        # An Insights reader without Intake read access is an expected outcome, not an error.
        (403, False),
        (401, True),
        (500, True),
    ],
)
def test_list_insights_leaves_counts_unset_when_intake_cannot_count(upstream_status, expect_error_log, caplog) -> None:
    caplog.set_level(logging.INFO)
    entity_client = AsyncMock()
    entity_client.list.return_value = _insights_page([_insight("first", "insight-a"), _insight("second", "insight-b")])
    spans_service = AsyncMock()
    spans_service.latest_trace_started_at_by_group.return_value = {}

    def intake(request: httpx.Request) -> httpx.Response:
        if _insight_id_filter(request) == "insight-b":
            return httpx.Response(upstream_status, json={})
        return _experiments_page(2)

    app = _app(entity_client, spans_service)
    app.dependency_overrides[get_nemo_client] = lambda: _intake_client(intake)

    response = TestClient(app).get("/v2/workspaces/default/insights")

    # The page still succeeds, with all counts or none: a partial set would read as zero for the insights
    # that failed.
    assert response.status_code == 200
    assert [item["experiment_count"] for item in response.json()["data"]] == [None, None]
    assert [item["experiment_group_count"] for item in response.json()["data"]] == [None, None]
    failed = [record for record in caplog.records if "Failed to count experiments" in record.message]
    assert bool(failed) is expect_error_log
    # A 403 is the expected no-entitlement outcome and is logged as such, not as an error.
    no_access = [record for record in caplog.records if "Caller cannot read Intake experiments" in record.message]
    assert bool(no_access) is (upstream_status == 403)


def test_counting_bounds_the_in_flight_requests() -> None:
    in_flight = peak = 0

    async def intake(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return _experiments_page(1)

    insight_ids = [f"insight-{index}" for index in range(_MAX_CONCURRENT_COUNT_REQUESTS * 4)]
    counts = asyncio.run(
        _count_experiments_by_insight(_intake_client(intake), workspace="default", insight_ids=insight_ids)
    )

    assert counts == dict.fromkeys(insight_ids, 1)
    assert peak == _MAX_CONCURRENT_COUNT_REQUESTS


def test_counting_stops_issuing_requests_after_the_first_failure() -> None:
    started: list[str] = []

    async def intake(request: httpx.Request) -> httpx.Response:
        started.append(_insight_id_filter(request))
        if len(started) == 1:
            return httpx.Response(403, json={})
        await asyncio.sleep(0.01)
        return _experiments_page(1)

    insight_ids = [f"insight-{index}" for index in range(_MAX_CONCURRENT_COUNT_REQUESTS * 4)]
    with pytest.raises(NemoHTTPError) as excinfo:
        asyncio.run(_count_experiments_by_insight(_intake_client(intake), workspace="default", insight_ids=insight_ids))

    assert excinfo.value.status_code == 403
    # Cancellation is best-effort (a request queued behind the failed one can slip in before it lands), but
    # the queue must be dropped rather than run to completion.
    assert len(started) <= _MAX_CONCURRENT_COUNT_REQUESTS + 2
    assert len(started) < len(insight_ids)


def test_normalized_openapi_preserves_nullable_insight_fields():
    from jsonschema import Draft202012Validator

    from script.generate_openapi_spec import apply_standard_schema_fixes

    spec = apply_standard_schema_fixes(_app(AsyncMock(), AsyncMock()).openapi())
    for name in ("Insight", "InsightListItem", "CreateInsightRequest", "UpdateInsightRequest"):
        for field in ("severity", "confidence"):
            validator = Draft202012Validator(spec["components"]["schemas"][name]["properties"][field])
            for value in (None, "low", "med", "high"):
                validator.validate(value)
            assert not validator.is_valid("critical")
        props = spec["components"]["schemas"][name]["properties"]
        for field in ("resolved_by_evaluation", "resolution_note"):
            assert props[field]["type"] == ["string", "null"]
        if name in ("Insight", "InsightListItem"):
            assert props["resolved_by_evaluation_id"]["type"] == ["string", "null"]
        else:
            assert "resolved_by_evaluation_id" not in props
        date_schema = spec["components"]["schemas"][name]["properties"]["updated_date"]
        assert date_schema["format"] == "date-time"
        validator = Draft202012Validator(date_schema)
        validator.validate(None)
        validator.validate("2026-10-14T12:00:00Z")
        assert not validator.is_valid(123)
    for name in ("SpanEvidence", "TraceEvidence"):
        validator = Draft202012Validator(spec["components"]["schemas"][name]["properties"]["url"])
        validator.validate(None)
        validator.validate("https://provider.example/evidence")
        assert not validator.is_valid(123)
