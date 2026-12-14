# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""One logical execute submission must own at most one Job, however many times it is retried.

The CLI's client and the Agents plugin's in-service client each retry a 5xx twice. When the Jobs
service persists a ``creation_pending`` row and then fails to allocate the Job's Files fileset, each
of those attempts used to carry no name, so Jobs generated a fresh one every time and stored a new
pending row: one failed ``nemo compass analyze`` left 3 x 3 = 9 pending Jobs.

The Jobs service's execution profiles are pinned to Docker's defaults, so these tests do not need a
Docker daemon: no Job here ever runs.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from nemo_agents_plugin.service import AgentsService
from nemo_helix_plugin.agents.client import AgentsClient
from nemo_helix_plugin.agents.types import CreateExecuteJobRequest
from nemo_helix_plugin.client.errors import NemoHTTPError
from nemo_helix_plugin.client.types import PLATFORM_DEFAULT_RETRY_POLICY
from nemo_helix_plugin.config import Runtime
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest, HelixJobStatus
from nhx.core.files.app.backends.local import LocalStorageImpl
from nhx.core.files.service import FilesService
from nhx.core.jobs.app.test_helpers import TestConstants
from nhx.core.jobs.config import DefaultExecutionProfileConfig
from nhx.core.jobs.controllers.backends.config import get_default_executor_profiles_for_runtime
from nhx.core.jobs.service import JobsService
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import ClientContext, create_test_client

pytestmark = pytest.mark.integration

_EXECUTE_SOURCE = "nemo-agents-plugin-execute"


class _TestAgentsService(NemoServiceAdapter):
    def __init__(self) -> None:
        super().__init__(AgentsService())


@pytest.fixture
def _server_errors_as_responses() -> Iterator[None]:
    """Turn unhandled service exceptions into HTTP 500 replies, as a deployed platform does.

    The harness re-raises them through its in-process transports by default, which would end the
    request before either client's retry policy could see a 5xx.
    """
    asgi_init = httpx.ASGITransport.__init__
    test_client_init = TestClient.__init__

    def asgi_returning_500s(self: httpx.ASGITransport, *args: Any, **kwargs: Any) -> None:
        kwargs["raise_app_exceptions"] = False
        asgi_init(self, *args, **kwargs)

    def test_client_returning_500s(self: TestClient, *args: Any, **kwargs: Any) -> None:
        kwargs["raise_server_exceptions"] = False
        test_client_init(self, *args, **kwargs)

    with (
        patch.object(httpx.ASGITransport, "__init__", asgi_returning_500s),
        patch.object(TestClient, "__init__", test_client_returning_500s),
    ):
        yield


@pytest.fixture
def _docker_execution_profiles() -> Iterator[None]:
    """Offer the ``cpu/default`` profile execute jobs use whether or not Docker is running here."""
    docker_profiles = get_default_executor_profiles_for_runtime(Runtime.DOCKER, DefaultExecutionProfileConfig())
    with patch("nhx.core.jobs.api.v2.jobs.endpoints.profiles", docker_profiles):
        yield


@pytest.fixture
def ctx(_server_errors_as_responses: None, _docker_execution_profiles: None) -> Iterator[ClientContext]:
    with create_test_client(
        _TestAgentsService,
        FilesService,
        JobsService,
        client_type=ClientContext,
        workspace="default",
    ) as ctx:
        response = ctx.test_client.post(
            "/apis/agents/v2/workspaces/default/agents",
            json={
                "name": "calc",
                "config_format": "nemo-agents-spec-v1",
                "config": {
                    "config_format": "nemo-agents-spec-v1",
                    "name": "calc",
                    "default_harness": "hermes",
                    "harnesses": {"hermes": {"kind": "hermes"}},
                    "models": {"default": {"provider": "openai", "model": "openai/gpt-5.4"}},
                },
            },
        )
        assert response.status_code == 201, response.text
        yield ctx


@pytest.fixture(autouse=True)
def _no_retry_backoff() -> Iterator[None]:
    """Keep the real retry decisions but skip their sleeps."""

    async def no_async_sleep(_seconds: float) -> None:
        return None

    with (
        patch("nemo_helix_plugin.client.client.sleep", lambda _seconds: None),
        patch("nemo_helix_plugin.client.client.async_sleep", no_async_sleep),
    ):
        yield


def _unwritable_local_files() -> AbstractContextManager[Any]:
    """Fail every Files allocation the way a read-only local Files directory does."""

    async def validate_storage(self: LocalStorageImpl) -> None:
        raise RuntimeError(f"Local storage path {self.config.path} is not writable.")

    return patch.object(LocalStorageImpl, "validate_storage", validate_storage)


def _execute_jobs(ctx: ClientContext) -> list[Any]:
    jobs = JobsClient.from_client(ctx.client).list_jobs(workspace="default").items()
    return [job for job in jobs if job.source == _EXECUTE_SOURCE]


def test_failed_unnamed_execute_submission_leaves_at_most_one_job(ctx: ClientContext) -> None:
    """An execute submission without a name, as ``nemo compass analyze`` sends it, reports the server error."""
    cli_client = AgentsClient.from_client(ctx.client.with_retry(PLATFORM_DEFAULT_RETRY_POLICY))
    request = CreateExecuteJobRequest(spec={"agent": "calc", "input": "hello"})

    with _unwritable_local_files(), pytest.raises(NemoHTTPError) as excinfo:
        cli_client.create_execute_job(workspace="default", body=request)

    assert excinfo.value.status_code >= 500
    assert "a platform service it depends on answered HTTP 500" in excinfo.value.detail
    jobs = _execute_jobs(ctx)
    assert all(job.status == HelixJobStatus.CREATION_PENDING for job in jobs)
    assert len(jobs) <= 1, f"one failed submission left {len(jobs)} pending Jobs: {sorted(j.name for j in jobs)}"


def test_failed_unnamed_jobs_create_leaves_at_most_one_job(ctx: ClientContext) -> None:
    """A direct Jobs create without a name, as ``nemo jobs create`` sends it, is not resent after the Job is stored."""
    cli_client = JobsClient.from_client(ctx.client.with_retry(PLATFORM_DEFAULT_RETRY_POLICY))
    request = CreateHelixJobRequest.model_validate(
        {
            "source": "direct-submitter",
            "spec": {},
            "platform_spec": {
                "steps": [
                    {"name": "step", "executor": TestConstants.TEST_EXECUTOR.model_dump(mode="json"), "config": {}}
                ]
            },
        }
    )

    with _unwritable_local_files(), pytest.raises(NemoHTTPError) as excinfo:
        cli_client.create_job(workspace="default", body=request)

    assert excinfo.value.status_code == 500
    jobs = [job for job in JobsClient.from_client(ctx.client).list_jobs(workspace="default").items()]
    assert [job.source for job in jobs] == ["direct-submitter"]
    assert jobs[0].status == HelixJobStatus.CREATION_PENDING


def test_separate_unnamed_execute_submissions_still_create_distinct_jobs(ctx: ClientContext) -> None:
    """A fix must not collapse independent submissions into one Job."""
    cli_client = AgentsClient.from_client(ctx.client.with_retry(PLATFORM_DEFAULT_RETRY_POLICY))
    request = CreateExecuteJobRequest(spec={"agent": "calc", "input": "hello"})

    first = cli_client.create_execute_job(workspace="default", body=request).data()
    second = cli_client.create_execute_job(workspace="default", body=request).data()

    assert first["name"] != second["name"]
    assert len(_execute_jobs(ctx)) == 2
