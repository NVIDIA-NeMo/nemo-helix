# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read API for ClickHouse-backed Intake spans."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nhx.common.api.common import ErrorResponse, Page
from nhx.common.api.filter import FilterOperator
from nhx.common.api.parsed_filter import ParsedFilter
from nhx.common.api.utils import generate_openapi_extra_params
from nhx.intake.repository.span import SpanAmbiguousError
from nhx.intake.spans.api.attribute_filters import attribute_pair, make_attribute_filter_dep
from nhx.intake.spans.api.dependencies import SpansServiceDep, require_workspace_access, validate_list_query_params
from nhx.intake.spans.api.query_filters import (
    filter_comparisons,
    require_datetime_value,
    require_enum_value,
    require_string_value,
)
from nhx.intake.spans.api.spans_schemas import (
    Span,
    SpanFilter,
    SpanGroup,
    SpanGroupBy,
    SpanGroupSortField,
    SpanGroupsPage,
    SpanKind,
    SpanMode,
    SpanSortField,
    SpanStatus,
)
from nhx.intake.spans.domain import RawSpanAttributeFilter, SpanAttributeFilter, SpanListFilter
from nhx.intake.spans.service import SpanNotFoundError

router = APIRouter(dependencies=[Depends(require_workspace_access)])
API_TAG = "Spans"
# Which SpanFilter fields resolve to a span attribute rather than a column.
#
# Adding a name here is a deliberate act, because it must also exist in the span
# attribute catalog. The repository calls spec_for_field on every attribute filter, and
# an uncatalogued name raises ValueError there, which reaches the caller as HTTP 500
# rather than a rejected request. test_spans_filter_contract.py holds that line: it
# asserts every name below has a catalog entry, and that no SpanFilter field is
# published without a way to serve it.
ATTRIBUTE_EQ_FILTER_FIELD_MAP = {
    "agent_id": "agent_id",
    "agent_name": "agent_name",
    "evaluation_name": "evaluation_name",
    "evaluation_id": "evaluation_name",
    "model": "model",
    "project": "project",
    "provider": "provider",
    "test_case_name": "test_case_name",
    "test_case_id": "test_case_name",
    "tool_name": "tool_name",
}
ATTRIBUTE_EQ_FILTER_FIELDS = frozenset(ATTRIBUTE_EQ_FILTER_FIELD_MAP)


@router.get(
    "/v2/workspaces/{workspace}/spans",
    response_model=Page[Span],
    response_model_exclude_none=True,
    tags=[API_TAG],
    openapi_extra=generate_openapi_extra_params(
        filter_schema=SpanFilter,
        filter_description=(
            "Filter spans by session_id, trace_id, parent_span_id, project, evaluation_name, test_case_name, "
            "source, kind, status, model, tool_name, provider, agent_id, agent_name, and started_at. "
            "Every field takes one exact value, except started_at, which takes gte and lte. "
            "Use attributes for AND-combined stored span key/value pairs, e.g. "
            '{"attributes":{"label.source":"relay","label.task":"pick-place"}}.'
        ),
    ),
)
async def list_spans(
    workspace: str,
    request: Request,
    service: SpansServiceDep,
    page_params: PageParams = Depends(make_page_dep(default_size=10)),
    sort: SpanSortField = Query(default=SpanSortField.STARTED_AT_DESC),
    mode: SpanMode = Query(
        default="detailed",
        description=(
            "Response mode. summary omits payloads and raw attributes; preview includes input and output "
            "truncated to 300 characters; detailed returns full payloads and raw attributes."
        ),
    ),
    parsed: ParsedFilter = Depends(make_attribute_filter_dep(SpanFilter)),
) -> Page[Span]:
    validate_list_query_params(request, additional_params={"mode"})
    filters = _span_filter(workspace, parsed)
    result = await service.list_spans(
        filters=filters,
        page=page_params.page,
        page_size=page_params.page_size,
        sort=sort.value,
        mode=mode,
    )
    spans = [Span.from_domain(span, mode=mode) for span in result.data]
    return Page[Span](
        data=spans,
        pagination=result.pagination,
        sort=sort,
        filter=parsed.to_response(),
    )


@router.get(
    "/v2/workspaces/{workspace}/spans/groups",
    response_model=SpanGroupsPage,
    response_model_exclude_none=True,
    tags=[API_TAG],
    responses={
        400: {
            "description": "Invalid group-by parameter",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {"detail": {"type": "string"}},
                        "required": ["detail"],
                    }
                }
            },
        }
    },
    openapi_extra=generate_openapi_extra_params(
        filter_schema=SpanFilter,
        filter_description=(
            "Filter spans by the same fields as the span list endpoint, then group matching spans by the "
            "comma-separated fields in the by query parameter."
        ),
    ),
)
async def list_span_groups(
    workspace: str,
    request: Request,
    service: SpansServiceDep,
    by: str = Query(
        description=(
            "Comma-separated span fields to group by: trace_id, session_id, or project. "
            "Project grouping includes an empty-name bucket for unassigned spans."
        ),
        examples=["trace_id"],
    ),
    page_params: PageParams = Depends(make_page_dep(default_size=10)),
    sort: SpanGroupSortField = Query(
        default=SpanGroupSortField.SPAN_COUNT_DESC,
        description=(
            "Sort groups by size or by start time. Use -started_at for the traces or sessions that began "
            "most recently, which answers 'what ran lately' in one call instead of paging through spans. "
            "A group's time is its earliest matching span, so this orders by when work started and not by "
            "when it was last active."
        ),
    ),
    parsed: ParsedFilter = Depends(make_attribute_filter_dep(SpanFilter)),
) -> SpanGroupsPage:
    validate_list_query_params(request, additional_params={"by"})
    grouped_by = _parse_group_by(by)
    filters = _span_filter(workspace, parsed)
    result = await service.list_span_groups(
        filters=filters,
        group_by=[field.value for field in grouped_by],
        page=page_params.page,
        page_size=page_params.page_size,
        sort=sort.value,
    )
    groups = [SpanGroup.from_domain(group) for group in result.data]
    return SpanGroupsPage(
        grouped_by=grouped_by,
        data=groups,
        pagination=result.pagination,
        sort=sort,
        filter=parsed.to_response(),
    )


@router.get(
    "/v2/workspaces/{workspace}/spans/{span_id}",
    responses={
        404: {"model": ErrorResponse, "description": "Span not found"},
        409: {"description": "Span ID belongs to multiple sessions; supply session_id."},
    },
    response_model=Span,
    response_model_exclude_none=True,
    tags=[API_TAG],
)
async def get_span(
    workspace: str,
    span_id: str,
    service: SpansServiceDep,
    session_id: str | None = Query(
        default=None, description="Session containing the span. Required for ambiguous span IDs."
    ),
) -> Span:
    try:
        span = await service.get_span(workspace=workspace, span_id=span_id, session_id=session_id)
    except SpanAmbiguousError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Span {workspace}/{span_id} belongs to multiple sessions; supply session_id",
        ) from exc
    except SpanNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Span {workspace}/{span_id} not found")
    return Span.from_domain(span)


def _parse_group_by(value: str) -> list[SpanGroupBy]:
    raw_fields = [field.strip() for field in value.split(",") if field.strip()]
    if not raw_fields:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="At least one group-by field is required.")

    grouped_by: list[SpanGroupBy] = []
    seen: set[SpanGroupBy] = set()
    for raw_field in raw_fields:
        try:
            field = SpanGroupBy(raw_field)
        except ValueError:
            allowed = ", ".join(item.value for item in SpanGroupBy)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported span group-by field: {raw_field}. Allowed fields: {allowed}",
            ) from None
        if field in seen:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Duplicate span group-by field: {field.value}",
            )
        grouped_by.append(field)
        seen.add(field)
    return grouped_by


def _span_filter(workspace: str, parsed: ParsedFilter) -> SpanListFilter:
    filters = SpanListFilter(workspace=workspace)
    for comparison in filter_comparisons(parsed):
        if comparison.field.startswith("attributes."):
            key, value = attribute_pair(comparison)
            filters.raw_attribute_filters.append(RawSpanAttributeFilter(key=key, value=value))
        elif comparison.field == "session_id":
            filters.session_id = require_string_value(comparison)
        elif comparison.field == "trace_id":
            filters.trace_id = require_string_value(comparison)
        elif comparison.field == "parent_span_id":
            filters.external_parent_span_id = require_string_value(comparison)
        elif comparison.field == "project" and comparison.value is None and comparison.operator == FilterOperator.EQ:
            _add_attribute_eq_filter(filters, "project", "")
        elif comparison.field in ATTRIBUTE_EQ_FILTER_FIELDS:
            _add_attribute_eq_filter(
                filters,
                ATTRIBUTE_EQ_FILTER_FIELD_MAP[comparison.field],
                require_string_value(comparison),
            )
        elif comparison.field == "source":
            filters.source_format = require_string_value(comparison)
        elif comparison.field == "kind":
            filters.kind = require_enum_value(comparison, SpanKind)
        elif comparison.field == "status":
            filters.status = require_enum_value(comparison, SpanStatus)
        elif comparison.field == "started_at" and comparison.operator == FilterOperator.GTE:
            filters.started_at_gte = require_datetime_value(comparison)
        elif comparison.field == "started_at" and comparison.operator == FilterOperator.LTE:
            filters.started_at_lte = require_datetime_value(comparison)
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported span filter: {comparison.field} {comparison.operator.value}",
            )
    return filters


def _add_attribute_eq_filter(filters: SpanListFilter, field: str, value: str) -> None:
    filters.attribute_filters.append(SpanAttributeFilter(field=field, operator=FilterOperator.EQ.value, value=value))
