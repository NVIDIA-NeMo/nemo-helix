# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Attribute filtering against real ClickHouse, including child-span trace matching."""

import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize("mode", ["summary", "preview", "detailed"])
def test_attribute_filters_match_one_span_and_keep_full_trace_rollups(
    client: TestClient, make_otlp_request, mode, clickhouse_client, run_async
):
    base_ns = int(datetime.now(timezone.utc).timestamp() * 1_000_000_000)
    specs = []
    # Same trace ID across sessions: only matching sessions 'a' and 'd' may be returned.
    # 'b' splits pairs across two spans, which must not satisfy the filter.
    for session, pairs in [
        (
            "a",
            [
                {},
                {"label.source": "relay", "label.task": "pick-place"},
                {},
                {"label.source": "relay", "label.task": "pick-place"},
            ],
        ),
        ("b", [{"label.source": "relay"}, {"label.task": "pick-place"}]),
        ("c", [{"label.source": "relay", "label.task": "other"}]),
        ("d", [{"label.source": "relay", "label.task": "pick-place"}]),
    ]:
        root_id = f"{len(specs) + 1:016x}"
        for index, attributes in enumerate(pairs):
            spec = {
                "name": f"{session}-{index}",
                "span_id": f"{len(specs) + 1:016x}",
                "start_time_unix_nano": base_ns + len(specs) * 1_000_000,
                "attributes": {
                    "gen_ai.conversation.id": session,
                    "openinference.span.kind": "AGENT" if index == 0 else "LLM",
                    **attributes,
                },
            }
            if index:
                spec["parent_span_id"] = root_id
            if session == "a" and index == 2:
                spec["attributes"]["gen_ai.usage.input_tokens"] = 7
            specs.append(spec)
    response = client.post(
        "/apis/intake/v2/workspaces/default/ingest/otlp/v1/traces",
        content=make_otlp_request(specs),
        headers={"Content-Type": "application/x-protobuf"},
    )
    assert response.status_code == 200, response.text
    # A root with the same session/trace but a different source has no matching
    # span. It must not borrow the otel child's attributes through an incomplete join.
    table = f"{clickhouse_client.database}.trace_index"
    run_async(
        clickhouse_client.command(
            f"INSERT INTO {table} SELECT * REPLACE ('atif' AS source_format) FROM {table} FINAL "
            "WHERE session_id = 'a' AND source_format = 'otel'"
        )
    )
    criteria = {"attributes": {"label.source": "relay", "label.task": "pick-place"}}
    params = {"filter": json.dumps(criteria), "mode": mode, "page_size": 1, "sort": "started_at"}
    spans = client.get("/apis/intake/v2/workspaces/default/spans", params=params)
    assert spans.status_code == 200, spans.text
    assert spans.json()["pagination"]["total_results"] == 3
    assert spans.json()["data"][0]["name"] == "a-1"
    traces = client.get("/apis/intake/v2/workspaces/default/traces", params=params)
    assert traces.status_code == 200, traces.text
    assert traces.json()["pagination"]["total_results"] == 2
    trace = traces.json()["data"][0]
    assert trace["session_id"] == "a"
    assert trace["name"] == "a-0"
    if mode != "summary":
        assert trace["span_count"] == 4
        assert trace["input_tokens"] == 7  # From a span that did not match the attributes.
    groups = client.get(
        "/apis/intake/v2/workspaces/default/spans/groups",
        params={
            "filter": json.dumps(criteria),
            "by": "session_id",
        },
    )
    assert groups.status_code == 200, groups.text
    assert groups.json()["data"][0]["group"] == {"session_id": "a"}
    assert groups.json()["data"][0]["span_count"] == 2
    second_page = client.get("/apis/intake/v2/workspaces/default/traces", params={**params, "page": 2})
    assert second_page.status_code == 200, second_page.text
    assert [item["session_id"] for item in second_page.json()["data"]] == ["d"]
    empty_page = client.get("/apis/intake/v2/workspaces/default/traces", params={**params, "page": 3})
    assert empty_page.status_code == 200, empty_page.text
    assert empty_page.json()["data"] == []
    assert empty_page.json()["pagination"]["total_results"] == 2
    metrics = client.get(
        "/apis/intake/v2/workspaces/default/traces/metrics",
        params={"filter": json.dumps(criteria), "bucket": "total"},
    )
    assert metrics.status_code == 200, metrics.text
    assert metrics.json()["data"][0]["run_count"] == 2
    assert metrics.json()["data"][0]["input_tokens"]["sum"] == 7


@pytest.mark.parametrize("value", [0, False, "0"])
def test_attribute_filter_preserves_types_and_excludes_missing_keys(client: TestClient, make_otlp_request, value):
    specs = [
        {
            "name": f"typed-{index}",
            "attributes": {
                "gen_ai.conversation.id": "typed-session",
                "label.value": item,
            },
        }
        for index, item in enumerate([0, False, "0"])
    ]
    specs.append({"name": "missing", "attributes": {"gen_ai.conversation.id": "typed-session"}})
    response = client.post(
        "/apis/intake/v2/workspaces/default/ingest/otlp/v1/traces",
        content=make_otlp_request(specs),
        headers={"Content-Type": "application/x-protobuf"},
    )
    assert response.status_code == 200, response.text
    spans = client.get(
        "/apis/intake/v2/workspaces/default/spans",
        params={
            "filter": json.dumps({"attributes": {"label.value": value}}),
        },
    )
    assert spans.status_code == 200, spans.text
    expected = "typed-1" if isinstance(value, bool) else "typed-2" if isinstance(value, str) else "typed-0"
    assert [span["name"] for span in spans.json()["data"]] == [expected]


def test_attribute_filters_do_not_match_superseded_span_versions(client: TestClient, make_otlp_request):
    now = int(datetime.now(timezone.utc).timestamp() * 1_000_000_000)
    spec = {
        "span_id": "0000000000000001",
        "start_time_unix_nano": now,
        "attributes": {"gen_ai.conversation.id": "updated", "label.source": "old"},
    }
    for source in ["old", "new"]:
        spec["attributes"]["label.source"] = source
        response = client.post(
            "/apis/intake/v2/workspaces/default/ingest/otlp/v1/traces",
            content=make_otlp_request([spec]),
            headers={"Content-Type": "application/x-protobuf"},
        )
        assert response.status_code == 200, response.text
    for resource in ["spans", "traces"]:
        response = client.get(
            f"/apis/intake/v2/workspaces/default/{resource}",
            params={
                "filter": json.dumps({"attributes": {"label.source": "old"}}),
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["pagination"]["total_results"] == 0


def test_deleted_child_and_other_workspace_cannot_match_trace_attributes(
    client: TestClient, make_otlp_request, clickhouse_client, run_async
):
    specs = [
        {
            "name": "root",
            "span_id": "0000000000000001",
            "attributes": {
                "gen_ai.conversation.id": "deleted-child",
            },
        },
        {
            "name": "child",
            "span_id": "0000000000000002",
            "parent_span_id": "0000000000000001",
            "attributes": {"gen_ai.conversation.id": "deleted-child", "label.source": "relay"},
        },
    ]
    response = client.post(
        "/apis/intake/v2/workspaces/default/ingest/otlp/v1/traces",
        content=make_otlp_request(specs),
        headers={"Content-Type": "application/x-protobuf"},
    )
    assert response.status_code == 200, response.text
    table = f"{clickhouse_client.database}.spans"
    # Keep a live matching span in another workspace, then tombstone the local child.
    run_async(
        clickhouse_client.command(
            f"INSERT INTO {table} SELECT * REPLACE ('other' AS workspace) FROM {table} FINAL "
            "WHERE external_span_id = '0000000000000002'"
        )
    )
    run_async(
        clickhouse_client.command(
            f"INSERT INTO {table} SELECT * REPLACE (event_ts + INTERVAL 1 MILLISECOND AS event_ts, "
            f"1 AS is_deleted) FROM {table} FINAL WHERE workspace = 'default' "
            "AND external_span_id = '0000000000000002'"
        )
    )
    for resource in ["spans", "traces"]:
        response = client.get(
            f"/apis/intake/v2/workspaces/default/{resource}",
            params={
                "filter": json.dumps({"attributes": {"label.source": "relay"}}),
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["pagination"]["total_results"] == 0
    # Attribute filtering must not have deleted or hidden the root trace itself.
    response = client.get("/apis/intake/v2/workspaces/default/traces", params={"mode": "summary"})
    assert response.status_code == 200, response.text
    assert response.json()["pagination"]["total_results"] == 1
