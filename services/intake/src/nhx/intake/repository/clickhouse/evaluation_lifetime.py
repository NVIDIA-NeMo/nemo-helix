# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""SQL fragments that bound multi-Evaluation reads to each Evaluation's own lifetime.

An Evaluation's name can be reused after the Evaluation is deleted, and telemetry is keyed by
name, so every read must ignore rows ingested before the live Evaluation's ``created_at``. The
fragments assume the ``%(evaluation_name_N)s`` placeholders from ``evaluation_name_parameters``
and, for the joined bounds, a ``scoped_sessions`` CTE exposing ``evaluation_name`` and
``session_id``. The attributed bound instead checks each joined row against the Evaluation it is
attributed to, for rows whose session id more than one of the read's Evaluations share.
"""

from __future__ import annotations

from datetime import datetime

from nhx.intake.repository.evaluation_rollup import MissingCreatedAfterError
from nhx.intake.spans.storage import to_unix_micros

# Spans store ingest time at microseconds; evaluator results store it at milliseconds.
SPAN_INGESTED_AFTER = "event_ts >= fromUnixTimestamp64Micro(%(created_after_{index})s)"
RESULT_INGESTED_AFTER = "ingested_at >= toDateTime64(fromUnixTimestamp64Micro(%(created_after_{index})s), 3)"


def evaluation_name_parameters(evaluation_names: list[str]) -> tuple[str, dict[str, str]]:
    """Bind each name as ``evaluation_name_N`` and return the ``IN (...)`` placeholder list."""
    # Only the generated placeholders are interpolated into the SQL; the names travel as bound parameters.
    parameters = {f"evaluation_name_{index}": evaluation_name for index, evaluation_name in enumerate(evaluation_names)}
    return ", ".join(f"%({name})s" for name in parameters), parameters


def require_created_after_entries(
    evaluation_names: list[str],
    created_after_by_name: dict[str, datetime | None],
) -> None:
    missing = [evaluation_name for evaluation_name in evaluation_names if evaluation_name not in created_after_by_name]
    if missing:
        raise MissingCreatedAfterError(f"created_after_by_name is missing entries for: {', '.join(missing)}")


def created_after_bound_sql(
    evaluation_names: list[str],
    created_after_by_name: dict[str, datetime | None],
) -> tuple[str, dict[str, int]]:
    """Per-name ``event_ts`` lower bounds; a deleted Evaluation's name can be reused by a new one."""
    bounded: list[tuple[int, datetime]] = []
    for index, name in enumerate(evaluation_names):
        created_after = created_after_by_name[name]
        if created_after is not None:
            bounded.append((index, created_after))
    if not bounded:
        return "", {}
    parameters = {f"created_after_{index}": to_unix_micros(created_after) for index, created_after in bounded}
    if len(bounded) == 1 and len(evaluation_names) == 1:
        clauses = ["event_ts >= fromUnixTimestamp64Micro(%(created_after_0)s)"]
    else:
        clauses = [
            f"(evaluation_name != %(evaluation_name_{index})s"
            f" OR event_ts >= fromUnixTimestamp64Micro(%(created_after_{index})s))"
            for index, _created_after in bounded
        ]
    return "".join(f" AND {clause}" for clause in clauses), parameters


def joined_lifetime_sql(
    time_expr: str,
    evaluation_names: list[str],
    created_after_by_name: dict[str, datetime | None],
) -> str:
    """Restrict rows joined by session id to the session's own Evaluation lifetime.

    A reused session id would otherwise pull in spans and scores ingested for the deleted namesake.
    A name without a bound keeps every row.
    """
    bounded = [index for index, name in enumerate(evaluation_names) if created_after_by_name[name] is not None]
    if not bounded:
        return ""
    parts = [
        "(session_id IN (SELECT session_id FROM scoped_sessions"
        f" WHERE evaluation_name = %(evaluation_name_{index})s) AND {time_expr.format(index=index)})"
        for index in bounded
    ]
    unbounded = [index for index in range(len(evaluation_names)) if index not in bounded]
    if unbounded:
        names = ", ".join(f"%(evaluation_name_{index})s" for index in unbounded)
        parts.append(f"session_id IN (SELECT session_id FROM scoped_sessions WHERE evaluation_name IN ({names}))")
    return " AND (" + " OR ".join(parts) + ")"


def attributed_lifetime_sql(
    time_expr: str,
    evaluation_name_expr: str,
    evaluation_names: list[str],
    created_after_by_name: dict[str, datetime | None],
) -> str:
    """Restrict joined rows to the lifetime of the Evaluation they are attributed to.

    A session id can belong to several of the read's Evaluations, so bounding by the row's own session would admit
    it under the oldest of their lifetimes. A name without a bound keeps every row.
    """
    branches = [
        f"{evaluation_name_expr} = %(evaluation_name_{index})s, {time_expr.format(index=index)}"
        for index, name in enumerate(evaluation_names)
        if created_after_by_name[name] is not None
    ]
    return f" AND multiIf({', '.join(branches)}, 1)" if branches else ""
