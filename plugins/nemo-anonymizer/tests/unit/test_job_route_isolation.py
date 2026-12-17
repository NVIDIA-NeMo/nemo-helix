# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from nemo_anonymizer_plugin.service import EVALUATE_JOB_DISCRIMINATOR, EVALUATE_JOB_SOURCE, AnonymizerService
from nemo_helix_plugin.dependencies import get_entity_client, get_nemo_client, get_request_authorizer
from starlette.testclient import TestClient

_RUN_SOURCE = "nemo-anonymizer-plugin"


def _job(name: str, *, source: str, discriminator: str | None) -> SimpleNamespace:
    spec: dict[str, object] = {"job": "anon-run-1"}
    if discriminator is not None:
        spec["_nemo_job_route"] = discriminator
    return SimpleNamespace(
        id=f"id-{name}",
        attempt_id=f"attempt-{name}",
        project=None,
        name=name,
        description=None,
        source=source,
        workspace="default",
        created_at=None,
        updated_at=None,
        spec=spec,
        status=None,
        status_details=None,
        error_details=None,
        ownership=None,
        custom_fields=None,
        control={},
    )


_JOBS = {
    "eval-1": _job("eval-1", source=EVALUATE_JOB_SOURCE, discriminator=EVALUATE_JOB_DISCRIMINATOR),
    "run-1": _job("run-1", source=_RUN_SOURCE, discriminator=None),
}


class _JobsClient:
    def __init__(self) -> None:
        self.delete_job = AsyncMock()

    def with_retry(self, _policy: object) -> _JobsClient:
        return self

    async def get_job(self, *, name: str, workspace: str) -> SimpleNamespace:
        del workspace
        return SimpleNamespace(data=lambda: _JOBS[name])


class _InternalClient:
    def __init__(self, jobs_client: _JobsClient) -> None:
        self.jobs_client = jobs_client

    async def __aenter__(self) -> _InternalClient:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


@pytest.fixture
def jobs_client() -> Iterator[_JobsClient]:
    client = _JobsClient()
    with (
        patch(
            "nemo_helix_plugin.jobs.api_factory.AsyncJobsClient.from_client",
            side_effect=lambda nemo_client: nemo_client.jobs_client,
        ),
        patch("nemo_helix_plugin.jobs.api_factory.get_async_nemo_client", return_value=_InternalClient(client)),
    ):
        yield client


def _app(jobs_client: _JobsClient) -> FastAPI:
    async def allow(_method: str, _path: str) -> None:
        return None

    app = FastAPI()
    for spec in AnonymizerService().get_routers():
        app.include_router(spec.router, prefix=spec.prefix)
    app.dependency_overrides[get_nemo_client] = lambda: SimpleNamespace(jobs_client=jobs_client)
    app.dependency_overrides[get_entity_client] = lambda: SimpleNamespace()
    app.dependency_overrides[get_request_authorizer] = lambda: allow
    return app


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/v2/workspaces/default/jobs/run/eval-1"),
        ("get", "/v2/workspaces/default/jobs/run/eval-1/status"),
        ("delete", "/v2/workspaces/default/jobs/run/eval-1"),
        ("get", "/v2/workspaces/default/jobs/evaluate/run-1"),
        ("delete", "/v2/workspaces/default/jobs/evaluate/run-1"),
    ],
)
def test_job_routes_reject_the_other_collections_jobs(jobs_client: _JobsClient, method: str, path: str) -> None:
    response = TestClient(_app(jobs_client)).request(method, path)

    assert response.status_code == 404, response.text
    jobs_client.delete_job.assert_not_called()
