# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""AuthClient keeps actor and represented-user permissions apart when it queries the shipped WASM."""

import json
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from nhx.common.auth.client import AuthClient
from nhx.common.auth.models import Principal
from nhx.common.config import AuthConfig
from nhx.core.auth.app.embedded_pdp import OPAPolicy
from nhx.core.entities.api.v2.entity_access import (
    get_control_entity_list_workspaces,
    require_control_entity_access,
    require_entity_read_access,
)
from nhx.core.entities.app.repository import WorkspaceRepositoryInterface


@pytest.fixture
def pdp_calls() -> list[dict[str, Any]]:
    return []


@pytest_asyncio.fixture
async def pdp_client(policy: OPAPolicy, pdp_calls: list[dict[str, Any]]) -> AsyncIterator[httpx.AsyncClient]:
    def evaluate(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)["input"]
        pdp_calls.append(body)
        entrypoint = 0 if request.url.path.endswith("/allow") else 1
        result = policy.evaluate(body, entrypoint=entrypoint)
        return httpx.Response(200, json={"result": result[0]["result"]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(evaluate)) as client:
        yield client


def auth_client(pdp_client: httpx.AsyncClient, actor: str, subject: str | None = "viewer") -> AuthClient:
    return AuthClient(
        principal=Principal(id=actor, on_behalf_of=subject),
        config=AuthConfig(enabled=True, policy_decision_point_base_url="http://pdp"),
        http_client=pdp_client,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("actor", "subject", "expected"),
    [
        ("service:storage", "administrator", True),
        ("service:storage", "viewer", False),
        ("service:viewer", "administrator", False),
        ("service:viewer", "viewer", False),
    ],
)
async def test_real_query_actor_storage_and_subject_iam_are_independent(
    pdp_client: httpx.AsyncClient, actor: str, subject: str, expected: bool
) -> None:
    client = auth_client(pdp_client, actor, subject)
    assert await client.check_permissions("private", actor=["entities.read"], subject=["iam.read"]) is expected
    if expected:
        await require_entity_read_access(client, "private", "role_binding")
    else:
        with pytest.raises(HTTPException, match="403"):
            await require_entity_read_access(client, "private", "role_binding")


@pytest.mark.asyncio
async def test_real_legacy_query_and_control_guard_cannot_use_actor_admin(pdp_client: httpx.AsyncClient) -> None:
    client = auth_client(pdp_client, "service:platform-admin")
    assert await client.has_permissions("private", ["iam.create"]) is False
    with pytest.raises(HTTPException) as caught:
        await require_control_entity_access(client, "private", "role_binding", "create")
    assert caught.value.status_code == 403
    assert await client.check_permissions("private", subject=["iam.create"]) is False
    assert await client.check_permissions("private", actor=[], subject=["iam.create"]) is False
    assert await client.check_permissions("private", subject=["workspaces.read"]) is True
    assert await client.check_permissions("private", actor=[], subject=["workspaces.read"]) is True


@pytest.mark.asyncio
async def test_internal_storage_read_does_not_require_user_storage_grants(pdp_client: httpx.AsyncClient) -> None:
    client = auth_client(pdp_client, "service:storage")
    await require_entity_read_access(client, "private", "operational_record")
    allowed = await client.authorize_request("GET", "/apis/entities/v2/workspaces/private/entities/operational_record")
    assert allowed.allowed is True
    assert await client.check_permissions("private", subject=["entities.read"]) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("subject", [None, "", " "])
@pytest.mark.parametrize("enabled", [False, True])
async def test_selected_empty_subject_requires_identity_before_grant_bypass(
    pdp_client: httpx.AsyncClient, pdp_calls: list[dict[str, Any]], subject: str | None, enabled: bool
) -> None:
    client = auth_client(pdp_client, "service:intake", subject)
    client.config.enabled = enabled
    with pytest.raises(ValueError, match="on-behalf-of"):
        await client.check_permissions("private", subject=[])
    with pytest.raises(ValueError, match="on-behalf-of"):
        await client.check_permissions("private", actor=["iam.create"], subject=[])
    assert pdp_calls == []


@pytest.mark.asyncio
async def test_empty_subject_and_direct_actor_queries(pdp_client: httpx.AsyncClient) -> None:
    client = auth_client(pdp_client, "service:storage")
    assert await client.check_permissions("private", subject=[]) is True
    with pytest.raises(ValueError, match="At least one"):
        await client.check_permissions("private")
    direct = auth_client(pdp_client, "service:storage", None)
    assert await direct.check_permissions("private", actor=["entities.read"]) is True
    assert await direct.has_permissions("private", ["entities.read"]) is True


@pytest.mark.asyncio
async def test_actor_claims_do_not_leak_into_subject_grants(
    pdp_client: httpx.AsyncClient, policy: OPAPolicy, policy_data: dict[str, Any], pdp_calls: list[dict[str, Any]]
) -> None:
    policy_data["authz"]["principals"]["actor-admin-group"] = {"workspaces": {"private": ["Admin"]}}
    policy.set_data(policy_data)
    client = auth_client(pdp_client, "service:viewer")
    client.principal.groups = ["actor-admin-group"]
    client.principal.on_behalf_of_groups = ["subject-viewers"]
    client.principal.on_behalf_of_email = "viewer@example.com"
    assert await client.check_permissions("private", actor=["iam.create"]) is True
    assert await client.check_permissions("private", subject=["iam.create"]) is False
    assert pdp_calls[-1]["actor_groups"] == ["actor-admin-group"]
    assert pdp_calls[-1]["principal_groups"] == ["subject-viewers"]


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", ["true", "false", 1, None])
async def test_malformed_pdp_allow_values_fail_closed(allowed: str | int | None) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": {"allowed": allowed}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        client = auth_client(transport, "service:intake")
        assert await client.check_permissions("private", subject=["iam.create"]) is False
        assert (await client.authorize_request("POST", "/apis/entities/v2/workspaces/private/members")).allowed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 503])
async def test_pdp_failure_never_retries_with_actor_authority(status: int) -> None:
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        client = auth_client(transport, "service:platform-admin")
        with pytest.raises(HTTPException) as caught:
            await client.check_permissions("private", subject=["iam.create"])
        assert caught.value.status_code == 503
        assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", ["service:intake", "service:platform-admin"])
@pytest.mark.parametrize("entity_type", ["role_binding", "access_key"])
@pytest.mark.parametrize("subject_role", ["Admin", "Viewer"])
async def test_control_list_uses_subject_iam_in_real_workspaces(
    policy: OPAPolicy,
    policy_data: dict[str, Any],
    pdp_client: httpx.AsyncClient,
    pdp_calls: list[dict[str, Any]],
    actor: str,
    entity_type: str,
    subject_role: str,
) -> None:
    policy_data["authz"]["principals"]["system-user"] = {
        "workspaces": {"system": [subject_role], "private": ["Viewer"]}
    }
    policy.set_data(policy_data)
    client = auth_client(pdp_client, actor, "system-user")
    allowed = await get_control_entity_list_workspaces(
        client, AsyncMock(spec=WorkspaceRepositoryInterface), entity_type, {"system", "private"}
    )
    assert allowed == ({"system"} if subject_role == "Admin" else set())
    assert len(pdp_calls) == 1
    assert set(pdp_calls[0]["workspaces"]) == {"system", "private"}
    assert pdp_calls[0]["subject_permissions"] == ["iam.list"]
    assert "actor_permissions" not in pdp_calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("delegated", [False, True])
async def test_workspace_batch_matches_scalar_permission_decisions(
    policy: OPAPolicy,
    policy_data: dict[str, Any],
    pdp_client: httpx.AsyncClient,
    pdp_calls: list[dict[str, Any]],
    delegated: bool,
) -> None:
    policy_data["authz"]["principals"]["system-user"] = {"workspaces": {"system": ["Admin"], "private": ["Viewer"]}}
    policy.set_data(policy_data)
    client = auth_client(
        pdp_client, "service:platform-admin" if delegated else "system-user", "system-user" if delegated else None
    )
    candidates = {"system", "private", "no-binding"}
    requirements = {"subject": ["iam.list"]} if delegated else {"actor": ["iam.list"]}
    scalar = {workspace for workspace in candidates if await client.check_permissions(workspace, **requirements)}
    pdp_calls.clear()
    assert await client.filter_workspaces(candidates, **requirements) == scalar == {"system"}
    assert len(pdp_calls) == 1


@pytest.mark.asyncio
async def test_large_workspace_batch_uses_one_pdp_request_with_current_wasm(
    pdp_client: httpx.AsyncClient,
    pdp_calls: list[dict[str, Any]],
) -> None:
    client = auth_client(pdp_client, "service:intake", "viewer")
    candidates = {f"workspace-{i}" for i in range(1000)} | {"private"}
    assert await client.filter_workspaces(candidates, subject=["models.read"]) == {"private"}
    assert len(pdp_calls) == 1


@pytest.mark.asyncio
async def test_workspace_batch_preserves_service_workspace_overrides(
    policy: OPAPolicy,
    policy_data: dict[str, Any],
    pdp_client: httpx.AsyncClient,
    pdp_calls: list[dict[str, Any]],
) -> None:
    policy_data["authz"]["principals"]["service:limited"] = {"workspaces": {"private": ["Viewer"]}}
    policy.set_data(policy_data)
    client = auth_client(pdp_client, "service:limited", None)
    assert await client.filter_workspaces({"private", "no-binding"}, actor=["iam.list"]) == {"no-binding"}
    assert len(pdp_calls) == 1
