# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Evaluation rollup integration tests."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

ATIF_INGEST = "/apis/intake/v2/workspaces/default/ingest/atif"
EVALUATIONS = "/apis/intake/v2/workspaces/default/evaluations"
EXPERIMENTS = "/apis/intake/v2/workspaces/default/experiments"


def _ensure_group(client: TestClient, name: str = "rollup-test-group") -> str:
    """Create or fetch an Experiment; returns its id."""
    response = client.post(EXPERIMENTS, json={"name": name})
    if response.status_code == 409:
        response = client.get(f"{EXPERIMENTS}/{name}")
    response.raise_for_status()
    return response.json()["id"]


# Older than every entity a test creates (sessions are bounded by ingest time, not span start), yet
# inside intake's span retention window, which rules out a fixed calendar date.
SESSION_STARTED_AT = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def test_evaluation_response_hydrates_clickhouse_rollups(client: TestClient) -> None:
    evaluation_id = "rollup-exp"
    group_id = _ensure_group(client)
    created = client.post(
        EVALUATIONS,
        json={
            "name": evaluation_id,
            "experiment_group_id": group_id,
            "dataset_name": "rollup-dataset",
            "dataset_version": "v1",
        },
    )
    assert created.status_code == 201, created.text

    rows = [
        ("run-1", "case-1a", 0.4, 0.05, 500),
        ("run-1", "case-1b", 0.8, 0.10, 1500),
        ("run-2", "case-2", 0.8, 0.20, 2000),
        ("run-3", "case-3", 1.0, 0.30, 3000),
    ]
    started_at = SESSION_STARTED_AT
    for index, (run_id, test_case_id, score, cost_usd, latency_ms) in enumerate(rows):
        response = client.post(
            ATIF_INGEST,
            json=_atif_body(
                started_at=started_at,
                evaluation_id=evaluation_id,
                run_id=run_id,
                test_case_id=test_case_id,
                score=score,
                cost_usd=cost_usd,
                latency_ms=latency_ms,
                offset_seconds=index * 10,
            ),
        )
        assert response.status_code == 201, response.text

    fetched = client.get(f"{EVALUATIONS}/{evaluation_id}")
    assert fetched.status_code == 200, fetched.text
    evaluation = fetched.json()

    assert evaluation["run_count"] == 4
    assert evaluation["test_case_count"] == 4  # 4 distinct test_case_ids, each run once
    assert evaluation["evaluator_names"] == ["reward"]
    assert evaluation["model_names"] == ["provider/sample-model"]

    score = evaluation["aggregate_scores"]["reward"]
    assert score["sum"] == pytest.approx(3.0)
    assert score["mean"] == pytest.approx(0.75)
    assert score["median"] == pytest.approx(0.8)
    assert score["p90"] == pytest.approx(1.0)
    assert score["p95"] == pytest.approx(1.0)
    assert score["p99"] == pytest.approx(1.0)
    assert score["count"] == 4

    cost = evaluation["cost_usd"]
    assert cost["sum"] == pytest.approx(0.65)
    assert cost["mean"] == pytest.approx(0.1625)
    assert cost["median"] == pytest.approx(0.2)
    assert cost["p90"] == pytest.approx(0.3)
    assert cost["p95"] == pytest.approx(0.3)
    assert cost["p99"] == pytest.approx(0.3)
    assert cost["count"] == 4

    latency = evaluation["latency_ms"]
    assert latency["sum"] == pytest.approx(7000.0)
    assert latency["mean"] == pytest.approx(1750.0)
    assert latency["median"] == pytest.approx(2000.0)
    assert latency["p90"] == pytest.approx(3000.0)
    assert latency["p95"] == pytest.approx(3000.0)
    assert latency["p99"] == pytest.approx(3000.0)
    assert latency["count"] == 4

    listed = client.get(EVALUATIONS)
    assert listed.status_code == 200, listed.text
    listed_evaluation = next(item for item in listed.json()["data"] if item["name"] == evaluation_id)
    assert listed_evaluation["aggregate_scores"]["reward"]["mean"] == pytest.approx(0.75)


def test_evaluation_rollups_aggregate_per_test_case_before_pooling(client: TestClient) -> None:
    # Unbalanced k: test case A has 1 attempt, test case B has 3. Test-case-weighting counts each test case once, so the
    # heavily-retried test case can't dominate. Pooling all 4 attempts would give score mean 0.75; the
    # correct two-level rollup (average per test case, then across test cases) is 0.5.
    evaluation_id = "rollup-k-exp"
    group_id = _ensure_group(client)
    created = client.post(
        EVALUATIONS,
        json={
            "name": evaluation_id,
            "experiment_group_id": group_id,
            "dataset_name": "rollup-dataset",
            "dataset_version": "v1",
        },
    )
    assert created.status_code == 201, created.text

    rows = [
        # (run_id, test_case_id, score, cost_usd, latency_ms)
        ("run-1", "case-a", 0.0, 0.10, 1000),  # test case A: 1 attempt
        ("run-1", "case-b", 1.0, 0.10, 1000),  # test case B: 3 attempts, differing cost/latency
        ("run-2", "case-b", 1.0, 0.20, 2000),
        ("run-3", "case-b", 1.0, 0.30, 3000),
    ]
    started_at = SESSION_STARTED_AT
    for index, (run_id, test_case_id, score, cost_usd, latency_ms) in enumerate(rows):
        response = client.post(
            ATIF_INGEST,
            json=_atif_body(
                started_at=started_at,
                evaluation_id=evaluation_id,
                run_id=run_id,
                test_case_id=test_case_id,
                score=score,
                cost_usd=cost_usd,
                latency_ms=latency_ms,
                offset_seconds=index * 10,
            ),
        )
        assert response.status_code == 201, response.text

    evaluation = client.get(f"{EVALUATIONS}/{evaluation_id}").json()

    # run_count stays the number of attempts (4); the distributions are over the 2 test cases.
    assert evaluation["run_count"] == 4
    assert evaluation["test_case_count"] == 2  # 2 distinct test cases (case-a, case-b)

    score = evaluation["aggregate_scores"]["reward"]
    assert score["mean"] == pytest.approx(0.5)  # per test case: A=0.0, B=1.0 -> not the pooled 0.75
    assert score["sum"] == pytest.approx(1.0)
    assert score["count"] == 2

    cost = evaluation["cost_usd"]
    # per-test-case cost is avg per attempt: A=0.10, B=avg(0.10, 0.20, 0.30)=0.20 -> mean 0.15 (not sum 0.60)
    assert cost["mean"] == pytest.approx(0.15)
    assert cost["count"] == 2

    latency = evaluation["latency_ms"]
    # per-test-case latency avg per attempt: A=1000, B=avg(1000, 2000, 3000)=2000 -> mean 1500
    assert latency["mean"] == pytest.approx(1500.0)
    assert latency["count"] == 2


def test_evaluation_rollups_exclude_sessions_without_test_case_id(client: TestClient) -> None:
    # Sessions with no test_case_id aren't attributable to a test case, so they're dropped from the
    # test-case-weighted rollup: no scores/cost/latency and test_case_count 0, though run_count still
    # reflects that the runs were ingested.
    evaluation_id = "rollup-no-test-case-exp"
    group_id = _ensure_group(client)
    created = client.post(
        EVALUATIONS,
        json={
            "name": evaluation_id,
            "experiment_group_id": group_id,
            "dataset_name": "rollup-dataset",
            "dataset_version": "v1",
        },
    )
    assert created.status_code == 201, created.text

    rows = [
        ("run-1", "", 0.0, 0.10, 1000),
        ("run-2", "", 1.0, 0.30, 3000),
    ]
    started_at = SESSION_STARTED_AT
    for index, (run_id, test_case_id, score, cost_usd, latency_ms) in enumerate(rows):
        response = client.post(
            ATIF_INGEST,
            json=_atif_body(
                started_at=started_at,
                evaluation_id=evaluation_id,
                run_id=run_id,
                test_case_id=test_case_id,
                score=score,
                cost_usd=cost_usd,
                latency_ms=latency_ms,
                offset_seconds=index * 10,
            ),
        )
        assert response.status_code == 201, response.text

    evaluation = client.get(f"{EVALUATIONS}/{evaluation_id}").json()
    assert evaluation["run_count"] == 2  # the runs were ingested
    assert evaluation["test_case_count"] == 0  # but none are attributable to a test case
    assert not evaluation.get("aggregate_scores")  # excluded from the test-case-weighted score rollup
    assert evaluation.get("cost_usd") is None
    assert evaluation.get("latency_ms") is None


def test_atif_ingest_rejects_deleted_evaluation(client: TestClient) -> None:
    evaluation_id = "soft-deleted-exp"
    group_id = _ensure_group(client)
    created = client.post(
        EVALUATIONS,
        json={
            "name": evaluation_id,
            "experiment_group_id": group_id,
            "dataset_name": "rollup-dataset",
            "dataset_version": "v1",
        },
    )
    assert created.status_code == 201, created.text
    deleted = client.delete(f"{EVALUATIONS}/{evaluation_id}")
    assert deleted.status_code == 204, deleted.text

    response = client.post(
        ATIF_INGEST,
        json=_atif_body(
            started_at=SESSION_STARTED_AT,
            evaluation_id=evaluation_id,
            run_id="run-1",
            test_case_id="case-1",
            score=1.0,
            cost_usd=0.01,
            latency_ms=100,
            offset_seconds=0,
        ),
    )
    assert response.status_code == 400, response.text
    assert "deleted" in response.json()["detail"].lower()


def test_atif_ingest_rejects_unknown_evaluation_context(client: TestClient) -> None:
    response = client.post(
        ATIF_INGEST,
        json=_atif_body(
            started_at=SESSION_STARTED_AT,
            evaluation_id="missing-exp",
            run_id="run-1",
            test_case_id="case-1",
            score=1.0,
            cost_usd=0.01,
            latency_ms=100,
            offset_seconds=0,
        ),
    )

    assert response.status_code == 400, response.text
    assert "must be created before it can be logged" in response.json()["detail"]


def test_atif_ingest_keeps_an_agent_tagged_trace_whose_evaluation_is_unknown(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    body = _atif_body(
        started_at=SESSION_STARTED_AT,
        evaluation_id="missing-agent-exp\nFORGED evaluation line",
        run_id=f"run-{uuid4().hex[:8]}",
        test_case_id="case-1",
        score=None,
        cost_usd=0.01,
        latency_ms=100,
        offset_seconds=0,
    )
    tag = body.pop("evaluation_context")
    body["agent"]["extra"] = {"evaluation_context": tag, "nemo.eval.session_id": "job-1:case-1"}
    body["session_id"] += "\r\nFORGED session line"

    response = client.post(ATIF_INGEST, json=body)

    assert response.status_code == 201, response.text
    (warning,) = [record.getMessage() for record in caplog.records if "evaluation tag" in record.getMessage()]
    assert "FORGED session line" in warning and "FORGED evaluation line" in warning
    assert "\n" not in warning and "\r" not in warning
    traces = client.get(
        "/apis/intake/v2/workspaces/default/traces",
        params={"filter": json.dumps({"session_id": body["session_id"]})},
    ).json()["data"]
    assert len(traces) == 1
    assert traces[0].get("evaluation_context") is None


def test_deprecated_evaluation_context_hydrates_evaluation_rollups(client: TestClient) -> None:
    evaluation_id = "legacy-eval-context-exp"
    group_id = _ensure_group(client)
    created = client.post(
        EVALUATIONS,
        json={
            "name": evaluation_id,
            "experiment_group_id": group_id,
            "dataset_name": "rollup-dataset",
            "dataset_version": "v1",
        },
    )
    assert created.status_code == 201, created.text

    response = client.post(
        ATIF_INGEST,
        json={
            **_atif_body(
                started_at=SESSION_STARTED_AT,
                evaluation_id=evaluation_id,
                run_id="run-1",
                test_case_id="case-1",
                score=1.0,
                cost_usd=0.01,
                latency_ms=100,
                offset_seconds=0,
            ),
            "evaluation_context": {"evaluation_id": evaluation_id, "test_case_id": "case-1"},
        },
    )

    assert response.status_code == 201, response.text

    fetched = client.get(f"{EVALUATIONS}/{evaluation_id}")
    assert fetched.status_code == 200, fetched.text
    evaluation = fetched.json()
    assert evaluation["run_count"] == 1
    assert evaluation["aggregate_scores"]["reward"]["mean"] == pytest.approx(1.0)


def test_evaluation_rollups_count_missing_scores_as_zero(client: TestClient) -> None:
    # ASE-616 fixed denominator: a run with no score counts as 0 regardless of whether it errored; a run
    # that did record a score keeps it. So every attempted test case lands in the denominator.
    evaluation_id = "rollup-missing-zero"
    group_id = _ensure_group(client)
    created = client.post(
        EVALUATIONS,
        json={
            "name": evaluation_id,
            "experiment_group_id": group_id,
            "dataset_name": "rollup-dataset",
            "dataset_version": "v1",
        },
    )
    assert created.status_code == 201, created.text

    started_at = SESSION_STARTED_AT
    # (run_id, test_case_id, score, errored) — error state is irrelevant to scoring; it's varied only to
    # show an errored and a successful unscored run both count as 0.
    seeds: list[tuple[str, str, float | None, bool]] = [
        ("run-ok", "case-ok", 1.0, False),  # scored -> 1.0
        ("run-err", "case-err", None, True),  # errored + no score -> 0
        ("run-skip", "case-skip", None, False),  # succeeded + no score -> 0 (still counts)
        ("run-err-scored", "case-err-scored", 0.8, True),  # errored + scored -> keeps 0.8 (not zeroed)
    ]
    for index, (run_id, test_case_id, score, errored) in enumerate(seeds):
        response = client.post(
            ATIF_INGEST,
            json=_atif_body(
                started_at=started_at,
                evaluation_id=evaluation_id,
                run_id=run_id,
                test_case_id=test_case_id,
                score=score,
                cost_usd=0.10,
                latency_ms=1000,
                offset_seconds=index * 10,
                errored=errored,
            ),
        )
        assert response.status_code == 201, response.text

    evaluation = client.get(f"{EVALUATIONS}/{evaluation_id}").json()
    assert evaluation["run_count"] == 4

    reward = evaluation["aggregate_scores"]["reward"]
    # All 4 test cases are in the denominator: the two unscored runs (errored and successful) count as 0,
    # and the errored-but-scored run keeps its 0.8. mean = avg(1.0, 0.0, 0.0, 0.8) = 0.45.
    assert reward["count"] == 4
    assert reward["sum"] == pytest.approx(1.8)
    assert reward["mean"] == pytest.approx(0.45)


def test_recreated_evaluation_does_not_inherit_deleted_namesake_results(client: TestClient) -> None:
    """A recreated Evaluation sees only runs ingested since its own creation, even under a reused session id."""
    evaluation_name = f"rollup-recreate-{uuid4().hex}"
    group_id = _ensure_group(client)
    body = {
        "name": evaluation_name,
        "experiment_group_id": group_id,
        "dataset_name": "rollup-dataset",
        "dataset_version": "v1",
    }
    first = client.post(EVALUATIONS, json=body)
    assert first.status_code == 201, first.text

    # The deleted evaluation's lifetime: one run, ingested before the delete.
    response = client.post(
        ATIF_INGEST,
        json=_atif_body(
            started_at=SESSION_STARTED_AT,
            evaluation_id=evaluation_name,
            run_id="old-run",
            test_case_id="old-case",
            score=0.4,
            cost_usd=0.05,
            latency_ms=500,
            offset_seconds=0,
        ),
    )
    assert response.status_code == 201, response.text
    assert client.get(f"{EVALUATIONS}/{evaluation_name}").json()["run_count"] == 1

    deleted = client.delete(f"{EVALUATIONS}/{evaluation_name}")
    assert deleted.status_code == 204, deleted.text

    second = client.post(EVALUATIONS, json=body)
    assert second.status_code == 201, second.text
    assert second.json()["id"] != first.json()["id"]

    fetched = client.get(f"{EVALUATIONS}/{evaluation_name}")
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["run_count"] == 0
    sessions = client.get(f"{EVALUATIONS}/{evaluation_name}/sessions")
    assert sessions.status_code == 200, sessions.text
    assert sessions.json()["pagination"]["total_results"] == 0
    assert sessions.json()["data"] == []

    response = client.post(
        ATIF_INGEST,
        json=_atif_body(
            started_at=SESSION_STARTED_AT,
            evaluation_id=evaluation_name,
            run_id="old-run",
            test_case_id="old-case",
            score=1.0,
            cost_usd=0.10,
            latency_ms=100,
            offset_seconds=0,
        ),
    )
    assert response.status_code == 201, response.text

    fetched = client.get(f"{EVALUATIONS}/{evaluation_name}")
    assert fetched.status_code == 200, fetched.text
    recreated = fetched.json()
    assert recreated["run_count"] == 1
    assert recreated["test_case_count"] == 1
    assert recreated["aggregate_scores"]["reward"]["count"] == 1
    assert recreated["aggregate_scores"]["reward"]["mean"] == pytest.approx(1.0)
    assert recreated["cost_usd"]["mean"] == pytest.approx(0.10)
    assert recreated["latency_ms"]["mean"] == pytest.approx(100)

    sessions = client.get(f"{EVALUATIONS}/{evaluation_name}/sessions")
    assert sessions.status_code == 200, sessions.text
    assert sessions.json()["pagination"]["total_results"] == 1
    session = sessions.json()["data"][0]
    assert session["test_case_name"] == "old-case"
    assert session["evaluator_scores"] == {"reward": pytest.approx(1.0)}
    assert session["cost_total_usd"] == pytest.approx(0.10)


def test_a_session_list_filter_applies_to_the_agent_trace_that_shows_a_row(client: TestClient) -> None:
    """Filtering by status or test case does not bring back a row's copy that its agent trace hides."""
    evaluation_id = f"filtered-join-{uuid4().hex[:8]}"
    _create_named_evaluation(client, evaluation_id)
    copy_of_case_1 = f"{evaluation_id}-fallback-case-1"

    # (run, test case, score, errored, the eval session id the agent tagged its trace with)
    seeds: list[tuple[str, str, float | None, bool, str | None]] = [
        ("fallback", "case-1", 1.0, False, None),
        ("agent", "case-1", None, True, copy_of_case_1),
        ("run", "case-2", 0.0, True, None),
        ("self", "case-3", 0.0, False, f"{evaluation_id}-self-case-3"),
    ]
    for index, (run_id, test_case_id, score, errored, eval_session_id) in enumerate(seeds):
        body = _atif_body(
            started_at=SESSION_STARTED_AT,
            evaluation_id=evaluation_id,
            run_id=run_id,
            test_case_id=test_case_id,
            score=score,
            cost_usd=0.10,
            latency_ms=1000,
            offset_seconds=index * 10,
        )
        if errored:
            body["extra"]["error"] = {"type": "AgentError", "message": "the agent failed"}
        if eval_session_id is not None:
            body["agent"]["extra"] = {"nemo.eval.session_id": eval_session_id}
        response = _post_atif(client, body)
        assert response.status_code == 201, response.text

    def listed(params: dict[str, str]) -> tuple[int, set[str]]:
        page = client.get(f"{EVALUATIONS}/{evaluation_id}/sessions", params=params).json()
        return page["pagination"]["total_results"], {row["session_id"] for row in page["data"]}

    agent_of_case_1, run_of_case_2 = f"{evaluation_id}-agent-case-1", f"{evaluation_id}-run-case-2"
    # A trace tagged with its own session id is not a copy that it hides.
    tagged_itself = f"{evaluation_id}-self-case-3"
    assert listed({}) == (3, {agent_of_case_1, run_of_case_2, tagged_itself})
    assert listed({"filter[status]": "error"}) == (2, {agent_of_case_1, run_of_case_2})
    assert listed({"filter[status]": "success"}) == (1, {tagged_itself})
    assert listed({"filter[test_case_name]": "case-1"}) == (1, {agent_of_case_1})


def test_a_recreated_evaluation_joins_agent_traces_on_its_own_lifetime_alone(client: TestClient) -> None:
    """A deleted namesake's tag or score under a reused session id neither hides a copy nor scores an agent trace."""
    suffix = uuid4().hex[:8]
    baseline, candidate = f"lifetime-join-base-{suffix}", f"lifetime-join-cand-{suffix}"
    _create_named_evaluation(client, baseline)
    _create_named_evaluation(client, candidate)

    # (evaluation, run, test case, score, cost, trajectory, the eval session id the agent tagged its trace with)
    def ingest(seeds: list[tuple[str, str, str, float | None, float, str, str | None]]) -> None:
        for index, (evaluation_id, run_id, test_case_id, score, cost_usd, trajectory_id, eval_session_id) in enumerate(
            seeds
        ):
            body = _atif_body(
                started_at=SESSION_STARTED_AT,
                evaluation_id=evaluation_id,
                run_id=run_id,
                test_case_id=test_case_id,
                score=score,
                cost_usd=cost_usd,
                latency_ms=1000,
                offset_seconds=index * 10,
            )
            body["trajectory_id"] = trajectory_id
            if eval_session_id is not None:
                body["agent"]["extra"] = {"nemo.eval.session_id": eval_session_id}
            response = _post_atif(client, body)
            assert response.status_code == 201, response.text

    copy_of_case_1, copy_of_case_2 = f"{candidate}-fallback-case-1", f"{candidate}-fallback-case-2"
    agent_of_case_1 = f"{candidate}-agent-case-1"
    ingest(
        [
            (candidate, "agent", "case-1", 0.4, 0.50, "old", None),
            (candidate, "current", "case-2", None, 0.50, "old", copy_of_case_2),
        ]
    )
    deleted = client.delete(f"{EVALUATIONS}/{candidate}")
    assert deleted.status_code == 204, deleted.text
    _create_named_evaluation(client, candidate)

    ingest(
        [
            (baseline, "run", "case-1", 1.0, 0.10, "new", None),
            (baseline, "run", "case-2", 0.5, 0.20, "new", None),
            (candidate, "fallback", "case-1", 1.0, 0.10, "new", None),
            (candidate, "agent", "case-1", None, 0.90, "new", copy_of_case_1),
            (candidate, "fallback", "case-2", 0.5, 0.10, "new", None),
            (candidate, "current", "case-2", None, 0.30, "new", None),
        ]
    )

    evaluation = client.get(f"{EVALUATIONS}/{candidate}").json()
    assert evaluation["run_count"] == 3
    # Per test case: case-1 is the agent trace alone; case-2 averages its copy with its other session.
    assert evaluation["cost_usd"]["sum"] == pytest.approx(0.90 + 0.20)
    assert evaluation["aggregate_scores"]["reward"]["mean"] == pytest.approx((1.0 + 0.25) / 2)
    sessions = client.get(f"{EVALUATIONS}/{candidate}/sessions").json()
    assert {row["session_id"]: row["evaluator_scores"] for row in sessions["data"]} == {
        agent_of_case_1: {"reward": 1.0},
        copy_of_case_2: {"reward": 0.5},
        f"{candidate}-current-case-2": {},
    }

    def compare(metric: str) -> tuple[int, int, int, int]:
        compared = client.get(
            f"{EVALUATIONS}/compare", params={"baseline": baseline, "candidate": candidate, "metric": metric}
        ).json()
        return compared["n_pairs"], compared["better"], compared["same"], compared["worse"]

    assert compare("evaluators.reward") == (2, 0, 2, 0)
    assert compare("cost_usd") == (2, 0, 1, 1)


def _atif_body(
    *,
    started_at: datetime,
    evaluation_id: str,
    run_id: str,
    test_case_id: str,
    score: float | None,
    cost_usd: float,
    latency_ms: int,
    offset_seconds: int,
    errored: bool = False,
) -> dict[str, Any]:
    """Build an ATIF ingest body. ``score=None`` records no evaluator reward (an unscored run);
    ``errored=True`` marks the trajectory as failed so the root span status is ``error``."""
    session_started_at = started_at + timedelta(seconds=offset_seconds)
    finished_at = session_started_at + timedelta(milliseconds=latency_ms)
    session_id = f"{evaluation_id}-{run_id}-{test_case_id}"
    step: dict[str, Any] = {
        "step_id": 1,
        "timestamp": _iso(session_started_at),
        "source": "agent",
        "model_name": "provider/sample-model",
        "message": f"solved {test_case_id}",
        "metrics": {
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "cost_usd": cost_usd,
        },
    }
    if errored:
        # A "[error]" tool result marks the trajectory as failed -> root span status becomes `error`.
        step["tool_calls"] = [{"tool_call_id": "call-1", "function_name": "bash", "arguments": {}}]
        step["observation"] = {"results": [{"source_call_id": "call-1", "content": "[error] task failed"}]}
    extra: dict[str, Any] = {
        "task_id": test_case_id,
        "task_name": test_case_id,
        "verifier": {
            "started_at": _iso(session_started_at),
            "finished_at": _iso(finished_at),
        },
    }
    if score is not None:
        extra["verifier_result"] = {"rewards": {"reward": score}}
    return {
        "schema_version": "ATIF-v1.7",
        "session_id": session_id,
        "evaluation_context": {
            "evaluation_name": evaluation_id,
            "test_case_name": test_case_id,
        },
        "extra": extra,
        "agent": {
            "name": "sample-agent",
            "version": "1.0.0",
            "model_name": "provider/sample-model",
        },
        "steps": [step],
    }


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def test_failed_evaluator_results_are_counted_not_inferred(client: TestClient) -> None:
    """A FAILED result keeps the attempt at 0 in the mean (as a missing row always did) but also
    surfaces it: the evaluation rollup reports ``failed_count`` and the session lists the evaluator."""
    evaluation_id = "rollup-failed-rows"
    group_id = _ensure_group(client)
    created = client.post(
        EVALUATIONS,
        json={
            "name": evaluation_id,
            "experiment_group_id": group_id,
            "dataset_name": "rollup-dataset",
            "dataset_version": "v1",
        },
    )
    assert created.status_code == 201, created.text

    started_at = SESSION_STARTED_AT
    seeds: list[tuple[str, str, float | None]] = [
        ("run-ok", "case-ok", 1.0),  # scored -> 1.0
        ("run-judge-down", "case-judge-down", None),  # no reward; the judge records a FAILED row below
    ]
    for index, (run_id, test_case_id, score) in enumerate(seeds):
        response = client.post(
            ATIF_INGEST,
            json=_atif_body(
                started_at=started_at,
                evaluation_id=evaluation_id,
                run_id=run_id,
                test_case_id=test_case_id,
                score=score,
                cost_usd=0.10,
                latency_ms=1000,
                offset_seconds=index * 10,
            ),
        )
        assert response.status_code == 201, response.text

    failed_session = f"{evaluation_id}-run-judge-down-case-judge-down"
    posted = client.post(
        "/apis/intake/v2/workspaces/default/evaluator-results",
        json={
            "span_id": "root-span-unknown",
            "session_id": failed_session,
            "name": "reward",
            "data_type": "NUMERIC",
            "status": "FAILED",
            "comment": "judge endpoint unreachable",
        },
    )
    assert posted.status_code == 201, posted.text

    evaluation = client.get(f"{EVALUATIONS}/{evaluation_id}").json()
    reward = evaluation["aggregate_scores"]["reward"]
    # Same arithmetic as a missing row: mean = avg(1.0, 0) over 2 test cases ...
    assert reward["count"] == 2
    assert reward["mean"] == pytest.approx(0.5)
    # ... but the failure is now a fact of the record, not an inference.
    assert reward["failed_count"] == 1

    sessions = client.get(f"{EVALUATIONS}/{evaluation_id}/sessions", params={"page_size": 50})
    assert sessions.status_code == 200, sessions.text
    by_session = {row["session_id"]: row for row in sessions.json()["data"]}
    assert by_session[failed_session]["failed_evaluators"] == ["reward"]
    assert by_session[failed_session]["evaluator_scores"] == {}
    scored_session = f"{evaluation_id}-run-ok-case-ok"
    assert by_session[scored_session]["failed_evaluators"] == []
    assert by_session[scored_session]["evaluator_scores"] == {"reward": 1.0}


def test_an_evaluator_that_failed_everywhere_still_appears_in_the_rollup(client: TestClient) -> None:
    evaluation_id = "rollup-all-failed"
    group_id = _ensure_group(client)
    created = client.post(
        EVALUATIONS,
        json={
            "name": evaluation_id,
            "experiment_group_id": group_id,
            "dataset_name": "rollup-dataset",
            "dataset_version": "v1",
        },
    )
    assert created.status_code == 201, created.text
    started_at = SESSION_STARTED_AT
    response = client.post(
        ATIF_INGEST,
        json=_atif_body(
            started_at=started_at,
            evaluation_id=evaluation_id,
            run_id="run-1",
            test_case_id="case-1",
            score=None,
            cost_usd=0.10,
            latency_ms=1000,
            offset_seconds=0,
        ),
    )
    assert response.status_code == 201, response.text
    posted = client.post(
        "/apis/intake/v2/workspaces/default/evaluator-results",
        json={
            "span_id": "root-span-unknown",
            "session_id": f"{evaluation_id}-run-1-case-1",
            "name": "judge.accuracy",
            "data_type": "NUMERIC",
            "status": "FAILED",
        },
    )
    assert posted.status_code == 201, posted.text

    evaluation = client.get(f"{EVALUATIONS}/{evaluation_id}").json()
    # Before FAILED rows existed this evaluator would simply be absent from the response.
    judge = evaluation["aggregate_scores"]["judge.accuracy"]
    assert judge["count"] == 1
    assert judge["mean"] == pytest.approx(0.0)
    assert judge["failed_count"] == 1


def _post_atif(client: TestClient, body: dict[str, Any]) -> Any:
    return client.post(ATIF_INGEST, json=body)


def _create_named_evaluation(client: TestClient, evaluation_id: str, group: str = "rollup-test-group") -> None:
    group_id = _ensure_group(client, group)
    created = client.post(
        EVALUATIONS,
        json={
            "name": evaluation_id,
            "experiment_group_id": group_id,
            "dataset_name": "rollup-dataset",
            "dataset_version": "v1",
        },
    )
    assert created.status_code == 201, created.text


def _body_with_context_in_extra(*, evaluation_id: str, test_case_id: str = "case-1") -> dict[str, Any]:
    body = _atif_body(
        started_at=SESSION_STARTED_AT,
        evaluation_id=evaluation_id,
        run_id="run-1",
        test_case_id=test_case_id,
        score=1.0,
        cost_usd=0.01,
        latency_ms=100,
        offset_seconds=0,
    )
    body["extra"]["evaluation_context"] = body.pop("evaluation_context")
    return body


def test_extra_evaluation_context_hydrates_evaluation_rollups(client: TestClient) -> None:
    evaluation_id = "extra-eval-context-exp"
    _create_named_evaluation(client, evaluation_id)

    response = _post_atif(client, _body_with_context_in_extra(evaluation_id=evaluation_id))
    assert response.status_code == 201, response.text

    fetched = client.get(f"{EVALUATIONS}/{evaluation_id}")
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["run_count"] == 1


def test_top_level_evaluation_context_still_hydrates_rollups(client: TestClient) -> None:
    evaluation_id = "top-level-eval-context-exp"
    _create_named_evaluation(client, evaluation_id)
    body = _atif_body(
        started_at=SESSION_STARTED_AT,
        evaluation_id=evaluation_id,
        run_id="run-1",
        test_case_id="case-1",
        score=1.0,
        cost_usd=0.01,
        latency_ms=100,
        offset_seconds=0,
    )

    response = _post_atif(client, body)
    assert response.status_code == 201, response.text
    assert client.get(f"{EVALUATIONS}/{evaluation_id}").json()["run_count"] == 1


def test_matching_top_level_and_extra_evaluation_context_hydrates_rollups(client: TestClient) -> None:
    evaluation_id = "matching-eval-context-exp"
    _create_named_evaluation(client, evaluation_id)
    body = _atif_body(
        started_at=SESSION_STARTED_AT,
        evaluation_id=evaluation_id,
        run_id="run-1",
        test_case_id="case-1",
        score=1.0,
        cost_usd=0.01,
        latency_ms=100,
        offset_seconds=0,
    )
    body["extra"]["evaluation_context"] = body["evaluation_context"]

    response = _post_atif(client, body)
    assert response.status_code == 201, response.text
    assert client.get(f"{EVALUATIONS}/{evaluation_id}").json()["run_count"] == 1


def test_conflicting_evaluation_context_locations_are_rejected(client: TestClient) -> None:
    evaluation_id = "conflict-eval-context-exp"
    _create_named_evaluation(client, evaluation_id)
    body = _atif_body(
        started_at=SESSION_STARTED_AT,
        evaluation_id=evaluation_id,
        run_id="run-1",
        test_case_id="case-1",
        score=1.0,
        cost_usd=0.01,
        latency_ms=100,
        offset_seconds=0,
    )
    body["extra"]["evaluation_context"] = {"evaluation_name": "other-eval", "test_case_name": "case-1"}

    response = _post_atif(client, body)
    assert response.status_code == 422, response.text
    assert "must match" in response.text


def test_extra_evaluation_context_for_missing_evaluation_is_rejected(client: TestClient) -> None:
    response = _post_atif(client, _body_with_context_in_extra(evaluation_id="missing-extra-eval"))

    assert response.status_code == 400, response.text
    assert "must be created before it can be logged" in response.json()["detail"]


def test_non_object_extra_evaluation_context_is_rejected(client: TestClient) -> None:
    body = _body_with_context_in_extra(evaluation_id="ignored-shape-eval")
    body["extra"]["evaluation_context"] = "not-an-object"

    response = _post_atif(client, body)
    assert response.status_code == 422, response.text


def test_an_agent_trace_shows_its_row_with_the_scores_of_the_rows_copy(client: TestClient) -> None:
    """A row shows once: as the newest agent trace tagged with the row's copy's session id, scored by the copy."""
    suffix = uuid4().hex[:8]
    baseline, candidate = f"agent-join-base-{suffix}", f"agent-join-cand-{suffix}"
    _create_named_evaluation(client, baseline)
    _create_named_evaluation(client, candidate)
    copy_of_case_1, copy_of_case_4 = f"{candidate}-fallback-case-1", f"{candidate}-fallback-case-4"

    # (evaluation, run, test case, score, cost, the eval session id the agent tagged its trace with)
    seeds: list[tuple[str, str, str, float | None, float, str | None]] = [
        (baseline, "run", "case-1", 0.0, 0.10, None),
        (baseline, "run", "case-2", 1.0, 0.10, None),
        (baseline, "run", "case-3", 0.0, 0.10, None),
        (baseline, "run", "case-4", 1.0, 0.10, None),
        (baseline, "run", "case-5", 1.0, 0.10, None),
        (candidate, "fallback", "case-1", 1.0, 0.10, None),
        (candidate, "agent", "case-1", None, 0.90, copy_of_case_1),
        (candidate, "agent", "case-2", None, 0.20, "job-1:case-2"),
        (candidate, "fallback", "case-3", 0.0, 0.30, None),
        (candidate, "fallback", "case-4", 0.5, 0.10, None),
        (candidate, "first", "case-4", None, 0.40, copy_of_case_4),
        (candidate, "retry", "case-4", None, 0.60, copy_of_case_4),
        (candidate, "run", "case-5", 1.0, 0.05, None),
    ]
    for index, (evaluation_id, run_id, test_case_id, score, cost_usd, eval_session_id) in enumerate(seeds):
        body = _atif_body(
            started_at=SESSION_STARTED_AT,
            evaluation_id=evaluation_id,
            run_id=run_id,
            test_case_id=test_case_id,
            score=score,
            cost_usd=cost_usd,
            latency_ms=1000,
            offset_seconds=index * 10,
        )
        if eval_session_id is not None:
            body["agent"]["extra"] = {"nemo.eval.session_id": eval_session_id}
        response = _post_atif(client, body)
        assert response.status_code == 201, response.text
    # The judge failed on case-1's copy and on case-4's superseded attempt; both count for the row's shown trace.
    for judged_session_id in (copy_of_case_1, f"{candidate}-first-case-4"):
        posted = client.post(
            "/apis/intake/v2/workspaces/default/evaluator-results",
            json={
                "span_id": "root-span-unknown",
                "session_id": judged_session_id,
                "name": "judge",
                "data_type": "NUMERIC",
                "status": "FAILED",
            },
        )
        assert posted.status_code == 201, posted.text

    evaluation = client.get(f"{EVALUATIONS}/{candidate}").json()
    assert evaluation["run_count"] == 5
    assert evaluation["cost_usd"]["sum"] == pytest.approx(2.05)
    assert evaluation["aggregate_scores"]["reward"]["mean"] == pytest.approx(0.5)
    assert evaluation["aggregate_scores"]["judge"]["failed_count"] == 2

    sessions = client.get(f"{EVALUATIONS}/{candidate}/sessions").json()
    assert sessions["pagination"]["total_results"] == 5
    assert {
        row["session_id"]: (row["evaluator_scores"], row["failed_evaluators"], row["cost_total_usd"])
        for row in sessions["data"]
    } == {
        f"{candidate}-agent-case-1": ({"reward": 1.0}, ["judge"], pytest.approx(0.90)),
        f"{candidate}-agent-case-2": ({}, [], pytest.approx(0.20)),
        f"{candidate}-fallback-case-3": ({"reward": 0.0}, [], pytest.approx(0.30)),
        f"{candidate}-retry-case-4": ({"reward": 0.5}, ["judge"], pytest.approx(0.60)),
        f"{candidate}-run-case-5": ({"reward": 1.0}, [], pytest.approx(0.05)),
    }

    def compare(metric: str) -> dict[str, Any]:
        return client.get(
            f"{EVALUATIONS}/compare", params={"baseline": baseline, "candidate": candidate, "metric": metric}
        ).json()

    # case-2 has no score and is left out; case-1 gains on the copy's score, case-4 loses.
    compared = compare("evaluators.reward")
    assert (compared["n_pairs"], compared["better"], compared["same"], compared["worse"]) == (4, 1, 2, 1)
    # Each row's cost is its shown session's: 0.90, 0.20, 0.30, 0.60 and 0.05 against 0.10 each.
    assert compare("cost_usd")["mean_paired_difference"] == pytest.approx(0.31)


def _ingest_seeds(client: TestClient, seeds: list[dict[str, Any]]) -> None:
    """Ingest ATIF sessions ten seconds apart unless ``offset`` says otherwise; ``tag`` is the eval session id the
    agent tagged its trace with."""
    for index, seed in enumerate(seeds):
        body = _atif_body(
            started_at=SESSION_STARTED_AT,
            evaluation_id=seed["evaluation"],
            run_id=seed["run"],
            test_case_id=seed["case"],
            score=seed.get("score"),
            cost_usd=seed.get("cost", 0.10),
            latency_ms=1000,
            offset_seconds=seed.get("offset", index * 10),
        )
        if "session_id" in seed:
            body["session_id"] = seed["session_id"]
            body["trajectory_id"] = seed["evaluation"]
        if seed.get("tag") is not None:
            body["agent"]["extra"] = {"nemo.eval.session_id": seed["tag"]}
        if "agent_name" in seed:
            body["agent"]["name"] = seed["agent_name"]
        if "model_name" in seed:
            body["agent"]["model_name"] = body["steps"][0]["model_name"] = seed["model_name"]
        response = _post_atif(client, body)
        assert response.status_code == 201, response.text


def _listed_scores(client: TestClient, evaluation_id: str) -> dict[str, dict[str, float]]:
    sessions = client.get(f"{EVALUATIONS}/{evaluation_id}/sessions").json()
    return {row["session_id"]: row["evaluator_scores"] for row in sessions["data"]}


def test_evaluations_that_share_an_agent_session_id_each_join_their_own_rows(client: TestClient) -> None:
    """One agent session id tagged for a row in each of two Evaluations, plus a tag naming the other Evaluation's
    copy: each Evaluation hides and scores only its own rows, alone or compared."""
    suffix = uuid4().hex[:8]
    baseline, candidate = f"shared-join-base-{suffix}", f"shared-join-cand-{suffix}"
    group = f"shared-join-{suffix}"
    _create_named_evaluation(client, baseline, group)
    _create_named_evaluation(client, candidate, group)
    shared = f"shared-agent-session-{suffix}"
    base_copy_1, base_copy_2 = f"{baseline}-fallback-case-1", f"{baseline}-fallback-case-2"
    cand_copy_1 = f"{candidate}-fallback-case-1"
    _ingest_seeds(
        client,
        [
            {"evaluation": baseline, "run": "fallback", "case": "case-1", "score": 0.0},
            {"evaluation": baseline, "run": "agent", "case": "case-1", "session_id": shared, "tag": base_copy_1},
            {"evaluation": baseline, "run": "fallback", "case": "case-2", "score": 1.0},
            {"evaluation": candidate, "run": "fallback", "case": "case-1", "score": 1.0},
            {"evaluation": candidate, "run": "agent", "case": "case-1", "session_id": shared, "tag": cand_copy_1},
            {"evaluation": candidate, "run": "agent", "case": "case-2", "tag": base_copy_2},
        ],
    )

    assert _listed_scores(client, baseline) == {shared: {"reward": 0.0}, base_copy_2: {"reward": 1.0}}
    assert _listed_scores(client, candidate) == {shared: {"reward": 1.0}, f"{candidate}-agent-case-2": {}}
    # The list reads both Evaluations' rollups in one batch.
    listed = client.get(EVALUATIONS, params={"filter[experiment_group_id]": _ensure_group(client, group)}).json()
    assert {
        evaluation["name"]: (evaluation["run_count"], evaluation["aggregate_scores"]["reward"]["mean"])
        for evaluation in listed["data"]
    } == {baseline: (2, pytest.approx(0.5)), candidate: (2, pytest.approx(0.5))}

    def compare(metric: str) -> tuple[int, int, int, int]:
        compared = client.get(
            f"{EVALUATIONS}/compare", params={"baseline": baseline, "candidate": candidate, "metric": metric}
        ).json()
        return compared["n_pairs"], compared["better"], compared["same"], compared["worse"]

    # case-2 has no candidate score and is left out; case-1 improves from 0.0 to 1.0.
    assert compare("evaluators.reward") == (1, 1, 0, 0)
    # Both test cases pair on latency: the candidate's tag naming the baseline's copy hides nothing.
    assert compare("latency_ms") == (2, 0, 2, 0)


def test_a_pooled_read_scores_each_evaluation_only_with_results_from_its_own_lifetime(client: TestClient) -> None:
    """A score on a shared agent session id, ingested before the newer Evaluation was created, scores only the older
    Evaluation, whether the two are read alone or together."""
    suffix = uuid4().hex[:8]
    baseline, candidate = f"pooled-lifetime-base-{suffix}", f"pooled-lifetime-cand-{suffix}"
    group = f"pooled-lifetime-{suffix}"
    shared = f"pooled-lifetime-session-{suffix}"
    cand_copy = f"{candidate}-fallback-case-1"
    _create_named_evaluation(client, baseline, group)
    _ingest_seeds(
        client, [{"evaluation": baseline, "run": "agent", "case": "case-1", "session_id": shared, "score": 1.0}]
    )
    _create_named_evaluation(client, candidate, group)
    _ingest_seeds(
        client,
        [
            {"evaluation": candidate, "run": "fallback", "case": "case-1", "score": 0.0},
            {"evaluation": candidate, "run": "agent", "case": "case-1", "session_id": shared, "tag": cand_copy},
        ],
    )

    assert _listed_scores(client, candidate) == {shared: {"reward": 0.0}}
    alone = client.get(f"{EVALUATIONS}/{candidate}").json()
    assert alone["aggregate_scores"]["reward"]["mean"] == pytest.approx(0.0)
    listed = client.get(EVALUATIONS, params={"filter[experiment_group_id]": _ensure_group(client, group)}).json()
    assert {evaluation["name"]: evaluation["aggregate_scores"]["reward"]["mean"] for evaluation in listed["data"]} == {
        baseline: pytest.approx(1.0),
        candidate: pytest.approx(0.0),
    }
    compared = client.get(
        f"{EVALUATIONS}/compare", params={"baseline": baseline, "candidate": candidate, "metric": "evaluators.reward"}
    ).json()
    assert compared["mean_paired_difference"] == pytest.approx(-1.0)


def test_a_corrected_agent_trace_without_its_tag_gives_its_row_back_to_the_copy(client: TestClient) -> None:
    """Re-ingesting an agent trace without its tag replaces the tagged version, so the row's copy shows again."""
    evaluation_id = f"corrected-join-{uuid4().hex[:8]}"
    _create_named_evaluation(client, evaluation_id)
    copy_of_case_1 = f"{evaluation_id}-fallback-case-1"
    agent = {"evaluation": evaluation_id, "run": "agent", "case": "case-1", "tag": copy_of_case_1, "offset": 10}
    _ingest_seeds(client, [{"evaluation": evaluation_id, "run": "fallback", "case": "case-1", "score": 1.0}, agent])
    assert _listed_scores(client, evaluation_id) == {f"{evaluation_id}-agent-case-1": {"reward": 1.0}}

    _ingest_seeds(client, [{**agent, "tag": None}])

    assert _listed_scores(client, evaluation_id) == {
        copy_of_case_1: {"reward": 1.0},
        f"{evaluation_id}-agent-case-1": {},
    }
    assert client.get(f"{EVALUATIONS}/{evaluation_id}").json()["run_count"] == 2


def test_each_session_of_a_row_counts_once_toward_its_owner(client: TestClient) -> None:
    """A trace tagged with its own session id that another trace of its row supersedes counts once in the mean."""
    evaluation_id = f"once-join-{uuid4().hex[:8]}"
    _create_named_evaluation(client, evaluation_id)
    tagged_itself = f"{evaluation_id}-self-case-1"
    _ingest_seeds(
        client,
        [
            {"evaluation": evaluation_id, "run": "self", "case": "case-1", "score": 1.0, "tag": tagged_itself},
            {"evaluation": evaluation_id, "run": "agent", "case": "case-1", "score": 0.0, "tag": tagged_itself},
        ],
    )

    assert _listed_scores(client, evaluation_id) == {f"{evaluation_id}-agent-case-1": {"reward": 0.5}}
    evaluation = client.get(f"{EVALUATIONS}/{evaluation_id}").json()
    assert evaluation["aggregate_scores"]["reward"]["mean"] == pytest.approx(0.5)


def test_a_tagged_session_stays_in_its_own_row_when_another_session_is_tagged_with_its_id(
    client: TestClient,
) -> None:
    """A session tagged for one row, whose id a newer session uses as its own tag, is owned once: by its own row."""
    evaluation_id = f"chain-join-{uuid4().hex[:8]}"
    _create_named_evaluation(client, evaluation_id)
    copy_of_case_1, agent_of_case_1 = f"{evaluation_id}-fallback-case-1", f"{evaluation_id}-agent-case-1"
    _ingest_seeds(
        client,
        [
            {"evaluation": evaluation_id, "run": "fallback", "case": "case-1", "score": 1.0},
            {"evaluation": evaluation_id, "run": "agent", "case": "case-1", "score": 0.0, "tag": copy_of_case_1},
            {"evaluation": evaluation_id, "run": "retry", "case": "case-2", "score": 1.0, "tag": agent_of_case_1},
        ],
    )

    assert _listed_scores(client, evaluation_id) == {
        agent_of_case_1: {"reward": 0.5},
        f"{evaluation_id}-retry-case-2": {"reward": 1.0},
    }
    evaluation = client.get(f"{EVALUATIONS}/{evaluation_id}").json()
    assert evaluation["run_count"] == 2
    assert evaluation["aggregate_scores"]["reward"]["mean"] == pytest.approx((0.5 + 1.0) / 2)


def test_a_row_names_the_sessions_that_hold_its_evaluator_results(client: TestClient) -> None:
    """The reason an evaluator failed can be looked up from the row, whichever of the row's sessions it judged."""
    evaluation_id = f"reason-join-{uuid4().hex[:8]}"
    _create_named_evaluation(client, evaluation_id)
    copy_of_case_1, copy_of_case_2 = f"{evaluation_id}-fallback-case-1", f"{evaluation_id}-fallback-case-2"
    first_try_of_case_2, untagged = f"{evaluation_id}-first-case-2", f"{evaluation_id}-run-case-3"
    _ingest_seeds(
        client,
        [
            {"evaluation": evaluation_id, "run": "fallback", "case": "case-1"},
            {"evaluation": evaluation_id, "run": "agent", "case": "case-1", "tag": copy_of_case_1},
            {"evaluation": evaluation_id, "run": "fallback", "case": "case-2", "score": 1.0},
            {"evaluation": evaluation_id, "run": "first", "case": "case-2", "tag": copy_of_case_2},
            {"evaluation": evaluation_id, "run": "retry", "case": "case-2", "tag": copy_of_case_2},
            {"evaluation": evaluation_id, "run": "run", "case": "case-3"},
            {"evaluation": evaluation_id, "run": "run", "case": "case-4"},
        ],
    )
    evaluator_results = "/apis/intake/v2/workspaces/default/evaluator-results"
    for judged_session_id in (copy_of_case_1, first_try_of_case_2, untagged):
        posted = client.post(
            evaluator_results,
            json={
                "span_id": "root-span-unknown",
                "session_id": judged_session_id,
                "name": "judge",
                "data_type": "NUMERIC",
                "status": "FAILED",
                "comment": f"no verdict on {judged_session_id}",
            },
        )
        assert posted.status_code == 201, posted.text

    def judge_failures(session_ids: list[str]) -> list[str]:
        reasons: list[str] = []
        for session_id in session_ids:
            params = {"filter[session_id]": session_id, "filter[name]": "judge", "filter[status]": "FAILED"}
            reasons += [result["comment"] for result in client.get(evaluator_results, params=params).json()["data"]]
        return reasons

    sessions = client.get(f"{EVALUATIONS}/{evaluation_id}/sessions").json()
    assert {
        row["session_id"]: (row["evaluator_result_session_ids"], judge_failures(row["evaluator_result_session_ids"]))
        for row in sessions["data"]
    } == {
        f"{evaluation_id}-agent-case-1": ([copy_of_case_1], [f"no verdict on {copy_of_case_1}"]),
        f"{evaluation_id}-retry-case-2": (
            [copy_of_case_2, first_try_of_case_2],
            [f"no verdict on {first_try_of_case_2}"],
        ),
        untagged: ([untagged], [f"no verdict on {untagged}"]),
        f"{evaluation_id}-run-case-4": ([], []),
    }


def test_agent_and_model_names_cover_every_session_of_a_row(client: TestClient) -> None:
    """The names stored as an Evaluation's facets include a row's copy, which the views hide behind its agent trace."""
    evaluation_id = f"names-join-{uuid4().hex[:8]}"
    _create_named_evaluation(client, evaluation_id)
    _ingest_seeds(
        client,
        [
            {
                "evaluation": evaluation_id,
                "run": "fallback",
                "case": "case-1",
                "score": 1.0,
                "agent_name": "eval-job-agent",
                "model_name": "provider/configured-model",
            },
            {
                "evaluation": evaluation_id,
                "run": "agent",
                "case": "case-1",
                "tag": f"{evaluation_id}-fallback-case-1",
                "agent_name": "deployed-agent",
                "model_name": "provider/served-model",
            },
        ],
    )

    evaluation = client.get(f"{EVALUATIONS}/{evaluation_id}").json()
    assert evaluation["run_count"] == 1
    assert set(evaluation["agent_names"]) == {"eval-job-agent", "deployed-agent"}
    assert set(evaluation["model_names"]) == {"provider/configured-model", "provider/served-model"}
