# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Publication reads protected identity through the real auth-enabled Entity Store."""

from nhx.common.auth import Principal
from nhx.common.service.dependencies import get_entity_client
from nhx.core.files.service import FilesService
from nhx.core.jobs.service import JobsService
from nhx.testing import TEST_ADMIN_EMAIL, create_test_client
from nhx.testing.client import ClientContext


def test_delegated_member_publication_preserves_redacted_submitter():
    service = JobsService()
    admin = Principal(id=TEST_ADMIN_EMAIL, email=TEST_ADMIN_EMAIL).get_headers()
    delegated = Principal(
        id="service:jobs", on_behalf_of=TEST_ADMIN_EMAIL, on_behalf_of_email=TEST_ADMIN_EMAIL
    ).get_headers()
    controller = Principal(id="service:jobs").get_headers()
    template = {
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
    }
    with create_test_client(
        lambda: service,
        FilesService,
        auth_enabled=True,
        client_type=ClientContext,
        dependency_overrides={get_entity_client: service.dependency_provider.get_entity_client},
    ) as clients:
        client = clients.test_client
        groups = "/apis/jobs/v2/workspaces/default/job-groups"
        created = client.post(
            groups, headers=admin, json={"name": "publication", "source": "test", "template": template, "members": [{}]}
        )
        assert created.status_code == 201, created.text
        member = client.put(
            f"{groups}/{created.json()['id']}/members/0/job",
            headers=delegated,
            json={
                "job": {"source": "test", "spec": {}, "platform_spec": template},
                "submitter": {"principal_id": TEST_ADMIN_EMAIL},
            },
        )
        assert member.status_code == 200, member.text
        job_id = member.json()["id"]
        entity_url = f"/apis/entities/v2/entities/{job_id}"
        hidden = client.get(entity_url, headers=delegated)
        assert hidden.status_code == 200, hidden.text
        assert hidden.json()["data"].get("_auth_context") is None
        visible = client.get(entity_url, headers=controller)
        assert visible.status_code == 200, visible.text
        assert visible.json()["data"]["_auth_context"]["principal_id"] == TEST_ADMIN_EMAIL
        job_path = f"/apis/jobs/v2/workspaces/default/jobs/{job_id}"
        prepared = client.put(f"{job_path}/attempts/reserved", headers=delegated)
        assert prepared.status_code == 200, prepared.text
        published = client.post(f"{job_path}/attempts/{prepared.json()['id']}/publish", headers=delegated)
        assert published.status_code == 200, published.text
        visible = client.get(entity_url, headers=controller)
        assert visible.json()["data"]["_auth_context"]["principal_id"] == TEST_ADMIN_EMAIL
        assert client.patch(job_path, headers=admin, json={"description": "changed"}).status_code == 409
        assert client.post(f"{job_path}/cancel", headers=admin).status_code == 403
        assert client.post(f"{job_path}/cancel", headers=controller).status_code == 200
