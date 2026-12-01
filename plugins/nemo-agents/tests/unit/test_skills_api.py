# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the Skill CRUD routes."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_agents_plugin.api.v2 import skills as skills_router_module
from nemo_agents_plugin.api.v2.dependencies import get_entity_client
from nemo_agents_plugin.entities import FilesetSkillSource, Skill
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.entity_client import NemoEntityConflictError, NemoEntityNotFoundError

_SKILLS = "/apis/agents/v2/workspaces/default/skills"


def _stamp(skill: Skill) -> Skill:
    skill._id = f"agent_skill-{skill.name}-id"
    skill._created_at = datetime.now(timezone.utc)
    return skill


def _test_client(mock_entity_client: AsyncMock) -> TestClient:
    app = FastAPI()
    app.include_router(skills_router_module.router, prefix="/apis/agents/v2/workspaces/{workspace}")
    app.dependency_overrides[get_entity_client] = lambda: mock_entity_client
    return TestClient(app, raise_server_exceptions=False)


def _review(**source: Any) -> Skill:
    fields = {"fileset": "default/review-skills", "path": "code-review", **source}
    return _stamp(Skill(name="code-review", workspace="default", source=FilesetSkillSource(**fields)))


def test_a_skill_is_a_name_a_description_and_a_source() -> None:
    assert Skill.__entity_type__ == "agent_skill"
    entity_client = AsyncMock()
    entity_client.create = AsyncMock(side_effect=_stamp)

    response = _test_client(entity_client).post(
        _SKILLS,
        json={
            "name": "code-review",
            "description": "Reviews a diff for correctness.",
            "source": {"fileset": "shared/review-skills", "path": "/skills/code-review/"},
        },
    )

    assert response.status_code == 201
    created: Skill = entity_client.create.call_args[0][0]
    assert (created.name, created.workspace, created.description) == (
        "code-review",
        "default",
        "Reviews a diff for correctness.",
    )
    assert created.source == FilesetSkillSource(fileset="shared/review-skills", path="skills/code-review")
    assert response.json()["source"] == {"fileset": "shared/review-skills", "path": "skills/code-review"}


def test_a_source_fileset_named_without_a_workspace_is_the_skills_own() -> None:
    """Stored qualified, so the Skill means the same FileSet from whatever workspace names it."""
    entity_client = AsyncMock()
    entity_client.create = AsyncMock(side_effect=_stamp)

    response = _test_client(entity_client).post(_SKILLS, json={"name": "triage", "source": {"fileset": "triage"}})

    assert response.status_code == 201
    assert entity_client.create.call_args[0][0].source == FilesetSkillSource(fileset="default/triage")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"name": "x"}, "Field required"),
        ({"name": "x", "source": {"path": "review"}}, "Field required"),
        ({"name": "x", "source": {"fileset": "default/review-skills#review"}}, "must name a whole FileSet"),
        ({"name": "x", "source": {"fileset": "review-skills", "path": "../other"}}, "must be a folder"),
        # A source holds no content and no version of its own.
        ({"name": "x", "source": {"fileset": "review-skills", "revision": 2}}, "Extra inputs are not permitted"),
    ],
)
def test_a_skill_without_a_valid_source_is_refused(body: dict[str, Any], message: str) -> None:
    entity_client = AsyncMock()

    response = _test_client(entity_client).post(_SKILLS, json=body)

    assert response.status_code == 422
    assert message in response.text
    entity_client.create.assert_not_awaited()


def test_a_skill_name_taken_in_the_workspace_is_a_conflict() -> None:
    entity_client = AsyncMock()
    entity_client.create = AsyncMock(side_effect=NemoEntityConflictError("exists"))

    response = _test_client(entity_client).post(_SKILLS, json={"name": "triage", "source": {"fileset": "triage"}})

    assert response.status_code == 409
    assert "Agent skill 'triage' already exists" in response.json()["detail"]


def test_get_and_list_return_the_skill() -> None:
    entity_client = AsyncMock()
    entity_client.get = AsyncMock(return_value=_review())
    page = AsyncMock()
    page.data = [_review()]
    page.pagination = None
    entity_client.list = AsyncMock(return_value=page)
    client = _test_client(entity_client)

    got = client.get(f"{_SKILLS}/code-review")
    listed = client.get(_SKILLS)

    assert got.status_code == 200
    assert got.json()["source"] == {"fileset": "default/review-skills", "path": "code-review"}
    assert listed.status_code == 200
    assert [skill["name"] for skill in listed.json()["data"]] == ["code-review"]


def test_a_missing_skill_is_not_found() -> None:
    entity_client = AsyncMock()
    entity_client.get = AsyncMock(side_effect=NemoEntityNotFoundError("gone"))
    client = _test_client(entity_client)

    assert client.get(f"{_SKILLS}/code-review").status_code == 404
    assert client.delete(f"{_SKILLS}/code-review").status_code == 404


def test_delete_removes_the_entity_it_read() -> None:
    skill = _review()
    entity_client = AsyncMock()
    entity_client.get = AsyncMock(return_value=skill)

    response = _test_client(entity_client).delete(f"{_SKILLS}/code-review")

    assert response.status_code == 204
    entity_client.delete_by_id.assert_awaited_once_with(Skill, skill.id, expected_db_version=skill.db_version)


def test_list_unknown_workspace_is_not_wrapped_as_500() -> None:
    """The entity store's 404 reaches the platform's handlers instead of becoming a 500."""
    request = httpx.Request("GET", "http://entities/apis/entities/v2/workspaces/no-such-ws/entities")
    error = NotFoundError(httpx.Response(404, json={"detail": "Workspace not found"}, request=request))
    entity_client = AsyncMock()
    entity_client.list = AsyncMock(side_effect=error)

    with pytest.raises(NotFoundError) as raised:
        TestClient(_test_client(entity_client).app).get("/apis/agents/v2/workspaces/no-such-ws/skills")

    assert raised.value is error
