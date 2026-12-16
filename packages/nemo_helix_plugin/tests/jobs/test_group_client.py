# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json

import httpx
from nemo_helix_plugin.jobs.client import AsyncJobsClient, JobsClient
from nemo_helix_plugin.jobs.group_types import JobGroupMembersUpdateRequest


def respond(request: httpx.Request) -> httpx.Response:
    assert request.method == "PATCH"
    assert request.url.path == "/apis/jobs/v2/workspaces/ws/job-groups/group/members"
    assert json.loads(request.content)[0]["attempt_name"] == "reserved"
    return httpx.Response(
        200, json={"status": "active", "retry_revision": 0, "results": [{"index": 0, "accepted": True}]}
    )


def admission_response(request: httpx.Request) -> httpx.Response:
    assert request.method == "PUT"
    assert request.url.path == "/apis/jobs/v2/workspaces/ws/job-groups/group/admissions/attempt"
    return httpx.Response(200, json=None)


def test_admission_sync_client():
    with httpx.Client(transport=httpx.MockTransport(admission_response)) as http:
        client = JobsClient(base_url="http://test", workspace="ws", http_client=http)
        client.admit_job_group_attempt(group="group", attempt="attempt")


async def test_admission_async_client():
    async with httpx.AsyncClient(transport=httpx.MockTransport(admission_response)) as http:
        client = AsyncJobsClient(base_url="http://test", workspace="ws", http_client=http)
        await client.admit_job_group_attempt(group="group", attempt="attempt")


def deletion_response(request: httpx.Request) -> httpx.Response:
    assert request.method == "DELETE"
    assert request.url.path == "/apis/jobs/v2/workspaces/ws/job-groups/group"
    assert request.url.params["finalize"] == "true"
    return httpx.Response(204)


def test_finalization_sync_client_no_content():
    with httpx.Client(transport=httpx.MockTransport(deletion_response)) as http:
        client = JobsClient(base_url="http://test", workspace="ws", http_client=http)
        assert client.finalize_job_group_deletion(group="group", query_params={"finalize": True}).data() is None


async def test_finalization_async_client_no_content():
    async with httpx.AsyncClient(transport=httpx.MockTransport(deletion_response)) as http:
        client = AsyncJobsClient(base_url="http://test", workspace="ws", http_client=http)
        response = await client.finalize_job_group_deletion(group="group", query_params={"finalize": True})
        assert response.data() is None


def test_group_member_report_sync_client():
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        client = JobsClient(base_url="http://test", workspace="ws", http_client=http)
        result = client.update_job_group_members(
            group="group",
            body=JobGroupMembersUpdateRequest.model_validate(
                [{"index": 0, "retry_revision": 0, "phase": "preparing", "attempt_name": "reserved"}]
            ),
        ).data()
        assert result.results[0].accepted


async def test_group_member_report_async_client():
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = AsyncJobsClient(base_url="http://test", workspace="ws", http_client=http)
        result = (
            await client.update_job_group_members(
                group="group",
                body=JobGroupMembersUpdateRequest.model_validate(
                    [{"index": 0, "retry_revision": 0, "phase": "preparing", "attempt_name": "reserved"}]
                ),
            )
        ).data()
        assert result.results[0].accepted
