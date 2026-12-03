# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""ID routing never falls back to a name, another type or another workspace."""

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from nhx.common.auth.client import AuthClient
from nhx.common.auth.models import Principal
from nhx.common.auth.token_claims import TokenClaims
from nhx.common.auth.token_resolver import ResolvedBearerToken
from nhx.common.config import AuthConfig
from nhx.core.entities.api.v2.entities.endpoints import _update_entity_target
from nhx.core.entities.api.v2.entities.schemas import EntityUpdate

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("concurrent_update", [False, True])
@pytest.mark.parametrize("version", ["omitted", "snapshot", "future"])
async def test_workload_progress_update_is_bound_to_its_snapshot(
    client: AsyncClient, ctx, repos, concurrent_update: bool, version: str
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

    auth_client = AuthClient(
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
