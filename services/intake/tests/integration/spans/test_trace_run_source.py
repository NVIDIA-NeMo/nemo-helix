# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Telling scheduled, job, evaluation and live traces apart against real ClickHouse."""

import json
from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

_API = "/apis/intake/v2/workspaces/default"
_SCHEDULED = {
    "nemo.job.name": "daily-report-202612280900",
    "nemo.schedule.name": "daily-report",
    "nemo.schedule.trigger": "scheduled",
}
_RUN_NOW = {
    "nemo.job.name": "daily-report-run-1a2b3c4d",
    "nemo.schedule.name": "daily-report",
    "nemo.schedule.trigger": "manual",
}


def _ingest(client: TestClient, session_id: str, extra: dict[str, Any], **fields: Any) -> None:
    now = datetime.now(timezone.utc).isoformat()
    response = client.post(
        f"{_API}/ingest/atif",
        json={
            "schema_version": "ATIF-v1.7",
            "session_id": session_id,
            "agent": {"name": "reporter", "version": "1.0", "extra": extra},
            "steps": [
                {"step_id": 1, "source": "user", "message": "hello", "timestamp": now},
                {"step_id": 2, "source": "agent", "message": "hi", "timestamp": now},
            ],
            **fields,
        },
    )
    assert response.status_code in (200, 201), response.text


@pytest.fixture
def traces(client: TestClient) -> None:
    group = client.post(f"{_API}/experiments", json={"name": "run-source-group"})
    if group.status_code == 409:
        group = client.get(f"{_API}/experiments/run-source-group")
    evaluation = client.post(
        f"{_API}/evaluations",
        json={
            "name": "run-source-eval",
            "experiment_group_id": group.json()["id"],
            "dataset_name": "dataset",
            "dataset_version": "v1",
        },
    )
    assert evaluation.status_code == 201, evaluation.text
    context = {"evaluation_name": "run-source-eval", "test_case_name": "case-a"}
    _ingest(client, "scheduled", _SCHEDULED)
    _ingest(client, "run-now", _RUN_NOW)
    _ingest(client, "one-off", {"nemo.job.name": "one-off"})
    _ingest(client, "evaluated", {}, evaluation_context=context)
    _ingest(client, "evaluated-in-a-job", {"nemo.job.name": "eval-job"}, evaluation_context=context)
    _ingest(client, "live", {})


def _list(client: TestClient, mode: str = "preview", **criteria: Any) -> dict[str, dict[str, Any]]:
    params = {"mode": mode, "page_size": 100, **({"filter": json.dumps(criteria)} if criteria else {})}
    response = client.get(f"{_API}/traces", params=params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["pagination"]["total_results"] == len(body["data"])
    return {trace["session_id"]: trace for trace in body["data"]}


@pytest.mark.usefixtures("traces")
def test_every_trace_has_one_source_and_the_filter_agrees(client: TestClient) -> None:
    expected = {
        "scheduled": {"scheduled"},
        "job": {"run-now", "one-off", "evaluated-in-a-job"},
        "evaluation": {"evaluated"},
        "live": {"live"},
    }

    listed = _list(client)

    for source, sessions in expected.items():
        assert {session for session, trace in listed.items() if trace["run_source"] == source} == sessions
        assert set(_list(client, run_source=source)) == sessions
        metrics = client.get(
            f"{_API}/traces/metrics", params={"filter": json.dumps({"run_source": source}), "bucket": "total"}
        )
        assert metrics.json()["data"][0]["run_count"] == len(sessions)
    named = {session: (trace.get("job_name"), trace.get("schedule_name")) for session, trace in listed.items()}
    assert named["scheduled"] == ("daily-report-202612280900", "daily-report")
    assert named["run-now"] == ("daily-report-run-1a2b3c4d", "daily-report")
    assert named["one-off"] == ("one-off", None)
    assert named["live"] == (None, None)


@pytest.mark.usefixtures("traces")
def test_the_source_filter_combines_with_attributes_and_works_in_summary_mode(client: TestClient) -> None:
    by_schedule = {"attributes": {"nemo.schedule.name": "daily-report"}}

    assert set(_list(client, **by_schedule)) == {"scheduled", "run-now"}
    assert set(_list(client, run_source="job", **by_schedule)) == {"run-now"}
    assert set(_list(client, run_source="live", **by_schedule)) == set()
    [live] = _list(client, mode="summary", run_source="live").values()
    assert "run_source" not in live


def test_an_unknown_source_is_refused(client: TestClient) -> None:
    response = client.get(f"{_API}/traces", params={"filter": json.dumps({"run_source": "cron"})})

    assert response.status_code in (400, 422)
