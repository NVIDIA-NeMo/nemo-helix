# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Skill CRUD through the real Agents service and entity store."""

import pytest
from nemo_agents_plugin.service import AgentsService
from nemo_helix_plugin.agents.client import AgentsClient
from nemo_helix_plugin.agents.types import CreateSkillRequest, FilesetSkillSource
from nemo_helix_plugin.client.errors import ConflictError, NotFoundError
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import ClientContext, create_test_client

pytestmark = pytest.mark.integration


class _TestAgentsService(NemoServiceAdapter):
    def __init__(self) -> None:
        super().__init__(AgentsService())


def test_a_skill_is_stored_read_listed_and_deleted() -> None:
    with create_test_client(_TestAgentsService, client_type=ClientContext, workspace="default") as ctx:
        agents = AgentsClient.from_client(ctx.client)
        review = CreateSkillRequest(
            name="code-review",
            description="Reviews a diff for correctness.",
            source=FilesetSkillSource(fileset="review-skills", path="code-review"),
        )

        created = agents.create_skill(workspace="default", body=review).data()

        # Stored with its FileSet qualified, and with nothing but the pointer.
        assert created.source == FilesetSkillSource(fileset="default/review-skills", path="code-review")
        assert agents.get_skill(workspace="default", name="code-review").data().source == created.source
        agents.create_skill(
            workspace="default",
            body=CreateSkillRequest(name="triage", source=FilesetSkillSource(fileset="shared/triage")),
        )
        assert {skill.name for skill in agents.list_skills(workspace="default").page().items} == {
            "code-review",
            "triage",
        }
        with pytest.raises(ConflictError):
            agents.create_skill(workspace="default", body=review)

        agents.delete_skill(workspace="default", name="code-review")

        with pytest.raises(NotFoundError):
            agents.get_skill(workspace="default", name="code-review")
        assert [skill.name for skill in agents.list_skills(workspace="default").page().items] == ["triage"]
