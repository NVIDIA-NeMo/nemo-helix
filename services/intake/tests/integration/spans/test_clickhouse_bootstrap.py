# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""ClickHouse schema bootstrap tests."""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from nemo_helix_plugin.intake.span_attributes import EVAL_SESSION_ATTRIBUTE
from nhx.intake.repository.clickhouse.tables import ClickHouseTable, qualified_table
from nhx.intake.service import IntakeService
from nhx.intake.spans.clickhouse_client import ClickHouseSpanClient, bootstrap_schema
from nhx.intake.spans.clickhouse_migrations import (
    _trace_index_select_sql,
    quote_clickhouse_identifier,
    run_clickhouse_migrations,
)


def test_clickhouse_server_matches_supported_lts(
    clickhouse_client: ClickHouseSpanClient,
    clickhouse_version: str,
    run_async,
) -> None:
    result = run_async(clickhouse_client.query("SELECT version()"))

    assert len(result.result_rows) == 1
    reported = str(result.result_rows[0][0])
    # `.clickhouse-version` may name a release line (`26.3`) or an exact build (`26.3.62.3`).
    assert reported == clickhouse_version or reported.startswith(f"{clickhouse_version}.")


def test_clickhouse_bootstrap_is_idempotent(clickhouse_client: ClickHouseSpanClient, run_async):
    run_async(bootstrap_schema(clickhouse_client))
    run_async(bootstrap_schema(clickhouse_client))

    version_table = (
        f"{quote_clickhouse_identifier(clickhouse_client.database)}."
        f"{quote_clickhouse_identifier('clickhouse_alembic_version')}"
    )
    result = run_async(clickhouse_client.query(f"SELECT version_num FROM {version_table} FINAL ORDER BY version_num"))
    assert result.result_rows == [
        ("ch_annotations_0001",),
        ("ch_evaluator_results_0001",),
        ("ch_evaluator_results_0002",),
        ("ch_evaluator_results_0003_status",),
        ("ch_spans_0002",),
        ("ch_trace_index_0003",),
        ("ch_trace_index_0004_nemo_keys",),
        ("ch_trace_index_0005_evaluation_id",),
        ("ch_trace_index_0006_nemo_evaluation_name",),
        ("ch_trace_index_0007_nemo_test_case_name",),
        ("ch_trace_index_0008_agent",),
        ("ch_trace_index_0009_eval_session",),
    ]
    expected_ttl = {
        ClickHouseTable.SPANS: "TTL toDate(start_time) + toIntervalDay(90)",
        ClickHouseTable.TRACE_INDEX: "TTL toDate(root_started_at) + toIntervalDay(90)",
    }
    for table, ttl in expected_ttl.items():
        create = run_async(
            clickhouse_client.query(f"SHOW CREATE TABLE {qualified_table(clickhouse_client.database, table)}")
        )
        assert ttl in str(create.result_rows[0][0])


def test_the_eval_session_migration_adds_its_column_without_rebuilding_trace_index(
    clickhouse_client: ClickHouseSpanClient, run_async
) -> None:
    """A database at 0008 gains ``eval_session_id`` in place: existing rows stay, and new roots carry their tag."""
    run_async(bootstrap_schema(clickhouse_client))
    database = clickhouse_client.database
    trace_index = qualified_table(database, ClickHouseTable.TRACE_INDEX)
    trace_index_mv = f"{quote_clickhouse_identifier(database)}.{quote_clickhouse_identifier('trace_index_mv')}"
    version_table = (
        f"{quote_clickhouse_identifier(database)}.{quote_clickhouse_identifier('clickhouse_alembic_version')}"
    )
    tag_column_sql = f"attributes_string['{EVAL_SESSION_ATTRIBUTE}'] AS eval_session_id,"
    old_query = _trace_index_select_sql(clickhouse_client.settings).replace(tag_column_sql, "")
    assert old_query != _trace_index_select_sql(clickhouse_client.settings)
    started_at = datetime.now(timezone.utc) - timedelta(days=1)

    def command(sql: str) -> None:
        run_async(clickhouse_client.command(sql, settings={"mutations_sync": 2}))

    try:
        command(f"ALTER TABLE {version_table} DELETE WHERE version_num = 'ch_trace_index_0009_eval_session'")
        command(f"ALTER TABLE {trace_index_mv} MODIFY QUERY {old_query}")
        command(f"ALTER TABLE {trace_index} DROP COLUMN eval_session_id")
        # A rebuild would re-derive trace_index from spans and lose this row, which has no span behind it.
        run_async(
            clickhouse_client.insert(
                ClickHouseTable.TRACE_INDEX,
                [["default", "atif", "existing-trace", "existing-session", "existing-root", started_at, started_at]],
                column_names=[
                    "workspace",
                    "source_format",
                    "trace_id",
                    "session_id",
                    "root_span_id",
                    "root_started_at",
                    "event_ts",
                ],
            )
        )
    finally:
        run_clickhouse_migrations(clickhouse_client.settings)

    run_async(
        clickhouse_client.insert(
            ClickHouseTable.SPANS,
            [
                [
                    "default",
                    "atif",
                    "tagged-trace",
                    "tagged-session",
                    "tagged-root",
                    started_at,
                    {EVAL_SESSION_ATTRIBUTE: "run:row-1"},
                    started_at,
                ]
            ],
            column_names=[
                "workspace",
                "source_format",
                "trace_id",
                "session_id",
                "external_span_id",
                "start_time",
                "attributes_string",
                "event_ts",
            ],
        )
    )
    rows = run_async(
        clickhouse_client.query(f"SELECT trace_id, eval_session_id FROM {trace_index} FINAL ORDER BY trace_id")
    ).result_rows
    assert rows == [("existing-trace", ""), ("tagged-trace", "run:row-1")]


def test_intake_service_readiness_bootstraps_and_probes_service_owned_clickhouse(
    client: TestClient, intake_service: IntakeService
):
    service = intake_service

    assert service.clickhouse_client is not None
    assert client.portal is not None
    assert client.portal.call(service.is_ready) is True
    assert service.clickhouse_client._bootstrapped is True

    response = client.get("/apis/intake/v2/workspaces/default/spans")

    assert response.status_code == 200, response.text
    assert service.clickhouse_client._bootstrapped is True
