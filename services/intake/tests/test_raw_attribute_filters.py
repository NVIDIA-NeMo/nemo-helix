# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise the shared filter dependency through Intake's SQL builders."""

import json
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from nhx.intake.repository.clickhouse.span import _span_where
from nhx.intake.repository.clickhouse.trace import _trace_index_sql
from nhx.intake.spans.api.attribute_filters import make_attribute_filter_dep
from nhx.intake.spans.api.spans import _span_filter
from nhx.intake.spans.api.spans_schemas import SpanFilter
from nhx.intake.spans.api.traces import _trace_filter
from nhx.intake.spans.api.traces_schemas import TraceFilter
from starlette.requests import Request


async def _parse(model, params):
    request = Request({"type": "http", "query_string": urlencode(params).encode(), "headers": []})
    return await make_attribute_filter_dep(model)(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("model,builder", [(SpanFilter, _span_filter), (TraceFilter, _trace_filter)])
@pytest.mark.parametrize(
    "params",
    [
        {"filter": json.dumps({"attributes": {"label.source": "relay", "label.task": "pick-place"}})},
        {"filter[attributes][label.source]": "relay", "filter[attributes][label.task]": "pick-place"},
        {"filter": json.dumps({"attributes.label.source": "relay", "attributes.label.task": {"$eq": "pick-place"}})},
    ],
)
async def test_namespace_forms_preserve_literal_dotted_keys(model, builder, params):
    parsed = await _parse(model, params)
    filters = builder("workspace-a", parsed)
    assert sorted((item.key, item.value) for item in filters.raw_attribute_filters) == [
        ("label.source", "relay"),
        ("label.task", "pick-place"),
    ]
    assert parsed.to_response() is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("model,builder", [(SpanFilter, _span_filter), (TraceFilter, _trace_filter)])
@pytest.mark.parametrize(
    "value",
    [
        {"attributes": "relay"},
        {"attributes": {}},
        {"attributes": {"": "relay"}},
        {"attributes": {"label": {"source": "relay"}}},
        {"attributes": {"key": None}},
        {"attributes": {"key": []}},
        {"attributes": {"key": {"$in": ["relay"]}}},
        {"attributes": {"key": {"$gte": 1}}},
        {"attributes": {"key": float("inf")}},
        {"attributes": {"key": float("nan")}},
        {"attributes": {"key": 10**400}},
        {"$or": [{"attributes.key": "a"}, {"attributes.key": "b"}]},
        {"$not": {"attributes.key": "a"}},
    ],
)
async def test_invalid_attribute_filters_return_bad_request(model, builder, value):
    with pytest.raises(HTTPException) as caught:
        builder("workspace-a", await _parse(model, {"filter": json.dumps(value)}))
    assert caught.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("value,bag", [("0", "string"), (0, "number"), (False, "bool"), ("", "string")])
async def test_attribute_values_select_typed_bags_and_require_presence(value, bag):
    key = "label.'unsafe%()\\key"
    parsed = await _parse(SpanFilter, {"filter": json.dumps({"attributes": {key: value}, "session_id": "s"})})
    sql, parameters = _span_where(_span_filter("workspace-a", parsed))
    assert f"mapContains(attributes_{bag}, %(raw_attr_0_key)s)" in sql
    assert f"attributes_{bag}[%(raw_attr_0_key)s] = %(raw_attr_0_value)s" in sql
    assert key not in sql
    assert parameters["raw_attr_0_key"] == key
    assert parameters["raw_attr_0_value"] == value
    assert parameters["session_id"] == "s"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["in", "eq", "gte", "$eq", "$or"])
@pytest.mark.parametrize("bracket", [False, True])
async def test_operator_shaped_keys_are_literal_attributes(key, bracket):
    params = (
        {f"filter[attributes][{key}]": "relay"} if bracket else {"filter": json.dumps({"attributes": {key: "relay"}})}
    )
    filters = _span_filter("workspace-a", await _parse(SpanFilter, params))
    assert [(item.key, item.value) for item in filters.raw_attribute_filters] == [(key, "relay")]


@pytest.mark.asyncio
async def test_duplicate_key_comparisons_are_not_overwritten():
    parsed = await _parse(
        SpanFilter, {"filter": json.dumps({"$and": [{"attributes.key": "a"}, {"attributes.key": "b"}]})}
    )
    sql, parameters = _span_where(_span_filter("workspace-a", parsed))
    assert "raw_attr_0_value" in sql and "raw_attr_1_value" in sql
    assert parameters["raw_attr_0_value"] == "a"
    assert parameters["raw_attr_1_value"] == "b"


@pytest.mark.asyncio
async def test_trace_matching_is_scoped_and_deduplicated_before_pagination():
    parsed = await _parse(
        TraceFilter,
        {
            "filter": json.dumps(
                {
                    "attributes": {"label.source": "relay", "label.task": "pick-place"},
                    "session_id": "session-a",
                    "id": "trace-a",
                    "status": "success",
                }
            )
        },
    )
    sql, parameters = _trace_index_sql(
        "trace_index", _trace_filter("workspace-a", parsed), mode="summary", spans_table="spans"
    )
    assert "(trace_roots.source_format, trace_roots.trace_id, trace_roots.session_id) IN" in sql
    assert "SELECT source_format, trace_id, session_id FROM spans FINAL" in sql
    span_where = sql.split("FROM spans FINAL", 1)[1].split("ORDER BY", 1)[0]
    assert "workspace = %(workspace)s AND is_deleted = 0" in span_where
    assert "session_id = %(session_id)s" in span_where
    assert "trace_id IN %(trace_ids)s" in span_where
    assert "root_status" not in span_where
    assert "raw_attr_0_value" in span_where and "raw_attr_1_value" in span_where
    assert "sumIf" not in sql
    assert parameters["workspace"] == "workspace-a"
    assert "FROM trace_index AS trace_roots FINAL" in sql
    assert "session_id IN (SELECT session_id FROM attribute_trace_candidates)" in span_where
    assert "trace_id IN (SELECT trace_id FROM attribute_trace_candidates)" in span_where
    assert "(SELECT source_format, trace_id, session_id FROM attribute_trace_candidates)" in span_where


@pytest.mark.asyncio
@pytest.mark.parametrize("model,builder", [(SpanFilter, _span_filter), (TraceFilter, _trace_filter)])
@pytest.mark.parametrize("value", ["", "a,b", "{literal}", "[literal]"])
async def test_special_literal_strings_require_top_level_json(model, builder, value):
    with pytest.raises(HTTPException) as caught:
        builder("workspace-a", await _parse(model, {"filter[attributes][k]": value}))
    assert caught.value.status_code == 400
    filters = builder("workspace-a", await _parse(model, {"filter": json.dumps({"attributes": {"k": value}})}))
    assert filters.raw_attribute_filters[0].value == value


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [5, False])
async def test_deep_object_transport_does_not_preserve_numeric_or_boolean_types(value):
    wire_value = "false" if value is False else "5"
    bracket = _span_filter("workspace-a", await _parse(SpanFilter, {"filter[attributes][k]": wire_value}))
    typed = _span_filter("workspace-a", await _parse(SpanFilter, {"filter": json.dumps({"attributes": {"k": value}})}))
    assert isinstance(bracket.raw_attribute_filters[0].value, str)
    assert bracket.raw_attribute_filters[0].value == wire_value
    assert not isinstance(typed.raw_attribute_filters[0].value, str)
    assert typed.raw_attribute_filters[0].value == value


@pytest.mark.parametrize("model", [SpanFilter, TraceFilter])
def test_schema_documents_deep_object_transport_limitations(model):
    attributes = model.model_json_schema()["properties"]["attributes"]
    assert "top-level JSON-encoded filter" in attributes["description"]
    assert "generated web SDK" in attributes["description"]
    assert "empty or comma-containing" in attributes["description"]
