# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceMemberRequest, CreateWorkspaceRequest
from nhx.common.auth import Principal
from nhx.common.entities import SYSTEM_WORKSPACE
from nhx.common.service.dependencies import get_entity_client
from nhx.core.files.service import FilesService
from nhx.core.jobs.service import JobsService
from nhx.testing import TEST_ADMIN_EMAIL, create_test_client, unique_email
from nhx.testing.client import ClientContext


def test_job_groups_routes_use_workspace_permissions() -> None:
    workspace = "job-group-registration"
    path = f"/apis/jobs/v2/workspaces/{workspace}/job-groups"
    finance = "job-group-finance"
    admin = Principal(id=TEST_ADMIN_EMAIL, email=TEST_ADMIN_EMAIL).get_headers()
    delegated_admin = Principal(
        id="service:evals", on_behalf_of=TEST_ADMIN_EMAIL, on_behalf_of_email=TEST_ADMIN_EMAIL
    ).get_headers()
    outsider = unique_email("job-group-outsider")
    denied = Principal(id=outsider, email=outsider).get_headers()
    delegated_denied = Principal(id="service:evals", on_behalf_of=outsider, on_behalf_of_email=outsider).get_headers()
    submission = {
        "name": "group-registration",
        "source": "registration",
        "template": {
            "steps": [
                {
                    "name": "run",
                    "executor": {
                        "provider": "cpu",
                        "profile": "default",
                        "container": {"image": "busybox:latest", "command": ["true"]},
                    },
                }
            ]
        },
        "members": [{}],
    }
    jobs_service = JobsService()
    with create_test_client(
        lambda: jobs_service,
        FilesService,
        auth_enabled=True,
        client_type=ClientContext,
        access_log=True,
        dependency_overrides={get_entity_client: jobs_service.dependency_provider.get_entity_client},
    ) as clients:
        workspaces = WorkspacesClient.from_client(clients.client.with_headers(admin))
        workspaces.delete_workspace_member(
            workspace=SYSTEM_WORKSPACE, principal_id="*", query_params={"wait_role_propagation": True}
        )
        workspaces.create_workspace(body=CreateWorkspaceRequest(name=workspace))
        workspaces.create_workspace(body=CreateWorkspaceRequest(name=finance))
        created = clients.test_client.post(path, headers=admin, json=submission)
        assert created.status_code == 201, created.text
        group_id = created.json()["id"]
        listed = clients.test_client.get(path, headers=admin)
        assert listed.status_code == 200, listed.text
        assert [group["id"] for group in listed.json()["data"]] == [group_id]
        updated = clients.test_client.patch(
            f"{path}/{group_id}", headers=delegated_admin, json={"description": "checked"}
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["description"] == "checked"
        assert clients.test_client.post(path, headers=denied, json=submission).status_code == 403
        assert clients.test_client.post(path, headers=delegated_denied, json=submission).status_code == 403

        finance_group = clients.test_client.post(
            f"/apis/jobs/v2/workspaces/{finance}/job-groups", headers=admin, json=submission
        )
        assert finance_group.status_code == 201, finance_group.text
        wildcard_path = "/apis/jobs/v2/workspaces/-/job-groups"
        # Direct callers need the list permission in "system": with the wildcard Viewer revoked they are denied.
        assert clients.test_client.get(wildcard_path, headers=denied).status_code == 403
        workspaces.create_workspace_member(
            workspace=SYSTEM_WORKSPACE,
            body=CreateWorkspaceMemberRequest(principal="*", roles=["Viewer"]),
            query_params={"wait_role_propagation": True},
        )
        empty = clients.test_client.get(wildcard_path, headers=denied)
        assert empty.status_code == 200, empty.text
        assert empty.json()["pagination"]["total_results"] == 0
        for name, role in ((workspace, "Viewer"), (finance, "JobRunner")):
            workspaces.create_workspace_member(
                workspace=name,
                body=CreateWorkspaceMemberRequest(principal=outsider, roles=[role]),
                query_params={"wait_role_propagation": True},
            )
        for headers in (denied, delegated_denied):
            visible = clients.test_client.get(
                wildcard_path, headers=headers, params={"page_size": 1, "sort": "-created_at"}
            )
            assert visible.status_code == 200, visible.text
            assert [group["id"] for group in visible.json()["data"]] == [group_id]
            assert visible.json()["pagination"]["total_results"] == 1
        wildcard_list = clients.test_client.get(wildcard_path, headers=admin)
        assert wildcard_list.status_code == 200, wildcard_list.text
        assert {group["id"] for group in wildcard_list.json()["data"]} == {group_id, finance_group.json()["id"]}

        assert clients.access_log is not None
        entity_path = f"/apis/entities/v2/workspaces/{workspace}/entities/platform_job_group"
        writes = [
            request
            for request in clients.access_log.filter(path_startswith=entity_path)
            if request.method in {"POST", "PUT"}
        ]
        assert [request.method for request in writes] == ["POST", "PUT"]
        assert all(request.principal_id == "service:jobs" for request in writes)
        assert all(request.on_behalf_of == TEST_ADMIN_EMAIL for request in writes)
