# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""When the job create route resends a create to the Jobs service, and what it tells the submitter when it can't."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from nemo_helix_plugin.client.errors import InternalServerError, NemoTransportError
from nemo_helix_plugin.client.retry import is_retryable
from nemo_helix_plugin.dependencies import get_entity_client, get_nemo_client
from nemo_helix_plugin.jobs.api_factory import (
    ContainerSpec,
    GPUExecutionProviderSpec,
    HelixJobSpec,
    HelixJobStep,
    JobRouteOption,
    job_route_factory,
)
from pydantic import BaseModel
from starlette.testclient import TestClient

_CREATE_URL = "/apis/widgets/v2/workspaces/default/jobs"
_JOBS_REQUEST = httpx.Request("POST", "http://jobs/apis/jobs/v2")


class _Spec(BaseModel):
    label: str


def _compile(workspace: str, input_spec: _Spec, spec: _Spec, *args: object) -> HelixJobSpec:
    del workspace, input_spec, args
    executor = GPUExecutionProviderSpec(provider="gpu", profile="default", container=ContainerSpec(image="w:1"))
    return HelixJobSpec(steps=[HelixJobStep(name="work", executor=executor, config={"label": spec.label})])


def _post(*, create_error: Exception | None = None) -> tuple[Any, MagicMock]:
    router = job_route_factory(
        service_name="widgets",
        job_type="Widget",
        job_input=_Spec,
        platform_job_config_compiler=_compile,
        route_options=[JobRouteOption.CORE],
    )
    app = FastAPI()
    app.include_router(router, prefix="/apis/widgets/v2/workspaces/{workspace}")
    app.dependency_overrides[get_nemo_client] = lambda: MagicMock()
    app.dependency_overrides[get_entity_client] = lambda: MagicMock()
    jobs = MagicMock()
    jobs.with_retry = MagicMock(return_value=jobs)
    # The route's reply needs a whole job record; these tests read what it sent instead.
    jobs.create_job = AsyncMock(side_effect=create_error or RuntimeError("stop after create"))
    jobs.list_execution_profiles = AsyncMock(return_value=[SimpleNamespace(provider="gpu", profile="default")])
    with patch("nemo_helix_plugin.jobs.api_factory.AsyncJobsClient.from_client", return_value=jobs):
        client = TestClient(app, raise_server_exceptions=False)
        response = client.post(_CREATE_URL, json={"spec": {"label": "x"}})
    return response, jobs


def _create_retry_policy() -> Any:
    _, jobs = _post()
    [(policy,), _] = jobs.with_retry.call_args
    return policy


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("refused", request=_JOBS_REQUEST),
        httpx.Response(429, request=_JOBS_REQUEST),
        httpx.Response(500, request=_JOBS_REQUEST),
        httpx.Response(503, request=_JOBS_REQUEST),
    ],
    ids=["never connected", "rate limited", "server error", "unavailable"],
)
def test_the_create_is_resent_after_a_failure_before_jobs_stored_it(
    failure: httpx.Response | httpx.TransportError,
) -> None:
    assert is_retryable(_create_retry_policy(), failure)


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("no reply", request=_JOBS_REQUEST),
        httpx.RemoteProtocolError("dropped", request=_JOBS_REQUEST),
        httpx.Response(409, request=_JOBS_REQUEST),
        httpx.Response(500, headers={"x-should-retry": "false"}, request=_JOBS_REQUEST),
    ],
    ids=["read timeout", "dropped connection", "conflict", "stored then failed"],
)
def test_the_create_is_not_resent_after_a_try_that_may_have_made_the_job(
    failure: httpx.Response | httpx.TransportError,
) -> None:
    assert not is_retryable(_create_retry_policy(), failure)


def test_a_stored_then_failed_create_tells_the_submitter_not_to_retry() -> None:
    reply = httpx.Response(
        500,
        headers={"x-should-retry": "false"},
        json={"detail": "Job 'widget-1' in workspace 'default' was stored, but its setup failed."},
        request=_JOBS_REQUEST,
    )

    response, _ = _post(create_error=InternalServerError(reply))

    assert response.status_code == 500
    assert response.headers["x-should-retry"] == "false"
    assert "was stored, but its setup failed" in response.json()["detail"]


def test_a_lost_create_reply_tells_the_submitter_not_to_retry() -> None:
    lost = NemoTransportError(httpx.ReadTimeout("no reply", request=_JOBS_REQUEST))

    response, _ = _post(create_error=lost)

    assert response.status_code == 502
    assert response.headers["x-should-retry"] == "false"
