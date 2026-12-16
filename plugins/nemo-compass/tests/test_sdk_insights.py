# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ``client.compass.insights`` SDK sub-resource."""

import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from nemo_compass_plugin.client import AsyncCompassClient, CompassClient
from nemo_compass_plugin.entities import InsightStatus
from nemo_compass_plugin.sdk_resources.insights import _AsyncInsightResource, _build_update_body, _InsightResource


def test_update_insight_sdk_body_omits_none_fields() -> None:
    empty = _build_update_body(agent=None, description=None, status=None, evidence=None, updated_date=None)
    partial = _build_update_body(
        agent=None,
        description="Updated description",
        status=InsightStatus.RESOLVED,
        evidence=[],
        updated_date=None,
    )

    assert empty.model_dump(mode="json", exclude_unset=True) == {}
    assert partial.model_dump(mode="json", exclude_unset=True) == {
        "description": "Updated description",
        "status": "resolved",
        "evidence": [],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    "patch",
    [
        {},
        {"severity": None},
        {"confidence": None},
        {"severity": "high", "confidence": "med"},
        {"resolution_note": None},
        {"resolved_by_evaluation": None},
        {"resolved_by_evaluation": "candidate", "resolution_note": "passed"},
    ],
)
async def test_public_sdk_update_preserves_nullable_patch(asynchronous, patch):
    response = MagicMock()
    response.http_response.json.return_value = {
        "id": "id",
        "title": "Issue",
        "description": "Details",
        "agent": "target",
        "workspace": "test",
    }
    parent = MagicMock()
    parent._client.update_insight = (
        AsyncMock(return_value=response) if asynchronous else MagicMock(return_value=response)
    )
    if asynchronous:
        await _AsyncInsightResource(parent).update(workspace="test", insight_id="id", **patch)
    else:
        _InsightResource(parent).update(workspace="test", insight_id="id", **patch)
    body = parent._client.update_insight.call_args.kwargs["body"]
    assert body.model_dump(mode="json", exclude_unset=True) == patch


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    "unexpected", [{"resolved_by_evalution": "candidate"}, {"resolved_by_evaluation_id": "forged"}]
)
async def test_sdk_rejects_unknown_or_server_owned_resolution_argument(asynchronous, unexpected):
    parent = MagicMock()
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        if asynchronous:
            await _AsyncInsightResource(parent).update(
                workspace="test", insight_id="id", status="resolved", **unexpected
            )
        else:
            _InsightResource(parent).update(workspace="test", insight_id="id", status="resolved", **unexpected)
    parent._client.update_insight.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_sdk_resolution_fields_on_the_wire(asynchronous):
    def respond(request: httpx.Request):
        body = json.loads(request.content)
        if request.method == "POST":
            assert body["resolved_by_evaluation"] == "candidate" and body["resolution_note"] == "Passed val"
            assert "resolved_by_evaluation_id" not in body
        else:
            assert request.method == "PATCH" and body == {"resolved_by_evaluation": None}
        return httpx.Response(
            200,
            json={
                "workspace": "test",
                "title": "Problem",
                "description": "Slow",
                "agent": "agent",
                "status": "resolved",
                "resolved_by_evaluation": body["resolved_by_evaluation"],
                "resolved_by_evaluation_id": "original" if body["resolved_by_evaluation"] else None,
                "resolution_note": "Passed val",
            },
        )

    parent = MagicMock()
    transport = httpx.MockTransport(respond)
    if asynchronous:
        async with httpx.AsyncClient(transport=transport) as http_client:
            parent._client = AsyncCompassClient(base_url="https://test", http_client=http_client)
            resource = _AsyncInsightResource(parent)
            created = await resource.create(
                workspace="test",
                title="Problem",
                agent="agent",
                description="Slow",
                status="resolved",
                resolved_by_evaluation="candidate",
                resolution_note="Passed val",
            )
            cleared = await resource.update(workspace="test", insight_id="id", resolved_by_evaluation=None)
    else:
        with httpx.Client(transport=transport) as http_client:
            parent._client = CompassClient(base_url="https://test", http_client=http_client)
            resource = _InsightResource(parent)
            created = resource.create(
                workspace="test",
                title="Problem",
                agent="agent",
                description="Slow",
                status="resolved",
                resolved_by_evaluation="candidate",
                resolution_note="Passed val",
            )
            cleared = resource.update(workspace="test", insight_id="id", resolved_by_evaluation=None)
    assert created.resolved_by_evaluation_id == "original" and created.resolution_note == "Passed val"
    assert cleared.resolved_by_evaluation_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_sdk_list_sends_the_experiment_count_opt_out_only_when_asked(asynchronous):
    response = MagicMock()
    response.http_response.json.return_value = {
        "data": [],
        "pagination": {"page": 1, "page_size": 20, "current_page_size": 0, "total_pages": 0, "total_results": 0},
    }
    parent = MagicMock()
    parent._client.list_insights = (
        AsyncMock(return_value=response) if asynchronous else MagicMock(return_value=response)
    )

    async def list_insights(**kwargs):
        if asynchronous:
            return await _AsyncInsightResource(parent).list_insights(workspace="test", **kwargs)
        return _InsightResource(parent).list_insights(workspace="test", **kwargs)

    await list_insights()
    await list_insights(include_experiment_count=False)

    default_params, opted_out_params = (
        call.kwargs["query_params"] for call in parent._client.list_insights.call_args_list
    )
    assert "include_experiment_count" not in default_params
    assert opted_out_params["include_experiment_count"] is False
