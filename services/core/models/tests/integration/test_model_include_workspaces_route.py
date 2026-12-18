# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Generator

import pytest
from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceQueryParams, CreateWorkspaceRequest
from nhx.common.auth import Principal
from nhx.core.models.service import ModelsService
from nhx.testing import (
    TEST_ADMIN_EMAIL,
    ClientContext,
    as_user,
    create_test_client,
    grant_workspace_role,
    short_unique_name,
    unique_email,
)

DEFAULT_WORKSPACE = "default"


def _models_path(workspace: str) -> str:
    return f"/apis/models/v2/workspaces/{workspace}/models"


def _create_workspace(test_clients: ClientContext) -> str:
    workspace = short_unique_name("wks")
    response = test_clients.test_client.post("/apis/entities/v2/workspaces", json={"name": workspace})
    assert response.status_code == 201, response.text
    return workspace


def _create_model(test_clients: ClientContext, workspace: str, name: str, **body: object) -> None:
    response = test_clients.test_client.post(_models_path(workspace), json={"name": name, **body})
    assert response.status_code == 201, response.text


def _create_lora_config(test_clients: ClientContext, workspace: str, model_name: str) -> None:
    body = {
        "name": f"{model_name}-config",
        "model_entity_id": f"{workspace}/{model_name}",
        "engine": "nim",
        "model_spec": {
            "model_type": "llm",
            "lora_enabled": True,
            "model_namespace": "nvidia",
            "model_name": "llama-3-8b",
        },
        "executor_config": {
            "gpu": 1,
            "disk_size": "50Gi",
            "image_name": "nvcr.io/nvidia/nim/llm",
            "image_tag": "latest",
        },
    }
    response = test_clients.test_client.post(f"/apis/models/v2/workspaces/{workspace}/deployment-configs", json=body)
    assert response.status_code == 201, response.text


def _list(test_clients: ClientContext, workspace: str, params: dict[str, str | int]) -> dict:
    response = test_clients.test_client.get(_models_path(workspace), params=params)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.integration
class TestIncludeWorkspaces:
    def test_unique_by_name_lists_each_name_once_with_matching_totals(self, test_clients: ClientContext):
        mine = _create_workspace(test_clients)
        shared = short_unique_name("shared")
        own = short_unique_name("own")
        base = short_unique_name("base")
        _create_model(test_clients, mine, shared)
        _create_model(test_clients, mine, own)
        _create_model(test_clients, DEFAULT_WORKSPACE, shared)
        _create_model(test_clients, DEFAULT_WORKSPACE, base)
        names = {shared, own, base}

        body = _list(
            test_clients,
            mine,
            {
                "include_workspaces": DEFAULT_WORKSPACE,
                "unique_by": "name",
                "filter[name][$in]": ",".join(names),
                "page_size": 2,
            },
        )

        assert body["pagination"]["total_results"] == 3
        assert body["pagination"]["total_pages"] == 2
        rest = _list(
            test_clients,
            mine,
            {
                "include_workspaces": DEFAULT_WORKSPACE,
                "unique_by": "name",
                "filter[name][$in]": ",".join(names),
                "page": 2,
                "page_size": 2,
            },
        )
        listed = {(m["name"], m["workspace"]) for m in body["data"] + rest["data"]}
        assert listed == {(shared, mine), (own, mine), (base, DEFAULT_WORKSPACE)}

    def test_lists_every_workspaces_models_without_unique_by(self, test_clients: ClientContext):
        mine = _create_workspace(test_clients)
        shared = short_unique_name("shared")
        _create_model(test_clients, mine, shared)
        _create_model(test_clients, DEFAULT_WORKSPACE, shared)

        body = _list(test_clients, mine, {"include_workspaces": DEFAULT_WORKSPACE, "filter[name]": shared})

        assert body["pagination"]["total_results"] == 2
        assert {m["workspace"] for m in body["data"]} == {mine, DEFAULT_WORKSPACE}

    def test_unique_by_requires_include_workspaces(self, test_clients: ClientContext):
        response = test_clients.test_client.get(_models_path(DEFAULT_WORKSPACE), params={"unique_by": "name"})

        assert response.status_code == 400, response.text

    def test_bare_provider_name_matches_each_workspaces_own_provider(self, test_clients: ClientContext):
        mine = _create_workspace(test_clients)
        provider = short_unique_name("provider")
        in_mine = short_unique_name("in-mine")
        in_default = short_unique_name("in-default")
        _create_model(test_clients, mine, in_mine, model_providers=[f"{mine}/{provider}"])
        _create_model(test_clients, DEFAULT_WORKSPACE, in_default, model_providers=[f"{DEFAULT_WORKSPACE}/{provider}"])
        _create_model(
            test_clients, DEFAULT_WORKSPACE, short_unique_name("crossed"), model_providers=[f"{mine}/{provider}"]
        )

        body = _list(test_clients, mine, {"include_workspaces": DEFAULT_WORKSPACE, "filter[model_providers]": provider})

        assert sorted(m["name"] for m in body["data"]) == sorted([in_mine, in_default])

    def test_lora_filter_covers_included_workspaces(self, test_clients: ClientContext):
        mine = _create_workspace(test_clients)
        lora = short_unique_name("lora")
        plain = short_unique_name("plain")
        _create_model(test_clients, DEFAULT_WORKSPACE, lora)
        _create_model(test_clients, mine, plain)
        _create_lora_config(test_clients, DEFAULT_WORKSPACE, lora)

        body = _list(
            test_clients,
            mine,
            {
                "include_workspaces": DEFAULT_WORKSPACE,
                "filter[lora_enabled]": "true",
                "filter[name][$in]": f"{lora},{plain}",
            },
        )

        assert [(m["name"], m["workspace"]) for m in body["data"]] == [(lora, DEFAULT_WORKSPACE)]

    @pytest.mark.parametrize(("workspace", "included"), [("-", DEFAULT_WORKSPACE), (DEFAULT_WORKSPACE, "-")])
    def test_rejects_the_all_workspaces_marker(self, test_clients: ClientContext, workspace: str, included: str):
        response = test_clients.test_client.get(_models_path(workspace), params={"include_workspaces": included})

        assert response.status_code == 400, response.text


@pytest.fixture(scope="module")
def auth_clients() -> Generator[ClientContext, None, None]:
    with create_test_client(ModelsService, auth_enabled=True, client_type=ClientContext) as ctx:
        yield ctx


@pytest.mark.integration
def test_inaccessible_included_workspace_is_forbidden(auth_clients: ClientContext):
    user = unique_email("user")
    own = short_unique_name("wks-own")
    other = short_unique_name("wks-other")
    admin = as_user(auth_clients.client, TEST_ADMIN_EMAIL)
    workspaces = WorkspacesClient.from_client(admin)
    for workspace in (own, other):
        workspaces.create_workspace(
            query_params=CreateWorkspaceQueryParams(wait_role_propagation=True),
            body=CreateWorkspaceRequest(name=workspace),
        ).data()
    grant_workspace_role(admin, workspace=own, principal=user, roles=["Editor"])
    headers = Principal(id=user, email=user, groups=[], authz_aliases=[user]).get_headers()

    allowed = auth_clients.test_client.get(_models_path(own), params={"include_workspaces": own}, headers=headers)
    denied = auth_clients.test_client.get(_models_path(own), params={"include_workspaces": other}, headers=headers)

    assert allowed.status_code == 200, allowed.text
    assert denied.status_code == 403, denied.text
    assert other in denied.json()["detail"]


@pytest.mark.integration
def test_included_workspace_without_models_list_is_forbidden(auth_clients: ClientContext):
    user = unique_email("user")
    own = short_unique_name("wks-own")
    other = short_unique_name("wks-other")
    admin = as_user(auth_clients.client, TEST_ADMIN_EMAIL)
    workspaces = WorkspacesClient.from_client(admin)
    for workspace in (own, other):
        workspaces.create_workspace(
            query_params=CreateWorkspaceQueryParams(wait_role_propagation=True),
            body=CreateWorkspaceRequest(name=workspace),
        ).data()
    grant_workspace_role(admin, workspace=own, principal=user, roles=["Viewer"])
    grant_workspace_role(admin, workspace=other, principal=user, roles=["JobRunner"])
    headers = Principal(id=user, email=user, groups=[], authz_aliases=[user]).get_headers()

    denied = auth_clients.test_client.get(_models_path(own), params={"include_workspaces": other}, headers=headers)

    assert denied.status_code == 403, denied.text
    assert other in denied.json()["detail"]
