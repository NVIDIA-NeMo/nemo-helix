# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The job create route names an unnamed job, and reads that job back when a retry of its create conflicts."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from nemo_helix_plugin.client.errors import ConflictError
from nemo_helix_plugin.dependencies import get_entity_client, get_nemo_client
from nemo_helix_plugin.jobs.api_factory import (
    ContainerSpec,
    GPUExecutionProviderSpec,
    HelixJobSpec,
    HelixJobStep,
    JobRouteOption,
    job_route_factory,
)
from nemo_helix_plugin.jobs.types import HelixJobResponse, HelixJobStatus
from pydantic import BaseModel
from starlette.testclient import TestClient

_CREATE_URL = "/apis/widgets/v2/workspaces/default/jobs"
_JOBS_REQUEST = httpx.Request("POST", "http://jobs/apis/jobs/v2")


class _Spec(BaseModel):
    label: str


#: The job names the compiler was given.
_COMPILED_NAMES: list[str | None] = []


def _compile(
    workspace: str,
    input_spec: _Spec,
    spec: _Spec,
    entity_client: object = None,
    job_name: str | None = None,
    *args: object,
) -> HelixJobSpec:
    del entity_client
    del workspace, input_spec, args
    _COMPILED_NAMES.append(job_name)
    executor = GPUExecutionProviderSpec(provider="gpu", profile="default", container=ContainerSpec(image="w:1"))
    return HelixJobSpec(steps=[HelixJobStep(name="work", executor=executor, config={"label": spec.label})])


def _post(
    *,
    name: str | None = None,
    create_error: Exception | None = None,
    existing_job: Any = None,
    raise_server_exceptions: bool = False,
) -> tuple[Any, MagicMock]:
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
    jobs.get_job = AsyncMock(return_value=SimpleNamespace(data=lambda: existing_job))
    body: dict[str, Any] = {"spec": {"label": "x"}} | ({"name": name} if name is not None else {})
    with patch("nemo_helix_plugin.jobs.api_factory.AsyncJobsClient.from_client", return_value=jobs):
        client = TestClient(app, raise_server_exceptions=raise_server_exceptions)
        response = client.post(_CREATE_URL, json=body)
    return response, jobs


def _job(name: str, status: HelixJobStatus, *, source: str = "widgets") -> HelixJobResponse:
    return HelixJobResponse(
        id=f"platform-job-{name}",
        name=name,
        workspace="default",
        source=source,
        spec={"label": "x"},
        platform_spec=_compile("default", _Spec(label="x"), _Spec(label="x")),
        fileset=f"job-fileset-{name}",
        status=status,
    )


def _conflict() -> Exception:
    return ConflictError(httpx.Response(409, request=_JOBS_REQUEST))


def test_an_unnamed_job_is_named_by_the_route_before_it_is_compiled() -> None:
    _COMPILED_NAMES.clear()

    _, jobs = _post()

    name = jobs.create_job.await_args.kwargs["body"].name
    assert name is not None and name.startswith("widgets-")
    assert _COMPILED_NAMES == [name]


def test_a_conflict_on_the_routes_own_name_reports_the_earlier_try_that_failed_setup() -> None:
    pending = _job("widgets-abcd1234", HelixJobStatus.CREATION_PENDING)

    response, jobs = _post(create_error=_conflict(), existing_job=pending)

    assert response.status_code == 500
    assert response.headers["x-should-retry"] == "false"
    name = jobs.create_job.await_args.kwargs["body"].name
    assert f"Job '{name}'" in response.json()["detail"]
    assert "could not finish setting it up" in response.json()["detail"]


def test_a_conflict_on_the_routes_own_name_returns_the_job_whose_reply_was_lost() -> None:
    created = _job("widgets-abcd1234", HelixJobStatus.CREATED)

    response, _ = _post(create_error=_conflict(), existing_job=created)

    assert response.status_code == 201, response.text
    assert response.json()["name"] == "widgets-abcd1234"


def test_a_conflict_with_another_sources_job_is_relayed() -> None:
    other = _job("widgets-abcd1234", HelixJobStatus.CREATION_PENDING, source="someone-else")

    with pytest.raises(ConflictError):
        _post(create_error=_conflict(), existing_job=other, raise_server_exceptions=True)


def test_a_conflict_on_a_submitted_name_is_relayed_without_reading_the_job() -> None:
    with (
        patch("nemo_helix_plugin.jobs.api_factory._own_earlier_job", new=AsyncMock()) as own_earlier_job,
        pytest.raises(ConflictError),
    ):
        _post(name="widget-1", create_error=_conflict(), raise_server_exceptions=True)

    own_earlier_job.assert_not_called()
