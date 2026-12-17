# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wire-level tests for ``nemo intake`` against a scripted typed client."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from nemo_helix_ext.cli.core.context import CLIContext
from nhx.intake.cli import IntakeCLI

WS = "/apis/intake/v2/workspaces/default"

TRACE = {
    "id": "trace-1",
    "root_span_id": "span-1",
    "session_id": "sess-1",
    "workspace": "default",
    "name": "run",
    "started_at": "2026-01-01T00:00:00Z",
    "status": "success",
}
SPAN = {
    "span_id": "span-1",
    "session_id": "sess-1",
    "workspace": "default",
    "kind": "LLM",
    "name": "chat",
    "source": "otel",
    "trace_id": "trace-1",
    "started_at": "2026-01-01T00:00:00Z",
    "status": "success",
    "ingested_at": "2026-01-01T00:00:01Z",
}
SPAN_GROUP = {"group": {"trace_id": "trace-1"}, "span_count": 3, "started_at": "2026-01-01T00:00:00Z"}
SESSION = {
    "id": "sess-1",
    "workspace": "default",
    "started_at": "2026-01-01T00:00:00Z",
    "status": "success",
    "trace_count": 1,
    "span_count": 3,
}
ANNOTATION = {
    "kind": "note",
    "annotation_id": "ann-1",
    "workspace": "default",
    "session_id": "sess-1",
    "text": "looks good",
    "created_at": "2026-01-01T00:00:00Z",
    "ingested_at": "2026-01-01T00:00:00Z",
}
EVALUATOR_RESULT = {
    "evaluator_result_id": "eval-1",
    "span_id": "span-1",
    "session_id": "sess-1",
    "workspace": "default",
    "name": "faithfulness/v1",
    "value": 0.9,
    "data_type": "NUMERIC",
    "created_at": "2026-01-01T00:00:00Z",
    "ingested_at": "2026-01-01T00:00:00Z",
}
TRACE_METRICS = {
    "bucket": "day",
    "timezone": "UTC",
    "data": [
        {
            "bucket_start": "2026-01-01T00:00:00Z",
            "run_count": 2,
            "failed_run_count": 0,
            "input_tokens": {"sum": 10},
            "output_tokens": {"sum": 5},
            "cached_tokens": {},
            "total_tokens": {"sum": 15},
            "cost_usd": {"sum": 0.01},
            "latency_ms": {"mean": 120.0},
        }
    ],
}


EVALUATION_COMPARE = {
    "workspace": "default",
    "baseline": "base-eval",
    "candidate": "cand-eval",
    "metric": "evaluators.accuracy",
    "higher_is_better": True,
    "n_pairs": 2,
    "better": 2,
    "same": 0,
    "worse": 0,
    "mean_paired_difference": 0.375,
    "interval_low": 0.25,
    "interval_high": 0.5,
    "p_candidate_better": 1.0,
    "interval_caveat": "Only 2 paired test cases: this 95% bootstrap interval is a weak estimate.",
}


def test_plugin_metadata() -> None:
    assert IntakeCLI.name == "intake"
    assert IntakeCLI.description == "Intake operations."
    groups = {group.name for group in IntakeCLI().get_cli().registered_groups}
    assert groups == {"annotations", "evaluations", "evaluator-results", "ingest", "sessions", "spans", "traces"}


# ---------------------------------------------------------------------------
# traces
# ---------------------------------------------------------------------------


def test_traces_get(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["traces", "get", "trace-1", "--mode", "summary"], [httpx.Response(200, json=TRACE)]
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.method == "GET"
    assert recorder.last.url.path == f"{WS}/traces/trace-1"
    assert dict(recorder.last.url.params) == {"mode": "summary"}
    assert json.loads(result.stdout)["id"] == "trace-1"


def test_traces_get_without_mode_sends_no_query(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["traces", "get", "trace-1", "--workspace", "other"], [httpx.Response(200, json=TRACE)]
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.url.path == "/apis/intake/v2/workspaces/other/traces/trace-1"
    assert dict(recorder.last.url.params) == {}


def test_traces_get_not_found(intake_cli) -> None:
    result, _ = intake_cli.run(
        ["traces", "get", "nope"], [httpx.Response(404, json={"detail": "Trace default/nope not found"})]
    )

    assert result.exit_code == 3
    assert "Not found: (404) Trace default/nope not found" in result.stderr


def test_traces_get_without_workspace_is_usage_error(intake_cli) -> None:
    result, recorder = intake_cli.run(["traces", "get", "trace-1"], workspace=None)

    assert result.exit_code == 2
    assert "Missing workspace" in result.stderr
    assert recorder.requests == []


def test_traces_list_filters_mode_sort_and_pages(intake_cli) -> None:
    result, recorder = intake_cli.run(
        [
            "traces",
            "list",
            "--filter.agent-name",
            "bot",
            "--filter.status",
            "success",
            "--mode",
            "detailed",
            "--sort",
            "-started_at",
            "--page",
            "1",
            "--page-size",
            "1",
        ],
        [intake_cli.page([TRACE], 1, 3)],
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.url.path == f"{WS}/traces"
    params = dict(recorder.last.url.params)
    assert json.loads(params.pop("filter")) == {"agent_name": "bot", "status": "success"}
    assert params == {"mode": "detailed", "sort": "-started_at", "page": "1", "page_size": "1"}
    body = json.loads(result.stdout)
    assert [item["id"] for item in body["data"]] == ["trace-1"]
    assert body["pagination"]["total_pages"] == 3
    assert "More pages" in result.stderr


def test_traces_list_json_filter_with_started_at_range(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["traces", "list", "--filter", '{"started_at": {"gte": "2026-01-01T00:00:00Z"}}', "--filter.id", "trace-1"],
        [intake_cli.page([TRACE], 1, 1)],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(dict(recorder.last.url.params)["filter"]) == {
        "started_at": {"gte": "2026-01-01T00:00:00Z"},
        "id": "trace-1",
    }


def test_traces_list_all_pages(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["traces", "list", "--page-size", "1", "--all-pages"],
        [intake_cli.page([TRACE], 1, 2), intake_cli.page([{**TRACE, "id": "trace-2"}], 2, 2)],
    )

    assert result.exit_code == 0, result.output
    assert [dict(r.url.params).get("page") for r in recorder.requests] == [None, "2"]
    body = json.loads(result.stdout)
    assert [item["id"] for item in body["data"]] == ["trace-1", "trace-2"]
    assert "More pages" not in result.stderr


def test_traces_list_table_default_columns(intake_cli) -> None:
    result, _ = intake_cli.run(["traces", "list", "-f", "table"], [intake_cli.page([TRACE], 1, 1)])

    assert result.exit_code == 0, result.output
    output = result.stdout.lower()
    assert "name" in output and "workspace" in output
    assert "session_id" not in output and "status" not in output


def test_traces_list_stream_requires_json(intake_cli) -> None:
    result, recorder = intake_cli.run(["traces", "list", "--stream", "-f", "table"])

    assert result.exit_code == 2
    assert recorder.requests == []


def test_traces_get_metrics(intake_cli) -> None:
    result, recorder = intake_cli.run(
        [
            "traces",
            "get-metrics",
            "--bucket",
            "day",
            "--timezone",
            "America/Los_Angeles",
            "--filter.agent-name",
            "bot",
        ],
        [httpx.Response(200, json=TRACE_METRICS)],
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.method == "GET"
    assert recorder.last.url.path == f"{WS}/traces/metrics"
    params = dict(recorder.last.url.params)
    assert json.loads(params.pop("filter")) == {"agent_name": "bot"}
    assert params == {"bucket": "day", "timezone": "America/Los_Angeles"}
    body = json.loads(result.stdout)
    assert body["bucket"] == "day"
    assert body["data"][0]["run_count"] == 2


def test_traces_get_metrics_bad_timezone_maps_to_remote_error(intake_cli) -> None:
    result, _ = intake_cli.run(
        ["traces", "get-metrics", "--timezone", "Mars/Olympus"],
        [httpx.Response(400, json={"detail": "Unknown timezone: Mars/Olympus"})],
    )

    assert result.exit_code == 3
    assert "Bad request: (400) Unknown timezone: Mars/Olympus" in result.stderr


TRANSCRIPT_SPANS = [
    {**SPAN, "span_id": "root", "kind": "AGENT", "name": "agent", "input": "agent input"},
    {
        **SPAN,
        "span_id": "llm-1",
        "parent_span_id": "root",
        "model": "gpt-4o",
        "started_at": "2026-01-01T00:00:01Z",
        "ended_at": "2026-01-01T00:00:01.250Z",
        "input_tokens": 10,
        "output_tokens": 5,
        "input": "What is the weather?",
        "output": "call get_weather",
    },
    {
        **SPAN,
        "span_id": "tool-1",
        "parent_span_id": "root",
        "kind": "TOOL",
        "name": "tool",
        "tool_name": "get_weather",
        "started_at": "2026-01-01T00:00:02Z",
        "ended_at": "2026-01-01T00:00:03.500Z",
        "input": '{"city": "Paris"}',
        "output": "sunny " * 20,
    },
]


def test_traces_show_renders_llm_and_tool_spans_in_order(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["traces", "show", "trace-1", "--max-chars", "12"],
        [httpx.Response(200, json=TRACE), intake_cli.page(TRANSCRIPT_SPANS, 1, 1, page_size=1000)],
        output_format="table",
    )

    assert result.exit_code == 0, result.output
    trace_request, spans_request = recorder.requests
    assert trace_request.url.path == f"{WS}/traces/trace-1"
    assert dict(trace_request.url.params) == {"mode": "summary"}
    assert spans_request.url.path == f"{WS}/spans"
    params = dict(spans_request.url.params)
    assert json.loads(params.pop("filter")) == {"trace_id": "trace-1"}
    assert params == {"sort": "started_at", "mode": "detailed", "page_size": "1000"}

    out = result.stdout
    assert "Trace trace-1 · run · success" in out
    assert "2 of 3 spans shown (LLM, TOOL)" in out
    assert "hidden: 1 AGENT (add them with --kinds, or --kinds all)" in out
    assert "agent input" not in out
    assert "[1] LLM chat · gpt-4o · 250ms · tokens in 10 / out 5" in out
    assert "    input: What is the …" in out
    assert "[2] TOOL get_weather · 1.50s" in out
    assert '    args: {"city": "Pa…' in out
    assert "    result: sunny sunny …" in out
    assert out.index("[1] LLM") < out.index("[2] TOOL")


def test_traces_show_json_has_same_blocks_and_bound(intake_cli) -> None:
    result, _ = intake_cli.run(
        ["traces", "show", "trace-1", "--max-chars", "12", "-f", "json"],
        [httpx.Response(200, json=TRACE), intake_cli.page(TRANSCRIPT_SPANS, 1, 1, page_size=1000)],
    )

    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert body["trace_id"] == "trace-1"
    assert body["span_count"] == 3
    assert body["kinds"] == ["LLM", "TOOL"]
    assert body["hidden_kinds"] == {"AGENT": 1}
    assert body["max_chars"] == 12
    llm, tool = body["blocks"]
    assert (llm["span_id"], llm["kind"], llm["model"]) == ("llm-1", "LLM", "gpt-4o")
    assert llm["duration_ms"] == 250
    assert (llm["input_tokens"], llm["output_tokens"]) == (10, 5)
    assert llm["input"] == "What is the " and llm["input_truncated"] is True
    assert (tool["span_id"], tool["kind"], tool["tool_name"]) == ("tool-1", "TOOL", "get_weather")
    assert tool["output"] == "sunny sunny " and tool["output_truncated"] is True


def test_traces_show_no_truncate_returns_full_payloads(intake_cli) -> None:
    result, _ = intake_cli.run(
        ["traces", "show", "trace-1", "--no-truncate", "-f", "json"],
        [httpx.Response(200, json=TRACE), intake_cli.page(TRANSCRIPT_SPANS, 1, 1, page_size=1000)],
    )

    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert body["max_chars"] is None
    assert body["blocks"][1]["output"] == "sunny " * 20
    assert body["blocks"][1]["output_truncated"] is False


def test_traces_show_pages_every_span(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["traces", "show", "trace-1", "-f", "json"],
        [
            httpx.Response(200, json=TRACE),
            intake_cli.page([TRANSCRIPT_SPANS[1]], 1, 2),
            intake_cli.page([TRANSCRIPT_SPANS[2]], 2, 2),
        ],
    )

    assert result.exit_code == 0, result.output
    assert dict(recorder.last.url.params)["page"] == "2"
    assert [block["span_id"] for block in json.loads(result.stdout)["blocks"]] == ["llm-1", "tool-1"]


def test_traces_show_without_transcript_spans(intake_cli) -> None:
    result, _ = intake_cli.run(
        ["traces", "show", "trace-1"],
        [httpx.Response(200, json=TRACE), intake_cli.page([TRANSCRIPT_SPANS[0]], 1, 1)],
        output_format="table",
    )

    assert result.exit_code == 0, result.output
    assert "0 of 1 spans shown" in result.stdout
    assert "No spans of the selected kinds in this trace." in result.stdout


def test_traces_show_kinds_selects_extra_kinds(intake_cli) -> None:
    retriever = {
        **SPAN,
        "span_id": "retrieve-1",
        "kind": "RETRIEVER",
        "name": "vector-retrieve",
        "started_at": "2026-01-01T00:00:00.500Z",
        "input": "weather paris",
    }
    spans = [TRANSCRIPT_SPANS[0], retriever, *TRANSCRIPT_SPANS[1:]]
    result, _ = intake_cli.run(
        ["traces", "show", "trace-1", "--kinds", " retriever, llm ,LLM", "-f", "json"],
        [httpx.Response(200, json=TRACE), intake_cli.page(spans, 1, 1, page_size=1000)],
    )

    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert body["kinds"] == ["RETRIEVER", "LLM"]
    assert [block["span_id"] for block in body["blocks"]] == ["retrieve-1", "llm-1"]
    assert body["hidden_kinds"] == {"AGENT": 1, "TOOL": 1}


@pytest.mark.parametrize("kinds", ["all", "LLM,all"])
def test_traces_show_kinds_all_shows_every_span(intake_cli, kinds: str) -> None:
    result, _ = intake_cli.run(
        ["traces", "show", "trace-1", "--kinds", kinds],
        [httpx.Response(200, json=TRACE), intake_cli.page(TRANSCRIPT_SPANS, 1, 1, page_size=1000)],
        output_format="table",
    )

    assert result.exit_code == 0, result.output
    assert "3 of 3 spans shown (all kinds)" in result.stdout
    assert "hidden:" not in result.stdout
    assert "[1] AGENT agent" in result.stdout
    assert "    input: agent input" in result.stdout


def test_traces_show_kinds_rejects_empty_list(intake_cli) -> None:
    result, recorder = intake_cli.run(["traces", "show", "trace-1", "--kinds", " , "])

    assert result.exit_code == 2
    assert "--kinds" in result.stderr
    assert recorder.requests == []


def test_traces_show_tool_name_selects_genai_tool_spans(intake_cli) -> None:
    # OTel GenAI execute_tool spans are stored as UNKNOWN but keep gen_ai.tool.name as tool_name.
    genai_tool = {**TRANSCRIPT_SPANS[2], "kind": "UNKNOWN", "name": "execute_tool get_weather"}
    unknown = {**SPAN, "span_id": "mystery", "kind": "UNKNOWN", "started_at": "2026-01-01T00:00:04Z"}
    result, _ = intake_cli.run(
        ["traces", "show", "trace-1"],
        [
            httpx.Response(200, json=TRACE),
            intake_cli.page([TRANSCRIPT_SPANS[1], genai_tool, unknown], 1, 1, page_size=1000),
        ],
        output_format="table",
    )

    assert result.exit_code == 0, result.output
    assert "2 of 3 spans shown (LLM, TOOL)" in result.stdout
    assert "hidden: 1 UNKNOWN" in result.stdout
    assert "[2] UNKNOWN get_weather · 1.50s" in result.stdout
    assert '    args: {"city": "Paris"}' in result.stdout


def test_traces_show_tool_name_on_llm_span_stays_a_model_turn(intake_cli) -> None:
    llm = {**TRANSCRIPT_SPANS[1], "tool_name": "get_weather"}
    result, _ = intake_cli.run(
        ["traces", "show", "trace-1", "--kinds", "TOOL"],
        [httpx.Response(200, json=TRACE), intake_cli.page([llm], 1, 1, page_size=1000)],
        output_format="table",
    )

    assert result.exit_code == 0, result.output
    assert "0 of 1 spans shown (TOOL)" in result.stdout
    assert "hidden: 1 LLM" in result.stdout


def test_traces_show_llm_message_list_shows_last_message(intake_cli) -> None:
    messages = {
        "messages": [
            {"role": "system", "content": "You are a helpful assistant. " * 10},
            {"role": "assistant", "content": "Earlier answer."},
            {"role": "user", "content": [{"type": "text", "text": "And the weather in Paris?"}]},
        ]
    }
    span = {**TRANSCRIPT_SPANS[1], "input": json.dumps(messages)}
    responses = [httpx.Response(200, json=TRACE), intake_cli.page([span], 1, 1, page_size=1000)]

    text, _ = intake_cli.run(["traces", "show", "trace-1", "--max-chars", "20"], responses, output_format="table")
    assert text.exit_code == 0, text.output
    assert "    input (3 messages, last shown) user: And the weather in P…" in text.stdout
    assert "You are a helpful" not in text.stdout

    responses = [httpx.Response(200, json=TRACE), intake_cli.page([span], 1, 1, page_size=1000)]
    as_json, _ = intake_cli.run(["traces", "show", "trace-1", "--max-chars", "20", "-f", "json"], responses)
    assert as_json.exit_code == 0, as_json.output
    (block,) = json.loads(as_json.stdout)["blocks"]
    assert block["input"] == '{"messages": [{"role' and block["input_truncated"] is True
    assert block["input_last_message"] == {
        "role": "user",
        "content": "And the weather in P",
        "content_truncated": True,
        "message_count": 3,
    }


@pytest.mark.parametrize(
    "span_input",
    [
        "plain prompt text",
        '{"messages": "not a list"}',
        '{"messages": []}',
        '[{"role": "user", "content": {"unexpected": "shape"}}]',
        '{"messages": [{"content": "no role"}]}',
    ],
)
def test_traces_show_falls_back_to_raw_input(intake_cli, span_input: str) -> None:
    span = {**TRANSCRIPT_SPANS[1], "input": span_input}
    result, _ = intake_cli.run(
        ["traces", "show", "trace-1", "-f", "json"],
        [httpx.Response(200, json=TRACE), intake_cli.page([span], 1, 1, page_size=1000)],
    )

    assert result.exit_code == 0, result.output
    (block,) = json.loads(result.stdout)["blocks"]
    assert block["input"] == span_input
    assert block["input_last_message"] is None


def test_traces_show_tool_input_is_never_parsed_as_messages(intake_cli) -> None:
    span = {**TRANSCRIPT_SPANS[2], "input": '{"messages": [{"role": "user", "content": "hi"}]}'}
    result, _ = intake_cli.run(
        ["traces", "show", "trace-1"],
        [httpx.Response(200, json=TRACE), intake_cli.page([span], 1, 1, page_size=1000)],
        output_format="table",
    )

    assert result.exit_code == 0, result.output
    assert '    args: {"messages": [{"role": "user", "content": "hi"}]}' in result.stdout


def test_traces_show_output_schema_needs_no_trace_or_api(intake_cli) -> None:
    result, recorder = intake_cli.run(["traces", "show", "--output-schema"], workspace=None)

    assert result.exit_code == 0, result.output
    assert recorder.requests == []
    schema = json.loads(result.stdout)
    assert schema["title"] == "Transcript"
    assert {"blocks", "kinds", "hidden_kinds", "max_chars"} <= set(schema["properties"])


def test_traces_show_output_schema_matches_json_output(intake_cli) -> None:
    schema_result, _ = intake_cli.run(["traces", "show", "--output-schema"])
    schema = json.loads(schema_result.stdout)
    result, _ = intake_cli.run(
        ["traces", "show", "trace-1", "-f", "json"],
        [httpx.Response(200, json=TRACE), intake_cli.page(TRANSCRIPT_SPANS, 1, 1, page_size=1000)],
    )

    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert set(body) == set(schema["properties"])
    assert set(body["blocks"][0]) == set(schema["$defs"]["TranscriptBlock"]["properties"])


def test_traces_show_not_found(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["traces", "show", "nope"], [httpx.Response(404, json={"detail": "Trace default/nope not found"})]
    )

    assert result.exit_code == 3
    assert "Not found: (404) Trace default/nope not found" in result.stderr
    assert len(recorder.requests) == 1


# ---------------------------------------------------------------------------
# spans
# ---------------------------------------------------------------------------


def test_spans_list(intake_cli) -> None:
    result, recorder = intake_cli.run(
        [
            "spans",
            "list",
            "--filter.trace-id",
            "trace-1",
            "--filter.kind",
            "LLM",
            "--filter.model",
            "m",
            "--mode",
            "summary",
            "--page-size",
            "1",
        ],
        [intake_cli.page([SPAN], 1, 2)],
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.url.path == f"{WS}/spans"
    params = dict(recorder.last.url.params)
    assert json.loads(params.pop("filter")) == {"trace_id": "trace-1", "kind": "LLM", "model": "m"}
    assert params == {"mode": "summary", "page_size": "1"}
    assert [item["span_id"] for item in json.loads(result.stdout)["data"]] == ["span-1"]
    assert "More pages" in result.stderr


def test_spans_list_all_pages(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["spans", "list", "--all-pages"],
        [intake_cli.page([SPAN], 1, 2), intake_cli.page([{**SPAN, "span_id": "span-2"}], 2, 2)],
    )

    assert result.exit_code == 0, result.output
    assert len(recorder.requests) == 2
    assert [item["span_id"] for item in json.loads(result.stdout)["data"]] == ["span-1", "span-2"]


def test_spans_get(intake_cli) -> None:
    result, recorder = intake_cli.run(["spans", "get", "span-1"], [httpx.Response(200, json=SPAN)])

    assert result.exit_code == 0, result.output
    assert recorder.last.method == "GET"
    assert recorder.last.url.path == f"{WS}/spans/span-1"
    assert json.loads(result.stdout)["span_id"] == "span-1"


def test_spans_get_not_found(intake_cli) -> None:
    result, _ = intake_cli.run(
        ["spans", "get", "nope"], [httpx.Response(404, json={"detail": "Span default/nope not found"})]
    )

    assert result.exit_code == 3
    assert "Not found: (404)" in result.stderr


def test_spans_groups_list_requires_by(intake_cli) -> None:
    result, recorder = intake_cli.run(["spans", "groups", "list"])

    assert result.exit_code == 2
    assert "<BY>" in result.stderr
    assert recorder.requests == []


def test_spans_groups_list(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["spans", "groups", "list", "--by", "trace_id", "--sort", "-started_at", "--filter.session-id", "sess-1"],
        [intake_cli.page([SPAN_GROUP], 1, 1)],
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.url.path == f"{WS}/spans/groups"
    params = dict(recorder.last.url.params)
    assert json.loads(params.pop("filter")) == {"session_id": "sess-1"}
    assert params == {"by": "trace_id", "sort": "-started_at"}
    assert json.loads(result.stdout)["data"][0]["span_count"] == 3
    assert "More pages" not in result.stderr


def test_spans_groups_list_all_pages(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["spans", "groups", "list", "--by", "session_id", "--all-pages"],
        [intake_cli.page([SPAN_GROUP], 1, 2), intake_cli.page([SPAN_GROUP], 2, 2)],
    )

    assert result.exit_code == 0, result.output
    assert [dict(r.url.params)["by"] for r in recorder.requests] == ["session_id", "session_id"]
    assert [dict(r.url.params).get("page") for r in recorder.requests] == [None, "2"]
    assert len(json.loads(result.stdout)["data"]) == 2


def test_spans_evaluator_results_list_is_not_paginated(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["spans", "evaluator-results", "list", "span-1"], [httpx.Response(200, json=[EVALUATOR_RESULT])]
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.method == "GET"
    assert recorder.last.url.path == f"{WS}/spans/span-1/evaluator-results"
    assert dict(recorder.last.url.params) == {}
    assert json.loads(result.stdout) == [
        {**EVALUATOR_RESULT, "status": "SCORED", "string_value": None, "comment": None, "created_by": None}
    ]


def test_spans_evaluator_results_list_table(intake_cli) -> None:
    result, _ = intake_cli.run(
        ["spans", "evaluator-results", "list", "span-1", "-f", "table"], [httpx.Response(200, json=[EVALUATOR_RESULT])]
    )

    assert result.exit_code == 0, result.output
    assert "faithfulness/v1" in result.stdout


# ---------------------------------------------------------------------------
# sessions
# ---------------------------------------------------------------------------


def test_sessions_get(intake_cli) -> None:
    result, recorder = intake_cli.run(["sessions", "get", "sess-1"], [httpx.Response(200, json=SESSION)])

    assert result.exit_code == 0, result.output
    assert recorder.last.url.path == f"{WS}/sessions/sess-1"
    assert json.loads(result.stdout)["trace_count"] == 1


def test_sessions_get_code_output(intake_cli) -> None:
    result, recorder = intake_cli.run(["sessions", "get", "sess-1", "-f", "code"])

    assert result.exit_code == 0, result.output
    assert recorder.requests == []
    assert 'response = client.get_session(id="sess-1")' in result.stdout


def test_evaluations_compare(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["evaluations", "compare", "base-eval", "cand-eval", "--metric", "evaluators.accuracy"],
        [httpx.Response(200, json=EVALUATION_COMPARE)],
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.method == "GET"
    assert recorder.last.url.path == f"{WS}/evaluations/compare"
    assert dict(recorder.last.url.params) == {
        "baseline": "base-eval",
        "candidate": "cand-eval",
        "metric": "evaluators.accuracy",
    }
    body = json.loads(result.stdout)
    assert (body["better"], body["same"], body["worse"]) == (2, 0, 0)


def test_evaluations_compare_without_metric_is_usage_error(intake_cli) -> None:
    result, recorder = intake_cli.run(["evaluations", "compare", "base-eval", "cand-eval"])

    assert result.exit_code == 2
    assert "METRIC" in result.stderr
    assert recorder.requests == []


def test_evaluations_compare_maps_remote_errors(intake_cli) -> None:
    result, _ = intake_cli.run(
        [
            "evaluations",
            "compare",
            "base-eval",
            "cand-eval",
            "--metric",
            "duration_ms",
            "--workspace",
            "other",
        ],
        [httpx.Response(400, json={"detail": "Unsupported metric 'duration_ms': use 'evaluators.<name>'."})],
    )

    assert result.exit_code == 3
    assert "Unsupported metric" in result.stderr


# ---------------------------------------------------------------------------
# annotations
# ---------------------------------------------------------------------------


def test_annotations_create_note(intake_cli) -> None:
    result, recorder = intake_cli.run(
        [
            "annotations",
            "create",
            "--kind",
            "note",
            "--session-id",
            "sess-1",
            "--text",
            "looks good",
            "--span-id",
            "span-1",
        ],
        [httpx.Response(201, json={**ANNOTATION, "span_id": "span-1"})],
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.method == "POST"
    assert recorder.last.url.path == f"{WS}/annotations"
    assert json.loads(recorder.last.content) == {
        "kind": "note",
        "session_id": "sess-1",
        "text": "looks good",
        "span_id": "span-1",
    }
    assert json.loads(result.stdout)["annotation_id"] == "ann-1"


def test_annotations_create_label_from_input_data(intake_cli) -> None:
    payload = {"kind": "label", "session_id": "sess-1", "value_type": "numeric", "value": 4, "name": "helpfulness"}
    result, recorder = intake_cli.run(
        ["annotations", "create", "--input-data", json.dumps(payload)],
        [httpx.Response(201, json={**ANNOTATION, **payload})],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(recorder.last.content) == payload


def test_annotations_create_numeric_label_from_flags_sends_number(intake_cli) -> None:
    result, recorder = intake_cli.run(
        [
            "annotations",
            "create",
            "helpfulness",
            "--kind",
            "label",
            "--session-id",
            "sess-1",
            "--value-type",
            "numeric",
            "--value",
            "4",
        ],
        [httpx.Response(201, json=ANNOTATION)],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(recorder.last.content) == {
        "kind": "label",
        "session_id": "sess-1",
        "value_type": "numeric",
        "value": 4.0,
        "name": "helpfulness",
    }


def test_annotations_create_numeric_label_flag_overrides_input_data_value(intake_cli) -> None:
    payload = {"kind": "label", "session_id": "sess-1", "value_type": "numeric", "value": 1, "name": "helpfulness"}
    result, recorder = intake_cli.run(
        ["annotations", "create", "--input-data", json.dumps(payload), "--value", "2.5"],
        [httpx.Response(201, json=ANNOTATION)],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(recorder.last.content)["value"] == 2.5


@pytest.mark.parametrize("bad_value", ["abc", "nan", "inf", ""])
def test_annotations_create_numeric_label_rejects_non_numeric_value(intake_cli, bad_value: str) -> None:
    result, recorder = intake_cli.run(
        [
            "annotations",
            "create",
            "helpfulness",
            "--kind",
            "label",
            "--session-id",
            "sess-1",
            "--value-type",
            "numeric",
            "--value",
            bad_value,
        ]
    )

    assert result.exit_code == 2
    assert "--value" in result.stderr
    assert recorder.requests == []


def test_annotations_create_numeric_label_rejects_non_finite_input_data_value(intake_cli) -> None:
    payload = "kind: label\nsession_id: sess-1\nvalue_type: numeric\nvalue: .inf\nname: helpfulness\n"
    result, recorder = intake_cli.run(["annotations", "create", "--input-data", payload])

    assert result.exit_code == 2
    assert "--value" in result.stderr
    assert recorder.requests == []


def test_annotations_create_feedback_value_is_not_coerced(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["annotations", "create", "--kind", "feedback", "--session-id", "sess-1", "--value", "positive"],
        [httpx.Response(201, json=ANNOTATION)],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(recorder.last.content)["value"] == "positive"


def test_annotations_create_positional_name_and_exist_ok(intake_cli) -> None:
    result, recorder = intake_cli.run(
        [
            "annotations",
            "create",
            "severity",
            "--kind",
            "label",
            "--session-id",
            "sess-1",
            "--value-type",
            "text",
            "--value",
            "high",
            "--exist-ok",
        ],
        [httpx.Response(201, json=ANNOTATION)],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(recorder.last.content) == {
        "kind": "label",
        "session_id": "sess-1",
        "value_type": "text",
        "value": "high",
        "name": "severity",
    }


def test_annotations_create_requires_kind_and_session(intake_cli) -> None:
    result, recorder = intake_cli.run(["annotations", "create", "--text", "hi"])

    assert result.exit_code == 2
    assert "--kind" in result.stderr and "--session-id" in result.stderr
    assert recorder.requests == []


def test_annotations_create_invalid_variant_is_usage_error(intake_cli) -> None:
    result, recorder = intake_cli.run(["annotations", "create", "--kind", "note", "--session-id", "sess-1"])

    assert result.exit_code == 2
    assert "Invalid input" in result.stderr
    assert recorder.requests == []


def test_annotations_list(intake_cli) -> None:
    result, recorder = intake_cli.run(
        [
            "annotations",
            "list",
            "--filter.kind",
            "note",
            "--filter.span-id",
            "span-1",
            "--sort",
            "created_at",
            "--page-size",
            "1",
        ],
        [intake_cli.page([ANNOTATION], 1, 2)],
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.url.path == f"{WS}/annotations"
    params = dict(recorder.last.url.params)
    assert json.loads(params.pop("filter")) == {"kind": "note", "span_id": "span-1"}
    assert params == {"sort": "created_at", "page_size": "1"}
    assert json.loads(result.stdout)["data"][0]["text"] == "looks good"
    assert "More pages" in result.stderr


def test_annotations_list_all_pages(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["annotations", "list", "--all-pages"],
        [intake_cli.page([ANNOTATION], 1, 2), intake_cli.page([{**ANNOTATION, "annotation_id": "ann-2"}], 2, 2)],
    )

    assert result.exit_code == 0, result.output
    assert len(recorder.requests) == 2
    assert [item["annotation_id"] for item in json.loads(result.stdout)["data"]] == ["ann-1", "ann-2"]


def test_annotations_get(intake_cli) -> None:
    result, recorder = intake_cli.run(["annotations", "get", "ann-1"], [httpx.Response(200, json=ANNOTATION)])

    assert result.exit_code == 0, result.output
    assert recorder.last.url.path == f"{WS}/annotations/ann-1"
    assert json.loads(result.stdout)["kind"] == "note"


def test_annotations_delete(intake_cli) -> None:
    result, recorder = intake_cli.run(["annotations", "delete", "ann-1"], [httpx.Response(204)])

    assert result.exit_code == 0, result.output
    assert recorder.last.method == "DELETE"
    assert recorder.last.url.path == f"{WS}/annotations/ann-1"
    assert "Deleted successfully" in result.stdout


def test_annotations_delete_not_found(intake_cli) -> None:
    result, _ = intake_cli.run(
        ["annotations", "delete", "nope"], [httpx.Response(404, json={"detail": "Annotation default/nope not found"})]
    )

    assert result.exit_code == 3


# ---------------------------------------------------------------------------
# evaluator-results
# ---------------------------------------------------------------------------


def test_evaluator_results_create_numeric(intake_cli) -> None:
    result, recorder = intake_cli.run(
        [
            "evaluator-results",
            "create",
            "faithfulness/v1",
            "--data-type",
            "NUMERIC",
            "--session-id",
            "sess-1",
            "--span-id",
            "span-1",
            "--value",
            "0.9",
            "--comment",
            "ok",
            "--exist-ok",
        ],
        [httpx.Response(201, json=EVALUATOR_RESULT)],
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.method == "POST"
    assert recorder.last.url.path == f"{WS}/evaluator-results"
    assert json.loads(recorder.last.content) == {
        "name": "faithfulness/v1",
        "data_type": "NUMERIC",
        "session_id": "sess-1",
        "span_id": "span-1",
        "value": 0.9,
        "comment": "ok",
    }
    assert json.loads(result.stdout)["evaluator_result_id"] == "eval-1"


def test_evaluator_results_create_text_from_input_file(intake_cli, tmp_path) -> None:
    payload = {
        "name": "verdict",
        "data_type": "TEXT",
        "session_id": "sess-1",
        "span_id": "span-1",
        "string_value": "pass",
    }
    path = tmp_path / "result.json"
    path.write_text(json.dumps(payload))

    result, recorder = intake_cli.run(
        ["evaluator-results", "create", "--input-file", str(path)], [httpx.Response(201, json=EVALUATOR_RESULT)]
    )

    assert result.exit_code == 0, result.output
    assert json.loads(recorder.last.content) == payload


def test_evaluator_results_create_requires_fields(intake_cli) -> None:
    result, recorder = intake_cli.run(["evaluator-results", "create", "faithfulness/v1", "--value", "1"])

    assert result.exit_code == 2
    assert "--data-type" in result.stderr and "--session-id" in result.stderr and "--span-id" in result.stderr
    assert recorder.requests == []


def test_evaluator_results_create_numeric_without_value_is_usage_error(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["evaluator-results", "create", "n", "--data-type", "NUMERIC", "--session-id", "s", "--span-id", "p"]
    )

    assert result.exit_code == 2
    assert "Invalid input" in result.stderr
    assert recorder.requests == []


def test_evaluator_results_list(intake_cli) -> None:
    result, recorder = intake_cli.run(
        [
            "evaluator-results",
            "list",
            "--filter.name",
            "faithfulness/v1",
            "--filter.data-type",
            "NUMERIC",
            "--sort",
            "-value",
        ],
        [intake_cli.page([EVALUATOR_RESULT], 1, 1)],
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.url.path == f"{WS}/evaluator-results"
    params = dict(recorder.last.url.params)
    assert json.loads(params.pop("filter")) == {"name": "faithfulness/v1", "data_type": "NUMERIC"}
    assert params == {"sort": "-value"}
    assert json.loads(result.stdout)["data"][0]["value"] == 0.9


def test_evaluator_results_list_all_pages(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["evaluator-results", "list", "--all-pages"],
        [intake_cli.page([EVALUATOR_RESULT], 1, 2), intake_cli.page([EVALUATOR_RESULT], 2, 2)],
    )

    assert result.exit_code == 0, result.output
    assert [dict(r.url.params).get("page") for r in recorder.requests] == [None, "2"]
    assert len(json.loads(result.stdout)["data"]) == 2


def test_evaluator_results_get(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["evaluator-results", "get", "eval-1"], [httpx.Response(200, json=EVALUATOR_RESULT)]
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.url.path == f"{WS}/evaluator-results/eval-1"
    assert json.loads(result.stdout)["name"] == "faithfulness/v1"


# ---------------------------------------------------------------------------
# ingest
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["codex", "claude"])
def test_ingest_local_history_create(intake_cli, tmp_path, source: str) -> None:
    now = datetime.now(timezone.utc)
    timestamp = now.isoformat().replace("+00:00", "Z")
    old_timestamp = (now - timedelta(days=100)).isoformat()
    project = "-code-example"
    actual_project = tmp_path / "project"
    actual_project.mkdir()
    linked_project = tmp_path / "project-link"
    linked_project.symlink_to(actual_project, target_is_directory=True)

    def codex_record(record_type, **payload):
        return {"type": record_type, "timestamp": timestamp, "payload": payload}

    def claude_record(role, message_id, content, **message):
        return {
            "type": role,
            "timestamp": timestamp,
            "sessionId": "session",
            "uuid": message_id,
            "message": {"content": content, **message},
        }

    codex_records = [
        codex_record("session_meta", id="session", cwd=str(linked_project)),
        codex_record("event_msg", type="task_started", turn_id="turn-1"),
        codex_record(
            "response_item",
            type="message",
            role="user",
            content=[{"type": "input_text", "text": "<environment_context>internal</environment_context>"}],
        ),
        codex_record(
            "event_msg",
            type="item_completed",
            item={"type": "UserMessage", "content": [{"type": "text", "text": "question"}]},
        ),
        codex_record("event_msg", type="user_message", message="question"),
        codex_record("event_msg", type="user_message", message="please also add tests"),
        codex_record(
            "event_msg",
            type="item_completed",
            item={
                "type": "CommandExecution",
                "id": "call-1",
                "command": "pwd",
                "aggregated_output": "/tmp",
                "status": "completed",
            },
        ),
        codex_record("event_msg", type="task_complete", last_agent_message="answer"),
        codex_record("event_msg", type="task_started", turn_id="turn-2"),
        codex_record("event_msg", type="user_message", message="follow-up"),
        codex_record("event_msg", type="task_complete", last_agent_message="second answer"),
    ]
    claude_records = [
        claude_record("user", "old-turn", "out of retention") | {"timestamp": old_timestamp},
        claude_record("assistant", "old-reply", "old answer") | {"timestamp": old_timestamp},
        claude_record("user", "turn-1", "question"),
        claude_record(
            "assistant",
            "tool-request",
            [{"type": "tool_use", "id": "call-1", "name": "Bash", "input": {"command": "pwd"}}],
            id="message-1",
            stop_reason="tool_use",
        ),
        claude_record("user", "tool-result", [{"type": "tool_result", "tool_use_id": "call-1", "content": "/tmp"}]),
        claude_record(
            "assistant", "answer-1", [{"type": "text", "text": "answer"}], id="message-2", model="claude-test"
        ),
        claude_record(
            "assistant", "answer-usage", [], id="message-2", stop_reason="end_turn", usage={"output_tokens": 42}
        ),
        claude_record("user", "turn-2", "follow-up"),
        claude_record("assistant", "answer-2", "second answer", id="message-3", stop_reason="end_turn"),
    ]
    if source == "codex":
        path = tmp_path / "2026" / "rollout-session.jsonl"
        args = ["--project", str(actual_project)]
        records = codex_records
    else:
        path = tmp_path / project / "session.jsonl"
        args = [f"--project={project}"]
        records = claude_records
    path.parent.mkdir()
    path.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
    if source == "codex":
        for index, metadata in enumerate(
            [{"thread_source": "guardian_review"}, {"source": {"subagent": {"other": "guardian"}}}]
        ):
            review = [
                codex_record("session_meta", id=f"review-{index}", cwd=str(actual_project), **metadata),
                codex_record("event_msg", type="task_started", turn_id="review-turn"),
                codex_record("event_msg", type="user_message", message="Assess the parent thread's tool call."),
                codex_record("event_msg", type="task_complete", last_agent_message="Approved"),
            ]
            path.with_name(f"rollout-review-{index}.jsonl").write_text(
                "\n".join(map(json.dumps, review)) + "\ninvalid excluded JSON", encoding="utf-8"
            )
    else:
        outside = tmp_path / "outside.jsonl"
        outside.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        path.with_name("linked.jsonl").symlink_to(outside)
        (tmp_path / "linked-project").symlink_to(path.parent, target_is_directory=True)
        result, recorder = intake_cli.run(
            [
                "ingest",
                "claude",
                "create",
                "--directory",
                str(tmp_path),
                "--project=linked-project",
                "--workspace",
                "history",
            ]
        )
        assert result.exit_code == 2, result.output
        assert not recorder.requests

    command = ["ingest", source, "create", "--directory", str(tmp_path), *args]
    for workspace_args in ([], ["--workspace", "default"]):
        result, recorder = intake_cli.run(command + workspace_args)
        assert result.exit_code == 2, result.output
        assert not recorder.requests

    result, recorder = intake_cli.run(command + ["--workspace", "history"], [httpx.Response(201)])
    assert result.exit_code == 0, result.output
    assert len(recorder.requests) == 1
    assert recorder.last.url.path == "/apis/intake/v2/workspaces/history/ingest/spans"
    body = json.loads(recorder.last.content)
    assert body["source"] == source
    spans = body["spans"]
    first, second = [span for span in spans if span["kind"] == "AGENT"]
    assert first["session_id"] == second["session_id"] == f"local-history:{source}:session"
    assert first["attributes"]["local_history.session_id"] == "session"
    assert first["trace_id"] != second["trace_id"]
    assert first["input"] == ("question\n\nplease also add tests" if source == "codex" else "question")
    assert first["output"] == "answer"
    assert second["input"] == "follow-up"
    assert second["output"] == "second answer"
    (tool,) = [span for span in spans if span["kind"] == "TOOL"]
    assert tool["parent_span_id"] == first["span_id"]
    assert tool["output"] == "/tmp"
    if source == "claude":
        assert "Skipped 1 turns" in result.stderr
        replies = [span for span in spans if span["kind"] == "LLM" and span.get("output")]
        assert len(replies) == 2
        assert replies[0]["output"] == [{"role": "assistant", "content": "answer"}]
        assert replies[0]["attributes"]["gen_ai.usage.output_tokens"] == 42
        assert replies[0]["started_at"] == replies[0]["ended_at"]


@pytest.mark.parametrize("source", ["codex", "claude"])
def test_local_history_code_output_does_not_open_directory(intake_cli, tmp_path, monkeypatch, source: str) -> None:
    monkeypatch.setattr(CLIContext, "get_output_format", lambda self: "code")
    project = ["--project=example"] if source == "claude" else []
    result, recorder = intake_cli.run(
        ["ingest", source, "create", "--workspace", "history", "--directory", str(tmp_path / "missing"), *project],
    )
    assert result.exit_code == 2, result.output
    assert "do not support" in result.stderr
    assert not recorder.requests


def test_ingest_local_history_reports_sessions_written_before_error(intake_cli, tmp_path) -> None:
    timestamp = datetime.now(timezone.utc).isoformat()
    good = tmp_path / "rollout-1.jsonl"
    metadata = {"type": "session_meta", "payload": {"id": "saved-session"}}
    prompt = {
        "type": "response_item",
        "timestamp": timestamp,
        "payload": {"type": "message", "role": "user", "content": "hello"},
    }
    good.write_text("\n".join(map(json.dumps, [metadata, prompt])), encoding="utf-8")
    (tmp_path / "rollout-2.jsonl").write_text("invalid JSON", encoding="utf-8")
    result, recorder = intake_cli.run(
        ["ingest", "codex", "create", "--workspace", "history", "--directory", str(tmp_path)],
        [httpx.Response(201)],
    )
    assert result.exit_code == 2, result.output
    assert len(recorder.requests) == 1
    assert "rollout-2.jsonl" in result.stderr
    assert "local-history:codex:saved-session" in result.stderr


def test_ingest_codex_imports_legacy_tool_pairs_without_duplicating_native_spans(intake_cli, tmp_path) -> None:
    now = datetime.now(timezone.utc)

    def record(record_type, offset=0, **payload):
        return {"type": record_type, "timestamp": (now + timedelta(seconds=offset)).isoformat(), "payload": payload}

    records = [
        record("session_meta", id="session"),
        record("event_msg", type="task_started", turn_id="turn"),
        record("event_msg", type="user_message", message="Run both tools"),
        record(
            "response_item", 1, type="function_call", name="shell_command", call_id="shell", arguments='{"cmd":"pwd"}'
        ),
        record(
            "response_item",
            2,
            type="function_call",
            name="mcp__repo__search",
            call_id="search",
            arguments='{"query":"example"}',
        ),
        record("response_item", 3, type="function_call_output", call_id="search", output="Search results"),
        record(
            "event_msg",
            4,
            type="item_completed",
            item={"type": "CommandExecution", "id": "native-shell", "command": "pwd", "aggregated_output": "/tmp"},
        ),
        record("response_item", 5, type="function_call_output", call_id="shell", output="Duplicate output"),
        record("event_msg", 6, type="task_complete", last_agent_message="Done"),
    ]
    (tmp_path / "rollout-session.jsonl").write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
    result, recorder = intake_cli.run(
        ["ingest", "codex", "create", "--workspace", "history", "--directory", str(tmp_path)],
        [httpx.Response(201)],
    )
    assert result.exit_code == 0, result.output
    root, native, legacy = json.loads(recorder.last.content)["spans"]
    assert native["parent_span_id"] == legacy["parent_span_id"] == root["span_id"]
    assert native["output"] == "/tmp"
    assert legacy["kind"] == "TOOL"
    assert legacy["attributes"]["gen_ai.tool.name"] == "mcp__repo__search"
    assert legacy["input"] == {"query": "example"}
    assert legacy["output"] == "Search results"
    assert legacy["started_at"] < legacy["ended_at"]


def test_ingest_atif_create_from_flags(intake_cli) -> None:
    result, recorder = intake_cli.run(
        [
            "ingest",
            "atif",
            "create",
            "--agent",
            '{"name": "bot", "version": "1"}',
            "--schema-version",
            "ATIF-v1.7",
            "--session-id",
            "sess-1",
            "--steps",
            '[{"source": "agent", "step_id": 1, "message": "hi"}]',
        ],
        [httpx.Response(201)],
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.method == "POST"
    assert recorder.last.url.path == f"{WS}/ingest/atif"
    assert json.loads(recorder.last.content) == {
        "agent": {"name": "bot", "version": "1"},
        "schema_version": "ATIF-v1.7",
        "session_id": "sess-1",
        "steps": [{"source": "agent", "step_id": 1, "message": "hi"}],
    }
    assert result.stdout.strip() == "null"


def test_ingest_atif_create_forwards_unknown_keys_from_input(intake_cli) -> None:
    payload = {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "bot", "version": "1", "model_name": "m"},
        "final_metrics": {"total_steps": 1},
        "custom_top_level": True,
    }
    result, recorder = intake_cli.run(
        ["ingest", "atif", "create", "--input-data", json.dumps(payload)],
        [httpx.Response(422, json={"detail": "Extra inputs are not permitted"})],
    )

    assert result.exit_code == 3
    assert json.loads(recorder.last.content) == payload
    assert "Invalid input: (422)" in result.stderr


def test_ingest_atif_create_requires_agent_and_schema_version(intake_cli) -> None:
    result, recorder = intake_cli.run(["ingest", "atif", "create", "--session-id", "s"])

    assert result.exit_code == 2
    assert "--agent" in result.stderr and "--schema-version" in result.stderr
    assert recorder.requests == []


def test_ingest_chat_completions_create(intake_cli) -> None:
    request = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    response = {"choices": [{"message": {"role": "assistant", "content": "hello"}}], "usage": {"total_tokens": 3}}
    result, recorder = intake_cli.run(
        [
            "ingest",
            "chat-completions",
            "create",
            "--request",
            json.dumps(request),
            "--response",
            json.dumps(response),
            "--session-id",
            "sess-1",
            "--cost-usd",
            "0.5",
            "--provider",
            "openai",
        ],
        [httpx.Response(201, json={"session_id": "sess-1", "span_id": "span-1"})],
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.method == "POST"
    assert recorder.last.url.path == f"{WS}/ingest/chat-completions"
    assert json.loads(recorder.last.content) == {
        "request": request,
        "response": response,
        "session_id": "sess-1",
        "cost_usd": 0.5,
        "provider": "openai",
    }
    assert json.loads(result.stdout) == {"session_id": "sess-1", "span_id": "span-1"}


def test_ingest_chat_completions_requires_request_and_response(intake_cli) -> None:
    result, recorder = intake_cli.run(["ingest", "chat-completions", "create", "--provider", "x"])

    assert result.exit_code == 2
    assert "--request" in result.stderr and "--response" in result.stderr
    assert recorder.requests == []


def test_ingest_spans_create_from_flags(intake_cli) -> None:
    spans = [{"span_id": "span-1", "trace_id": "trace-1", "started_at": "2026-08-14T00:00:00Z"}]
    result, recorder = intake_cli.run(
        ["ingest", "spans", "create", "--source", "langsmith", "--spans", json.dumps(spans)], [httpx.Response(201)]
    )

    assert result.exit_code == 0, result.output
    assert recorder.last.method == "POST"
    assert recorder.last.url.path == f"{WS}/ingest/spans"
    assert json.loads(recorder.last.content) == {"source": "langsmith", "spans": spans}


def test_ingest_spans_create_from_stdin(intake_cli) -> None:
    payload = {
        "source": "mlflow",
        "spans": [
            {
                "span_id": "s1",
                "trace_id": "t1",
                "started_at": "2026-08-14T00:00:00Z",
                "kind": "TOOL",
                "attributes": {"tool.name": "search"},
            }
        ],
    }
    result, recorder = intake_cli.run(
        ["ingest", "spans", "create", "--input-file", "-"], [httpx.Response(201)], input=json.dumps(payload)
    )

    assert result.exit_code == 0, result.output
    assert json.loads(recorder.last.content) == payload


def test_ingest_spans_create_requires_source_and_spans(intake_cli) -> None:
    result, recorder = intake_cli.run(["ingest", "spans", "create"])

    assert result.exit_code == 2
    assert "--source" in result.stderr and "--spans" in result.stderr
    assert recorder.requests == []


def test_ingest_spans_create_retention_error_maps_to_remote_error(intake_cli) -> None:
    spans = [{"span_id": "s1", "trace_id": "t1", "started_at": "2020-01-01T00:00:00Z"}]
    result, _ = intake_cli.run(
        ["ingest", "spans", "create", "--source", "x", "--spans", json.dumps(spans)],
        [httpx.Response(422, json={"detail": "1 span(s) fall outside Intake's retention window"})],
    )

    assert result.exit_code == 3
    assert "Invalid input: (422)" in result.stderr


# ---------------------------------------------------------------------------
# -f code
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["traces", "list", "--mode", "summary"], 'client.list_traces(query_params={"mode": "summary"})'),
        (["traces", "get", "trace-1"], 'client.get_trace(id="trace-1")'),
        (["traces", "get-metrics", "--bucket", "hour"], 'client.get_trace_metrics(query_params={"bucket": "hour"})'),
        (["spans", "list"], "client.list_spans()"),
        (["spans", "get", "span-1"], 'client.get_span(span_id="span-1")'),
        (["spans", "groups", "list", "--by", "trace_id"], 'client.list_span_groups(query_params={"by": "trace_id"})'),
        (
            ["spans", "evaluator-results", "list", "span-1"],
            'client.list_evaluator_results_for_span(span_id="span-1")',
        ),
        (["annotations", "list"], "client.list_annotations()"),
        (["annotations", "get", "ann-1"], 'client.get_annotation(annotation_id="ann-1")'),
        (["evaluator-results", "list"], "client.list_evaluator_results()"),
        (["evaluator-results", "get", "eval-1"], 'client.get_evaluator_result(evaluator_result_id="eval-1")'),
    ],
)
def test_code_output_for_reads(intake_cli, args: list[str], expected: str) -> None:
    result, recorder = intake_cli.run([*args, "-f", "code"])

    assert result.exit_code == 0, result.output
    assert recorder.requests == []
    assert "from nemo_helix_plugin.intake.client import IntakeClient" in result.stdout
    assert 'client = IntakeClient(base_url="http://test/")' in result.stdout
    assert expected in result.stdout


def test_code_output_for_annotation_create_renders_variant(intake_cli) -> None:
    result, recorder = intake_cli.run(
        ["annotations", "create", "--kind", "note", "--session-id", "sess-1", "--text", "hi", "-f", "code"]
    )

    assert result.exit_code == 0, result.output
    assert recorder.requests == []
    assert "from nemo_helix_plugin.intake.types import NoteAnnotationInput" in result.stdout
    assert 'body=NoteAnnotationInput(session_id="sess-1", kind="note", text="hi")' in result.stdout


def test_code_output_for_evaluator_result_create(intake_cli) -> None:
    result, recorder = intake_cli.run(
        [
            "evaluator-results",
            "create",
            "n",
            "--data-type",
            "NUMERIC",
            "--session-id",
            "s",
            "--span-id",
            "p",
            "--value",
            "1",
            "-f",
            "code",
        ]
    )

    assert result.exit_code == 0, result.output
    assert recorder.requests == []
    assert "EvaluatorResultCreateRequest(" in result.stdout
    assert 'data_type="NUMERIC"' in result.stdout


def test_code_output_for_ingest_spans_renders_iso_timestamps(intake_cli) -> None:
    spans = [{"span_id": "s1", "trace_id": "t1", "started_at": "2026-08-14T00:00:00Z"}]
    result, recorder = intake_cli.run(
        ["ingest", "spans", "create", "--source", "langsmith", "--spans", json.dumps(spans), "-f", "code"]
    )

    assert result.exit_code == 0, result.output
    assert recorder.requests == []
    assert "DirectSpansIngestRequest(" in result.stdout
    assert 'started_at="2026-08-14T00:00:00+00:00"' in result.stdout
    assert "datetime.datetime" not in result.stdout


def test_code_output_for_ingest_atif(intake_cli) -> None:
    result, recorder = intake_cli.run(
        [
            "ingest",
            "atif",
            "create",
            "--agent",
            '{"name": "b", "version": "1"}',
            "--schema-version",
            "ATIF-v1.7",
            "-f",
            "code",
        ]
    )

    assert result.exit_code == 0, result.output
    assert recorder.requests == []
    assert 'AtifCreateRequest({"schema_version": "ATIF-v1.7", "agent": {"name": "b", "version": "1"}})' in result.stdout
