# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""ClickHouse implementation of the per-session inputs for Evaluation comparison.

One query per request covers both evaluations and reads every session — the
pairing pipeline in ``nhx.intake.experiments.compare`` needs each attempt, so
unlike the session pages there is no LIMIT.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from nhx.intake.experiments.compare import (
    CompareMetric,
    EvaluationMetricSession,
    InvalidEvaluationMetricError,
)
from nhx.intake.repository.clickhouse.evaluation_lifetime import (
    RESULT_INGESTED_AFTER,
    SPAN_INGESTED_AFTER,
    created_after_bound_sql,
    evaluation_name_parameters,
    joined_lifetime_sql,
    require_created_after_entries,
)
from nhx.intake.repository.clickhouse.evaluation_session import (
    RESULT_OWNER_SQL,
    SESSION_USAGE,
    eval_session_join_ctes_sql,
    usage_by_session_sql,
)
from nhx.intake.repository.clickhouse.executor import ClickHouseExecutor, ClickHouseQuery
from nhx.intake.repository.clickhouse.tables import ClickHouseTable
from nhx.intake.repository.clickhouse.trace import current_spans_sql
from nhx.intake.repository.evaluation_compare import EvaluationCompareRepository
from nhx.intake.spans.storage import float_or_none, str_or_none


class ClickHouseEvaluationCompareRepository(EvaluationCompareRepository):
    def __init__(self, executor: ClickHouseExecutor) -> None:
        self._executor = executor

    async def get_metric_sessions(
        self,
        *,
        workspace: str,
        evaluation_names: list[str],
        created_after_by_name: dict[str, datetime | None],
        metric: CompareMetric,
    ) -> list[EvaluationMetricSession]:
        evaluation_names = list(dict.fromkeys(evaluation_names))
        require_created_after_entries(evaluation_names, created_after_by_name)
        if not evaluation_names:
            return []

        evaluation_names_sql, evaluation_parameters = evaluation_name_parameters(evaluation_names)
        # A deleted Evaluation's name can be reused: each side reads only what was ingested
        # since its own creation, matching the session list and the rollups.
        created_after_sql, created_after_parameters = created_after_bound_sql(evaluation_names, created_after_by_name)
        parameters: dict[str, Any] = {"workspace": workspace, **evaluation_parameters, **created_after_parameters}
        trace_index_table = self._executor.table(ClickHouseTable.TRACE_INDEX)
        spans_table = self._executor.table(ClickHouseTable.SPANS)
        span_after_sql = joined_lifetime_sql(SPAN_INGESTED_AFTER, evaluation_names, created_after_by_name)
        scoped_sessions = _scoped_sessions_sql(
            trace_index_table=trace_index_table,
            spans_table=spans_table,
            evaluation_names_sql=evaluation_names_sql,
            created_after_sql=created_after_sql,
            span_after_sql=span_after_sql,
        )

        evaluator_name = metric.evaluator_name
        if evaluator_name is not None:
            parameters["evaluator_name"] = evaluator_name
            statement, query_name = (
                _evaluator_sessions_sql(
                    scoped_sessions_sql=scoped_sessions,
                    evaluator_results_table=self._executor.table(ClickHouseTable.EVALUATOR_RESULTS),
                    result_after_sql=joined_lifetime_sql(
                        RESULT_INGESTED_AFTER, evaluation_names, created_after_by_name
                    ),
                ),
                "evaluation_compare.evaluator_sessions",
            )
        elif metric.id == "latency_ms":
            statement, query_name = (
                _latency_sessions_sql(scoped_sessions_sql=scoped_sessions),
                "evaluation_compare.latency_sessions",
            )
        elif metric.id in _USAGE_VALUE_EXPR:
            # The usage pipeline reads span attribute bags by parameterized key, so its
            # parameters must be bound like the session reads do.
            parameters.update(SESSION_USAGE.parameters)
            statement, query_name = (
                _usage_sessions_sql(
                    scoped_sessions_sql=scoped_sessions,
                    spans_table=spans_table,
                    span_after_sql=span_after_sql,
                    metric=metric,
                ),
                "evaluation_compare.usage_sessions",
            )
        else:
            raise InvalidEvaluationMetricError(
                f"Unsupported metric {metric.id!r}: use 'evaluators.<name>', 'cost_usd', 'latency_ms', or 'tokens'."
            )

        rows = await self._executor.fetch_all(
            ClickHouseQuery(name=query_name, statement=statement, parameters=parameters)
        )
        return [_session(record) for record in rows]


def _scoped_sessions_sql(
    *,
    trace_index_table: str,
    spans_table: str,
    evaluation_names_sql: str,
    created_after_sql: str,
    span_after_sql: str,
) -> str:
    # Every session of both evaluations' current lifetimes, deduped like the session reads, then
    # joined to the agent traces like the session list and the rollups (``displayed_sessions``).
    # No LIMIT: the comparison needs every attempt, not one 1,000-row page.
    return f"""
        scoped_sessions AS (
            SELECT
                workspace,
                evaluation_name,
                session_id,
                test_case_name,
                latency_ms
            FROM {trace_index_table} FINAL
            WHERE workspace = %(workspace)s
                AND is_deleted = 0
                AND evaluation_name IN ({evaluation_names_sql}){created_after_sql}
            ORDER BY root_started_at ASC, root_span_id ASC
            LIMIT 1 BY workspace, session_id, evaluation_name
        ),
        {eval_session_join_ctes_sql(spans_table=spans_table, span_after_sql=span_after_sql)}
    """


def _latency_sessions_sql(*, scoped_sessions_sql: str) -> str:
    # The root-span latency lives on trace_index itself; NULL means the session never
    # finished, and the pairing pipeline omits it there.
    return f"""
        WITH {scoped_sessions_sql}
        SELECT
            sessions.evaluation_name AS evaluation_name,
            sessions.test_case_name AS test_case_name,
            sessions.latency_ms AS value
        FROM displayed_sessions AS sessions
        ORDER BY sessions.evaluation_name, sessions.session_id
    """


def _evaluator_sessions_sql(
    *,
    scoped_sessions_sql: str,
    evaluator_results_table: str,
    result_after_sql: str,
) -> str:
    # One row per session that has any result for the named evaluator. A session whose
    # evaluator only failed still joins (avgIf over no scored rows is NaN, mapped to a
    # NULL value) and scores 0 in the pairing rules; a session with no result at all
    # stays absent and is omitted from the mean. ``result_after_sql`` drops results that
    # a deleted namesake ingested under a reused session id.
    return f"""
        WITH {scoped_sessions_sql}
        SELECT
            sessions.evaluation_name AS evaluation_name,
            sessions.test_case_name AS test_case_name,
            avgIf(results.value, isNotNull(results.value)) AS value,
            max(results.status = 'FAILED') AS failed
        FROM displayed_sessions AS sessions
        INNER JOIN (
            SELECT
                results.workspace AS workspace,
                {RESULT_OWNER_SQL} AS owner_session_id,
                results.value AS value,
                results.status AS status
            FROM (
                SELECT workspace, session_id, value, status
                FROM {evaluator_results_table} FINAL
                WHERE workspace = %(workspace)s
                    AND (workspace, session_id) IN (
                        SELECT DISTINCT workspace, session_id
                        FROM scoped_sessions
                    ){result_after_sql}
                    AND name = %(evaluator_name)s
                    AND (
                        (data_type IN ('NUMERIC', 'BOOLEAN') AND value IS NOT NULL)
                        OR status = 'FAILED'
                    )
            ) AS results
            LEFT JOIN session_owners AS owners ON results.session_id = owners.session_id
        ) AS results
            ON sessions.workspace = results.workspace
            AND sessions.session_id = results.owner_session_id
        GROUP BY
            sessions.workspace,
            sessions.session_id,
            sessions.evaluation_name,
            sessions.test_case_name
        ORDER BY sessions.evaluation_name, sessions.session_id
    """


_USAGE_VALUE_EXPR: dict[str, str] = {
    # summed_metric_columns already scales cost from stored micro-dollars once.
    "cost_usd": "usage.cost_usd",
    "tokens": (
        "if("
        "isNull(usage.input_tokens) AND isNull(usage.output_tokens), "
        "NULL, "
        "coalesce(usage.input_tokens, 0) + coalesce(usage.output_tokens, 0))"
    ),
}


def _usage_sessions_sql(
    *,
    scoped_sessions_sql: str,
    spans_table: str,
    span_after_sql: str,
    metric: CompareMetric,
) -> str:
    # Sessions keep their row even when no span reported the metric (value NULL), so
    # the pairing pipeline can omit that attempt rather than count it as zero.
    # ``span_after_sql`` drops spans that a deleted namesake ingested under a reused session id.
    current_scoped_spans = current_spans_sql(
        spans_table,
        extra_where_sql=(
            "(span_versions.workspace, span_versions.session_id) IN (SELECT workspace, session_id FROM scoped_sessions)"
            + span_after_sql
        ),
    )
    return f"""
        WITH
        {scoped_sessions_sql},
        current_scoped_spans AS (
            {current_scoped_spans}
        ),
        session_usage AS (
            {usage_by_session_sql("current_scoped_spans")}
        )
        SELECT
            sessions.evaluation_name AS evaluation_name,
            sessions.test_case_name AS test_case_name,
            {_USAGE_VALUE_EXPR[metric.id]} AS value
        FROM displayed_sessions AS sessions
        LEFT JOIN session_usage AS usage
            ON sessions.workspace = usage.workspace
            AND sessions.session_id = usage.session_id
        ORDER BY sessions.evaluation_name, sessions.session_id
    """


def _session(record: dict[str, Any]) -> EvaluationMetricSession:
    value = float_or_none(record.get("value"))
    if value is not None and math.isnan(value):
        # avgIf over no scored rows yields NaN (a failed-only session); the pairing
        # rules score it 0 via the failed flag, not via a NaN mean.
        value = None
    return EvaluationMetricSession(
        evaluation_name=record["evaluation_name"],
        test_case_name=str_or_none(record.get("test_case_name")),
        value=value,
        failed=bool(record.get("failed")),
    )
