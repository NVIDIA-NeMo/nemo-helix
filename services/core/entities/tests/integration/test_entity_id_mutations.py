# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""ID routing never falls back to a name, another type or another workspace."""

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from nhx.common.auth import get_auth_client
from nhx.common.auth.client import AuthClient
from nhx.common.auth.models import Principal
from nhx.common.auth.token_claims import TokenClaims
from nhx.common.auth.token_resolver import ResolvedBearerToken
from nhx.common.config import AuthConfig
from nhx.core.entities.api.server import app
from nhx.core.entities.api.v2.entities.endpoints import _update_entity_target
from nhx.core.entities.api.v2.entities.schemas import EntityUpdate

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
def builder_auth(monkeypatch: pytest.MonkeyPatch) -> AuthClient:
    monkeypatch.setattr(AuthClient, "check_permissions", AsyncMock(return_value=False))
    return AuthClient(
        principal=Principal(id="system:serviceaccount:test:jobs", on_behalf_of="creator"),
        config=AuthConfig(enabled=True),
        resolved_bearer_token=ResolvedBearerToken(
            token_kind="workload_access_token",
            claims=TokenClaims(
                subject="creator",
                email=None,
                groups=[],
                scopes=["platform:write"],
                raw_claims={
                    "nhx_workload_job": "build-own",
                    "nhx_workload_job_uid": "own-id",
                    "nhx_workload_workspace": "default",
                },
            ),
        ),
    )


@pytest.mark.parametrize("concurrent_update", [False, True])
@pytest.mark.parametrize("version", ["omitted", "snapshot", "future"])
async def test_workload_progress_update_is_bound_to_its_snapshot(
    client: AsyncClient, ctx, repos, concurrent_update: bool, version: str, builder_auth: AuthClient
) -> None:
    for project in ("original-project", "new-project"):
        response = await client.post(
            "/apis/entities/v2/workspaces/default/entities/project", json={"name": project, "data": {}}
        )
        assert response.status_code == 201, response.text
    original_data = {"job": "build-own", "job_id": "own-id", "revision_digest": "original", "status": "pending"}
    response = await client.post(
        "/apis/entities/v2/workspaces/default/entities/task_image_build",
        json={"name": "build", "project": "original-project", "data": original_data},
    )
    assert response.status_code == 201, response.text
    repository = repos["entity"]
    target = await repository.get_entity_by_id(entity_id=response.json()["id"])
    assert target is not None

    latest = target
    if concurrent_update:
        latest = await repository.update_entity(
            entity_id=target.id,
            data={"job": "build-other", "revision_digest": "new-revision", "status": "cancelled"},
            project="new-project",
        )

    auth_client = builder_auth
    expected_version = {"omitted": None, "snapshot": target.db_version, "future": target.db_version + 1}[version]
    update = EntityUpdate(data={"status": "running"}, expected_db_version=expected_version)
    if concurrent_update or version == "future":
        with pytest.raises(HTTPException) as caught:
            await _update_entity_target(target, update, repository, repos["workspace"], auth_client)
        assert caught.value.status_code == 409
        stored = await repository.get_entity_by_id(entity_id=target.id)
        assert stored is not None
        assert (stored.data, stored.project, stored.db_version) == (latest.data, latest.project, latest.db_version)
    else:
        stored = await _update_entity_target(target, update, repository, repos["workspace"], auth_client)
        assert stored.data == {**original_data, "status": "running"}
        assert stored.project == "original-project"
        assert stored.db_version == target.db_version + 1


async def test_mixed_progress_and_project_change_is_rejected_atomically(client: AsyncClient, ctx, repos, builder_auth):
    for project in ("original-project", "new-project"):
        response = await client.post(
            "/apis/entities/v2/workspaces/default/entities/project", json={"name": project, "data": {}}
        )
        assert response.status_code == 201, response.text
    data = {"job": "build-own", "job_id": "own-id", "status": "pending"}
    response = await client.post(
        "/apis/entities/v2/workspaces/default/entities/task_image_build",
        json={"name": "build", "project": "original-project", "data": data},
    )
    assert response.status_code == 201, response.text
    repository = repos["entity"]
    target = await repository.get_entity_by_id(entity_id=response.json()["id"])
    assert target is not None

    with pytest.raises(HTTPException) as caught:
        await _update_entity_target(
            target,
            EntityUpdate(data={**data, "status": "running"}, project="new-project"),
            repository,
            repos["workspace"],
            builder_auth,
        )

    assert caught.value.status_code == 403
    stored = await repository.get_entity_by_id(entity_id=target.id)
    assert stored is not None
    assert (stored.data, stored.project, stored.db_version) == (target.data, target.project, target.db_version)


@pytest.mark.parametrize("ordinary_read", [False, True])
@pytest.mark.parametrize("owner", ["own", "pending", "replacement", "other", "missing-claim"])
async def test_build_reads_enforce_job_binding_before_returning_data(
    client: AsyncClient, ctx, repos, builder_auth: AuthClient, monkeypatch, ordinary_read, owner
):
    data = {
        "job": "other-build" if owner == "other" else "build-own",
        "job_id": None if owner == "pending" else "own-id" if owner == "own" else "other-id",
        "images": [{"image_ref": "private-registry/image@sha256:private"}],
        "error": "private build error",
    }
    response = await client.post(
        "/apis/entities/v2/workspaces/default/entities/task_image_build", json={"name": "build", "data": data}
    )
    assert response.status_code == 201, response.text
    entity_id = response.json()["id"]
    if owner == "missing-claim":
        assert builder_auth.resolved_bearer_token is not None
        builder_auth.resolved_bearer_token.claims.raw_claims.pop("nhx_workload_job_uid")
    permission_check = AsyncMock(return_value=ordinary_read)
    monkeypatch.setattr(AuthClient, "check_permissions", permission_check)
    monkeypatch.setitem(app.dependency_overrides, get_auth_client, lambda: builder_auth)

    response = await client.get("/apis/entities/v2/workspaces/default/entities/task_image_build/build")

    permission_check.assert_awaited_once_with("default", actor=["entities.read"], subject=[])
    if ordinary_read or owner == "own":
        assert response.status_code == 200, response.text
        assert response.json()["data"] == data
    else:
        assert response.status_code == (409 if owner == "pending" else 403), response.text
        assert "private" not in response.text
        assert "data" not in response.json()
        if owner == "pending":
            assert response.json()["detail"]["code"] == "task_image_build_binding_pending"
            assert response.headers["Retry-After"] == "1"
            await repos["entity"].update_entity(entity_id=entity_id, data={**data, "job_id": "own-id"})
            ready = await client.get("/apis/entities/v2/workspaces/default/entities/task_image_build/build")
            assert ready.status_code == 200, ready.text
            assert ready.json()["data"]["job_id"] == "own-id"


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
@pytest.mark.parametrize("scope", ["missing-id", "wrong-type", "wrong-workspace", "wrong-parent"])
async def test_id_mutation_does_not_retarget(client: AsyncClient, repos, ctx, method: str, scope: str) -> None:
    await repos["workspace"].create_workspace(name="other")
    created = (
        await client.post(
            "/apis/entities/v2/workspaces/default/entities/widget",
            json={"name": "missing-object", "data": {"colour": "red"}},
        )
    ).json()
    target_id = "missing-object" if scope == "missing-id" else created["id"]
    workspace = "other" if scope == "wrong-workspace" else "default"
    entity_type = "other_type" if scope == "wrong-type" else "widget"
    response = await client.request(
        method,
        f"/apis/entities/v2/workspaces/{workspace}/entities/{entity_type}/by-id/{target_id}",
        json={"data": {"colour": "blue"}} if method == "PUT" else None,
        params={"parent": "different-parent"} if scope == "wrong-parent" else None,
    )
    assert response.status_code == 404, response.text
    survivor = (await client.get(f"/apis/entities/v2/entities/{created['id']}")).json()
    assert survivor["data"] == {"colour": "red"}


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_id_mutation_enforces_version(client: AsyncClient, ctx, method: str) -> None:
    created = (
        await client.post(
            "/apis/entities/v2/workspaces/default/entities/widget",
            json={"name": "versioned", "data": {"colour": "red"}},
        )
    ).json()
    url = f"/apis/entities/v2/workspaces/default/entities/widget/by-id/{created['id']}"
    response = await client.request(
        method,
        url,
        json={"data": {"colour": "blue"}, "expected_db_version": created["db_version"] + 1}
        if method == "PUT"
        else None,
        params={"expected_db_version": created["db_version"] + 1} if method == "DELETE" else None,
    )
    assert response.status_code == 409, response.text
    survivor = (await client.get(f"/apis/entities/v2/entities/{created['id']}")).json()
    assert survivor["data"] == {"colour": "red"}
