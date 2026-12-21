# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The image builds of every member of a taskset revision, read in one paged request."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import yaml
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from nemo_evals.api.dependencies import get_image_build_service, get_taskset_service
from nemo_evals.api.schemas import TaskRef, TasksetInput
from nemo_evals.api.service.task_service import TaskService
from nemo_evals.api.service.taskset_service import TasksetService
from nemo_evals.api.v2 import image_builds as image_builds_routes
from nemo_evals.entities import TaskEntity
from nemo_evals.image_builds.models import (
    BuildStatus,
    TaskImageBuildEntity,
    TasksetMemberImageBuild,
    build_entity_name,
    build_job_name,
)
from nemo_evals.image_builds.service import ImageBuildService
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.dependencies import get_request_authorizer
from nemo_helix_plugin.evals.types import TasksetMemberImageBuild as ClientTasksetMemberImageBuild
from pydantic import ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

_BUILDS = "/v2/workspaces/default/tasksets/suite/revisions/{revision}/image-builds"


class _Authorizer:
    """The platform's request authorizer, denying every path in a refused workspace."""

    def __init__(self) -> None:
        self.refused: set[str] = set()
        self.checked: list[tuple[str, str]] = []

    async def __call__(self, method: str, path: str) -> None:
        self.checked.append((method, path))
        if any(path.startswith(f"/apis/evals/v2/workspaces/{ws}/") for ws in self.refused):
            raise HTTPException(status_code=403, detail="Access to taskset member denied")


@pytest.fixture
def authorizer() -> _Authorizer:
    return _Authorizer()


@pytest.fixture
def client(entity_store, authorizer) -> TestClient:
    tasks = TaskService(entity_store, AsyncMock(), files_client=Mock(), authorize_metric_read=AsyncMock())
    app = FastAPI()
    app.include_router(image_builds_routes.router, prefix="/v2/workspaces/{workspace}")
    app.dependency_overrides[get_image_build_service] = lambda: ImageBuildService(entity_store, Mock(), AsyncMock())
    app.dependency_overrides[get_taskset_service] = lambda: TasksetService(
        entity_store, tasks, authorize_task_read=AsyncMock()
    )
    app.dependency_overrides[get_request_authorizer] = lambda: authorizer
    return TestClient(app)


def _taskset(entity_store, members: list[str]) -> str:
    """Publish taskset ``default/suite`` over ``members`` and return its revision digest."""
    tasks = TaskService(entity_store, AsyncMock(), files_client=Mock(), authorize_metric_read=AsyncMock())
    service = TasksetService(entity_store, tasks, authorize_task_read=AsyncMock())

    async def publish() -> str:
        await service.replace_taskset(
            "suite", TasksetInput(tasks=[TaskRef(member) for member in members]), workspace="default"
        )
        revisions = await service.list_revisions("default", "suite")
        assert revisions is not None
        return revisions.data[0].content_hash

    return asyncio.run(publish())


def _build(
    entity_store,
    task: str,
    digest: str,
    attempt: int,
    status: BuildStatus,
    *,
    error: str | None = None,
    platform: str | None = None,
) -> None:
    workspace, _, name = task.partition("/")

    async def create() -> None:
        head = await entity_store.get(TaskEntity, name=name, workspace=workspace)
        build = TaskImageBuildEntity(
            name=build_entity_name(digest, attempt),
            workspace=workspace,
            task=task,
            revision_digest=digest,
            attempt=attempt,
            job=build_job_name(task, digest, attempt),
            status=status,
            error=error,
            platform=platform,
        )
        build._parent = head.id
        await entity_store.create(build)

    asyncio.run(create())


def _store(store_task, name: str, *, workspace: str = "default") -> str:
    return asyncio.run(store_task(name, workspace=workspace))


def test_each_member_shows_its_newest_build_in_the_tasksets_order(client, store_task, entity_store) -> None:
    digests = {name: _store(store_task, name) for name in ("a-ready", "b-running", "c-failed", "d-new")}
    _build(entity_store, "default/a-ready", digests["a-ready"], 1, "ready")
    _build(entity_store, "default/b-running", digests["b-running"], 1, "running")
    _build(entity_store, "default/c-failed", digests["c-failed"], 1, "failed", error="Dockerfile not found")
    revision = _taskset(entity_store, ["a-ready", "b-running", "c-failed", "d-new"])

    response = client.get(_BUILDS.format(revision=revision))

    assert response.status_code == 200
    assert response.json()["data"] == [
        {
            "task": "default/a-ready",
            "revision": digests["a-ready"],
            "build": {"id": "1", "status": "ready", "error": None},
            "unavailable": None,
        },
        {
            "task": "default/b-running",
            "revision": digests["b-running"],
            "build": {"id": "1", "status": "running", "error": None},
            "unavailable": None,
        },
        {
            "task": "default/c-failed",
            "revision": digests["c-failed"],
            "build": {"id": "1", "status": "failed", "error": "Dockerfile not found"},
            "unavailable": None,
        },
        {"task": "default/d-new", "revision": digests["d-new"], "build": None, "unavailable": None},
    ]


def test_the_newest_default_platform_attempt_wins_as_it_does_at_submit(client, store_task, entity_store) -> None:
    """A rebuild sends a ready member back to pending; another platform's build is no answer for a run."""
    digest = _store(store_task, "sort-task")
    _build(entity_store, "default/sort-task", digest, 1, "ready")
    _build(entity_store, "default/sort-task", digest, 2, "pending")
    _build(entity_store, "default/sort-task", digest, 3, "ready", platform="linux/arm64")
    revision = _taskset(entity_store, ["sort-task"])

    [row] = client.get(_BUILDS.format(revision=revision)).json()["data"]

    assert row["build"] == {"id": "2", "status": "pending", "error": None}


def test_a_member_in_another_workspace_is_read_there(client, store_task, entity_store, authorizer) -> None:
    digest = _store(store_task, "shared-task", workspace="team-b")
    _build(entity_store, "team-b/shared-task", digest, 1, "ready")
    revision = _taskset(entity_store, ["team-b/shared-task"])

    [row] = client.get(_BUILDS.format(revision=revision)).json()["data"]

    assert (row["task"], row["build"]["status"]) == ("team-b/shared-task", "ready")
    assert authorizer.checked == [
        ("GET", f"/apis/evals/v2/workspaces/team-b/tasks/shared-task/revisions/{digest}/image-builds")
    ]


def test_a_member_the_caller_may_not_read_is_forbidden_without_failing_the_rest(
    client, store_task, entity_store, authorizer
) -> None:
    hidden = _store(store_task, "hidden-task", workspace="team-b")
    _build(entity_store, "team-b/hidden-task", hidden, 1, "failed", error="secret registry credentials rejected")
    _store(store_task, "sort-task")
    revision = _taskset(entity_store, ["team-b/hidden-task", "sort-task"])
    authorizer.refused.add("team-b")

    response = client.get(_BUILDS.format(revision=revision))

    assert response.status_code == 200
    assert [(row["task"], row["build"], row["unavailable"]) for row in response.json()["data"]] == [
        ("default/sort-task", None, None),
        ("team-b/hidden-task", None, "forbidden"),
    ]
    assert response.json()["data"][1]["revision"] == hidden


def test_a_member_whose_task_was_deleted_is_missing(client, store_task, entity_store) -> None:
    deleted = _store(store_task, "deleted-task")
    _store(store_task, "sort-task")
    revision = _taskset(entity_store, ["deleted-task", "sort-task"])
    asyncio.run(entity_store.delete(TaskEntity, name="deleted-task", workspace="default"))

    response = client.get(_BUILDS.format(revision=revision))

    assert response.status_code == 200
    assert [(row["task"], row["unavailable"]) for row in response.json()["data"]] == [
        ("default/deleted-task", "missing"),
        ("default/sort-task", None),
    ]
    assert response.json()["data"][0]["revision"] == deleted


def test_a_deleted_member_the_caller_may_not_read_is_forbidden_not_missing(
    client, store_task, entity_store, authorizer
) -> None:
    """Reporting it missing would tell a caller who can't read the workspace what exists there."""
    _store(store_task, "deleted-task", workspace="team-b")
    revision = _taskset(entity_store, ["team-b/deleted-task"])
    asyncio.run(entity_store.delete(TaskEntity, name="deleted-task", workspace="team-b"))
    authorizer.refused.add("team-b")

    [row] = client.get(_BUILDS.format(revision=revision)).json()["data"]

    assert row["unavailable"] == "forbidden"


def test_a_member_the_entity_store_refuses_is_forbidden(client, store_task, entity_store, monkeypatch) -> None:
    """The store can deny a read the permission check just allowed, as when a caller is removed from a workspace."""
    _store(store_task, "sort-task")
    revision = _taskset(entity_store, ["sort-task"])

    async def refuse(*args, **kwargs):
        raise PermissionDeniedError(httpx.Response(403, json={"detail": "not a member"}))

    monkeypatch.setattr(ImageBuildService, "newest_build", refuse)

    response = client.get(_BUILDS.format(revision=revision))

    assert response.status_code == 200
    assert response.json()["data"][0]["unavailable"] == "forbidden"


def test_members_are_paged(client, store_task, entity_store) -> None:
    names = ["task-a", "task-b", "task-c"]
    for name in names:
        _store(store_task, name)
    revision = _taskset(entity_store, names)

    second = client.get(_BUILDS.format(revision=revision), params={"page": 2, "page_size": 2}).json()
    beyond = client.get(_BUILDS.format(revision=revision), params={"page": 3, "page_size": 2}).json()

    assert [row["task"] for row in second["data"]] == ["default/task-c"]
    assert second["pagination"] == {
        "page": 2,
        "page_size": 2,
        "current_page_size": 1,
        "total_pages": 2,
        "total_results": 3,
    }
    assert beyond["data"] == []


def test_a_tag_selects_the_revision_it_names(client, store_task, entity_store) -> None:
    _store(store_task, "sort-task")
    _taskset(entity_store, ["sort-task"])

    response = client.get(_BUILDS.format(revision="latest"))

    assert [row["task"] for row in response.json()["data"]] == ["default/sort-task"]


def test_unknown_taskset_or_revision_is_not_found(client, store_task, entity_store) -> None:
    _store(store_task, "sort-task")
    _taskset(entity_store, ["sort-task"])

    assert client.get(_BUILDS.format(revision="c" * 64)).status_code == 404
    assert client.get("/v2/workspaces/default/tasksets/nope/revisions/latest/image-builds").status_code == 404


@pytest.mark.parametrize(
    "row",
    [
        {"task": "default/sort-task", "revision": "latest"},
        {"task": "sort-task", "revision": "a" * 64},
        {"task": "default/sort-task", "revision": "a" * 64, "build": {"id": "0", "status": "ready"}},
    ],
)
def test_a_row_names_a_qualified_task_a_digest_and_an_attempt(row: dict) -> None:
    """Clients key rows by them; a tag or bare name would break that silently."""
    with pytest.raises(ValidationError):
        TasksetMemberImageBuild.model_validate(row)
    with pytest.raises(ValidationError):
        ClientTasksetMemberImageBuild.model_validate(row)


def test_every_kind_of_row_matches_the_published_schema(client, store_task, entity_store, authorizer) -> None:
    """Clients validating against the spec must accept the page the route sends, nulls included.

    The whole body is validated against the route's published 200 response, so the shared ``Page``
    envelope's ``null`` ``sort`` and ``filter`` are checked along with the rows.
    """
    ready = _store(store_task, "a-ready")
    _build(entity_store, "default/a-ready", ready, 1, "ready")
    _store(store_task, "b-new")
    _store(store_task, "deleted-task")
    _store(store_task, "hidden-task", workspace="team-b")
    revision = _taskset(entity_store, ["a-ready", "b-new", "deleted-task", "team-b/hidden-task"])
    asyncio.run(entity_store.delete(TaskEntity, name="deleted-task", workspace="default"))
    authorizer.refused.add("team-b")
    spec = yaml.safe_load((Path(__file__).resolve().parents[2] / "openapi/openapi.yaml").read_text())
    registry = Registry().with_resource(
        "urn:evals-openapi", Resource.from_contents(spec, default_specification=DRAFT202012)
    )
    route = "/apis/evals/v2/workspaces/{workspace}/tasksets/{name}/revisions/{revision}/image-builds"
    pointer = f"/paths/{route.replace('/', '~1')}/get/responses/200/content/application~1json/schema"
    validator = Draft202012Validator({"$ref": f"urn:evals-openapi#{pointer}"}, registry=registry)

    page = client.get(_BUILDS.format(revision=revision)).json()
    validator.validate(page)
    rows = page["data"]

    assert [(row["build"] is None, row["unavailable"]) for row in rows] == [
        (False, None),
        (True, None),
        (True, "missing"),
        (True, "forbidden"),
    ]
    assert (page["sort"], page["filter"]) == (None, None)
