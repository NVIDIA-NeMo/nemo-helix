# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for periodic insights analysis plumbing."""

import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Generic, TypeVar
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import httpx
import pytest
import yaml
from nemo_compass_plugin.analysis.backend import (
    InsightsFileStore,
    LocalCompassBackend,
    RemoteCompassBackend,
    _merge_eval_filter,
    _merge_since_filter,
    make_backend,
)
from nemo_compass_plugin.analysis.result import CompassResult, InsightUpdate, NewInsight
from nemo_compass_plugin.config import (
    CompassConfig,
    CompassSchedulerConfig,
    Frequency,
    Weekday,
)
from nemo_compass_plugin.controller import CompassAnalysisController, mint_compass_job_name
from nemo_compass_plugin.entities import (
    AnalysisConfig,
    AnalysisConfigStatus,
    AnalysisRunStatus,
    Insight,
    InsightRating,
    InsightStatus,
)
from nemo_compass_plugin.evidence import TraceEvidence
from nemo_compass_plugin.schedule import is_due, previous_scheduled
from nemo_helix_plugin.agents.types import CreateExecuteJobRequest
from nemo_helix_plugin.api.filter import (
    ComparisonOperation,
    FilterOperator,
    LogicalOperation,
    parse_json_filter,
)
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NemoHTTPError
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entity_client import NemoEntitiesClient, NemoEntityNotFoundError
from nemo_helix_plugin.intake.client import AsyncIntakeClient
from nemo_helix_plugin.intake.types import SpanFilterParam, SpanGroup, SpanGroupsPage
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from nemo_helix_plugin.jobs.spec import HelixJobSpec
from nemo_helix_plugin.jobs.types import HelixJobResponse, ListJobsQueryParams
from nemo_helix_plugin.schema import PaginationData
from pydantic import JsonValue, ValidationError

_BASE_URL = "https://example.com"
_T = TypeVar("_T")


def _async_platform() -> AsyncNemoClient:
    return AsyncNemoClient(base_url=_BASE_URL)


def _http_not_found_error() -> httpx.HTTPStatusError:
    request = httpx.Request("GET", _BASE_URL)
    response = httpx.Response(404, request=request)
    return httpx.HTTPStatusError("not found", request=request, response=response)


@dataclass
class _TypedResponse(Generic[_T]):
    body: _T

    def data(self) -> _T:
        return self.body


class _AsyncItems(Generic[_T]):
    def __init__(self, items: list[_T]) -> None:
        self._items = items

    async def items(self) -> AsyncIterator[_T]:
        for item in self._items:
            yield item


def test_merge_since_filter_adds_lower_bound() -> None:
    since = datetime(2026, 6, 4, 12, tzinfo=timezone.utc)

    result = _merge_since_filter({"agent_name": "research-agent"}, since=since)

    assert result == {
        "agent_name": "research-agent",
        "started_at": {"$gte": "2026-06-04T12:00:00+00:00"},
    }


def test_merge_since_filter_keeps_later_existing_lower_bound() -> None:
    since = datetime(2026, 6, 4, 12, tzinfo=timezone.utc)

    result = _merge_since_filter(
        {"started_at": {"$gte": "2026-06-04T13:00:00+00:00"}},
        since=since,
    )

    assert result == {"started_at": {"$gte": "2026-06-04T13:00:00+00:00"}}


def test_merge_since_filter_compares_equivalent_iso_representations() -> None:
    since = datetime(2026, 6, 4, 12, tzinfo=timezone.utc)
    current = "2026-06-04T07:00:00-05:00"

    result = _merge_since_filter({"started_at": {"$gte": current}}, since=since)

    assert result == {"started_at": {"$gte": current}}


def test_merge_since_filter_parses_as_gte_on_the_server() -> None:
    since = datetime(2026, 6, 4, 12, tzinfo=timezone.utc)

    merged = _merge_since_filter({"agent_name": "research-agent"}, since=since)
    operation = parse_json_filter(json.dumps(merged))

    assert isinstance(operation, LogicalOperation)
    started_at = next(
        op for op in operation.operations if isinstance(op, ComparisonOperation) and op.field == "started_at"
    )
    assert started_at.operator == FilterOperator.GTE


_STAMP = datetime(2026, 6, 4, 12, tzinfo=timezone.utc)


class _RecordingInsights:
    def __init__(self) -> None:
        self.rows: dict[str, Insight] = {}

    async def create(
        self,
        *,
        workspace: str,
        title: str,
        agent: str,
        description: str,
        status: InsightStatus | str = InsightStatus.OPEN,
        evidence: list | None = None,
        updated_date: datetime | None = None,
        severity: InsightRating | None = None,
        confidence: InsightRating | None = None,
    ) -> Insight:
        insight_id = f"insight-remote-{len(self.rows) + 1}"
        row = Insight(
            workspace=workspace,
            name=f"{insight_id}-slug",
            title=title,
            agent=agent,
            description=description,
            status=InsightStatus(status),
            evidence=list(evidence or []),
            updated_date=updated_date,
            severity=severity,
            confidence=confidence,
        )
        row._id = insight_id
        row._created_at = _STAMP
        row._updated_at = _STAMP
        row._db_version = 1
        self.rows[insight_id] = row
        return row

    async def get(self, *, workspace: str, insight_id: str) -> Insight:
        del workspace
        row = self.rows.get(insight_id)
        if row is None:
            raise _http_not_found_error()
        return row

    async def update(
        self,
        *,
        workspace: str,
        insight_id: str,
        agent: str | None = None,
        description: str | None = None,
        status: InsightStatus | str | None = None,
        evidence: list | None = None,
        updated_date: datetime | None = None,
    ) -> Insight:
        del workspace
        row = self.rows.get(insight_id)
        if row is None:
            raise _http_not_found_error()
        if agent is not None:
            row.agent = agent
        if description is not None:
            row.description = description
        if status is not None:
            row.status = InsightStatus(status)
        if evidence is not None:
            row.evidence = list(evidence)
        if updated_date is not None:
            row.updated_date = updated_date
        return row


@asynccontextmanager
async def _remote_backend_with_mirror(
    path: Path | None,
    monkeypatch: pytest.MonkeyPatch,
    *,
    insights: _RecordingInsights | None = None,
) -> AsyncGenerator[tuple[RemoteCompassBackend, _RecordingInsights], None]:
    async with _async_platform() as sdk:
        insights_resource = sdk.compass.insights
        recording = insights or _RecordingInsights()
        monkeypatch.setattr(insights_resource, "create", recording.create)
        monkeypatch.setattr(insights_resource, "get", recording.get)
        monkeypatch.setattr(insights_resource, "update", recording.update)
        mirror = InsightsFileStore(path) if path is not None else None
        yield RemoteCompassBackend(sdk, mirror=mirror), recording


@pytest.mark.asyncio
async def test_remote_persist_validates_updates_without_trace_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    result = CompassResult(
        summary="Nothing new.",
        updated_insights=[InsightUpdate(id="missing-insight")],
    )

    async with _remote_backend_with_mirror(None, monkeypatch) as (backend, _):
        report = await backend.persist_result(workspace="default", agent="research-agent", result=result)

    assert "- skipped (insight not found): missing-insight" in report
    assert "- updated: missing-insight" not in report


@pytest.mark.asyncio
async def test_remote_persist_mirrors_platform_records_to_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "insights.yaml"
    result = CompassResult(
        summary="Found one.",
        new_insights=[
            NewInsight(
                title="Retrieval drops context", description="Long inputs.", evidence=[TraceEvidence(trace_id="t1")]
            )
        ],
    )

    async with _remote_backend_with_mirror(path, monkeypatch) as (backend, _):
        report = await backend.persist_result(workspace="default", agent="research-agent", result=result)

    records = yaml.safe_load(path.read_text(encoding="utf-8"))["insights"]
    assert [r["id"] for r in records] == ["insight-remote-1"]
    assert [item["trace_id"] for item in records[0]["evidence"]] == ["t1"]
    assert records[0]["created_at"] == _STAMP.isoformat()
    assert f"- mirrored 1 insight(s) to {path}" in report


@pytest.mark.asyncio
async def test_mirror_updates_match_platform_ids_across_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "insights.yaml"
    async with _remote_backend_with_mirror(path, monkeypatch) as (backend, _):
        await backend.persist_result(
            workspace="default",
            agent="research-agent",
            result=CompassResult(
                summary="Found one.",
                new_insights=[
                    NewInsight(
                        title="Retrieval drops context",
                        description="Long inputs.",
                        evidence=[TraceEvidence(trace_id="t1")],
                    )
                ],
            ),
        )

        await backend.persist_result(
            workspace="default",
            agent="research-agent",
            result=CompassResult(
                summary="More evidence.",
                updated_insights=[InsightUpdate(id="insight-remote-1", evidence=[TraceEvidence(trace_id="t2")])],
            ),
        )

    records = yaml.safe_load(path.read_text(encoding="utf-8"))["insights"]
    assert len(records) == 1, "the second run must update the mirrored record, not append a second one"
    assert [item["trace_id"] for item in records[0]["evidence"]] == ["t1", "t2"]


@pytest.mark.asyncio
async def test_mirror_write_failure_warns_without_failing_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    result = CompassResult(
        summary="Found one.",
        new_insights=[NewInsight(title="Retrieval drops context", description="Long inputs.")],
    )

    async with _remote_backend_with_mirror(blocked / "insights.yaml", monkeypatch) as (backend, insights):
        report = await backend.persist_result(workspace="default", agent="research-agent", result=result)

    assert "- created: Retrieval drops context" in report
    assert "could not be written" in report
    assert list(insights.rows) == ["insight-remote-1"], "the platform write is the source of truth and must stand"


@pytest.mark.asyncio
async def test_make_backend_always_writes_to_the_platform(tmp_path: Path) -> None:
    """An output path adds a mirror; it never diverts writes off the platform."""
    async with _async_platform() as client:
        plain = make_backend(client=client, insights_output=None)
        mirrored = make_backend(client=client, insights_output=str(tmp_path / "insights.yaml"))

    assert isinstance(plain, RemoteCompassBackend) and plain.mirror is None
    assert isinstance(mirrored, RemoteCompassBackend)
    assert mirrored.mirror is not None and mirrored.mirror.path == tmp_path / "insights.yaml"


@pytest.mark.asyncio
async def test_local_only_is_evaluation_plumbing_and_requires_a_path(tmp_path: Path) -> None:
    """``local_only`` stays reachable for the evaluation, which no CLI flag sets."""
    async with _async_platform() as client:
        local = make_backend(
            client=client,
            insights_output=str(tmp_path / "insights.yaml"),
            local_only=True,
        )
        assert isinstance(local, LocalCompassBackend)

        with pytest.raises(ValueError, match="requires an insights output path"):
            make_backend(client=client, insights_output=None, local_only=True)


@pytest.mark.asyncio
async def test_local_backend_reads_and_writes_insights_file_with_explicit_utf8(tmp_path: Path) -> None:
    read_calls: list[dict[str, object]] = []
    write_calls: list[dict[str, object]] = []

    class _SpyPath(Path):
        def read_text(self, encoding: str | None = None, errors: str | None = None) -> str:
            read_calls.append({"encoding": encoding, "errors": errors})
            return super().read_text(encoding=encoding, errors=errors)

        def write_text(
            self,
            data: str,
            encoding: str | None = None,
            errors: str | None = None,
            newline: str | None = None,
        ) -> int:
            write_calls.append({"encoding": encoding, "errors": errors, "newline": newline})
            return super().write_text(data, encoding=encoding, errors=errors, newline=newline)

    async with _async_platform() as client:
        backend = LocalCompassBackend(client=client, path=_SpyPath(tmp_path / "insights.yaml"))
        backend.store.write_records([])
        backend.store.read_records()

    assert write_calls[-1].get("encoding") == "utf-8"
    assert read_calls[-1].get("encoding") == "utf-8"


@pytest.mark.asyncio
async def test_local_backend_write_preserves_other_top_level_keys(tmp_path: Path) -> None:
    path = tmp_path / "insights.yaml"
    path.write_text("metadata: retained\ninsights:\n- id: stale\n", encoding="utf-8")

    async with _async_platform() as client:
        backend = LocalCompassBackend(client=client, path=path)
        backend.store.write_records([{"id": "insight-1"}])

    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "metadata": "retained",
        "insights": [{"id": "insight-1"}],
    }


@pytest.mark.asyncio
async def test_local_backend_list_preserves_entity_metadata(tmp_path: Path) -> None:
    async with _async_platform() as client:
        backend = LocalCompassBackend(client=client, path=tmp_path / "insights.yaml")
        backend.store.write_records(
            [
                {
                    "id": "insight-local-1",
                    "workspace": "default",
                    "title": "Repeated failure",
                    "description": "The agent repeats the same failure.",
                    "agent": "research-agent",
                    "status": "open",
                    "trace_refs": ["trace-1"],
                    "created_at": _STAMP.isoformat(),
                    "updated_at": _STAMP.isoformat(),
                }
            ]
        )
        page = await backend.list_insights(
            workspace="default",
            page=1,
            page_size=10,
            agent=None,
            status=None,
        )

    assert page.data[0].id == "insight-local-1"
    assert page.data[0].created_at == _STAMP
    assert page.data[0].updated_at == _STAMP


@pytest.mark.asyncio
async def test_remote_backend_listing_skips_the_experiment_counts():
    # Deduping findings never reads the counts, and each costs an Intake request per insight.
    backend = RemoteCompassBackend(MagicMock())
    list_insights = AsyncMock(return_value=MagicMock(data=[]))
    backend.client.compass.insights.list_insights = list_insights

    await backend.list_insights(workspace="default", page=1, page_size=100, agent="research-agent", status=None)

    list_insights.assert_awaited_once()
    assert list_insights.await_args is not None
    assert list_insights.await_args.kwargs["include_experiment_count"] is False


@pytest.mark.asyncio
async def test_local_persistence_converts_legacy_evidence(tmp_path):
    backend = LocalCompassBackend(client=MagicMock(), path=tmp_path / "insights.yaml")
    backend.store.write_records(
        [dict(id="id", workspace="test", title="Issue", description="Details", agent="target", trace_refs=["a", "b"])]
    )
    date = datetime(2026, 10, 7, tzinfo=timezone.utc)
    await backend.persist_result(
        workspace="test",
        agent="target",
        result=CompassResult(
            summary="Updated",
            updated_insights=[InsightUpdate(id="id", evidence=[TraceEvidence(trace_id="c")], updated_date=date)],
        ),
    )
    record = backend.store.read_records()[0]
    assert [item["trace_id"] for item in record["evidence"]] == ["a", "b", "c"]
    assert record["title"] == "Issue"
    assert record["updated_date"] == date.isoformat()


@pytest.mark.asyncio
async def test_remote_persistence_merges_evidence_and_preserves_newer_date():
    date = datetime(2026, 10, 7, tzinfo=timezone.utc)
    backend = RemoteCompassBackend(MagicMock())
    backend._get = AsyncMock(
        return_value=Insight(
            workspace="test",
            title="Issue",
            description="Details",
            agent="target",
            evidence=[TraceEvidence(trace_id="a"), TraceEvidence(trace_id="b")],
            updated_date=date,
        )
    )
    backend.client.compass.insights.update = AsyncMock()
    await backend._add_evidence(
        workspace="test", agent="target", insight_id="id", evidence=[TraceEvidence(trace_id="c")]
    )
    assert backend.client.compass.insights.update.await_args is not None
    args = backend.client.compass.insights.update.await_args.kwargs
    assert args["updated_date"] == date
    assert [item.trace_id for item in args["evidence"]] == ["a", "b", "c"]


@pytest.mark.parametrize("severity,confidence", [(None, None), ("high", "med")])
@pytest.mark.asyncio
async def test_persistence_preserves_optional_ratings(tmp_path, severity, confidence):
    insight = NewInsight(
        title="Issue",
        description="Details",
        evidence=[TraceEvidence(trace_id="a"), TraceEvidence(trace_id="b")],
        severity=severity,
        confidence=confidence,
    )
    result = CompassResult(summary="Created", new_insights=[insight])
    local = LocalCompassBackend(client=MagicMock(), path=tmp_path / "insights.yaml")
    await local.persist_result(workspace="test", agent="target", result=result)
    record = local.store.read_records()[0]
    assert record["severity"] == severity
    assert record["confidence"] == confidence
    await local.persist_result(
        workspace="test",
        agent="target",
        result=CompassResult(
            summary="Updated", updated_insights=[InsightUpdate(id=record["id"], evidence=[TraceEvidence(trace_id="c")])]
        ),
    )
    record = local.store.read_records()[0]
    assert record["severity"] == severity
    assert record["confidence"] == confidence
    remote = RemoteCompassBackend(MagicMock())
    remote.client.compass.insights.create = AsyncMock(return_value=Insight.model_validate(record))
    await remote.persist_result(workspace="test", agent="target", result=result)
    call = remote.client.compass.insights.create.await_args
    assert call is not None
    kwargs = call.kwargs
    assert kwargs["severity"] == severity
    assert kwargs["confidence"] == confidence


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_day,incoming_day,expected_day",
    [(10, 9, 10), (9, 10, 10), (10, None, 10), (None, 10, 10), (None, None, None)],
)
async def test_local_evidence_update_keeps_latest_date(tmp_path, stored_day, incoming_day, expected_day):
    def date(day):
        return datetime(2026, 10, day, tzinfo=timezone.utc) if day else None

    backend = LocalCompassBackend(client=MagicMock(), path=tmp_path / "insights.yaml")
    record = Insight(
        workspace="test",
        title="Issue",
        description="Details",
        agent="target",
        name="issue",
        evidence=[TraceEvidence(trace_id="a")],
        updated_date=date(stored_day),
    ).model_dump(mode="json")
    record["id"] = "id"
    backend.store.write_records([record])
    await backend.persist_result(
        workspace="test",
        agent="target",
        result=CompassResult(
            summary="Updated",
            updated_insights=[
                InsightUpdate(id="id", evidence=[TraceEvidence(trace_id="b")], updated_date=date(incoming_day))
            ],
        ),
    )
    reread = Insight.model_validate(backend.store.read_records()[0])
    assert reread.updated_date == date(expected_day)
    assert [entry.trace_id for entry in reread.evidence] == ["a", "b"]


def test_merge_eval_filter_pins_evaluation_id() -> None:
    assert _merge_eval_filter({"agent_name": "a"}, evaluation_id="run-1") == {
        "agent_name": "a",
        "evaluation_id": "run-1",
    }


def test_merge_eval_filter_none_is_noop() -> None:
    assert _merge_eval_filter({"agent_name": "a"}, evaluation_id=None) == {"agent_name": "a"}
    assert _merge_eval_filter(None, evaluation_id=None) is None


def test_merge_eval_filter_overwrites_model_supplied_scope() -> None:
    assert _merge_eval_filter({"evaluation_id": "sneaky"}, evaluation_id="run-1") == {
        "evaluation_id": "run-1",
    }


@dataclass
class _SpanGroupsCall:
    workspace: str | None
    by: str
    filter: SpanFilterParam | dict[str, JsonValue] | None
    page: int | None
    page_size: int | None
    sort: str | None


class _SpanGroups:
    def __init__(self, *, data: list[SpanGroup], total: int) -> None:
        self.data = data
        self.total = total
        self.calls: list[_SpanGroupsCall] = []

    async def list(
        self,
        *,
        workspace: str | None = None,
        by: str,
        filter: SpanFilterParam | dict[str, JsonValue] | None,
        page: int | None,
        page_size: int | None,
        sort: str | None,
    ) -> SpanGroupsPage:
        self.calls.append(
            _SpanGroupsCall(
                workspace=workspace,
                by=by,
                filter=filter,
                page=page,
                page_size=page_size,
                sort=sort,
            )
        )
        current_page = page or 1
        size = page_size or len(self.data)
        return SpanGroupsPage(
            data=self.data,
            grouped_by=[by],
            pagination=PaginationData(
                page=current_page,
                page_size=size,
                current_page_size=len(self.data),
                total_pages=1,
                total_results=self.total,
            ),
        )


class _SpansWithGroups:
    def __init__(self, groups: _SpanGroups) -> None:
        self.groups = groups


class _IntakeWithGroups:
    def __init__(self, groups: _SpanGroups) -> None:
        self.spans = _SpansWithGroups(groups)


def _patch_intake_groups(monkeypatch: pytest.MonkeyPatch, groups: _SpanGroups) -> None:
    monkeypatch.setattr(AsyncIntakeClient, "from_client", classmethod(lambda cls, client: _IntakeWithGroups(groups)))


@pytest.mark.asyncio
async def test_count_agent_sessions_uses_server_side_session_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    since = datetime(2026, 6, 4, 12, tzinfo=timezone.utc)
    groups = _SpanGroups(data=[SpanGroup(group={"session_id": "session-1"}, span_count=3, started_at=_STAMP)], total=7)

    async with _async_platform() as client:
        _patch_intake_groups(monkeypatch, groups)
        backend = RemoteCompassBackend(client)
        count = await backend.count_agent_sessions(
            agent="research-agent",
            workspace="default",
            since=since,
        )

    assert count == 7
    assert groups.calls == [
        _SpanGroupsCall(
            workspace="default",
            by="session_id",
            filter={
                "agent_name": "research-agent",
                "started_at": {"$gte": "2026-06-04T12:00:00+00:00"},
            },
            page=1,
            page_size=1,
            sort="-span_count",
        )
    ]


@pytest.mark.asyncio
async def test_list_span_groups_fans_out_over_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    since = datetime(2026, 6, 4, 12, tzinfo=timezone.utc)
    groups = _SpanGroups(
        data=[
            SpanGroup(group={"session_id": "session-1"}, span_count=12, started_at=_STAMP),
            SpanGroup(group={"session_id": "session-2"}, span_count=5, started_at=_STAMP),
        ],
        total=37,
    )

    async with _async_platform() as client:
        _patch_intake_groups(monkeypatch, groups)
        backend = RemoteCompassBackend(client)
        result = await backend.list_span_groups(
            workspace="default",
            filter={"agent_name": "research-agent"},
            group_by="session_id",
            limit=100,
            since=since,
        )

    stamp = _STAMP.isoformat().replace("+00:00", "Z")
    assert result == {
        "groups": [
            {"group": {"session_id": "session-1"}, "span_count": 12, "started_at": stamp},
            {"group": {"session_id": "session-2"}, "span_count": 5, "started_at": stamp},
        ],
        "grouped_by": "session_id",
        "count": 2,
        "total": 37,
        "truncated": True,
    }
    assert groups.calls == [
        _SpanGroupsCall(
            workspace="default",
            by="session_id",
            filter={
                "agent_name": "research-agent",
                "started_at": {"$gte": "2026-06-04T12:00:00+00:00"},
            },
            page=1,
            page_size=100,
            sort="-span_count",
        )
    ]


@pytest.mark.asyncio
async def test_count_agent_sessions_pins_evaluation_id(monkeypatch: pytest.MonkeyPatch) -> None:
    groups = _SpanGroups(data=[SpanGroup(group={"session_id": "session-1"}, span_count=3, started_at=_STAMP)], total=7)

    async with _async_platform() as client:
        _patch_intake_groups(monkeypatch, groups)
        backend = RemoteCompassBackend(client)
        await backend.count_agent_sessions(
            agent="research-agent",
            workspace="default",
            evaluation_id="run-1",
        )

    assert groups.calls == [
        _SpanGroupsCall(
            workspace="default",
            by="session_id",
            filter={"agent_name": "research-agent", "evaluation_id": "run-1"},
            page=1,
            page_size=1,
            sort="-span_count",
        )
    ]


@pytest.mark.asyncio
async def test_list_span_groups_pins_evaluation_id(monkeypatch: pytest.MonkeyPatch) -> None:
    groups = _SpanGroups(
        data=[SpanGroup(group={"session_id": "session-1"}, span_count=3, started_at=_STAMP)],
        total=7,
    )

    async with _async_platform() as client:
        _patch_intake_groups(monkeypatch, groups)
        backend = RemoteCompassBackend(client)
        await backend.list_span_groups(
            workspace="default",
            filter={"agent_name": "research-agent"},
            group_by="session_id",
            limit=100,
            evaluation_id="run-1",
        )

    assert groups.calls[0].filter == {
        "agent_name": "research-agent",
        "evaluation_id": "run-1",
    }


_DENVER = ZoneInfo("America/Denver")


def test_previous_scheduled_daily_converts_local_hour_to_utc() -> None:
    # During MDT (UTC-6), 02:00 Denver local is 08:00 UTC.
    now = datetime(2026, 6, 10, 12, tzinfo=timezone.utc)

    scheduled = previous_scheduled(
        now,
        frequency=Frequency.DAILY,
        run_at_hour=2,
        run_on_weekday=int(Weekday.MONDAY),
        tz=_DENVER,
    )

    assert scheduled == datetime(2026, 6, 10, 8, tzinfo=timezone.utc)


def test_previous_scheduled_daily_rolls_back_when_hour_not_reached() -> None:
    # 03:00 UTC on 2026-06-10 is 21:00 Denver on 2026-06-09, before 02:00 local,
    # so the most recent 02:00-local run was the prior day.
    now = datetime(2026, 6, 10, 3, tzinfo=timezone.utc)

    scheduled = previous_scheduled(
        now,
        frequency=Frequency.DAILY,
        run_at_hour=2,
        run_on_weekday=int(Weekday.MONDAY),
        tz=_DENVER,
    )

    assert scheduled == datetime(2026, 6, 9, 8, tzinfo=timezone.utc)


def test_previous_scheduled_weekly_lands_on_configured_weekday() -> None:
    # 2026-06-10 is a Wednesday; the prior Monday 02:00 Denver is 2026-06-08.
    now = datetime(2026, 6, 10, 12, tzinfo=timezone.utc)

    scheduled = previous_scheduled(
        now,
        frequency=Frequency.WEEKLY,
        run_at_hour=2,
        run_on_weekday=int(Weekday.MONDAY),
        tz=_DENVER,
    )

    assert scheduled == datetime(2026, 6, 8, 8, tzinfo=timezone.utc)
    assert scheduled.astimezone(_DENVER).weekday() == int(Weekday.MONDAY)


def test_is_due_true_when_no_prior_run() -> None:
    now = datetime(2026, 6, 10, 12, tzinfo=timezone.utc)

    assert is_due(
        now,
        None,
        frequency=Frequency.DAILY,
        run_at_hour=2,
        run_on_weekday=int(Weekday.MONDAY),
        tz=_DENVER,
    )


def test_is_due_false_when_run_after_last_scheduled() -> None:
    now = datetime(2026, 6, 10, 12, tzinfo=timezone.utc)
    anchor = datetime(2026, 6, 10, 9, tzinfo=timezone.utc)  # after 08:00 UTC slot

    assert not is_due(
        now,
        anchor,
        frequency=Frequency.DAILY,
        run_at_hour=2,
        run_on_weekday=int(Weekday.MONDAY),
        tz=_DENVER,
    )


def test_is_due_true_when_run_before_last_scheduled() -> None:
    now = datetime(2026, 6, 10, 12, tzinfo=timezone.utc)
    anchor = datetime(2026, 6, 9, 9, tzinfo=timezone.utc)  # prior day's run

    assert is_due(
        now,
        anchor,
        frequency=Frequency.DAILY,
        run_at_hour=2,
        run_on_weekday=int(Weekday.MONDAY),
        tz=_DENVER,
    )


def test_is_due_treats_naive_anchor_as_utc() -> None:
    now = datetime(2026, 6, 10, 12, tzinfo=timezone.utc)
    anchor = datetime(2026, 6, 10, 9)  # naive, after the 08:00 UTC slot

    assert not is_due(
        now,
        anchor,
        frequency=Frequency.DAILY,
        run_at_hour=2,
        run_on_weekday=int(Weekday.MONDAY),
        tz=_DENVER,
    )


def test_weekly_not_due_until_configured_weekday() -> None:
    # Sunday 2026-06-07 12:00 UTC; the upcoming Monday slot has not passed, so
    # the most recent scheduled run is the previous Monday (2026-06-01).
    now = datetime(2026, 6, 7, 12, tzinfo=timezone.utc)
    anchor = datetime(2026, 6, 2, tzinfo=timezone.utc)  # after 2026-06-01 slot

    assert not is_due(
        now,
        anchor,
        frequency=Frequency.WEEKLY,
        run_at_hour=2,
        run_on_weekday=int(Weekday.MONDAY),
        tz=_DENVER,
    )


def test_config_accepts_weekday_name() -> None:
    config = CompassSchedulerConfig.model_validate({"run_on_weekday": "friday"})

    assert config.run_on_weekday is Weekday.FRIDAY


def test_config_rejects_unknown_timezone() -> None:
    with pytest.raises(ValidationError):
        CompassSchedulerConfig(timezone="Mars/Olympus_Mons")


class _RecordingJobs:
    def __init__(
        self,
        *,
        jobs: list[HelixJobResponse] | None = None,
    ) -> None:
        self.runs: list[CreateExecuteJobRequest] = []
        self.saved_statuses: list[AnalysisRunStatus] = []
        self.query_params: list[ListJobsQueryParams | None] = []
        self._listed_jobs = list(jobs or [])

    async def list_jobs(
        self,
        *,
        workspace: str | None = None,
        query_params: ListJobsQueryParams | None = None,
    ) -> _AsyncItems[HelixJobResponse]:
        del workspace
        self.query_params.append(query_params)
        return _AsyncItems(self._listed_jobs)


class _RunStatusLookup:
    def __init__(self, run_status: AnalysisRunStatus | None) -> None:
        self._run_status = run_status

    async def get(
        self,
        entity_type: type[AnalysisRunStatus],
        name: str,
        *,
        workspace: str | None = None,
        parent: str | None = None,
    ) -> AnalysisRunStatus:
        del entity_type, name, workspace, parent
        if self._run_status is None:
            raise NemoEntityNotFoundError("missing")
        return self._run_status


@asynccontextmanager
async def _controller(
    monkeypatch: pytest.MonkeyPatch,
    *,
    jobs: list[HelixJobResponse] | None = None,
    run_status: AnalysisRunStatus | None = None,
    compass_agent: str | None = "compass-analyst",
    create_error: Exception | None = None,
) -> AsyncGenerator[tuple[CompassAnalysisController, _RecordingJobs], None]:
    controller = CompassAnalysisController()
    controller._config = CompassConfig(
        analysis=CompassSchedulerConfig(
            frequency=Frequency.DAILY,
            run_at_hour=0,
        )
    )
    async with _async_platform() as client:
        jobs_client = AsyncJobsClient.from_client(client)
        recording_jobs = _RecordingJobs(jobs=jobs)
        entities = NemoEntitiesClient(AsyncEntitiesClient.from_client(client))
        monkeypatch.setattr(jobs_client, "list_jobs", recording_jobs.list_jobs)
        monkeypatch.setattr(entities, "get", _RunStatusLookup(run_status).get)
        controller._client = client
        controller._jobs = jobs_client
        controller._entities = entities

        async def compass_agent_name(workspace: str) -> str | None:
            del workspace
            return compass_agent

        async def create_execute_job(*, workspace: str, body: CreateExecuteJobRequest) -> None:
            del workspace
            recording_jobs.runs.append(body)
            if create_error is not None:
                raise create_error

        async def save_status(status: AnalysisRunStatus) -> AnalysisRunStatus:
            recording_jobs.saved_statuses.append(status.model_copy())
            return status

        monkeypatch.setattr(entities, "create", save_status)
        monkeypatch.setattr(entities, "update", save_status)
        monkeypatch.setattr(controller, "_compass_agent_name", compass_agent_name)
        monkeypatch.setattr(controller, "_create_execute_job", create_execute_job)
        yield controller, recording_jobs


def test_generated_job_name_fits_derived_fileset_name_limit() -> None:
    name = mint_compass_job_name()

    assert len(name) <= 63 - len("job-fileset-")
    assert len(f"job-fileset-{name}") <= 63


@pytest.mark.asyncio
async def test_controller_submits_due_job(monkeypatch: pytest.MonkeyPatch) -> None:
    config = AnalysisConfig(
        name="research-agent",
        workspace="default",
        agent="research-agent",
        default_model="default/gpt-5",
        fast_model="default/gpt-5-mini",
    )

    async with _controller(monkeypatch) as (controller, jobs):
        await controller._reconcile_config(config)

    [created] = jobs.runs
    # Compass's prepare() applies analysis.job_profile to every run, so the scheduler names none.
    assert created.profile is None
    assert created.spec == {
        "agent": "compass-analyst",
        "context": {
            "agent": "research-agent",
            "default_model": "default/gpt-5",
            "fast_model": "default/gpt-5-mini",
        },
        "post_run_action": {"kind": "compass.save-insights"},
    }
    assert jobs.saved_statuses[-1].last_submitted_job == created.name


@pytest.mark.asyncio
async def test_controller_reports_a_workspace_without_a_compass_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    config = AnalysisConfig(
        name="research-agent", workspace="default", agent="research-agent", default_model="default/gpt-5"
    )

    async with _controller(monkeypatch, compass_agent=None) as (controller, jobs):
        await controller._reconcile_config(config)

    assert jobs.runs == []
    [status] = jobs.saved_statuses
    assert status.status == AnalysisConfigStatus.ERROR
    assert "nemo agents create compass.analyst --workspace default" in status.last_error
    assert "--name <name>" in status.last_error


@pytest.mark.asyncio
async def test_controller_records_why_a_job_was_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    config = AnalysisConfig(
        name="research-agent", workspace="default", agent="research-agent", default_model="default/gpt-5"
    )
    rejected = NemoHTTPError(
        httpx.Response(422, json={"detail": "default_model 'default/gpt-5' is not a known Model Entity."})
    )

    async with _controller(monkeypatch, create_error=rejected) as (controller, jobs):
        await controller._reconcile_config(config)

    status = jobs.saved_statuses[-1]
    assert status.status == AnalysisConfigStatus.ERROR
    assert status.last_error == (
        "Analysis job was rejected: default_model 'default/gpt-5' is not a known Model Entity."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [500, 503, 409])
async def test_controller_keeps_an_attempt_pending_when_the_job_may_exist(
    monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    """A server error can follow the job's creation, so the next pass resolves the attempt by name."""
    config = AnalysisConfig(
        name="research-agent", workspace="default", agent="research-agent", default_model="default/gpt-5"
    )
    failed = NemoHTTPError(httpx.Response(status_code, json={"detail": "upstream failed"}))

    async with _controller(monkeypatch, create_error=failed) as (controller, jobs):
        await controller._reconcile_config(config)

    status = jobs.saved_statuses[-1]
    assert status.status == AnalysisConfigStatus.RUNNING
    assert status.last_submitted_job
    assert status.last_error == ""


@pytest.mark.asyncio
async def test_controller_defers_legacy_config_without_persisted_models(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = AnalysisConfig(name="research-agent", workspace="default", agent="research-agent")

    async with _controller(monkeypatch) as (controller, jobs):
        with caplog.at_level("ERROR", logger="nemo_compass_plugin.controller"):
            await controller._reconcile_config(config)

    assert jobs.runs == []
    assert "has no model selection" in caplog.text
    assert "nemo compass analysis enable" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spec", "custom_fields"),
    [
        pytest.param(
            {"plugin_managed_agent_type": "compass.analyst", "subject": "research-agent"}, None, id="by-subject"
        ),
    ],
)
async def test_controller_skips_active_job(
    monkeypatch: pytest.MonkeyPatch, spec: dict[str, str], custom_fields: dict[str, str] | None
) -> None:
    config = AnalysisConfig(
        name="research-agent",
        workspace="default",
        agent="research-agent",
        default_model="default/gpt-5",
        fast_model="default/gpt-5-mini",
    )

    async with _controller(
        monkeypatch,
        jobs=[
            HelixJobResponse(
                name="existing-analysis-job",
                id="job-1",
                attempt_id="attempt-1",
                workspace="default",
                source="agents.execute",
                platform_spec=HelixJobSpec.model_validate(
                    {"steps": [{"name": "analysis", "executor": {"provider": "cpu", "container": {"image": "test"}}}]}
                ),
                fileset="fileset-1",
                status=HelixJobStatus.ACTIVE,
                spec=spec,
                custom_fields=custom_fields,
            )
        ],
    ) as (controller, jobs):
        await controller._reconcile_config(config)

    assert jobs.runs == []


@pytest.mark.asyncio
async def test_controller_passes_success_cursor_and_fast_model_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    config = AnalysisConfig(
        name="research-agent",
        workspace="default",
        agent="research-agent",
        default_model="default/gpt-5",
    )
    status = AnalysisRunStatus(
        name=config.agent,
        workspace=config.workspace,
        agent=config.agent,
        last_successful_run_at=_STAMP,
    )
    backend = AsyncMock()
    backend.count_agent_sessions.return_value = 10
    monkeypatch.setattr("nemo_compass_plugin.controller.make_backend", lambda **kwargs: backend)

    async with _controller(monkeypatch, run_status=status) as (controller, jobs):
        await controller._reconcile_config(config)

    [created] = jobs.runs
    assert created.spec["context"]["since"] == _STAMP.isoformat()
    assert created.spec["context"]["fast_model"] == config.default_model
    backend.count_agent_sessions.assert_awaited_once_with(
        agent=config.agent,
        workspace=config.workspace,
        since=_STAMP,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 9, None])
async def test_controller_defers_insufficient_or_unreadable_new_traces(
    monkeypatch: pytest.MonkeyPatch,
    count: int | None,
) -> None:
    config = AnalysisConfig(
        name="research-agent",
        workspace="default",
        agent="research-agent",
        default_model="default/gpt-5",
    )
    status = AnalysisRunStatus(
        name=config.agent,
        workspace=config.workspace,
        agent=config.agent,
        last_successful_run_at=_STAMP,
    )
    backend = AsyncMock()
    backend.count_agent_sessions.return_value = count
    if count is None:
        backend.count_agent_sessions.side_effect = RuntimeError("Intake unavailable")
    monkeypatch.setattr("nemo_compass_plugin.controller.make_backend", lambda **kwargs: backend)

    async with _controller(monkeypatch, run_status=status) as (controller, jobs):
        await controller._reconcile_config(config)

    assert jobs.runs == []
