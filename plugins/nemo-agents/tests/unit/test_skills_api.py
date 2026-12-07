# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What a Skill create request may hold.

Reading, listing, conflicts and deletion run against the real entity store, in
``tests/integration/test_skills_integration.py``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_agents_plugin.api.v2 import skills as skills_router_module
from nemo_agents_plugin.api.v2.dependencies import get_entity_client
from nemo_agents_plugin.entities import FilesetSkillSource, Skill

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


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"name": "x"}, "Field required"),
        # A run couldn't refer to these names, or an agent's harness would skip their folder.
        ({"name": "review@v2", "source": {"fileset": "review-skills"}}, "should match pattern"),
        ({"name": "team/review", "source": {"fileset": "review-skills"}}, "should match pattern"),
        ({"name": ".hidden", "source": {"fileset": "review-skills"}}, "should match pattern"),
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


@pytest.mark.parametrize("fileset", ["review-skills", "shared/review-skills"])
def test_a_skill_no_reference_could_name_is_refused(fileset: str) -> None:
    """A workspace's name may hold `+`, which a reference can't: no run could name the Skill, and a FileSet
    the Skill names without a workspace would not be read back."""
    entity_client = AsyncMock()
    skills = "/apis/agents/v2/workspaces/team+qa/skills"

    refused = _test_client(entity_client).post(skills, json={"name": "x", "source": {"fileset": fileset}})

    assert refused.status_code == 422
    assert "can't name workspace 'team+qa'" in refused.text
    entity_client.create.assert_not_awaited()
