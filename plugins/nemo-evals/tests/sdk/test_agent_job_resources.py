# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reconnect to an agent evaluation through the public sync and async SDKs."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from nemo_evals.jobs.agent_spec import HarborRunnerTarget
from nemo_evals.sdk.job_resources import AgentEvaluatorJobResource, AsyncAgentEvaluatorJobResource
from nemo_evals.sdk.resources import AsyncEvaluator, Evaluator
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.errors import AuthenticationError, NotFoundError
from nemo_helix_plugin.jobs.schemas import HelixJobStatusResponse

_AGENT_JOBS = "/apis/evals/v2/workspaces/team/agent-evaluate/jobs"


def _agent_transport(*polls: str | httpx.Response) -> httpx.MockTransport:
    """A fresh client knows only the name. All subsequent polls must use the returned ID."""
    responses = iter(polls)

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path == f"{_AGENT_JOBS}/job-123":
            return httpx.Response(200, json={"id": "job-id", "name": "job-123", "spec": {"task_count": 3}})
        assert request.url.path == f"{_AGENT_JOBS}/job-id/status"
        poll = next(responses)
        if isinstance(poll, httpx.Response):
            return poll
        return httpx.Response(
            200,
            json={
                "id": "job-id",
                "name": "job-123",
                "status": poll,
                "steps": [],
                "status_details": {"trial_counts": {"completed": 2, "total": 3}} if poll == "active" else {},
                "error_details": {"message": "trial failed"} if poll == "error" else None,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:01Z",
            },
        )

    return httpx.MockTransport(handle)


def test_reconnect_harbor_job_with_previously_accepted_telemetry_option() -> None:
    target = {"kind": "harbor", "source": {"name": "codex"}, "agent_kwargs": {"fabric_telemetry": "relay"}}

    def read_job(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == f"{_AGENT_JOBS}/old-job"
        return httpx.Response(
            200, json={"id": "job-id", "name": "old-job", "spec": {"task_count": 2, "target": target}}
        )

    with httpx.Client(transport=httpx.MockTransport(read_job)) as http_client:
        client = NemoClient(base_url="https://nhx.test", workspace="team", http_client=http_client)
        stored = Evaluator.from_client(client).get_agent_eval_job_resource("old-job").job.spec
    assert isinstance(stored.target, HarborRunnerTarget)
    assert stored.target.agent_kwargs == target["agent_kwargs"]


def test_reconnect_agent_job_and_report_progress() -> None:
    polls = ["pending", "active", "completed"]
    seen: list[HelixJobStatusResponse] = []
    with httpx.Client(transport=_agent_transport(*polls)) as http_client:
        client = NemoClient(base_url="https://nhx.test", workspace="other", http_client=http_client)
        job = Evaluator.from_client(client).get_agent_eval_job_resource("job-123", workspace="team")
        assert isinstance(job, AgentEvaluatorJobResource)
        assert job.name == "job-123"
        assert job.job.spec.task_count == 3
        job.wait_until_done(poll_interval_seconds=0, on_progress=seen.append)
    assert [status.status for status in seen] == polls
    assert seen[-2].status_details["trial_counts"]["completed"] == 2


async def test_async_reconnect_agent_job_and_await_progress() -> None:
    polls = ["active", "completed"]
    seen: list[HelixJobStatusResponse] = []

    async def record(status: HelixJobStatusResponse) -> None:
        seen.append(status)

    async with httpx.AsyncClient(transport=_agent_transport(*polls)) as http_client:
        async_client = AsyncNemoClient(base_url="https://nhx.test", workspace="team", http_client=http_client)
        job = await AsyncEvaluator.from_client(async_client).get_agent_eval_job_resource("job-123")
        assert isinstance(job, AsyncAgentEvaluatorJobResource)
        assert job.job.spec.task_count == 3
        await job.wait_until_done(poll_interval_seconds=0, on_progress=record)
    assert [status.status for status in seen] == polls
    assert seen[-2].status_details["trial_counts"]["completed"] == 2


@pytest.mark.parametrize(
    ("state", "error", "message"),
    [
        ("pending", TimeoutError, "stuck in pending"),
        ("active", TimeoutError, "timed out"),
        ("error", RuntimeError, "trial failed"),
        ("cancelled", RuntimeError, "cancelled"),
    ],
)
async def test_agent_wait_reports_last_status_before_raising(state: str, error: type[Exception], message: str) -> None:
    seen: list[HelixJobStatusResponse] = []
    with httpx.Client(transport=_agent_transport(state)) as http_client:
        client = NemoClient(base_url="https://nhx.test", workspace="team", http_client=http_client)
        job = Evaluator.from_client(client).get_agent_eval_job_resource("job-123")
        with pytest.raises(error, match=message):
            job.wait_until_done(job_timeout_seconds=0, pending_timeout_seconds=0, on_progress=seen.append)
    assert [status.status for status in seen] == [state]

    seen.clear()
    async with httpx.AsyncClient(transport=_agent_transport(state)) as async_http_client:
        async_client = AsyncNemoClient(base_url="https://nhx.test", workspace="team", http_client=async_http_client)
        async_job = await AsyncEvaluator.from_client(async_client).get_agent_eval_job_resource("job-123")
        with pytest.raises(error, match=message):
            await async_job.wait_until_done(job_timeout_seconds=0, pending_timeout_seconds=0, on_progress=seen.append)
    assert [status.status for status in seen] == [state]


def test_agent_wait_propagates_callback_errors() -> None:
    def stop(status: HelixJobStatusResponse) -> None:
        raise ValueError(status.name)

    with httpx.Client(transport=_agent_transport("active")) as http_client:
        client = NemoClient(base_url="https://nhx.test", workspace="team", http_client=http_client)
        job = Evaluator.from_client(client).get_agent_eval_job_resource("job-123")
        with pytest.raises(ValueError, match="job-123"):
            job.wait_until_done(on_progress=stop)


def test_sync_wait_rejects_an_async_callback() -> None:
    with httpx.Client(transport=_agent_transport("completed")) as http_client:
        client = NemoClient(base_url="https://nhx.test", workspace="team", http_client=http_client)
        job = Evaluator.from_client(client).get_agent_eval_job_resource("job-123")
        with pytest.raises(TypeError, match="on_progress.*AsyncEvaluator"):
            job.wait_until_done(on_progress=AsyncMock())


async def test_agent_wait_propagates_status_read_errors_without_reporting_progress() -> None:
    async with httpx.AsyncClient(transport=_agent_transport(httpx.Response(401))) as http_client:
        async_client = AsyncNemoClient(base_url="https://nhx.test", workspace="team", http_client=http_client)
        job = await AsyncEvaluator.from_client(async_client).get_agent_eval_job_resource("job-123")
        seen: list[HelixJobStatusResponse] = []
        with pytest.raises(AuthenticationError):
            await job.wait_until_done(on_progress=seen.append)
        assert seen == []


def test_agent_lookup_propagates_not_found() -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404))) as http_client:
        client = NemoClient(base_url="https://nhx.test", workspace="team", http_client=http_client)
        with pytest.raises(NotFoundError):
            Evaluator.from_client(client).get_agent_eval_job_resource("missing")
