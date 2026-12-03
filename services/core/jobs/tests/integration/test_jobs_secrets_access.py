# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for job creation with secret references and user-scoped client.

Validates that when creating a job that references platform secrets:
- If the user has access to the secret (same workspace or other workspace they can access),
  job creation succeeds.
- If the user does not have access to the secret (e.g. secret in another workspace they
  are not a member of), job creation fails with a clear error.

The jobs API uses the request-scoped (user) client for secret validation so that only
secrets the user can access are allowed in the job spec.
"""

from typing import Generator

import pytest
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import PermissionDeniedError, UnprocessableEntityError
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest
from nemo_helix_plugin.secrets.client import SecretsClient
from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest
from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceRequest
from nhx.core.files.service import FilesService
from nhx.core.jobs.service import JobsService
from nhx.core.secrets.service import SecretsService
from nhx.testing import (
    TEST_ADMIN_EMAIL,
    as_user,
    create_test_client,
    grant_workspace_role,
    short_unique_name,
    unique_email,
)
from pydantic import SecretStr

# client is module-scoped (expensive to boot, auth_enabled=True): keep this file's tests on
# one xdist worker so they share it instead of each worker re-provisioning it from scratch.
pytestmark = pytest.mark.xdist_group("jobs_secrets_access")


@pytest.fixture(scope="module")
def client() -> Generator[NemoClient, None, None]:
    """Typed client with JobsService, FilesService, and SecretsService (auth enabled)."""
    with create_test_client(
        JobsService,
        FilesService,
        SecretsService,
        auth_enabled=True,
        client_type=NemoClient,
    ) as client:
        yield client


def _platform_spec_with_secret(secret_ref: str, env_var_name: str = "MY_SECRET") -> dict:
    """Build platform_spec with one step that references a secret."""
    return {
        "steps": [
            {
                "name": "step-with-secret",
                "executor": {
                    "provider": "cpu",
                    "profile": "default",
                    "container": {
                        "image": "busybox:latest",
                        "entrypoint": ["entrypoint"],
                        "command": ["command"],
                    },
                },
                "environment": [
                    {"name": env_var_name, "from_secret": {"name": secret_ref}},
                ],
            },
        ],
    }


@pytest.mark.integration
class TestJobCreationWithSecretsAccess:
    """Job creation with secret references: allowed when user has access, denied when not."""

    def test_create_job_with_secret_user_has_access_succeeds(self, client: NemoClient):
        """When the user has access to the secret, job creation succeeds."""
        workspace = "default"
        secret_name = short_unique_name("job-secret")
        job_name = short_unique_name("job-with-secret")
        user_email = unique_email("editor")

        admin_client = as_user(client, TEST_ADMIN_EMAIL)
        SecretsClient.from_client(admin_client).create_secret(
            body=HelixSecretCreateRequest(name=secret_name, value=SecretStr("secret-value-for-job")),
            workspace=workspace,
        )
        grant_workspace_role(
            admin_client,
            workspace=workspace,
            principal=user_email,
            roles=["Editor"],
        )

        user_client = as_user(client, user_email)
        job = (
            JobsClient.from_client(user_client)
            .create_job(
                workspace=workspace,
                body=CreateHelixJobRequest(
                    name=job_name,
                    source="integration-test",
                    spec={},
                    platform_spec=_platform_spec_with_secret(secret_name),
                ),
            )
            .data()
        )

        assert job.id is not None
        assert job.name == job_name
        assert job.workspace == workspace

    def test_create_job_with_secret_user_lacks_access_fails(self, client: NemoClient):
        """When the user does not have access to the secret (other workspace), job creation fails."""
        workspace_own = short_unique_name("user-ws")
        workspace_other = short_unique_name("other-ws")
        secret_name = short_unique_name("other-secret")
        job_name = short_unique_name("job-denied-secret")
        user_email = unique_email("user")

        admin_client = as_user(client, TEST_ADMIN_EMAIL)
        workspaces = WorkspacesClient.from_client(admin_client)
        workspaces.create_workspace(body=CreateWorkspaceRequest(name=workspace_own)).data()
        workspaces.create_workspace(body=CreateWorkspaceRequest(name=workspace_other)).data()
        grant_workspace_role(
            admin_client,
            workspace=workspace_own,
            principal=user_email,
            roles=["Editor"],
        )
        # Secret only in workspace_other; user is not a member of workspace_other
        SecretsClient.from_client(admin_client).create_secret(
            body=HelixSecretCreateRequest(name=secret_name, value=SecretStr("secret-in-other-ws")),
            workspace=workspace_other,
        )

        user_client = as_user(client, user_email)
        # Reference secret in workspace user cannot access (workspace_other/secret_name)
        secret_ref = f"{workspace_other}/{secret_name}"

        with pytest.raises(Exception) as exc_info:
            JobsClient.from_client(user_client).create_job(
                workspace=workspace_own,
                body=CreateHelixJobRequest(
                    name=job_name,
                    source="integration-test",
                    spec={},
                    platform_spec=_platform_spec_with_secret(secret_ref),
                ),
            )

        msg = str(exc_info.value).lower()
        assert "secret" in msg and ("not found" in msg or "access" in msg or "403" in msg)

    def test_create_job_with_secret_user_may_only_reference_fails(self, client: NemoClient):
        """A Viewer of the secret's workspace can see and reference the secret, but not take its value into a job."""
        workspace_own = short_unique_name("user-ws")
        workspace_shared = short_unique_name("shared-ws")
        secret_name = short_unique_name("shared-secret")
        user_email = unique_email("user")

        admin_client = as_user(client, TEST_ADMIN_EMAIL)
        workspaces = WorkspacesClient.from_client(admin_client)
        workspaces.create_workspace(body=CreateWorkspaceRequest(name=workspace_own)).data()
        workspaces.create_workspace(body=CreateWorkspaceRequest(name=workspace_shared)).data()
        grant_workspace_role(admin_client, workspace=workspace_own, principal=user_email, roles=["Editor"])
        grant_workspace_role(admin_client, workspace=workspace_shared, principal=user_email, roles=["Viewer"])
        SecretsClient.from_client(admin_client).create_secret(
            body=HelixSecretCreateRequest(name=secret_name, value=SecretStr("shared-value")),
            workspace=workspace_shared,
        )

        user_client = as_user(client, user_email)
        # The Viewer role still reads the secret's metadata.
        visible = SecretsClient.from_client(user_client).get_secret(name=secret_name, workspace=workspace_shared)
        assert visible.data().name == secret_name

        with pytest.raises(PermissionDeniedError) as exc_info:
            JobsClient.from_client(user_client).create_job(
                workspace=workspace_own,
                body=CreateHelixJobRequest(
                    name=short_unique_name("job-reference-only"),
                    source="integration-test",
                    spec={},
                    platform_spec=_platform_spec_with_secret(f"{workspace_shared}/{secret_name}"),
                ),
            )

        assert "secrets.value.read" in str(exc_info.value)
        assert workspace_shared in str(exc_info.value)

    @pytest.mark.parametrize("secret_ref", ["a/b/c", "shared/"])
    def test_create_job_with_malformed_secret_reference_is_a_validation_error(
        self, client: NemoClient, secret_ref: str
    ):
        """A secret reference that cannot be parsed is rejected as invalid input, not as a server error."""
        workspace = short_unique_name("user-ws")
        admin_client = as_user(client, TEST_ADMIN_EMAIL)
        WorkspacesClient.from_client(admin_client).create_workspace(body=CreateWorkspaceRequest(name=workspace)).data()

        with pytest.raises(UnprocessableEntityError) as exc_info:
            JobsClient.from_client(admin_client).create_job(
                workspace=workspace,
                body=CreateHelixJobRequest(
                    name=short_unique_name("job-bad-secret-ref"),
                    source="integration-test",
                    spec={},
                    platform_spec=_platform_spec_with_secret(secret_ref),
                ),
            )

        assert "invalid entity reference" in str(exc_info.value)

    def test_contributor_runs_jobs_but_cannot_pass_secret_value(self, client: NemoClient):
        """A Contributor can create jobs, and can see a workspace secret, but not take its value into a job."""
        workspace = short_unique_name("team-ws")
        secret_name = short_unique_name("team-secret")
        user_email = unique_email("contributor")

        admin_client = as_user(client, TEST_ADMIN_EMAIL)
        WorkspacesClient.from_client(admin_client).create_workspace(body=CreateWorkspaceRequest(name=workspace)).data()
        grant_workspace_role(admin_client, workspace=workspace, principal=user_email, roles=["Contributor"])
        SecretsClient.from_client(admin_client).create_secret(
            body=HelixSecretCreateRequest(name=secret_name, value=SecretStr("team-value")),
            workspace=workspace,
        )

        user_client = as_user(client, user_email)
        jobs = JobsClient.from_client(user_client)
        spec_without_secret = _platform_spec_with_secret(secret_name)
        spec_without_secret["steps"][0]["environment"] = []
        job = jobs.create_job(
            workspace=workspace,
            body=CreateHelixJobRequest(
                name=short_unique_name("job-no-secret"),
                source="integration-test",
                spec={},
                platform_spec=spec_without_secret,
            ),
        ).data()
        assert job.workspace == workspace

        assert SecretsClient.from_client(user_client).get_secret(name=secret_name, workspace=workspace).data()
        with pytest.raises(PermissionDeniedError) as exc_info:
            jobs.create_job(
                workspace=workspace,
                body=CreateHelixJobRequest(
                    name=short_unique_name("job-with-secret"),
                    source="integration-test",
                    spec={},
                    platform_spec=_platform_spec_with_secret(secret_name),
                ),
            )
        assert "secrets.value.read" in str(exc_info.value)

    def test_create_job_with_nonexistent_secret_fails(self, client: NemoClient):
        """When the referenced secret does not exist, job creation fails."""
        workspace = "default"
        job_name = short_unique_name("job-missing-secret")
        user_email = unique_email("user")

        admin_client = as_user(client, TEST_ADMIN_EMAIL)
        grant_workspace_role(
            admin_client,
            workspace=workspace,
            principal=user_email,
            roles=["Editor"],
        )

        user_client = as_user(client, user_email)
        with pytest.raises(Exception) as exc_info:
            JobsClient.from_client(user_client).create_job(
                workspace=workspace,
                body=CreateHelixJobRequest(
                    name=job_name,
                    source="integration-test",
                    spec={},
                    platform_spec=_platform_spec_with_secret("nonexistent-secret-name"),
                ),
            )

        msg = str(exc_info.value).lower()
        assert "secret" in msg and "not found" in msg
