# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wire-level regressions for standalone Compass imports."""

import json
from pathlib import Path

import pytest
import typer
import yaml
from nemo_compass_plugin.cli import CompassCLI
from nemo_compass_plugin.schema import CreateInsightRequest, UpdateInsightRequest
from nemo_compass_plugin.testing.cli import FakeCompassAPI, WireState, page_json
from typer.testing import CliRunner

runner = CliRunner()


def insight(*, id: str = "platform-1", agent: str = "demo-agent", **fields: object) -> dict:
    return {
        "id": id,
        "name": id,
        "workspace": "default",
        "agent": agent,
        "title": "Problem",
        "description": "Details",
        "status": "open",
        "evidence": [],
        **fields,
    }


def invoke(tmp_path: Path, api: FakeCompassAPI, document: object, *options: str):
    path = tmp_path / "insights.yml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    parent = typer.Typer()

    @parent.callback()
    def root(ctx: typer.Context) -> None:
        ctx.obj = WireState(api)

    parent.add_typer(CompassCLI().get_cli(), name="compass")
    return runner.invoke(parent, ["compass", "import-insights", str(path), "--agent", "demo-agent", *options])


@pytest.mark.parametrize("mapping", [False, True])
def test_accepts_both_roots_and_reimports_by_title(tmp_path: Path, api: FakeCompassAPI, mapping: bool) -> None:
    record = {
        "name": "Problem",
        "description": "Details",
        "evidence": [{"trace_id": "t1", "reason": "ignored Compass metadata"}, {"trace_id": "t1"}],
    }
    document = {"insights": [record], "metadata": "retained"} if mapping else [record]
    saved = insight(evidence=[{"trace_id": "t1"}])
    api.on("GET", "/insights", page_json([]), page_json([saved]))
    api.on("POST", "/insights", saved, status=201)
    api.on("PATCH", "/insights/platform-1", saved)

    for _ in range(2):
        result = invoke(tmp_path, api, document)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)[0]["id"] == "platform-1"
    assert [request.method for request in api.requests] == ["GET", "POST", "GET", "PATCH"]
    assert api.requests[1].body == {
        "compass_id": None,
        "title": "Problem",
        "agent": "demo-agent",
        "description": "Details",
        "evidence": [{"trace_id": "t1", "url": None, "spans": []}],
    }
    assert api.requests[3].body == {
        "title": "Problem",
        "description": "Details",
        "evidence": [{"trace_id": "t1", "url": None, "spans": []}],
    }
    assert api.requests[0].params == {
        "agent": "demo-agent",
        "page_size": "100",
        "sort": "created_at",
        # Matching records to insights never reads the counts, and each costs an Intake request.
        "include_experiment_count": "false",
    }


def test_source_id_survives_rename_and_unions_trace_and_span_evidence(tmp_path: Path, api: FakeCompassAPI) -> None:
    saved = insight(
        compass_id="external/ID",
        status="resolved",
        severity="high",
        evidence=[
            {"trace_id": "old", "url": "https://trace/old", "spans": [{"span_id": "s1", "url": "https://span/1"}]}
        ],
    )
    api.on("GET", "/insights", page_json([saved]))
    api.on("PATCH", "/insights/platform-1", {**saved, "title": "Renamed"})
    result = invoke(
        tmp_path,
        api,
        [
            {
                "id": "external/ID",
                "name": "Renamed",
                "description": "New details",
                "status": "open",
                "evidence": [{"trace_id": "old", "spans": [{"span_id": "s2"}]}, {"trace_id": "new"}],
            }
        ],
    )
    assert result.exit_code == 0, result.output
    patch = api.requests[-1].body
    assert patch["title"] == "Renamed"
    assert patch["description"] == "New details"
    assert "status" not in patch and "compass_id" not in patch and "severity" not in patch
    assert patch["evidence"] == [
        {
            "trace_id": "old",
            "url": "https://trace/old",
            "spans": [{"span_id": "s1", "url": "https://span/1"}, {"span_id": "s2"}],
        },
        {"trace_id": "new", "url": None, "spans": []},
    ]


def test_first_external_id_import_then_rename_reimports_without_duplicate(tmp_path: Path, api: FakeCompassAPI) -> None:
    saved = insight(compass_id="compass-123")
    api.on("GET", "/insights", page_json([]), page_json([saved]))
    api.on("POST", "/insights", saved, status=201)
    api.on("PATCH", "/insights/platform-1", {**saved, "title": "Renamed"})
    for title in ("Problem", "Renamed"):
        result = invoke(tmp_path, api, [{"id": "compass-123", "name": title, "description": "Details"}])
        assert result.exit_code == 0, result.output
    assert api.requests[1].body["compass_id"] == "compass-123"
    assert [r.method for r in api.requests].count("POST") == 1


def test_platform_id_mapping_import_and_legacy_refs(tmp_path: Path, api: FakeCompassAPI) -> None:
    legacy = insight(trace_refs=["old"])
    legacy.pop("evidence")
    api.on("GET", "/insights", page_json([legacy]))
    api.on("PATCH", "/insights/platform-1", insight())
    result = invoke(
        tmp_path,
        api,
        {
            "insights": [
                {
                    "id": "platform-1",
                    "title": "Problem",
                    "name": "slug-not-title",
                    "description": "Details",
                    "agent": "ignored-agent",
                    "workspace": "ignored-workspace",
                    "trace_refs": ["new", "old"],
                }
            ]
        },
    )
    assert result.exit_code == 0, result.output
    assert [e["trace_id"] for e in api.requests[-1].body["evidence"]] == ["old", "new"]
    assert api.requests[-1].body["title"] == "Problem"


def test_matching_drains_all_pages(tmp_path: Path, api: FakeCompassAPI) -> None:
    api.on(
        "GET",
        "/insights",
        page_json([insight(id="unrelated", title="Other")], page=1, total_pages=2),
        page_json([insight()], page=2, total_pages=2),
    )
    api.on("PATCH", "/insights/platform-1", insight())
    result = invoke(tmp_path, api, [{"name": "Problem", "description": "Details"}])
    assert result.exit_code == 0, result.output
    assert [r.method for r in api.requests] == ["GET", "GET", "PATCH"]
    assert api.requests[1].params["page"] == "2"


@pytest.mark.parametrize(
    "foreign",
    [insight(agent="other-agent", compass_id="external"), insight(workspace="other-workspace", compass_id="external")],
)
def test_identity_does_not_cross_agent_or_workspace(tmp_path: Path, api: FakeCompassAPI, foreign: dict) -> None:
    api.on("GET", "/insights", page_json([foreign]))
    api.on("POST", "/insights", insight(compass_id="external"), status=201)
    result = invoke(tmp_path, api, [{"id": "external", "name": "Problem", "description": "Details"}])
    assert result.exit_code == 0, result.output
    assert api.requests[-1].method == "POST"


def test_id_does_not_fallback_to_title(tmp_path: Path, api: FakeCompassAPI) -> None:
    api.on("GET", "/insights", page_json([insight(compass_id="other")]))
    api.on("POST", "/insights", insight(id="platform-2", compass_id="new"), status=201)
    result = invoke(tmp_path, api, [{"id": "new", "name": "Problem", "description": "Details"}])
    assert result.exit_code == 0, result.output
    assert api.requests[-1].method == "POST"


@pytest.mark.parametrize("with_id", [False, True])
def test_ambiguous_existing_matches_fail_before_writes(tmp_path: Path, api: FakeCompassAPI, with_id: bool) -> None:
    api.on(
        "GET",
        "/insights",
        page_json([insight(compass_id="duplicate"), insight(id="platform-2", compass_id="duplicate")]),
    )
    record = {"name": "Problem", "description": "Details", **({"id": "duplicate"} if with_id else {})}
    result = invoke(tmp_path, api, [record])
    assert result.exit_code == 2
    assert "Ambiguous insight" in result.output
    assert [r.method for r in api.requests] == ["GET"]


@pytest.mark.parametrize(
    "document",
    [
        None,
        "scalar",
        {},
        {"insights": None},
        ["not-a-record"],
        [{"name": "", "description": "Details"}],
        [{"name": "Problem"}],
        [{"name": "Problem", "description": 12}],
        [{"id": "", "name": "Problem", "description": "Details"}],
        [{"id": 42, "name": "Problem", "description": "Details"}],
        [{"name": "Problem", "description": "Details", "severity": "critical"}],
        [{"name": "Problem", "description": "Details", "evidence": [{"trace_id": ""}]}],
        [{"name": "Valid", "description": "Details"}, {"name": "Invalid"}],
    ],
)
def test_invalid_input_fails_before_network(tmp_path: Path, api: FakeCompassAPI, document: object) -> None:
    result = invoke(tmp_path, api, document)
    assert result.exit_code == 2, result.output
    assert "insights file" in result.output
    assert "Traceback" not in result.output
    assert api.requests == []


@pytest.mark.parametrize("document", [[], {"insights": []}])
def test_empty_import_is_a_noop(tmp_path: Path, api: FakeCompassAPI, document: object) -> None:
    result = invoke(tmp_path, api, document)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == []
    assert api.requests == []


def test_code_output_rejected_before_network(tmp_path: Path, api: FakeCompassAPI) -> None:
    result = invoke(tmp_path, api, [], "-f", "code")
    assert result.exit_code == 2
    assert "multi-request import" in " ".join(result.output.split())
    assert api.requests == []


@pytest.mark.parametrize("status", [403, 500])
def test_api_errors_keep_standard_exit_code(tmp_path: Path, api: FakeCompassAPI, status: int) -> None:
    api.on("GET", "/insights", {"detail": "unavailable"}, status=status)
    result = invoke(tmp_path, api, [{"name": "Problem", "description": "Details"}])
    assert result.exit_code == 3, result.output


def test_duplicate_records_in_file_merge_against_just_created_entity(tmp_path: Path, api: FakeCompassAPI) -> None:
    api.on("GET", "/insights", page_json([]))
    api.on("POST", "/insights", insight(evidence=[{"trace_id": "one"}]), status=201)
    api.on("PATCH", "/insights/platform-1", insight())
    result = invoke(
        tmp_path,
        api,
        [{"name": "Problem", "description": "Details", "trace_refs": [trace]} for trace in ("one", "two")],
    )
    assert result.exit_code == 0, result.output
    assert [r.method for r in api.requests] == ["GET", "POST", "PATCH"]
    assert [e["trace_id"] for e in api.requests[-1].body["evidence"]] == ["one", "two"]


@pytest.mark.parametrize("content", [b"insights: [", b"\xff", None])
def test_unreadable_or_malformed_file_has_usage_error(
    tmp_path: Path, api: FakeCompassAPI, content: bytes | None
) -> None:
    path = tmp_path / "invalid.yaml"
    if content is not None:
        path.write_bytes(content)
    result = runner.invoke(
        CompassCLI().get_cli(), ["import-insights", str(path), "--agent", "demo-agent"], obj=WireState(api)
    )
    assert result.exit_code == 2
    assert "insights file" in result.output
    assert api.requests == []


def test_explicit_workspace_and_yaml_output(tmp_path: Path, api: FakeCompassAPI) -> None:
    api.on("GET", "/insights", page_json([]))
    api.on("POST", "/insights", insight(workspace="team"), status=201)
    result = invoke(tmp_path, api, [{"name": "Problem", "description": "Details"}], "--workspace", "team", "-f", "yaml")
    assert result.exit_code == 0, result.output
    assert yaml.safe_load(result.stdout)[0]["workspace"] == "team"
    assert all(request.workspace == "team" for request in api.requests)


def test_imported_export_uses_original_compass_id_not_new_platform_id(tmp_path: Path, api: FakeCompassAPI) -> None:
    api.on("GET", "/insights", page_json([insight(compass_id="original")]))
    api.on("PATCH", "/insights/platform-1", insight(compass_id="original"))
    result = invoke(
        tmp_path,
        api,
        [{"id": "platform-from-other-install", "compass_id": "original", "title": "Problem", "description": "Details"}],
    )
    assert result.exit_code == 0, result.output
    assert api.requests[-1].path == "/insights/platform-1"


@pytest.mark.parametrize("source_ids", [[None, "C"], ["C", "D", None], ["C", None, "D"], [None, "C", None]])
def test_planned_title_collisions_fail_before_writes(
    tmp_path: Path, api: FakeCompassAPI, source_ids: list[str | None]
) -> None:
    api.on("GET", "/insights", page_json([]))
    records = [{"id": source_id, "name": "T", "description": "Details"} for source_id in source_ids]
    result = invoke(tmp_path, api, records)
    assert result.exit_code == 2, result.output
    assert "Ambiguous insight" in result.output
    assert [request.method for request in api.requests] == ["GET"]


def test_distinct_source_ids_can_share_a_title_and_reimport(tmp_path: Path, api: FakeCompassAPI) -> None:
    saved = [insight(id=f"platform-{source_id}", compass_id=source_id) for source_id in ("C", "D")]
    api.on("GET", "/insights", page_json([]), page_json(saved))
    api.on("POST", "/insights", *saved, status=201)
    for item in saved:
        api.on("PATCH", f"/insights/{item['id']}", item)
    records = [{"id": source_id, "name": "Problem", "description": "Details"} for source_id in ("C", "D")]
    for _ in range(2):
        result = invoke(tmp_path, api, records)
        assert result.exit_code == 0, result.output
    assert [request.method for request in api.requests] == ["GET", "POST", "POST", "GET", "PATCH", "PATCH"]


def test_source_id_then_title_only_record_remains_reimportable(tmp_path: Path, api: FakeCompassAPI) -> None:
    saved = insight(compass_id="C")
    api.on("GET", "/insights", page_json([]), page_json([saved]))
    api.on("POST", "/insights", saved, status=201)
    api.on("PATCH", "/insights/platform-1", saved)
    records = [{"id": source_id, "name": "Problem", "description": "Details"} for source_id in ("C", None)]
    for _ in range(2):
        result = invoke(tmp_path, api, records)
        assert result.exit_code == 0, result.output
    assert sum(request.method == "POST" for request in api.requests) == 1


def test_planned_rename_collision_does_not_write_or_mutate_saved_identity(tmp_path: Path, api: FakeCompassAPI) -> None:
    api.on("GET", "/insights", page_json([insight(), insight(id="platform-2", compass_id="C", title="Other")]))
    records = [{"name": "Problem", "description": "Details"}, {"id": "C", "name": "Problem", "description": "Details"}]
    result = invoke(tmp_path, api, records)
    assert result.exit_code == 2, result.output
    assert "Ambiguous insight" in result.output
    assert [request.method for request in api.requests] == ["GET"]


@pytest.mark.parametrize("redirect", [False, True])
def test_planned_title_dependency_must_keep_same_reimport_target(
    tmp_path: Path, api: FakeCompassAPI, redirect: bool
) -> None:
    saved = [insight(compass_id="C")]
    if redirect:
        saved.append(insight(id="platform-2", compass_id="D", title="Other"))
    api.on("GET", "/insights", page_json(saved))
    records = [{"name": "Problem", "description": "A"}, {"id": "C", "name": "Renamed", "description": "B"}]
    if redirect:
        records.append({"id": "D", "name": "Problem", "description": "C"})
    result = invoke(tmp_path, api, records)
    assert result.exit_code == 2, result.output
    assert "Unstable insight" in result.output
    assert [request.method for request in api.requests] == ["GET"]


def test_import_insights_is_a_compass_command(app: typer.Typer, api: FakeCompassAPI) -> None:
    result = runner.invoke(app, ["compass", "import-insights", "--help"])
    assert result.exit_code == 0, result.output
    assert "PATH" in result.output
    assert "--agent" in result.output
    group_help = runner.invoke(app, ["compass", "--help"])
    assert "import-insights" in group_help.output
    assert "analyze" in group_help.output
    assert "analysis" in group_help.output
    assert api.requests == []


def test_compass_id_is_optional_nullable_and_not_patchable() -> None:
    body = CreateInsightRequest(title="Problem", agent="demo-agent", description="Details")
    assert body.compass_id is None
    assert "compass_id" not in UpdateInsightRequest.model_fields
    spec_path = Path(__file__).resolve().parents[1] / "openapi/openapi.yaml"
    schemas = yaml.safe_load(spec_path.read_text(encoding="utf-8"))["components"]["schemas"]
    for name in ("Insight", "InsightListItem", "CreateInsightRequest"):
        assert schemas[name]["properties"]["compass_id"]["type"] == ["string", "null"]
        assert "compass_id" not in schemas[name]["required"]
