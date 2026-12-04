# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Insight routes act only on Insights in the workspace named in the path.

Authorization checks the caller's permissions against the path's workspace, so
a route that loads an Insight by id alone would let a caller with access to one
workspace read, change or delete an Insight in another. These run the real
Compass and Entities services so the lookup the route actually makes is the one
under test.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_compass_plugin.client import CompassClient
from nemo_compass_plugin.insights_import import import_insights, load_import_records
from nemo_compass_plugin.service import CompassService
from nhx.core.entities.service import EntitiesService
from nhx.intake.spans.api.dependencies import get_spans_service
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import ClientContext, create_test_client

pytestmark = pytest.mark.integration

OWNER = "team-owner"
OTHER = "team-other"


class _TestCompassService(NemoServiceAdapter):
    def __init__(self) -> None:
        super().__init__(CompassService())


def _insights_url(workspace: str, insight_id: str = "") -> str:
    url = f"/apis/compass/v2/workspaces/{workspace}/insights"
    return f"{url}/{insight_id}" if insight_id else url


@pytest.fixture
def http() -> Iterator[TestClient]:
    with create_test_client(
        _TestCompassService,
        EntitiesService,
        client_type=ClientContext,
        workspaces=[OWNER, OTHER],
        workspace=OWNER,
    ) as ctx:
        spans = AsyncMock()
        spans.latest_trace_started_at_by_group.return_value = {}
        assert isinstance(ctx.test_client.app, FastAPI)
        ctx.test_client.app.dependency_overrides[get_spans_service] = lambda: spans
        yield ctx.test_client


@pytest.fixture
def insight(http: TestClient) -> dict[str, Any]:
    response = http.post(
        _insights_url(OWNER),
        json={"title": "Retrieval truncates long documents", "agent": "research-agent", "description": "d"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_compass_id_is_persisted_and_immutable(http: TestClient) -> None:
    response = http.post(
        _insights_url(OWNER),
        json={"compass_id": "standalone/123", "title": "Finding", "agent": "research-agent", "description": "d"},
    )
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["compass_id"] == "standalone/123"
    assert created["id"] != created["compass_id"]
    url = _insights_url(OWNER, created["id"])
    assert http.get(url).json()["compass_id"] == "standalone/123"
    updated = http.patch(url, json={"title": "Renamed", "compass_id": "replacement"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["compass_id"] == "standalone/123"
    assert updated.json()["title"] == "Renamed"
    assert (
        http.get(_insights_url(OWNER), params={"agent": "research-agent"}).json()["data"][0]["compass_id"]
        == "standalone/123"
    )


def test_import_reimports_against_real_entity_store(http: TestClient, tmp_path: Path) -> None:
    def dispatch(request: httpx.Request) -> httpx.Response:
        response = http.request(
            request.method, str(request.url), content=request.content, headers=dict(request.headers)
        )
        return httpx.Response(response.status_code, content=response.content, headers=dict(response.headers))

    path = tmp_path / "insights.yaml"
    with CompassClient(
        base_url="http://testserver", http_client=httpx.Client(transport=httpx.MockTransport(dispatch))
    ) as client:
        for title, trace in (("Original", "one"), ("Renamed", "two")):
            path.write_text(
                f"- id: external-1\n  name: {title}\n  description: Details\n  evidence:\n    - trace_id: {trace}\n",
                encoding="utf-8",
            )
            result = import_insights(
                client, workspace=OWNER, agent="demo-agent", records=load_import_records(path, agent="demo-agent")
            )
            assert result[0].compass_id == "external-1"
        page = http.get(_insights_url(OWNER), params={"agent": "demo-agent"}).json()
        assert len(page["data"]) == 1
        assert page["data"][0]["title"] == "Renamed"
        assert [e["trace_id"] for e in page["data"][0]["evidence"]] == ["one", "two"]


def test_resolution_evidence_round_trip(http: TestClient) -> None:
    # Compass and the entity store are real. Stub only the named Intake evaluation's HTTP response.
    evaluation_id = "eval-original"
    assert isinstance(http.app, FastAPI)

    @http.app.get(f"/apis/intake/v2/workspaces/{OWNER}/evaluations/candidate")
    @http.app.get(f"/apis/intake/v2/workspaces/{OTHER}/evaluations/candidate")
    def candidate():
        return {
            "workspace": OWNER,
            "name": "candidate",
            "id": evaluation_id,
            "dataset_name": "val",
            "experiment_ids": ["group"],
        }

    fields = {
        "title": "Issue",
        "description": "Slow",
        "agent": "agent",
        "status": "resolved",
        "resolved_by_evaluation": "candidate",
        "resolution_note": "Passed val",
    }
    assert http.post(_insights_url(OWNER), json={**fields, "resolved_by_evaluation_id": "forged"}).status_code == 422
    # Even a successful Intake response cannot attach an evaluation from a different workspace.
    wrong_workspace = http.post(_insights_url(OTHER), json=fields)
    assert wrong_workspace.status_code == 404
    assert wrong_workspace.json()["detail"] == "Resolving evaluation not found in this workspace."
    created = http.post(_insights_url(OWNER), json=fields)
    assert created.status_code == 201, created.text
    url = _insights_url(OWNER, created.json()["id"])

    def evidence():
        row = http.get(url).json()
        return row["resolved_by_evaluation"], row["resolved_by_evaluation_id"], row["resolution_note"]

    assert evidence() == ("candidate", "eval-original", "Passed val")
    assert http.patch(url, json={"resolved_by_evaluation_id": None}).is_success
    assert evidence() == ("candidate", "eval-original", "Passed val")
    assert http.patch(url, json={"resolution_note": None}).is_success
    assert evidence() == ("candidate", "eval-original", None)
    evaluation_id = "eval-recreated"
    assert http.patch(url, json={"resolved_by_evaluation": "candidate"}).is_success
    assert evidence() == ("candidate", "eval-recreated", None)
    assert http.patch(url, json={"resolved_by_evaluation": None, "resolution_note": "manual"}).is_success
    assert evidence() == (None, None, "manual")
    assert http.patch(url, json={"resolved_by_evaluation": "candidate"}).is_success
    assert evidence() == ("candidate", "eval-recreated", "manual")
    assert http.patch(url, json={"status": "open"}).is_success
    assert evidence() == (None, None, None)
    assert http.patch(url, json=http.get(url).json()).is_success
    for patch in ({"resolution_note": "not resolved"}, {"resolved_by_evaluation_id": "forged"}):
        assert http.patch(url, json=patch).status_code == 422
    assert http.patch(
        url, json={"status": "resolved", "resolved_by_evaluation": "candidate", "resolution_note": "before delete"}
    ).is_success
    assert evidence() == ("candidate", "eval-recreated", "before delete")
    deleted = http.patch(url, json={"status": "deleted"})
    assert deleted.is_success
    assert deleted.json()["status"] == "deleted"
    assert evidence() == (None, None, None)


def test_an_insight_is_readable_in_its_own_workspace(http: TestClient, insight: dict[str, Any]) -> None:
    """The control: the lookup the other tests rely on finds the Insight at all."""
    response = http.get(_insights_url(OWNER, insight["id"]))

    assert response.status_code == 200, response.text
    assert response.json()["workspace"] == OWNER


def test_another_workspace_cannot_read_an_insight(http: TestClient, insight: dict[str, Any]) -> None:
    response = http.get(_insights_url(OTHER, insight["id"]))

    assert response.status_code == 404, response.text


def test_another_workspace_cannot_update_an_insight(http: TestClient, insight: dict[str, Any]) -> None:
    response = http.patch(_insights_url(OTHER, insight["id"]), json={"description": "overwritten"})

    assert response.status_code == 404, response.text
    assert http.get(_insights_url(OWNER, insight["id"])).json()["description"] == "d"


def test_another_workspace_cannot_delete_an_insight(http: TestClient, insight: dict[str, Any]) -> None:
    response = http.delete(_insights_url(OTHER, insight["id"]))

    assert response.status_code == 404, response.text
    assert http.get(_insights_url(OWNER, insight["id"])).status_code == 200
