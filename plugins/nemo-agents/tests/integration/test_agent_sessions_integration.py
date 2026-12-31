# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Listing an agent's sessions through the real agents service and entity store."""

from typing import Any, cast

import pytest
from nemo_agents_plugin.service import AgentsService
from nemo_helix_plugin.agents.client import AgentsClient
from nemo_helix_plugin.agents.types import CreateSessionRequest, ListSessionsQueryParams
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.entities.client import EntitiesClient
from nemo_helix_plugin.entities.types import EntityCreateInput, EntityUpdate
from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceQueryParams, CreateWorkspaceRequest
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import (
    TEST_ADMIN_EMAIL,
    ClientContext,
    as_user,
    create_test_client,
    grant_workspace_role,
    short_unique_name,
    unique_email,
)

pytestmark = pytest.mark.integration


class _TestAgentsService(NemoServiceAdapter):
    def __init__(self) -> None:
        super().__init__(AgentsService())


def test_agent_filter_finds_sessions_stored_without_an_agent() -> None:
    with create_test_client(_TestAgentsService, auth_enabled=True, client_type=ClientContext) as ctx:
        workspace = short_unique_name("agent-sessions")
        admin = as_user(ctx.client, TEST_ADMIN_EMAIL)
        WorkspacesClient.from_client(admin).create_workspace(
            query_params=CreateWorkspaceQueryParams(wait_role_propagation=True),
            body=CreateWorkspaceRequest(name=workspace),
        ).data()
        user_email = unique_email("agent-sessions")
        grant_workspace_role(admin, workspace=workspace, principal=user_email, roles=["Editor"])
        user = as_user(ctx.client, user_email)

        admin_entities = EntitiesClient.from_client(admin)

        def deploy(name: str, agent: str) -> str:
            body = EntityCreateInput(name=name, data={"agent": agent})
            return (
                admin_entities.create_entity(workspace=workspace, entity_type="agent_deployment", body=body).data().id
            )

        def start_session(client: NemoClient, name: str, deployment_id: str) -> None:
            AgentsClient.from_client(client).create_session(
                workspace=workspace, body=CreateSessionRequest(name=name, deployment_id=deployment_id)
            ).data()

        def rewrite_session(name: str, data: dict[str, Any]) -> None:
            admin_entities.update_entity_by_name(
                workspace=workspace, entity_type="agent_session", name=name, body=EntityUpdate(data=data)
            ).data()

        def list_names(client: NemoClient, **filters: str) -> set[str]:
            query_params = cast(ListSessionsQueryParams, {f"filter[{key}]": value for key, value in filters.items()})
            sessions = AgentsClient.from_client(client).list_sessions(workspace=workspace, query_params=query_params)
            return {session.name for session in sessions.page().items}

        calc, other, removed = deploy("calc-dep", "calc"), deploy("other-dep", "other"), deploy("removed-dep", "calc")
        start_session(user, "current", calc)
        start_session(user, "missing-agent", calc)
        start_session(user, "empty-agent", calc)
        start_session(user, "other-agent", other)
        start_session(user, "removed-deployment", removed)
        start_session(admin, "someone-elses", calc)
        rewrite_session("missing-agent", {"deployment_id": calc, "status": "active"})
        rewrite_session("empty-agent", {"deployment_id": calc, "status": "expired", "agent": ""})
        rewrite_session("other-agent", {"deployment_id": other, "status": "active"})
        rewrite_session("someone-elses", {"deployment_id": calc, "status": "active"})
        admin_entities.delete_entity_by_name(
            workspace=workspace, entity_type="agent_deployment", name="removed-dep"
        ).data()

        assert list_names(user, agent="calc") == {"current", "missing-agent", "empty-agent", "removed-deployment"}
        assert list_names(user, agent="calc", status="expired") == {"empty-agent"}
        assert list_names(user, agent="other") == {"other-agent"}
        assert list_names(user, agent="nobody") == set()
        assert list_names(admin, agent="calc") == {"someone-elses"}
