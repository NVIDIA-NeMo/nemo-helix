# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""OpenShell checks fresh grant facts before workspace setup and again before using it."""

import json

import httpx
import pytest
from nemo_deployments_plugin.backends.openshell.credential_driver.workspace import (
    OwnedWorkspaceError,
    ensure_owned_workspace,
)
from nemo_helix_plugin.secrets.client import AsyncSecretsClient

IDENTITY = "/apis/auth/authenticate"
INSPECT = "/apis/auth/v2/iam/workspace-grant-boundaries/owned"
WORKSPACES = "/apis/entities/v2/workspaces"
ROLE_BINDINGS = "/apis/auth/v2/iam/role-bindings"
CHECK_PERMS = "/apis/auth/v2/authz/has_permissions"
SERVICE = "service:openshell"
DIRECT = {"principal": SERVICE, "token_kind": "workload_access_token"}
PRIVATE = {"workspace": "owned", "only_service_or_platform_admin_grantees": True}
STAMP = "2026-01-01T00:00:00Z"
WORKSPACE = {"id": "id", "name": "owned", "created_at": STAMP, "updated_at": STAMP}
GRANT = {
    "id": "rb-id",
    "name": "rb",
    "principal": SERVICE,
    "workspace": "owned",
    "role": "ServiceSystem",
    "granted_by": SERVICE,
    "granted_at": STAMP,
    "revoked_at": None,
}


async def exercise(requests, replies):
    def handle(request):
        method, path = request.method, request.url.path
        requests.append((method, path))
        queue = replies[(method, path)]
        assert queue, f"unexpected repeat request: {method} {path}"
        status, body = queue.pop(0)
        if path == ROLE_BINDINGS:
            assert json.loads(request.content) == {"workspace": "owned", "principal": SERVICE, "role": "ServiceSystem"}
            assert request.url.params["wait_role_propagation"] == "true"
        elif path == CHECK_PERMS:
            assert json.loads(request.content)["input"] == {
                "principal_id": SERVICE,
                "workspace": "owned",
                "permissions": ["secrets.create", "secrets.access", "secrets.update", "secrets.delete"],
            }
        return httpx.Response(status, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = AsyncSecretsClient(base_url="http://platform.test", http_client=http)
        return await ensure_owned_workspace(client, auth_enabled=True, workspace="owned")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_boundary",
    [
        (200, {**PRIVATE, "only_service_or_platform_admin_grantees": False}),
        (200, {**PRIVATE, "workspace": "other"}),
        (200, {**PRIVATE, "only_service_or_platform_admin_grantees": "true"}),
        (200, {**PRIVATE, "only_service_or_platform_admin_grantees": 1}),
        (200, {"workspace": "owned"}),
        (503, {"detail": "unavailable"}),
    ],
)
async def test_untrusted_first_inspection_stops_before_workspace_access(bad_boundary):
    calls = []
    with pytest.raises(OwnedWorkspaceError):
        await exercise(calls, {("GET", IDENTITY): [(200, DIRECT)], ("GET", INSPECT): [bad_boundary]})
    assert calls == [("GET", IDENTITY), ("GET", INSPECT)]


@pytest.mark.asyncio
@pytest.mark.parametrize("created", [False, True])
@pytest.mark.parametrize(("second", "allowed"), [(True, True), (False, True), (True, False)])
async def test_inspection_is_repeated_after_setup_and_permissions_are_still_required(created, second, allowed):
    calls = []
    replies = {
        ("GET", IDENTITY): [(200, DIRECT)],
        ("GET", INSPECT): [(200, PRIVATE), (200, {**PRIVATE, "only_service_or_platform_admin_grantees": second})],
        ("GET", WORKSPACES + "/owned"): [(404, {}) if created else (200, WORKSPACE)],
        ("POST", WORKSPACES): [(201, WORKSPACE)],
        ("POST", ROLE_BINDINGS): [(201, GRANT)],
        ("POST", CHECK_PERMS): [(200, {"result": {"allowed": allowed}})],
    }
    if second and allowed:
        assert await exercise(calls, replies) == "owned"
    else:
        with pytest.raises(OwnedWorkspaceError):
            await exercise(calls, replies)
    expected = [("GET", IDENTITY), ("GET", INSPECT), ("GET", WORKSPACES + "/owned")]
    if created:
        expected += [("POST", WORKSPACES), ("POST", ROLE_BINDINGS)]
    expected.append(("GET", INSPECT))
    if second:
        expected.append(("POST", CHECK_PERMS))
    assert calls == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claim",
    [{"token_kind": "access_key"}, {"principal": "human"}, {"email": "user@example.com"}, {"on_behalf_of": "user"}],
)
async def test_direct_service_identity_required_before_inspection(claim):
    calls = []
    with pytest.raises(OwnedWorkspaceError, match="direct internal service workload"):
        await exercise(calls, {("GET", IDENTITY): [(200, {**DIRECT, **claim})]})
    assert calls == [("GET", IDENTITY)]
