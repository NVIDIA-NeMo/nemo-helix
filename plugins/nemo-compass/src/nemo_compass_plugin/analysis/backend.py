# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Platform data access and persistence for analysis runs.

The caller supplies an authenticated typed client. The backend exposes:

- read-only Intake queries (spans, span groups, feedback annotations, and a
  span-rollup session count),
- ``list_insights`` so Compass can see what already exists, and
- ``persist_result``: the single write entry point that takes Compass's
  :class:`~nemo_compass_plugin.analysis.result.CompassResult` and stores it.

Intake reads (spans, span groups, annotations, session count) always hit the
live platform.

Insights always go to the platform. :class:`RemoteCompassBackend` lists them via
the plugin API and persists the result as Insight rows through it. Given an
:class:`InsightsFileStore`, it then mirrors what the platform stored — platform
ids included — into a local YAML file (``--insights-file-output``), so the two
stores speak the same identifiers and a later run's updates land in both. The
platform is the source of truth: it is written first and the file follows, and a
file that cannot be written degrades to a warning on the run report rather than
failing a run whose platform writes already succeeded.

:class:`LocalCompassBackend` never touches the plugin API, listing from and
persisting to the file alone. It is **maintainer tooling, not a user-facing
mode**: the insights evaluation treats the YAML as the artifact under test and runs
against subjects that expose Intake but not Compass plugin (see
``evaluation/README.md``). There is no CLI flag for it; only ``make_backend``'s
``local_only`` argument selects it.

:func:`make_backend` picks one. The client's lifecycle is owned by the
caller (the CLI), so the backend never closes it.
"""

import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncIterable
from datetime import datetime, timezone
from pathlib import Path

import httpx
import yaml
from nemo_compass_plugin.analysis.result import CompassResult
from nemo_compass_plugin.entities import Insight, InsightRating, InsightStatus
from nemo_compass_plugin.evidence import TraceEvidence, merge_evidence
from nemo_compass_plugin.schema import InsightListItem, InsightPage
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.intake.client import AsyncIntakeClient
from nemo_helix_plugin.intake.types import SpanMode
from nemo_helix_plugin.schema import PaginationData
from pydantic import BaseModel, JsonValue

FilterParam = dict[str, JsonValue]


class InsightNotFoundError(Exception):
    """No insight with the given id exists in the workspace."""


def _dump(item: BaseModel) -> dict[str, object]:
    """Serialize one SDK model to a plain JSON-able dict (drop null fields)."""
    return item.model_dump(mode="json", exclude_none=True)


async def _drain(paginator: AsyncIterable[BaseModel], *, limit: int) -> tuple[list[BaseModel], bool]:
    """Pull up to *limit* items across pages; return ``(items, truncated)``.

    ``truncated`` is True when the stream still had more items than *limit*,
    so the model knows it is looking at a capped view and can narrow its
    filter or raise the limit.
    """
    items: list[BaseModel] = []
    truncated = False
    async for item in paginator:
        if len(items) >= limit:
            truncated = True
            break
        items.append(item)
    return items, truncated


def _page_size_for(limit: int) -> int:
    """Per-page size for a drain: big enough to minimize round-trips."""
    return max(1, min(limit, 100))


def _merge_since_filter(filter_obj: FilterParam | None, *, since: datetime | None) -> FilterParam | None:
    """Return *filter_obj* with an enforced ``started_at >= since`` lower bound."""
    return _merge_datetime_lower_bound(filter_obj, key="started_at", since=since)


def _merge_created_since_filter(filter_obj: FilterParam | None, *, since: datetime | None) -> FilterParam | None:
    """Return *filter_obj* with an enforced ``created_at >= since`` lower bound."""
    return _merge_datetime_lower_bound(filter_obj, key="created_at", since=since)


def _merge_datetime_lower_bound(
    filter_obj: FilterParam | None, *, key: str, since: datetime | None
) -> FilterParam | None:
    if since is None:
        return filter_obj

    merged: FilterParam = dict(filter_obj or {})
    existing = merged.get(key)
    lower_bound = since.isoformat()
    if isinstance(existing, dict):
        existing = dict(existing)
        current = existing.get("$gte")
        current_datetime = _parse_datetime(current)
        since_datetime = _parse_datetime(since)
        if current_datetime is None or since_datetime is None or current_datetime < since_datetime:
            existing["$gte"] = lower_bound
        merged[key] = existing
    else:
        merged[key] = {"$gte": lower_bound}
    return merged


def _parse_datetime(value: object) -> datetime | None:
    """Parse a datetime-like lower bound and normalize it to UTC."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _merge_eval_filter(filter_obj: FilterParam | None, *, evaluation_id: str | None) -> FilterParam | None:
    """AND-pin the run scope onto a span filter.

    Mirrors ``_merge_since_filter``: a set ``evaluation_id`` is forced onto every
    read (overwriting any model-supplied value), so a run-scoped Compass backend never
    reads across runs that share a workspace. ``None`` is a no-op.
    """
    if evaluation_id is None:
        return filter_obj
    merged: FilterParam = dict(filter_obj or {})
    merged["evaluation_id"] = evaluation_id
    return merged


class CompassBackend(ABC):
    """Read-only Intake access (shared) plus pluggable result persistence.

    The read surface is a thin, uniform pass-through over the Intake SDK: every
    list method takes the raw Intake ``filter`` dict and ``sort`` field and
    drains pages up to ``limit``, and there are get-by-id and evaluator-score
    primitives. Reads always hit the live platform, even in local insights mode.
    """

    def __init__(self, client: AsyncNemoClient) -> None:
        self.client = client
        self.intake = AsyncIntakeClient.from_client(client)

    # -- reads: always against the live platform -------------------------- #

    async def count_agent_sessions(
        self,
        *,
        agent: str,
        workspace: str,
        since: datetime | None = None,
        evaluation_id: str | None = None,
    ) -> int:
        """Count distinct sessions (the agent's "traces") via the span rollup.

        Intake has no agent-scoped trace count — only spans carry the agent
        identity — so a "trace" is one distinct ``session_id`` among the agent's
        spans. This rolls those spans up server-side with :meth:`list_span_groups`
        and reports the full distinct-group ``total``.
        """
        groups = await self.list_span_groups(
            workspace=workspace,
            filter={"agent_name": agent},
            group_by="session_id",
            limit=1,
            since=since,
            evaluation_id=evaluation_id,
        )
        return groups["total"]

    async def list_spans(
        self,
        *,
        workspace: str,
        filter: FilterParam | None,
        sort: str,
        mode: SpanMode,
        limit: int,
        since: datetime | None = None,
        evaluation_id: str | None = None,
    ) -> dict:
        effective_filter = _merge_eval_filter(_merge_since_filter(filter, since=since), evaluation_id=evaluation_id)
        paginator = await self.intake.spans.list(
            workspace=workspace,
            page_size=_page_size_for(limit),
            sort=sort,
            filter=effective_filter,
            mode=mode,
        )
        items, truncated = await _drain(paginator.items(), limit=limit)
        return {
            "spans": [_dump(s) for s in items],
            "count": len(items),
            "truncated": truncated,
        }

    async def list_span_groups(
        self,
        *,
        workspace: str,
        filter: FilterParam | None,
        group_by: str = "session_id",
        sort: str = "-span_count",
        limit: int,
        since: datetime | None = None,
        evaluation_id: str | None = None,
    ) -> dict:
        """Group matching spans server-side and return the group rows.

        Each row is ``{"group": {<by-field>: value, ...}, "span_count": int}``.
        Grouping by ``session_id`` recovers the AUT's distinct sessions (its
        "traces") in a single request, so a wide survey fans out across many
        sessions instead of burning the budget on the spans of a few. ``total``
        is the server's full group count; ``truncated`` means more groups
        matched than were returned on this page.
        """
        effective_filter = _merge_eval_filter(_merge_since_filter(filter, since=since), evaluation_id=evaluation_id)
        page_size = max(1, min(limit, 1000))
        page = await self.intake.spans.groups.list(
            workspace=workspace,
            by=group_by,
            page=1,
            page_size=page_size,
            filter=effective_filter,
            sort=sort,
        )
        groups = [_dump(g) for g in page.data]
        total = page.pagination.total_results if page.pagination is not None else len(groups)
        return {
            "groups": groups,
            "grouped_by": group_by,
            "count": len(groups),
            "total": total,
            "truncated": total > len(groups),
        }

    async def list_annotations(
        self,
        *,
        workspace: str,
        filter: FilterParam | None,
        sort: str,
        limit: int,
        since: datetime | None = None,
    ) -> dict:
        effective_filter = _merge_created_since_filter(filter, since=since)
        paginator = await self.intake.annotations.list(
            workspace=workspace,
            page_size=_page_size_for(limit),
            sort=sort,
            filter=effective_filter,
        )
        items, truncated = await _drain(paginator.items(), limit=limit)
        return {
            "annotations": [_dump(a) for a in items],
            "count": len(items),
            "truncated": truncated,
        }

    async def get_span(self, *, workspace: str, span_id: str) -> dict:
        span = await self.intake.spans.retrieve(span_id, workspace=workspace)
        return _dump(span)

    async def get_annotation(self, *, workspace: str, annotation_id: str) -> dict:
        annotation = await self.intake.annotations.retrieve(annotation_id, workspace=workspace)
        return _dump(annotation)

    async def list_scores(self, *, workspace: str, span_id: str) -> dict:
        results = await self.intake.spans.evaluator_results.list(span_id, workspace=workspace)
        return {
            "evaluator_results": [_dump(r) for r in results],
            "count": len(results),
        }

    # -- insight read + result persistence: varies by backend ------------- #

    @abstractmethod
    async def list_insights(
        self,
        *,
        workspace: str,
        page: int,
        page_size: int,
        agent: str | None,
        status: InsightStatus | None,
    ) -> InsightPage:
        """List existing insights so Compass can dedupe its findings.

        The remote backend lists from Compass plugin API; the local
        backend lists from its YAML file, since the target deployment may not
        have the plugin installed.
        """
        ...

    @abstractmethod
    async def persist_result(self, *, workspace: str, agent: str, result: CompassResult) -> str:
        """Persist Compass's whole change-set and return a printable report.

        The shape on disk/in the store is the backend's concern; callers hand
        over the storage-agnostic :class:`CompassResult` and get back the text
        the CLI prints (the model's summary followed by a line-item log).
        """
        ...


def _generate_local_insight_id() -> str:
    """Mint a path-safe, unique insight id for offline mode.

    Mirrors the remote store's ``insight-<suffix>`` shape so file records look
    like what the platform would assign; the suffix is a uuid4 hex rather than
    the store's base58 encoding (no extra dependency), which is still unique.
    """
    return f"insight-{uuid.uuid4().hex}"


def _record_to_insight(record: dict) -> Insight:
    """Rebuild an :class:`Insight` (id/timestamps included) from a file record.

    A record is an :class:`Insight` JSON-able dump; any keys not on the entity
    are ignored by Pydantic during validation.
    """
    insight = Insight.model_validate(record)
    insight._id = record.get("id") or None
    for attr, key in (("_created_at", "created_at"), ("_updated_at", "updated_at")):
        raw = record.get(key)
        setattr(insight, attr, datetime.fromisoformat(raw) if raw else None)
    return insight


def _to_list_item(insight: Insight) -> InsightListItem:
    """Convert an Insight without dropping its private entity metadata."""
    item = InsightListItem.model_validate(insight.model_dump(exclude_computed_fields=True))
    if insight.__pydantic_private__ is not None:
        item.__pydantic_private__ = insight.__pydantic_private__.copy()
    return item


def _insight_to_record(insight: Insight, *, workspace: str) -> dict:
    """Flatten a stored :class:`Insight` into a file record.

    Keeps the platform's id and timestamps rather than minting local ones: the
    mirror is only useful if its records can be matched against the platform
    rows they came from on the next run.
    """
    return {
        "id": insight.id,
        "compass_id": insight.compass_id,
        "workspace": workspace,
        "name": insight.name,
        "title": insight.title,
        "agent": insight.agent,
        "description": insight.description,
        "status": insight.status.value,
        "evidence": [item.model_dump(mode="json", exclude_none=True) for item in insight.evidence],
        "updated_date": insight.updated_date.isoformat() if insight.updated_date else None,
        "severity": insight.severity,
        "confidence": insight.confidence,
        "created_at": insight.created_at.isoformat() if insight.created_at else None,
        "updated_at": insight.updated_at.isoformat() if insight.updated_at else None,
    }


class InsightsFileStore:
    """The local Insights YAML document: ``{"insights": [<record>, ...]}``.

    Shared by the local backend (as its store) and the remote backend (as its
    mirror). Writes preserve any other top-level keys the document carries, so
    a hand-maintained file keeps its own metadata across Compass runs.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def read_records(self) -> list[dict]:
        if not self.path.exists():
            return []
        raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        return list(raw.get("insights", []))

    def write_records(self, records: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        document = yaml.safe_load(self.path.read_text(encoding="utf-8")) if self.path.exists() else None
        if not isinstance(document, dict):
            document = {}
        document["insights"] = records
        self.path.write_text(yaml.safe_dump(document, sort_keys=False, allow_unicode=True), encoding="utf-8")

    def merge(self, records: list[dict]) -> None:
        """Upsert *records* by ``(workspace, id)`` into the existing document."""
        existing = self.read_records()
        index = {(r.get("workspace"), r.get("id")): position for position, r in enumerate(existing)}
        for record in records:
            key = (record.get("workspace"), record.get("id"))
            position = index.get(key)
            if position is None:
                index[key] = len(existing)
                existing.append(record)
            else:
                existing[position] = record
        self.write_records(existing)


class RemoteCompassBackend(CompassBackend):
    """Persist insights via Compass plugin API, optionally mirroring to a file.

    Translates the SDK's HTTP 404 on an update into the backend-neutral
    not-found error so the persistence logic doesn't depend on ``httpx``
    semantics.
    """

    def __init__(self, client: AsyncNemoClient, mirror: InsightsFileStore | None = None) -> None:
        super().__init__(client)
        self.mirror = mirror

    @property
    def _insights(self):
        return self.client.compass.insights

    async def list_insights(
        self,
        *,
        workspace: str,
        page: int,
        page_size: int,
        agent: str | None,
        status: InsightStatus | None,
    ) -> InsightPage:
        return await self._insights.list_insights(
            workspace=workspace,
            page=page,
            page_size=page_size,
            agent=agent,
            status=status,
            # Deduping findings never reads the counts, and each costs an Intake request per insight.
            include_experiment_count=False,
        )

    async def persist_result(self, *, workspace: str, agent: str, result: CompassResult) -> str:
        """Replay the change-set: insights into the DB, then into the mirror.

        New insights are created with their evidence; the store auto-assigns a
        unique slug name and an id. Existing insights are referenced by id —
        trace and span evidence is merged, retaining the latest evidence timestamp. Whatever the platform stored is then
        mirrored to the local file, if one is configured.
        """
        lines: list[str] = []
        stored: list[Insight] = []

        for new in result.new_insights:
            created = await self._create(
                workspace=workspace,
                title=new.title,
                agent=agent,
                description=new.description,
                status=new.status,
                evidence=new.evidence or None,
                updated_date=new.updated_date,
                severity=new.severity,
                confidence=new.confidence,
            )
            stored.append(created)
            lines.append(f"- created: {new.title} [{created.id}] ({len(new.evidence)} trace refs)")

        for upd in result.updated_insights:
            try:
                if upd.evidence:
                    updated = await self._add_evidence(
                        workspace=workspace,
                        agent=agent,
                        insight_id=upd.id,
                        evidence=upd.evidence,
                        updated_date=upd.updated_date,
                    )
                else:
                    updated = await self._get(workspace=workspace, insight_id=upd.id)
            except InsightNotFoundError:
                lines.append(f"- skipped (insight not found): {upd.id}")
                continue
            stored.append(updated)
            lines.append(f"- updated: {upd.id} ({len(upd.evidence)} trace refs)")

        if not lines:
            lines.append("- no insights created or updated")
        lines.extend(result.notes)

        lines.extend(self._mirror(workspace=workspace, stored=stored))
        return f"{result.summary}\n\n" + "\n".join(lines)

    def _mirror(self, *, workspace: str, stored: list[Insight]) -> list[str]:
        """Write what the platform stored to the mirror file; report the outcome.

        The platform writes have already landed by the time this runs, so a
        file that cannot be written is reported as a warning instead of raising
        — failing here would claim the whole run failed when the source of
        truth is up to date.
        """
        if self.mirror is None:
            return []
        try:
            self.mirror.merge([_insight_to_record(insight, workspace=workspace) for insight in stored])
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            detail = " ".join(str(exc).split())
            return [f"- warning: platform updated, but mirror {self.mirror.path} could not be written: {detail}"]
        return [f"- mirrored {len(stored)} insight(s) to {self.mirror.path}"]

    async def _create(
        self,
        *,
        workspace: str,
        title: str,
        agent: str,
        description: str,
        status: InsightStatus,
        evidence: list[TraceEvidence] | None,
        updated_date: datetime | None = None,
        severity: InsightRating | None = None,
        confidence: InsightRating | None = None,
    ) -> Insight:
        return await self._insights.create(
            workspace=workspace,
            title=title,
            agent=agent,
            description=description,
            status=status,
            evidence=merge_evidence([], evidence or []),
            updated_date=updated_date,
            severity=severity,
            confidence=confidence,
        )

    async def _add_evidence(
        self,
        *,
        workspace: str,
        agent: str,
        insight_id: str,
        evidence: list[TraceEvidence],
        updated_date: datetime | None = None,
    ) -> Insight:
        current = await self._get(workspace=workspace, insight_id=insight_id)
        if current.agent != agent:
            raise ValueError(f"Insight {insight_id!r} no longer belongs to agent {agent!r}")
        try:
            return await self._insights.update(
                workspace=workspace,
                insight_id=insight_id,
                evidence=merge_evidence(current.evidence, evidence),
                updated_date=max(filter(None, [current.updated_date, updated_date]), default=None),
            )
        except (httpx.HTTPStatusError, NotFoundError) as exc:
            if _is_not_found(exc):
                raise InsightNotFoundError(insight_id) from exc
            raise

    async def _get(self, *, workspace: str, insight_id: str) -> Insight:
        try:
            return await self._insights.get(workspace=workspace, insight_id=insight_id)
        except (httpx.HTTPStatusError, NotFoundError) as exc:
            if _is_not_found(exc):
                raise InsightNotFoundError(insight_id) from exc
            raise


def _is_not_found(error: httpx.HTTPStatusError | NotFoundError) -> bool:
    if isinstance(error, NotFoundError):
        return True
    return error.response.status_code == 404


class LocalCompassBackend(CompassBackend):
    """Persist Compass's result to a local YAML file only.

    Maintainer tooling for the insights evaluation, not a user-facing mode — no CLI
    flag reaches it. The evaluation treats the YAML as the artifact under test
    (checked in, hashed, diffed across runs) and analyzes subjects that expose
    Intake but not Compass plugin, so its runs must neither require nor
    touch platform Insight rows.

    Reads of traces/spans/annotations still hit the live platform, but insights
    are both listed from and written to the file. Ids are minted locally, so a
    file written this way is an independent store rather than a mirror of
    platform rows.

    The file accumulates across runs — ``persist_result`` merges the new
    change-set into whatever the file already holds rather than overwriting it,
    so re-running Compass against the same file folds new evidence into
    existing insights instead of dropping prior work.

    File shape: ``{"insights": [<Insight record>, ...]}`` — each record is the
    stored entity.
    """

    def __init__(self, *, client: AsyncNemoClient, path: Path) -> None:
        super().__init__(client)
        self.store = InsightsFileStore(path)

    @property
    def path(self) -> Path:
        return self.store.path

    async def persist_result(self, *, workspace: str, agent: str, result: CompassResult) -> str:
        records = self.store.read_records()
        by_id = {(r.get("workspace"), r.get("id")): r for r in records}
        now = datetime.now(timezone.utc).isoformat()
        lines: list[str] = []

        for new in result.new_insights:
            insight_id = _generate_local_insight_id()
            record = {
                "id": insight_id,
                "workspace": workspace,
                "title": new.title,
                "agent": agent,
                "description": new.description,
                "status": new.status.value,
                "evidence": [item.model_dump(mode="json", exclude_none=True) for item in new.evidence],
                "updated_date": new.updated_date.isoformat() if new.updated_date else None,
                "severity": new.severity,
                "confidence": new.confidence,
                "created_at": now,
                "updated_at": now,
            }
            records.append(record)
            by_id[(workspace, insight_id)] = record
            lines.append(f"- created: {new.title} [{insight_id}] ({len(new.evidence)} trace refs)")

        for upd in result.updated_insights:
            existing = by_id.get((workspace, upd.id))
            if existing is None:
                lines.append(f"- skipped (insight not found): {upd.id}")
                continue
            if existing.get("agent") != agent:
                raise ValueError(f"Insight {upd.id!r} no longer belongs to this agent")
            current = Insight.model_validate(existing)
            existing["evidence"] = [
                item.model_dump(mode="json", exclude_none=True)
                for item in merge_evidence(current.evidence, upd.evidence)
            ]
            latest = max(filter(None, [current.updated_date, upd.updated_date]), default=None)
            if latest is not None:
                existing["updated_date"] = latest.isoformat()
            existing["updated_at"] = now
            for field in ("trace_refs", "trace_links", "span_refs", "span_links"):
                existing.pop(field, None)
            lines.append(f"- updated: {upd.id} ({len(upd.evidence)} trace refs)")

        if not lines:
            lines.append("- no insights created or updated")
        lines.extend(result.notes)

        self.store.write_records(records)
        return f"{result.summary}\n\nWrote compass result to {self.path}\n" + "\n".join(lines)

    async def list_insights(
        self,
        *,
        workspace: str,
        page: int,
        page_size: int,
        agent: str | None,
        status: InsightStatus | None,
    ) -> InsightPage:
        items = [
            _to_list_item(_record_to_insight(r)) for r in self.store.read_records() if r.get("workspace") == workspace
        ]
        if agent:
            items = [i for i in items if i.agent == agent]
        if status is not None:
            items = [i for i in items if i.status == status]
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        items.sort(key=lambda i: i.created_at or epoch, reverse=True)

        total = len(items)
        start = (page - 1) * page_size
        page_items = items[start : start + page_size]
        pagination = PaginationData(
            page=page,
            page_size=page_size,
            current_page_size=len(page_items),
            total_pages=max(1, (total + page_size - 1) // page_size) if page_size else 1,
            total_results=total,
        )
        return InsightPage(data=page_items, pagination=pagination)


def make_backend(
    *,
    client: AsyncNemoClient,
    insights_output: str | None,
    local_only: bool = False,
) -> CompassBackend:
    """Select Compass backend.

    Results are written through Compass plugin API on *client*, and
    *insights_output* (when set) additionally receives a mirror of what the
    platform stored. *local_only* is reserved for the insights evaluation: it skips
    the platform and makes *insights_output* the sole store, so a path is
    required. No CLI flag sets it. Reads always go through *client*.
    """
    if local_only:
        if not insights_output:
            raise ValueError("local-only analysis requires an insights output path")
        return LocalCompassBackend(client=client, path=Path(insights_output))
    mirror = InsightsFileStore(Path(insights_output)) if insights_output else None
    return RemoteCompassBackend(client, mirror=mirror)
