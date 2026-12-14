# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Collection isolation for job schemas that intentionally share one source."""

from __future__ import annotations

import json
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException
from nemo_helix_plugin.dependencies import get_entity_client, get_nemo_client, get_request_authorizer
from nemo_helix_plugin.jobs.api_factory import JobRouteOption, SpecStorer, job_route_factory
from pydantic import BaseModel, ConfigDict, RootModel
from starlette.testclient import TestClient

_DISCRIMINATOR_KEY = "_nemo_job_route"


class _Spec(BaseModel):
    model_config = ConfigDict(extra="allow")

    value: str


def _compiler(*_args: object, **_kwargs: object) -> dict[str, object]:
    for arg in _args:
        if isinstance(arg, BaseModel):
            assert _DISCRIMINATOR_KEY not in arg.model_dump()
    return {
        "steps": [
            {
                "name": "step",
                "executor": {"provider": "cpu", "container": {"image": "test-image"}},
            }
        ]
    }


def _job(name: str, discriminator: str | None, *, source: str = "agent-hardener") -> SimpleNamespace:
    spec: dict[str, object] = {"value": name}
    if discriminator is not None:
        spec[_DISCRIMINATOR_KEY] = discriminator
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


class _Response:
    def __init__(self, value: object) -> None:
        self._value = value

    def data(self) -> object:
        return self._value


class _PageResponse:
    def __init__(self, items: Sequence[object]) -> None:
        self._items = list(items)

    def page(self) -> SimpleNamespace:
        return SimpleNamespace(
            items=self._items,
            metadata={
                "page": 1,
                "page_size": 10,
                "current_page_size": len(self._items),
                "total_pages": 1,
                "total_results": len(self._items),
            },
        )


class _JobsClient:
    def __init__(
        self,
        jobs: dict[str, SimpleNamespace] | None = None,
        *,
        list_items: list[SimpleNamespace] | None = None,
    ) -> None:
        self.jobs = jobs or {}
        self.list_items = list_items or []
        self.created_body: object | None = None
        self.updated_body: object | None = None
        self.updated_name: str | None = None
        self.list_query: dict[str, object] | None = None
        self.get_calls: list[str] = []
        self.action_calls: list[str] = []
        self.action_targets: list[str] = []

    def with_retry(self, _policy: object) -> _JobsClient:
        return self

    async def create_job(self, *, workspace: str, body: object) -> _Response:
        self.created_body = body
        job = _job(getattr(body, "name", None) or "generated", None, source=getattr(body, "source"))
        job.workspace = workspace
        job.spec = dict(getattr(body, "spec"))
        self.jobs[job.name] = job
        return _Response(job)

    async def list_jobs(self, **kwargs: object) -> _PageResponse:
        query_params = kwargs["query_params"]
        assert isinstance(query_params, dict)
        self.list_query = dict(query_params)
        return _PageResponse(self.list_items)

    async def get_job(self, *, name: str, workspace: str) -> _Response:
        del workspace
        self.get_calls.append(name)
        return _Response(self.jobs[name])

    async def _unexpected_action(self, action: str) -> None:
        self.action_calls.append(action)
        raise AssertionError(f"{action} must not run before collection ownership is verified")

    async def update_job(self, *, name: str, workspace: str, body: object) -> _Response:
        del name, workspace, body
        await self._unexpected_action("update")
        raise AssertionError("unreachable")

    async def list_job_attempts(self, **_kwargs: object) -> _PageResponse:
        await self._unexpected_action("list-attempts")
        raise AssertionError("unreachable")

    async def get_job_attempt(self, **_kwargs: object) -> _Response:
        await self._unexpected_action("get-attempt")
        raise AssertionError("unreachable")

    async def delete_job(self, *, name: str, workspace: str) -> None:
        await self._unexpected_action("delete")

    async def cancel_job(self, **_kwargs: object) -> _Response:
        await self._unexpected_action("cancel")
        raise AssertionError("unreachable")

    async def pause_job(self, **_kwargs: object) -> _Response:
        await self._unexpected_action("pause")
        raise AssertionError("unreachable")

    async def resume_job(self, **_kwargs: object) -> _Response:
        await self._unexpected_action("resume")
        raise AssertionError("unreachable")

    async def update_job_control(self, **_kwargs: object) -> _Response:
        await self._unexpected_action("control")
        raise AssertionError("unreachable")

    async def rerun_job(self, **_kwargs: object) -> _Response:
        await self._unexpected_action("rerun")
        raise AssertionError("unreachable")

    async def get_job_status(self, **_kwargs: object) -> _Response:
        await self._unexpected_action("status")
        raise AssertionError("unreachable")

    async def list_job_logs(self, **_kwargs: object) -> _PageResponse:
        await self._unexpected_action("logs")
        raise AssertionError("unreachable")

    async def list_job_results(self, **_kwargs: object) -> _Response:
        await self._unexpected_action("list-results")
        raise AssertionError("unreachable")

    async def get_job_result(self, **_kwargs: object) -> _Response:
        await self._unexpected_action("get-result")
        raise AssertionError("unreachable")


class _InternalNemoClient:
    """Async context-manager façade returned by the internal client factory."""

    def __init__(self, jobs_client: _JobsClient) -> None:
        self.jobs_client = jobs_client
        self.entered = False
        self.exited = False

    async def __aenter__(self) -> _InternalNemoClient:
        self.entered = True
        return self

    async def __aexit__(self, *_args: object) -> None:
        self.exited = True


class _WriteOnlyJobsClient(_JobsClient):
    """Caller client that can mutate but must never be used for ownership reads."""

    async def get_job(self, *, name: str, workspace: str) -> _Response:
        del name, workspace
        raise AssertionError("the caller's jobs.read permission must not be used for mutation preflight")

    async def delete_job(self, *, name: str, workspace: str) -> None:
        self.action_calls.append("delete")
        self.action_targets.append(name)

    async def cancel_job(self, **kwargs: object) -> _Response:
        return self._mutation_response("cancel", cast(str, kwargs["name"]), cast(str, kwargs["workspace"]))

    async def pause_job(self, **kwargs: object) -> _Response:
        return self._mutation_response("pause", cast(str, kwargs["name"]), cast(str, kwargs["workspace"]))

    async def resume_job(self, **kwargs: object) -> _Response:
        return self._mutation_response("resume", cast(str, kwargs["name"]), cast(str, kwargs["workspace"]))

    async def update_job_control(self, **kwargs: object) -> _Response:
        return self._mutation_response("control", cast(str, kwargs["name"]), cast(str, kwargs["workspace"]))

    async def rerun_job(self, **kwargs: object) -> _Response:
        return self._mutation_response("rerun", cast(str, kwargs["job"]), cast(str, kwargs["workspace"]))

    async def update_job(self, *, name: str, workspace: str, body: object) -> _Response:
        self.updated_body = body
        self.updated_name = name
        response = self._mutation_response("update", name, workspace)
        spec = getattr(body, "spec", None)
        if spec is not None:
            cast(SimpleNamespace, response.data()).spec = spec
        return response

    def _mutation_response(self, action: str, name: str, workspace: str) -> _Response:
        self.action_calls.append(action)
        self.action_targets.append(name)
        job = _job(name.removeprefix("id-"), "war-game")
        job.workspace = workspace
        return _Response(job)


def _build_app(
    jobs_client: _JobsClient, *, authorize: Any | None = None, store_spec: SpecStorer | None = None
) -> FastAPI:
    async def allow(_method: str, _path: str) -> None:
        return None

    app = FastAPI()
    app.include_router(
        job_route_factory(
            service_name="agent-hardener",
            job_type="WarGame",
            job_input=_Spec,
            platform_job_config_compiler=_compiler,
            route_options=[JobRouteOption.CORE, JobRouteOption.PAUSE_RESUME, JobRouteOption.RERUN],
            job_discriminator="war-game",
            store_spec=store_spec,
        ),
        prefix="/war/{workspace}",
    )
    app.include_router(
        job_route_factory(
            service_name="agent-hardener",
            job_type="SynthBenign",
            job_input=_Spec,
            platform_job_config_compiler=_compiler,
            route_options=[JobRouteOption.CORE, JobRouteOption.PAUSE_RESUME, JobRouteOption.RERUN],
            job_discriminator="synth-benign",
        ),
        prefix="/synth/{workspace}",
    )
    app.dependency_overrides[get_nemo_client] = lambda: SimpleNamespace(jobs_client=jobs_client)
    app.dependency_overrides[get_entity_client] = lambda: SimpleNamespace()
    app.dependency_overrides[get_request_authorizer] = lambda: authorize or allow
    return app


@pytest.fixture(autouse=True)
def _patch_jobs_client() -> Any:
    with patch(
        "nemo_helix_plugin.jobs.api_factory.AsyncJobsClient.from_client",
        side_effect=lambda client: client.jobs_client,
    ):
        yield


def test_create_stamps_unspoofable_discriminator_and_hides_it_from_response() -> None:
    jobs = _JobsClient()
    client = TestClient(_build_app(jobs))

    response = client.post(
        "/war/default/jobs",
        json={"name": "new-war", "spec": {"value": "payload", _DISCRIMINATOR_KEY: "synth-benign"}},
    )

    assert response.status_code == 201, response.text
    assert response.json()["spec"] == {"value": "payload"}
    assert jobs.created_body is not None
    assert getattr(jobs.created_body, "spec") == {
        "value": "payload",
        _DISCRIMINATOR_KEY: "war-game",
    }


def test_list_is_server_scoped_by_source_and_discriminator() -> None:
    jobs = _JobsClient()
    client = TestClient(_build_app(jobs))

    response = client.get("/war/default/jobs")

    assert response.status_code == 200, response.text
    assert jobs.list_query is not None
    assert json.loads(str(jobs.list_query["filter"])) == {
        "$and": [
            {"source": {"$eq": "agent-hardener"}},
            {f"spec.{_DISCRIMINATOR_KEY}": {"$eq": "war-game"}},
        ]
    }


def test_list_fails_closed_if_core_returns_another_subtype() -> None:
    jobs = _JobsClient(list_items=[_job("synth-1", "synth-benign")])
    client = TestClient(_build_app(jobs))

    response = client.get("/war/default/jobs")

    assert response.status_code == 502, response.text
    assert "outside the WarGame collection" in response.json()["detail"]


def test_get_accepts_only_matching_collection_and_hides_marker() -> None:
    jobs = _JobsClient({"war-1": _job("war-1", "war-game")})
    client = TestClient(_build_app(jobs))

    response = client.get("/war/default/jobs/war-1")

    assert response.status_code == 200, response.text
    assert response.json()["spec"] == {"value": "war-1"}
    # Reuse the ownership response rather than doubling Studio's named-job polls.
    assert jobs.get_calls == ["war-1"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/war/default/jobs/synth-1"),
        ("get", "/war/default/jobs/synth-1/status"),
        ("get", "/war/default/jobs/synth-1/attempts"),
        ("get", "/war/default/jobs/synth-1/attempts/attempt-1"),
        ("delete", "/war/default/jobs/synth-1"),
        ("post", "/war/default/jobs/synth-1/cancel"),
        ("get", "/war/default/jobs/synth-1/logs"),
        ("get", "/war/default/jobs/synth-1/results"),
        ("get", "/war/default/jobs/synth-1/results/report"),
        ("get", "/war/default/jobs/synth-1/results/report/download"),
        ("post", "/war/default/jobs/synth-1/pause"),
        ("post", "/war/default/jobs/synth-1/resume"),
        ("patch", "/war/default/jobs/synth-1/control"),
        ("post", "/war/default/jobs/synth-1/rerun"),
    ],
)
def test_every_name_scoped_route_rejects_another_subtype_before_action(method: str, path: str) -> None:
    jobs = _JobsClient({"synth-1": _job("synth-1", "synth-benign")})
    client = TestClient(_build_app(jobs))
    internal_client = _InternalNemoClient(jobs)

    with patch(
        "nemo_helix_plugin.jobs.api_factory.get_async_nemo_client",
        return_value=internal_client,
    ):
        response = client.request(method, path, json={} if method == "patch" else None)

    assert response.status_code == 404, response.text
    assert jobs.action_calls == []


@pytest.mark.parametrize(
    ("method", "path", "status_code", "action", "authorized_method", "authorized_path"),
    [
        ("delete", "/war/default/jobs/war-1", 204, "delete", "DELETE", "/apis/jobs/v2/workspaces/default/jobs/war-1"),
        (
            "post",
            "/war/default/jobs/war-1/cancel",
            200,
            "cancel",
            "POST",
            "/apis/jobs/v2/workspaces/default/jobs/war-1/cancel",
        ),
        (
            "post",
            "/war/default/jobs/war-1/pause",
            200,
            "pause",
            "POST",
            "/apis/jobs/v2/workspaces/default/jobs/war-1/pause",
        ),
        (
            "post",
            "/war/default/jobs/war-1/resume",
            200,
            "resume",
            "POST",
            "/apis/jobs/v2/workspaces/default/jobs/war-1/resume",
        ),
        (
            "patch",
            "/war/default/jobs/war-1/control",
            200,
            "control",
            "PATCH",
            "/apis/jobs/v2/workspaces/default/jobs/war-1/control",
        ),
        (
            "post",
            "/war/default/jobs/war-1/rerun",
            200,
            "rerun",
            "POST",
            "/apis/jobs/v2/workspaces/default/jobs/war-1/rerun",
        ),
    ],
)
def test_mutation_ownership_lookup_uses_internal_service_client_not_caller_read(
    method: str,
    path: str,
    status_code: int,
    action: str,
    authorized_method: str,
    authorized_path: str,
) -> None:
    authorization_calls: list[tuple[str, str]] = []

    async def authorize(call_method: str, call_path: str) -> None:
        authorization_calls.append((call_method, call_path))

    caller_jobs = _WriteOnlyJobsClient()
    ownership_jobs = _JobsClient({"war-1": _job("war-1", "war-game")})
    internal_client = _InternalNemoClient(ownership_jobs)
    client = TestClient(_build_app(caller_jobs, authorize=authorize))

    with patch(
        "nemo_helix_plugin.jobs.api_factory.get_async_nemo_client",
        return_value=internal_client,
    ) as client_factory:
        response = client.request(method, path, json={} if method == "patch" else None)

    assert response.status_code == status_code, response.text
    assert authorization_calls == [(authorized_method, authorized_path)]
    assert ownership_jobs.get_calls == ["war-1"]
    assert caller_jobs.action_calls == [action]
    assert caller_jobs.action_targets == ["id-war-1"]
    assert internal_client.entered and internal_client.exited
    client_factory.assert_called_once_with(
        as_service="agent-hardener",
        internal=True,
        workspace="default",
    )


@pytest.mark.parametrize(
    ("method", "suffix"), [("post", "/cancel"), ("patch", "/control"), ("post", "/rerun"), ("patch", "")]
)
def test_mutation_authorization_denial_happens_before_internal_ownership_lookup(method: str, suffix: str) -> None:
    async def deny(_method: str, _path: str) -> None:
        raise HTTPException(status_code=403, detail="mutation denied")

    caller_jobs = _WriteOnlyJobsClient()
    client = TestClient(_build_app(caller_jobs, authorize=deny))

    with patch("nemo_helix_plugin.jobs.api_factory.get_async_nemo_client") as client_factory:
        body = ({} if suffix else {"description": "updated"}) if method == "patch" else None
        response = client.request(method, f"/war/default/jobs/unknown{suffix}", json=body)

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "mutation denied"
    client_factory.assert_not_called()
    assert caller_jobs.action_calls == []


def test_unmarked_legacy_job_is_not_guessed_into_a_discriminated_collection() -> None:
    jobs = _JobsClient({"legacy": _job("legacy", None)})
    client = TestClient(_build_app(jobs))

    response = client.get("/war/default/jobs/legacy")

    assert response.status_code == 404, response.text


@pytest.mark.parametrize("body", [{"description": "updated"}, {"spec": {"value": "updated"}}])
@pytest.mark.parametrize(("prefix", "marker"), [("war", "synth-benign"), ("synth", "war-game")])
def test_definition_update_rejects_sibling_before_compilation_or_mutation(body: dict, prefix: str, marker: str) -> None:
    jobs = _JobsClient({"other": _job("other", marker)})
    client = TestClient(_build_app(jobs))
    with patch("nemo_helix_plugin.jobs.api_factory.get_async_nemo_client", return_value=_InternalNemoClient(jobs)):
        response = client.patch(f"/{prefix}/default/jobs/other", json=body)
    assert response.status_code == 404, response.text
    assert jobs.action_calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"description": "updated"},
        {"spec": {"value": "updated", _DISCRIMINATOR_KEY: "synth-benign"}},
    ],
)
def test_definition_update_preserves_marker_and_write_only_permissions(body: dict) -> None:
    authorized: list[tuple[str, str]] = []

    async def authorize(method: str, path: str) -> None:
        authorized.append((method, path))

    caller = _WriteOnlyJobsClient()
    ownership = _JobsClient({"war-1": _job("war-1", "war-game")})
    client = TestClient(_build_app(caller, authorize=authorize))
    with patch("nemo_helix_plugin.jobs.api_factory.get_async_nemo_client", return_value=_InternalNemoClient(ownership)):
        response = client.patch("/war/default/jobs/war-1", json=body)
    assert response.status_code == 200, response.text
    assert authorized == [("PATCH", "/apis/jobs/v2/workspaces/default/jobs/war-1")]
    assert ownership.get_calls == ["war-1"]  # reuse the canonical metadata for compilation, no caller read
    assert caller.action_calls == ["update"]
    if "spec" in body:
        assert caller.updated_name == "id-war-1"
        assert getattr(caller.updated_body, "spec") == {"value": "updated", _DISCRIMINATOR_KEY: "war-game"}
        assert response.json()["spec"] == {"value": "updated"}


async def _stores_nothing(spec: Any, workspace: str, job_name: str | None, async_client: Any) -> None:
    """A job type's ``store_spec`` that stores the canonical spec as is."""
    del spec, workspace, job_name, async_client


def test_a_job_that_stores_its_spec_refuses_a_spec_update() -> None:
    caller = _JobsClient({"war-1": _job("war-1", "war-game")})
    client = TestClient(_build_app(caller, store_spec=_stores_nothing))
    with patch("nemo_helix_plugin.jobs.api_factory.get_async_nemo_client", return_value=_InternalNemoClient(caller)):
        response = client.patch("/war/default/jobs/war-1", json={"spec": {"value": "updated"}})
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "This job's spec can't be replaced; submit a new job instead."
    assert caller.action_calls == []


def test_a_job_that_stores_its_spec_still_takes_a_new_description() -> None:
    caller = _WriteOnlyJobsClient()
    ownership = _JobsClient({"war-1": _job("war-1", "war-game")})
    client = TestClient(_build_app(caller, store_spec=_stores_nothing))
    with patch("nemo_helix_plugin.jobs.api_factory.get_async_nemo_client", return_value=_InternalNemoClient(ownership)):
        response = client.patch("/war/default/jobs/war-1", json={"description": "updated"})
    assert response.status_code == 200, response.text
    assert caller.action_calls == ["update"]
    assert getattr(caller.updated_body, "spec", None) is None


class _AttemptJobsClient(_JobsClient):
    def _attempt(self) -> SimpleNamespace:
        return SimpleNamespace(
            id="attempt-1",
            name="attempt-1",
            job="war-1",
            workspace="default",
            seq=1,
            spec={"value": "historical", _DISCRIMINATOR_KEY: "war-game"},
            status="completed",
            status_details={},
            error_details=None,
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
            is_current=True,
        )

    async def list_job_attempts(self, **_kwargs: object) -> _PageResponse:
        return _PageResponse([self._attempt()])

    async def get_job_attempt(self, **_kwargs: object) -> _Response:
        return _Response(self._attempt())


@pytest.mark.parametrize("suffix", ["/attempts", "/attempts/attempt-1"])
def test_owned_attempts_hide_internal_marker(suffix: str) -> None:
    jobs = _AttemptJobsClient({"war-1": _job("war-1", "war-game")})
    response = TestClient(_build_app(jobs)).get(f"/war/default/jobs/war-1{suffix}")
    assert response.status_code == 200, response.text
    payload = response.json()["data"][0] if suffix == "/attempts" else response.json()
    assert payload["spec"] == {"value": "historical"}
    assert jobs.get_calls == ["war-1"]


@pytest.mark.parametrize("value", ["", "   ", 3])
def test_factory_rejects_invalid_discriminator(value: object) -> None:
    with pytest.raises(ValueError, match="non-empty string"):
        job_route_factory(
            service_name="agent-hardener",
            job_type="WarGame",
            job_input=_Spec,
            platform_job_config_compiler=_compiler,
            job_discriminator=cast(Any, value),
        )


def test_factory_rejects_root_model_for_discriminated_collection() -> None:
    class _ListSpec(RootModel[list[str]]):
        pass

    with pytest.raises(ValueError, match="object-shaped BaseModel"):
        job_route_factory(
            service_name="agent-hardener",
            job_type="WarGame",
            job_input=_ListSpec,
            platform_job_config_compiler=_compiler,
            job_discriminator="war-game",
        )


@pytest.mark.parametrize("path", ["pause", "resume", "control", "rerun"])
def test_malformed_checked_spec_is_rejected_before_mutation(path):
    caller_jobs = _WriteOnlyJobsClient()
    invalid = _job("war-1", "war-game")
    invalid.spec = {_DISCRIMINATOR_KEY: "war-game"}
    ownership_jobs = _JobsClient({"war-1": invalid})
    internal_client = _InternalNemoClient(ownership_jobs)
    client = TestClient(_build_app(caller_jobs))
    with patch("nemo_helix_plugin.jobs.api_factory.get_async_nemo_client", return_value=internal_client):
        result = (
            client.patch("/war/default/jobs/war-1/control", json={})
            if path == "control"
            else client.post(f"/war/default/jobs/war-1/{path}")
        )
    assert result.status_code == 404
    assert caller_jobs.action_calls == []
    assert ownership_jobs.get_calls == ["war-1"]


# --- a router that excludes another router's marker, without marking its own jobs ---------------------


def _build_excluding_app(jobs_client: _JobsClient) -> FastAPI:
    """Training-style routes: no marker of their own, but they must not touch the ``synth-benign`` kind."""

    async def allow(_method: str, _path: str) -> None:
        return None

    app = FastAPI()
    app.include_router(
        job_route_factory(
            service_name="agent-hardener",
            job_type="Train",
            job_input=_Spec,
            platform_job_config_compiler=_compiler,
            route_options=[JobRouteOption.CORE, JobRouteOption.RERUN],
            excluded_job_discriminator="synth-benign",
        ),
        prefix="/train/{workspace}",
    )
    app.dependency_overrides[get_nemo_client] = lambda: SimpleNamespace(jobs_client=jobs_client)
    app.dependency_overrides[get_entity_client] = lambda: SimpleNamespace()
    app.dependency_overrides[get_request_authorizer] = lambda: allow
    return app


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/train/default/jobs/merge-1"),
        ("delete", "/train/default/jobs/merge-1"),
        ("post", "/train/default/jobs/merge-1/cancel"),
        ("post", "/train/default/jobs/merge-1/rerun"),
    ],
)
def test_a_router_that_excludes_a_marker_treats_those_jobs_as_not_found_before_any_action(
    method: str, path: str
) -> None:
    jobs = _JobsClient({"merge-1": _job("merge-1", "synth-benign")})
    client = TestClient(_build_excluding_app(jobs))

    with patch("nemo_helix_plugin.jobs.api_factory.get_async_nemo_client", return_value=_InternalNemoClient(jobs)):
        response = client.request(method, path)

    assert response.status_code == 404, response.text
    assert jobs.action_calls == []


@pytest.mark.parametrize("marker", [None, "war-game"], ids=["unmarked", "another-marker"])
def test_a_router_that_excludes_a_marker_still_serves_every_other_job(marker: str | None) -> None:
    jobs = _JobsClient({"train-1": _job("train-1", marker)})

    response = TestClient(_build_excluding_app(jobs)).get("/train/default/jobs/train-1")

    assert response.status_code == 200, response.text
