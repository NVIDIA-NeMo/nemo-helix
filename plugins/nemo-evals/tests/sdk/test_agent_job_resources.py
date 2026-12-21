# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Submit and reconnect to agent evaluations through the public sync and async SDKs."""

from __future__ import annotations

import json
import tarfile
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from nemo_evals.api.schemas import TaskInputs
from nemo_evals.jobs.agent_spec import HarborRunnerTarget
from nemo_evals.sdk import (
    AgentEvalInputSpec,
    AgentEvalTaskInput,
    AgentEvaluatorJobResource,
    AsyncAgentEvaluatorJobResource,
    AsyncEvaluator,
    Evaluator,
)
from nemo_evals.sdk.job_resources import _extract_agent_artifacts
from nemo_helix_plugin.client.auth import StaticToken
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.errors import AuthenticationError, NotFoundError
from nemo_helix_plugin.jobs.schemas import HelixJobStatusResponse

_AGENT_JOBS = "/apis/evals/v2/workspaces/team/agent-evaluate/jobs"


@pytest.fixture(
    params=[
        {"target": {"kind": "model", "model": {"name": "base", "url": "https://model.test/v1"}}},
        {
            "target": {
                "kind": "agent",
                "agent": {
                    "format": "generic",
                    "name": "assistant",
                    "url": "https://agent.test",
                    "body": {"message": "{{item.instruction}}"},
                    "response_path": "$.answer",
                },
            }
        },
        {"target": {"kind": "fabric", "source": {"config": {"harness": {"adapter_id": "nvidia.fabric.codex"}}}}},
        {"target": {"kind": "fabric", "source": {"agent": "registered"}}},
        {"tasks": "suite", "target": {"kind": "harbor", "source": {"name": "oracle"}}},
        {"trials": [{"id": "t1", "task_id": "hello", "status": "completed", "output": {"output_text": "hi"}}]},
    ],
    ids=["model", "generic-agent", "codex", "registered-fabric", "harbor-taskset", "precomputed"],
)
def agent_spec(request: pytest.FixtureRequest) -> AgentEvalInputSpec:
    task = AgentEvalTaskInput(id="hello", intent="Greet the user", inputs=TaskInputs(instruction="Say hi"))
    return AgentEvalInputSpec.model_validate(
        {
            "tasks": [task],
            "labels": {"suite": "smoke"},
            "fail_fast": True,
            "max_concurrent_tasks": 2,
            "result_ignore_patterns": ["debug/"],
            **request.param,
        }
    )


def _status_response(poll: str) -> httpx.Response:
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


def _agent_metadata(
    request: httpx.Request,
    *,
    workspace: str = "team",
    job_id: str = "job-id",
    name: str = "run",
    stale_result: str | None = None,
) -> httpx.Response:
    path = request.url.path
    job_path = f"/apis/evals/v2/workspaces/{workspace}/agent-evaluate/jobs/{job_id}"
    if path == job_path:
        return httpx.Response(
            200,
            json={
                "id": job_id,
                "name": name,
                "spec": {"task_count": 1},
                "status": "completed",
                "attempt_id": "B",
            },
        )
    result = path.rsplit("/", 1)[-1]
    assert path == f"{job_path}/results/{result}"
    assert result in {"summary", "agent-eval-results"}
    return httpx.Response(
        200,
        json={
            "name": result,
            "job": job_id,
            "workspace": workspace,
            "attempt_id": "A" if result == stale_result else "B",
            "artifact_url": f"fileset://run/{result}",
            "artifact_storage_type": "fileset",
        },
    )


def _submission_transport(spec: AgentEvalInputSpec) -> httpx.MockTransport:
    """Exercise the configured client through submission, a status read and result retrieval."""

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "nhx.test"
        assert request.headers["authorization"] == "Bearer test-token"
        if request.method == "POST":
            assert request.url.path == _AGENT_JOBS
            assert AgentEvalInputSpec.model_validate(json.loads(request.content)["spec"]) == spec
            return httpx.Response(201, json={"id": "job-id", "name": "job-123", "spec": {"task_count": 1}})
        assert request.method == "GET"
        if request.url.path == f"{_AGENT_JOBS}/job-id/status":
            return _status_response("completed")
        if not request.url.path.endswith("/download"):
            return _agent_metadata(request, name="job-123")
        if request.url.path == f"{_AGENT_JOBS}/job-id/results/summary/download":
            return httpx.Response(200, json={"task_count": 1, "trial_count": 2})
        assert request.url.path == f"{_AGENT_JOBS}/job-id/results/agent-eval-results/download"
        return httpx.Response(200, content=_trial_bundle())

    return httpx.MockTransport(handle)


def test_submit_agent_spec(agent_spec: AgentEvalInputSpec, tmp_path: Path) -> None:
    with httpx.Client(transport=_submission_transport(agent_spec)) as http_client:
        client = NemoClient(
            base_url="https://nhx.test", workspace="team", auth=StaticToken("test-token"), http_client=http_client
        )
        job = Evaluator.from_client(client).submit(spec=agent_spec)
        assert isinstance(job, AgentEvaluatorJobResource)
        assert job.name == "job-123"
        job.wait_until_done()
        assert job.get_result().trial_count == 2
        directory = job.download_artifacts(tmp_path)
        assert directory == tmp_path / job.name
        assert (directory / "agent-eval-results/trials.jsonl").is_file()


async def test_async_submit_agent_spec(agent_spec: AgentEvalInputSpec, tmp_path: Path) -> None:
    async with httpx.AsyncClient(transport=_submission_transport(agent_spec)) as http_client:
        async_client = AsyncNemoClient(
            base_url="https://nhx.test", workspace="team", auth=StaticToken("test-token"), http_client=http_client
        )
        job = await AsyncEvaluator.from_client(async_client).submit(spec=agent_spec)
        assert isinstance(job, AsyncAgentEvaluatorJobResource)
        assert job.name == "job-123"
        await job.wait_until_done()
        assert (await job.get_result()).trial_count == 2
        directory = await job.download_artifacts(tmp_path)
        assert directory == tmp_path / job.name
        assert (directory / "agent-eval-results/trials.jsonl").is_file()


def _trial_bundle() -> bytes:
    bundle = BytesIO()
    with tarfile.open(fileobj=bundle, mode="w:gz") as archive:
        archive.addfile(tarfile.TarInfo("agent-eval-results/trials.jsonl"))
    return bundle.getvalue()


def test_occupied_agent_directory_is_rejected_before_extraction(tmp_path: Path) -> None:
    with pytest.raises(FileExistsError):
        _extract_agent_artifacts(b"invalid archive", tmp_path)


def test_agent_download_preserves_a_concurrent_reservation(tmp_path: Path) -> None:
    class ContendedPath(Path):
        def exists(self, *, follow_symlinks: bool = True) -> bool:
            occupied = super().exists(follow_symlinks=follow_symlinks)
            if self == destination and not occupied:
                self.mkdir()  # Another writer claims the directory after the initial check.
            return occupied

    destination = ContendedPath(tmp_path / "run")
    with pytest.raises(FileExistsError):
        _extract_agent_artifacts(_trial_bundle(), destination)
    assert not list(destination.iterdir())


def test_failed_agent_extraction_can_retry_in_the_same_directory(tmp_path: Path) -> None:
    downloads = iter([b"invalid archive", _trial_bundle()])

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"{_AGENT_JOBS}/run":
            return httpx.Response(200, json={"id": "job-id", "name": "run", "spec": {"task_count": 1}})
        if not request.url.path.endswith("/download"):
            return _agent_metadata(request)
        assert request.url.path == f"{_AGENT_JOBS}/job-id/results/agent-eval-results/download"
        return httpx.Response(200, content=next(downloads))

    with httpx.Client(transport=httpx.MockTransport(handle)) as http_client:
        client = NemoClient(base_url="https://nhx.test", workspace="team", http_client=http_client)
        job = Evaluator.from_client(client).get_agent_eval_job_resource("run")
        with pytest.raises(tarfile.ReadError):
            job.download_artifacts(tmp_path)
        assert not list(tmp_path.iterdir())
        directory = job.download_artifacts(tmp_path)
        assert (directory / "agent-eval-results/trials.jsonl").is_file()


@pytest.mark.parametrize("stale_result", ["summary", "agent-eval-results"])
async def test_reconnected_readers_reject_results_from_a_previous_attempt(stale_result: str, tmp_path: Path) -> None:
    # A registered one result before failing. B finished, but the name still points to A.
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"{_AGENT_JOBS}/run":
            return httpx.Response(
                200,
                json={
                    "id": "job-id",
                    "name": "run",
                    "spec": {"task_count": 1},
                    "status": "completed",
                    "attempt_id": "B",
                },
            )
        if not request.url.path.endswith("/download"):
            return _agent_metadata(request, stale_result=stale_result)
        assert not request.url.path.endswith(f"/{stale_result}/download")
        if request.url.path.endswith("/summary/download"):
            return httpx.Response(200, json={"task_count": 1, "trial_count": 2})
        return httpx.Response(200, content=_trial_bundle())

    with httpx.Client(transport=httpx.MockTransport(handle)) as http_client:
        client = NemoClient(base_url="https://nhx.test", workspace="team", http_client=http_client)
        job = Evaluator.from_client(client).get_agent_eval_job_resource("run")
        if stale_result == "summary":
            with pytest.raises(RuntimeError, match="attempt"):
                job.get_result()
            assert job.download_artifacts(tmp_path / "sync").is_dir()
        else:
            with pytest.raises(RuntimeError, match="attempt"):
                job.download_artifacts(tmp_path / "sync")
            assert job.get_result().trial_count == 2

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as async_http_client:
        async_client = AsyncNemoClient(base_url="https://nhx.test", workspace="team", http_client=async_http_client)
        async_job = await AsyncEvaluator.from_client(async_client).get_agent_eval_job_resource("run")
        if stale_result == "summary":
            with pytest.raises(RuntimeError, match="attempt"):
                await async_job.get_result()
            assert (await async_job.download_artifacts(tmp_path / "async")).is_dir()
        else:
            with pytest.raises(RuntimeError, match="attempt"):
                await async_job.download_artifacts(tmp_path / "async")
            assert (await async_job.get_result()).trial_count == 2


async def test_same_named_jobs_cannot_mix_downloaded_evidence(tmp_path: Path) -> None:
    downloads: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        workspace = request.url.path.split("/workspaces/")[1].split("/")[0]
        if request.url.path.endswith("/jobs/run"):
            return httpx.Response(200, json={"id": f"id-{workspace}", "name": "run", "spec": {"task_count": 1}})
        if not request.url.path.endswith("/download"):
            return _agent_metadata(request, workspace=workspace, job_id=f"id-{workspace}")
        assert request.url.path.endswith(f"/id-{workspace}/results/agent-eval-results/download")
        downloads.append(workspace)
        payload = BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as archive:
            member = tarfile.TarInfo("agent-eval-results/trials.jsonl")
            member.size = len(workspace)
            archive.addfile(member, BytesIO(workspace.encode()))
        return httpx.Response(200, content=payload.getvalue())

    with httpx.Client(transport=httpx.MockTransport(handle)) as http_client:
        client = NemoClient(base_url="https://nhx.test", workspace="first", http_client=http_client)
        first = Evaluator.from_client(client).get_agent_eval_job_resource("run")
        directory = first.download_artifacts(tmp_path)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as async_http_client:
            async_client = AsyncNemoClient(
                base_url="https://nhx.test", workspace="second", http_client=async_http_client
            )
            second = await AsyncEvaluator.from_client(async_client).get_agent_eval_job_resource("run")
            with pytest.raises(FileExistsError):
                await second.download_artifacts(tmp_path)
            other = await second.download_artifacts(tmp_path / "other")

        with pytest.raises(FileExistsError):
            first.download_artifacts(tmp_path / "other")

    assert downloads == ["first", "second"]
    assert (directory / "agent-eval-results/trials.jsonl").read_text() == "first"
    assert (other / "agent-eval-results/trials.jsonl").read_text() == "second"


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
        return _status_response(poll)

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
