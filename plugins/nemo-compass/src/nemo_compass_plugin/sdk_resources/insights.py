# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""SDK sub-resources for ``Insight`` CRUD.

Mounted as ``client.compass.insights`` (sync) and on the async client.
Each method maps 1:1 onto the FastAPI routes in
:mod:`nemo_compass_plugin.service`.
"""

from datetime import datetime
from enum import Enum
from typing import Protocol, TypeAlias, TypedDict

from nemo_compass_plugin.client import AsyncCompassClient, CompassClient
from nemo_compass_plugin.entities import Insight, InsightRating, InsightStatus
from nemo_compass_plugin.evidence import TraceEvidence
from nemo_compass_plugin.schema import (
    CreateInsightRequest,
    InsightPage,
    UpdateInsightRequest,
)
from nemo_compass_plugin.sdk_resources._entity import entity_from_response, hydrate_page
from nemo_compass_plugin.sdk_resources._errors import httpx_status_errors
from nemo_compass_plugin.types import ListInsightsQueryParams


class _Unset(Enum):
    VALUE = "unset"


_UNSET = _Unset.VALUE
_NullableRatingUpdate: TypeAlias = InsightRating | None | _Unset
_NullableTextUpdate: TypeAlias = str | None | _Unset


class _InsightUpdatePatch(TypedDict, total=False):
    agent: str
    description: str
    status: InsightStatus
    evidence: list[TraceEvidence]
    updated_date: datetime
    severity: InsightRating | None
    confidence: InsightRating | None
    resolved_by_evaluation: str | None
    resolution_note: str | None


def _insight_from_response(data: dict[str, object]) -> Insight:
    """Parse one insight response body, preserving its store-assigned id."""
    return entity_from_response(Insight, data)


def _page_from_response(data: dict[str, object]) -> InsightPage:
    """Parse a list response, preserving each item's store-assigned id.

    Validated items lose their ids (computed field), so we re-attach them
    positionally from the raw payload, which preserves order.
    """
    page = InsightPage.model_validate(data)
    hydrate_page(page.data, data.get("data"))
    return page


class _ResourceParent(Protocol):
    """The slice of the Compass SDK namespace these sub-resources rely on.

    Both the sync and async ``CompassPluginResource`` satisfy this — typing
    against it (rather than importing the concrete classes from
    :mod:`nemo_compass_plugin.sdk`) avoids an import cycle, since ``sdk``
    imports the resource classes defined here.
    """

    _client: CompassClient


class _AsyncResourceParent(Protocol):
    _client: AsyncCompassClient


def _build_create_body(
    *,
    title: str,
    agent: str,
    description: str,
    status: InsightStatus | str,
    evidence: list[TraceEvidence] | None,
    updated_date: datetime | None,
    severity: InsightRating | None = None,
    confidence: InsightRating | None = None,
    resolved_by_evaluation: str | None = None,
    resolution_note: str | None = None,
) -> CreateInsightRequest:
    body = CreateInsightRequest(
        title=title,
        agent=agent,
        description=description,
        status=InsightStatus(status) if isinstance(status, str) else status,
        evidence=list(evidence or []),
        updated_date=updated_date,
        severity=severity,
        confidence=confidence,
        resolved_by_evaluation=resolved_by_evaluation,
        resolution_note=resolution_note,
    )
    return body


def _build_update_body(
    *,
    agent: str | None,
    description: str | None,
    status: InsightStatus | str | None,
    evidence: list[TraceEvidence] | None,
    updated_date: datetime | None,
    severity: _NullableRatingUpdate = _UNSET,
    confidence: _NullableRatingUpdate = _UNSET,
    resolved_by_evaluation: _NullableTextUpdate = _UNSET,
    resolution_note: _NullableTextUpdate = _UNSET,
) -> UpdateInsightRequest:
    update: _InsightUpdatePatch = {}
    if agent is not None:
        update["agent"] = agent
    if description is not None:
        update["description"] = description
    if status is not None:
        update["status"] = InsightStatus(status) if isinstance(status, str) else status
    if evidence is not None:
        update["evidence"] = evidence
    if updated_date is not None:
        update["updated_date"] = updated_date
    if not isinstance(severity, _Unset):
        update["severity"] = severity
    if not isinstance(confidence, _Unset):
        update["confidence"] = confidence
    if not isinstance(resolved_by_evaluation, _Unset):
        update["resolved_by_evaluation"] = resolved_by_evaluation
    if not isinstance(resolution_note, _Unset):
        update["resolution_note"] = resolution_note
    return UpdateInsightRequest(**update)


def _list_params(
    *,
    page: int,
    page_size: int,
    sort: str,
    agent: str | None,
    status: InsightStatus | str | None,
    include_experiment_count: bool = True,
) -> ListInsightsQueryParams:
    params: ListInsightsQueryParams = {"page": page, "page_size": page_size, "sort": sort}
    if not include_experiment_count:
        params["include_experiment_count"] = False
    if agent is not None:
        params["agent"] = agent
    if status is not None:
        params["status"] = status.value if isinstance(status, InsightStatus) else status
    return params


class _InsightResource:
    """Sync ``insights`` sub-resource — five CRUD verbs."""

    def __init__(self, parent: _ResourceParent) -> None:
        self._parent = parent

    def create(
        self,
        *,
        workspace: str,
        title: str,
        agent: str,
        description: str,
        status: InsightStatus | str = InsightStatus.OPEN,
        evidence: list[TraceEvidence] | None = None,
        updated_date: datetime | None = None,
        severity: InsightRating | None = None,
        confidence: InsightRating | None = None,
        resolved_by_evaluation: str | None = None,
        resolution_note: str | None = None,
    ) -> Insight:
        body = _build_create_body(
            title=title,
            agent=agent,
            description=description,
            status=status,
            evidence=evidence,
            updated_date=updated_date,
            severity=severity,
            confidence=confidence,
            resolved_by_evaluation=resolved_by_evaluation,
            resolution_note=resolution_note,
        )
        with httpx_status_errors():
            response = self._client.create_insight(workspace=workspace, body=body)
            return _insight_from_response(response.http_response.json())

    def list_insights(
        self,
        *,
        workspace: str,
        page: int = 1,
        page_size: int = 20,
        sort: str = "-created_at",
        agent: str | None = None,
        status: InsightStatus | str | None = None,
        include_experiment_count: bool = True,
    ) -> InsightPage:
        with httpx_status_errors():
            response = self._client.list_insights(
                workspace=workspace,
                query_params=_list_params(
                    page=page,
                    page_size=page_size,
                    sort=sort,
                    agent=agent,
                    status=status,
                    include_experiment_count=include_experiment_count,
                ),
            )
            response.page()
            return _page_from_response(response.http_response.json())

    def get(self, *, workspace: str, insight_id: str) -> Insight:
        with httpx_status_errors():
            response = self._client.get_insight(workspace=workspace, insight_id=insight_id)
            return _insight_from_response(response.http_response.json())

    def update(
        self,
        *,
        workspace: str,
        insight_id: str,
        agent: str | None = None,
        description: str | None = None,
        status: InsightStatus | str | None = None,
        evidence: list[TraceEvidence] | None = None,
        updated_date: datetime | None = None,
        severity: _NullableRatingUpdate = _UNSET,
        confidence: _NullableRatingUpdate = _UNSET,
        resolved_by_evaluation: _NullableTextUpdate = _UNSET,
        resolution_note: _NullableTextUpdate = _UNSET,
    ) -> Insight:
        body = _build_update_body(
            agent=agent,
            description=description,
            status=status,
            evidence=evidence,
            updated_date=updated_date,
            severity=severity,
            confidence=confidence,
            resolved_by_evaluation=resolved_by_evaluation,
            resolution_note=resolution_note,
        )
        with httpx_status_errors():
            response = self._client.update_insight(workspace=workspace, insight_id=insight_id, body=body)
            return _insight_from_response(response.http_response.json())

    def delete(self, *, workspace: str, insight_id: str) -> None:
        with httpx_status_errors():
            self._client.delete_insight(workspace=workspace, insight_id=insight_id).data()

    @property
    def _client(self) -> CompassClient:
        return self._parent._client


class _AsyncInsightResource:
    """Async ``insights`` sub-resource — mirrors :class:`_InsightResource`."""

    def __init__(self, parent: _AsyncResourceParent) -> None:
        self._parent = parent

    async def create(
        self,
        *,
        workspace: str,
        title: str,
        agent: str,
        description: str,
        status: InsightStatus | str = InsightStatus.OPEN,
        evidence: list[TraceEvidence] | None = None,
        updated_date: datetime | None = None,
        severity: InsightRating | None = None,
        confidence: InsightRating | None = None,
        resolved_by_evaluation: str | None = None,
        resolution_note: str | None = None,
    ) -> Insight:
        body = _build_create_body(
            title=title,
            agent=agent,
            description=description,
            status=status,
            evidence=evidence,
            updated_date=updated_date,
            severity=severity,
            confidence=confidence,
            resolved_by_evaluation=resolved_by_evaluation,
            resolution_note=resolution_note,
        )
        with httpx_status_errors():
            response = await self._client.create_insight(workspace=workspace, body=body)
            return _insight_from_response(response.http_response.json())

    async def list_insights(
        self,
        *,
        workspace: str,
        page: int = 1,
        page_size: int = 20,
        sort: str = "-created_at",
        agent: str | None = None,
        status: InsightStatus | str | None = None,
        include_experiment_count: bool = True,
    ) -> InsightPage:
        with httpx_status_errors():
            response = await self._client.list_insights(
                workspace=workspace,
                query_params=_list_params(
                    page=page,
                    page_size=page_size,
                    sort=sort,
                    agent=agent,
                    status=status,
                    include_experiment_count=include_experiment_count,
                ),
            )
            response.page()
            return _page_from_response(response.http_response.json())

    async def get(self, *, workspace: str, insight_id: str) -> Insight:
        with httpx_status_errors():
            response = await self._client.get_insight(workspace=workspace, insight_id=insight_id)
            return _insight_from_response(response.http_response.json())

    async def update(
        self,
        *,
        workspace: str,
        insight_id: str,
        agent: str | None = None,
        description: str | None = None,
        status: InsightStatus | str | None = None,
        evidence: list[TraceEvidence] | None = None,
        updated_date: datetime | None = None,
        severity: _NullableRatingUpdate = _UNSET,
        confidence: _NullableRatingUpdate = _UNSET,
        resolved_by_evaluation: _NullableTextUpdate = _UNSET,
        resolution_note: _NullableTextUpdate = _UNSET,
    ) -> Insight:
        body = _build_update_body(
            agent=agent,
            description=description,
            status=status,
            evidence=evidence,
            updated_date=updated_date,
            severity=severity,
            confidence=confidence,
            resolved_by_evaluation=resolved_by_evaluation,
            resolution_note=resolution_note,
        )
        with httpx_status_errors():
            response = await self._client.update_insight(workspace=workspace, insight_id=insight_id, body=body)
            return _insight_from_response(response.http_response.json())

    async def delete(self, *, workspace: str, insight_id: str) -> None:
        with httpx_status_errors():
            (await self._client.delete_insight(workspace=workspace, insight_id=insight_id)).data()

    @property
    def _client(self) -> AsyncCompassClient:
        return self._parent._client


__all__ = ["_AsyncInsightResource", "_InsightResource"]
