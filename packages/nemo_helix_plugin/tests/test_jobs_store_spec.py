# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A job type's ``store_spec`` on the job create route: the spec a new job stores in place of its canonical one."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from nemo_helix_plugin.client.errors import (
    ConflictError,
    InternalServerError,
    NemoTransportError,
    RateLimitError,
    UnprocessableEntityError,
)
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
from nemo_helix_plugin.jobs.types import StoredJobSpec
from pydantic import BaseModel, SerializerFunctionWrapHandler, model_serializer
from starlette.testclient import TestClient

_CREATE_URL = "/apis/widgets/v2/workspaces/default/jobs"


#: How many times the route serialized a canonical spec.
_DUMPS: list[str] = []


class _Spec(BaseModel):
    label: str

    @model_serializer(mode="wrap")
    def _count_dumps(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        _DUMPS.append(self.label)
        return handler(self)


class _StoredSpec(BaseModel):
    label: str
    stored: bool = True


class _Storer:
    """Stores a smaller spec in place of the canonical one, and records what it stored and discarded."""

    def __init__(self, *, refuse: Exception | None = None, discard_error: Exception | None = None) -> None:
        self.calls: list[tuple[str, str, str | None]] = []
        self.discarded = 0
        self.refuse = refuse
        self.discard_error = discard_error

    async def __call__(self, spec: _Spec, workspace: str, job_name: str | None, async_client: object) -> StoredJobSpec:
        del async_client
        self.calls.append((spec.label, workspace, job_name))
        if self.refuse is not None:
            raise self.refuse
        return StoredJobSpec(spec=_StoredSpec(label=spec.label), discard=self._discard)

    async def _discard(self) -> None:
        self.discarded += 1
        if self.discard_error is not None:
            raise self.discard_error


def _compile(workspace: str, input_spec: _Spec, spec: _Spec, *args: object) -> HelixJobSpec:
    del workspace, input_spec, args
    executor = GPUExecutionProviderSpec(provider="gpu", profile="default", container=ContainerSpec(image="w:1"))
    return HelixJobSpec(steps=[HelixJobStep(name="work", executor=executor, config={"label": spec.label})])


_JOBS_REQUEST = httpx.Request("POST", "http://jobs/apis/jobs/v2")


def _http_error(error: type[Exception], status_code: int) -> Exception:
    return error(httpx.Response(status_code, request=_JOBS_REQUEST))


def _post(
    storer: _Storer | None,
    *,
    name: str | None = "widget-1",
    dry_run: bool = False,
    create_error: Exception | None = None,
    raise_server_exceptions: bool = False,
) -> tuple[Any, MagicMock]:
    router = job_route_factory(
        service_name="widgets",
        job_type="Widget",
        job_input=_Spec,
        platform_job_config_compiler=_compile,
        route_options=[JobRouteOption.CORE, JobRouteOption.DRY_RUN],
        store_spec=storer,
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
    body: dict[str, Any] = {"spec": {"label": "x"}} | ({"name": name} if name is not None else {})
    with patch("nemo_helix_plugin.jobs.api_factory.AsyncJobsClient.from_client", return_value=jobs):
        client = TestClient(app, raise_server_exceptions=raise_server_exceptions)
        response = client.post(_CREATE_URL, params={"dry_run": "true"} if dry_run else None, json=body)
    return response, jobs


def test_the_job_stores_what_its_type_stores_and_runs_what_was_compiled() -> None:
    storer = _Storer()

    _, jobs = _post(storer)

    assert storer.calls == [("x", "default", "widget-1")]
    body = jobs.create_job.await_args.kwargs["body"]
    assert body.spec == {"label": "x", "stored": True}
    assert body.platform_spec.steps[0].config == {"label": "x"}


def test_an_unnamed_job_is_stored_without_a_name_and_the_jobs_service_names_it() -> None:
    storer = _Storer()

    _, jobs = _post(storer, name=None)

    assert storer.calls == [("x", "default", None)]
    assert jobs.create_job.await_args.kwargs["body"].name is None


def test_the_route_serializes_the_canonical_spec_only_when_its_type_stores_it_as_is() -> None:
    _DUMPS.clear()
    _post(_Storer())
    assert _DUMPS == []

    _post(None)
    assert _DUMPS == ["x"]


def test_a_job_type_that_stores_its_spec_as_is_keeps_the_retries() -> None:
    _, jobs = _post(None)

    [(policy,), _] = jobs.with_retry.call_args
    assert policy.retry_all_server_errors
    assert policy.respect_retry_decision_headers
    assert not policy.resend_after_body_sent


def _create_retry_policy() -> Any:
    _, jobs = _post(_Storer())
    [(policy,), _] = jobs.with_retry.call_args
    return policy


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("refused", request=_JOBS_REQUEST), httpx.Response(429, request=_JOBS_REQUEST)],
    ids=["never connected", "rate limited"],
)
def test_the_create_of_a_job_that_stored_its_spec_is_resent_after_a_try_jobs_cannot_have_acted_on(
    failure: httpx.Response | httpx.TransportError,
) -> None:
    policy = _create_retry_policy()

    assert policy.max_retries > 0
    assert is_retryable(policy, failure)


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("no reply", request=_JOBS_REQUEST),
        httpx.RemoteProtocolError("dropped", request=_JOBS_REQUEST),
        httpx.Response(409, request=_JOBS_REQUEST),
        httpx.Response(500, request=_JOBS_REQUEST),
        httpx.Response(503, request=_JOBS_REQUEST),
    ],
    ids=["read timeout", "dropped connection", "conflict", "server error", "unavailable"],
)
def test_the_create_of_a_job_that_stored_its_spec_is_not_resent_after_a_try_that_may_have_made_it(
    failure: httpx.Response | httpx.TransportError,
) -> None:
    assert not is_retryable(_create_retry_policy(), failure)


def test_a_dry_run_stores_nothing() -> None:
    storer = _Storer()

    response, jobs = _post(storer, dry_run=True)

    assert response.status_code == 200, response.text
    assert storer.calls == []
    jobs.create_job.assert_not_called()


@pytest.mark.parametrize(
    ("refusal", "status"),
    [
        (PermissionError("may not write"), 403),
        (ValueError("could not write"), 422),
        (HTTPException(status_code=409, detail="name taken"), 409),
    ],
    ids=["denied", "failed", "own status"],
)
def test_a_spec_that_cannot_be_stored_creates_no_job(refusal: Exception, status: int) -> None:
    response, jobs = _post(_Storer(refuse=refusal))

    assert response.status_code == status, response.text
    jobs.create_job.assert_not_called()


@pytest.mark.parametrize(
    ("create_error", "discarded"),
    [
        (_http_error(UnprocessableEntityError, 422), 1),
        # Sent once, so a 409 refuses this create too, such as for a missing secret or a taken name.
        (_http_error(ConflictError, 409), 1),
        (_http_error(RateLimitError, 429), 1),
        # Nothing was sent, so no job exists.
        (NemoTransportError(httpx.ConnectError("refused", request=_JOBS_REQUEST)), 1),
        # None of these says whether the job exists.
        (_http_error(InternalServerError, 500), 0),
        (NemoTransportError(httpx.ReadTimeout("no reply", request=_JOBS_REQUEST)), 0),
        (RuntimeError("connection lost"), 0),
    ],
    ids=["refused", "conflict", "rate limited", "never connected", "server error", "no reply", "unknown"],
)
def test_only_a_refused_job_undoes_what_its_spec_stored(create_error: Exception, discarded: int) -> None:
    storer = _Storer()

    _post(storer, create_error=create_error)

    assert storer.discarded == discarded


def test_a_failing_undo_leaves_the_refusal_to_surface() -> None:
    storer = _Storer(discard_error=RuntimeError("files are down"))

    with pytest.raises(UnprocessableEntityError):
        _post(storer, create_error=_http_error(UnprocessableEntityError, 422), raise_server_exceptions=True)

    assert storer.discarded == 1


@pytest.mark.parametrize("lost_reply", [False, True], ids=["stored then failed", "lost reply"])
def test_a_job_with_a_stored_spec_keeps_its_files_and_tells_the_submitter_not_to_retry(lost_reply: bool) -> None:
    storer = _Storer()
    error = (
        NemoTransportError(httpx.ReadTimeout("no reply", request=_JOBS_REQUEST))
        if lost_reply
        else InternalServerError(httpx.Response(500, headers={"x-should-retry": "false"}, request=_JOBS_REQUEST))
    )

    response, _ = _post(storer, create_error=error)

    assert response.status_code == (502 if lost_reply else 500)
    assert response.headers["x-should-retry"] == "false"
    assert storer.discarded == 0
