# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Job creates made for a user, directly or by a service on the user's behalf, with auth enabled.

``create_test_client`` builds the app the way the platform runner does, merging every service into
one app. The fixture removes the seeded wildcard Viewer binding on the ``system`` workspace, as on a
``nemo services run`` platform that does not run the platform seed, so users cannot read ``system``.
Jobs must still check for pending storage reclaims there as ``service:jobs``.
"""

from typing import Generator

import pytest
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import ConflictError, PermissionDeniedError
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.types import (
    AuthContext,
    CreateHelixJobRequest,
    HelixJobStatus,
    HelixJobStatusUpdateRequest,
    HelixJobStepWithContext,
    JobControl,
    UpdateHelixJobRequest,
)
from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceMemberRequest, CreateWorkspaceRequest
from nhx.common.auth.models import Principal
from nhx.common.entities import SYSTEM_WORKSPACE
from nhx.core.files.service import FilesService
from nhx.core.jobs.service import JobsService
from nhx.testing import TEST_ADMIN_EMAIL, as_user, create_test_client, short_unique_name, unique_email

# Module-scoped auth-enabled client: keep this file's tests on one xdist worker.
pytestmark = [pytest.mark.integration, pytest.mark.xdist_group("jobs_delegated_create")]

SERVICE_PRINCIPAL = "service:integration-test"


@pytest.fixture(scope="module")
def client() -> Generator[NemoClient, None, None]:
    with create_test_client(JobsService, FilesService, auth_enabled=True, client_type=NemoClient) as client:
        WorkspacesClient.from_client(as_user(client, TEST_ADMIN_EMAIL)).delete_workspace_member(
            workspace=SYSTEM_WORKSPACE, principal_id="*", query_params={"wait_role_propagation": True}
        )
        yield client


@pytest.fixture
def group_workspace(client: NemoClient) -> tuple[str, str]:
    """A new workspace where only ``group`` is bound, as Editor."""
    workspace = short_unique_name("jobs-obo")
    group = f"group-{short_unique_name('jobs')}"
    admin = WorkspacesClient.from_client(as_user(client, TEST_ADMIN_EMAIL))
    admin.create_workspace(body=CreateWorkspaceRequest(name=workspace))
    admin.create_workspace_member(
        workspace=workspace,
        body=CreateWorkspaceMemberRequest(principal=group, roles=["Editor"]),
        query_params={"wait_role_propagation": True},
    )
    return workspace, group


def _on_behalf_of(client: NemoClient, user: Principal, *, service: str = SERVICE_PRINCIPAL) -> NemoClient:
    """A service acting for ``user``, with the headers ``get_async_nemo_client(on_behalf_of=...)`` sends."""
    return client.with_headers(
        Principal(
            id=service,
            authz_aliases=[service],
            on_behalf_of=user.id,
            on_behalf_of_email=user.email,
            on_behalf_of_groups=user.groups,
            on_behalf_of_authz_aliases=user.authz_aliases,
        ).get_headers()
    )


def _job(name: str) -> CreateHelixJobRequest:
    return CreateHelixJobRequest.model_validate(
        {
            "name": name,
            "source": "delegated-create-test",
            "spec": {},
            "platform_spec": {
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
        }
    )


def _fail_step(controller: JobsClient, step: HelixJobStepWithContext) -> None:
    controller.update_attempt_step_status(
        workspace=step.workspace,
        job=step.job,
        attempt=step.attempt_id,
        name=step.name,
        body=HelixJobStatusUpdateRequest(status=HelixJobStatus.ERROR, expected_step_id=step.id),
    )


def test_user_creates_job(client: NemoClient, group_workspace: tuple[str, str]) -> None:
    workspace, group = group_workspace
    user = as_user(client, unique_email("creator"), groups=[group])
    name = short_unique_name("direct")

    job = JobsClient.from_client(user).create_job(workspace=workspace, body=_job(name)).data()

    assert job.name == name


def test_service_creates_job_for_user(client: NemoClient, group_workspace: tuple[str, str]) -> None:
    workspace, group = group_workspace
    email = unique_email("creator")
    user = Principal(id=email, email=email, groups=[group], authz_aliases=[email])
    name = short_unique_name("delegated")

    job = JobsClient.from_client(_on_behalf_of(client, user)).create_job(workspace=workspace, body=_job(name)).data()

    assert job.name == name
    # Only service principals see a step's auth_context, which the task runs as.
    service = JobsClient.from_client(as_user(client, SERVICE_PRINCIPAL))
    steps = list(service.list_steps(name=name, workspace=workspace).items())
    assert len(steps) == 1
    auth_context = steps[0].auth_context
    assert auth_context is not None
    assert auth_context.principal_id == SERVICE_PRINCIPAL
    assert auth_context.principal_on_behalf_of == email
    assert auth_context.principal_on_behalf_of_groups == [group]


def test_service_create_for_user_without_access_is_forbidden(
    client: NemoClient, group_workspace: tuple[str, str]
) -> None:
    """The user's group is not delegated, so the user has no role in the workspace."""
    workspace, _ = group_workspace
    email = unique_email("outsider")
    user = Principal(id=email, email=email, authz_aliases=[email])

    with pytest.raises(PermissionDeniedError) as denied:
        JobsClient.from_client(_on_behalf_of(client, user)).create_job(
            workspace=workspace, body=_job(short_unique_name("forbidden"))
        )
    assert denied.value.status_code == 403


def test_definition_edit_preserves_the_queued_attempts_identity_and_grant(
    client: NemoClient, group_workspace: tuple[str, str]
) -> None:
    workspace, group = group_workspace
    email = unique_email("creator")
    user = Principal(id=email, email=email, groups=[group], authz_aliases=[email])
    name = short_unique_name("granted")
    grant = {"result_publish": {"result_type": "evaluate"}}
    service = JobsClient.from_client(_on_behalf_of(client, user))
    controller = JobsClient.from_client(as_user(client, "service:jobs"))

    def execution_context() -> AuthContext:
        steps = list(controller.list_steps(name=name, workspace=workspace).items())
        assert len(steps) == 1
        assert steps[0].auth_context is not None
        return steps[0].auth_context

    service.create_job(workspace=workspace, body=_job(name).model_copy(update={"service_attributes": grant}))
    original = execution_context()
    assert original.service_attributes == {"integration-test": grant}
    assert original.principal_on_behalf_of == email

    service.update_job_control(name=name, workspace=workspace, body=JobControl(pause_ttl_seconds=600))
    assert execution_context() == original

    # An editor who cannot read the creator's auth context must not replace it by editing metadata.
    editor_email = unique_email("editor")
    editor = JobsClient.from_client(as_user(client, editor_email, groups=[group]))
    edited = editor.update_job(name=name, workspace=workspace, body=UpdateHelixJobRequest(description="changed")).data()
    assert edited.description == "changed"
    assert execution_context() == original

    replacement = _job(name).platform_spec
    replacement.steps[0].config = {"revision": 2}
    updated = editor.update_job(
        name=name,
        workspace=workspace,
        body=UpdateHelixJobRequest(spec={"revision": 2}, platform_spec=replacement),
    ).data()
    assert updated.spec == {"revision": 2}
    assert updated.attempt_id == edited.attempt_id
    assert updated.attempt_id is not None
    assert execution_context() == original
    [queued] = controller.list_attempt_steps(job=name, attempt=updated.attempt_id, workspace=workspace).items()
    assert queued.auth_context == original
    assert queued.step_spec is not None
    assert queued.step_spec.config == {}
    [visible] = editor.list_attempt_steps(job=name, attempt=updated.attempt_id, workspace=workspace).items()
    assert visible.auth_context is None

    _fail_step(controller, queued)
    rerun = editor.rerun_job(workspace=workspace, job=name).data()
    assert rerun.attempt_id is not None and rerun.attempt_id != queued.attempt_id
    steps = {step.attempt_id: step for step in controller.list_steps(name=name, workspace=workspace).items()}
    assert steps[queued.attempt_id].auth_context == original
    new_step = steps[rerun.attempt_id]
    assert new_step.step_spec is not None
    assert new_step.step_spec.config == {"revision": 2}
    assert new_step.auth_context is not None
    assert new_step.auth_context.principal_id == editor_email
    assert new_step.auth_context.principal_on_behalf_of is None
    assert new_step.auth_context.service_attributes == {}


@pytest.mark.parametrize(("result_type", "edit_spec"), [("evaluate", False), ("agent_eval", True)])
def test_cannot_rerun_an_eval_with_a_result_grant(
    client: NemoClient, group_workspace: tuple[str, str], result_type: str, edit_spec: bool
) -> None:
    workspace, group = group_workspace
    email = unique_email("creator")
    user = Principal(id=email, email=email, groups=[group], authz_aliases=[email])
    evals = JobsClient.from_client(_on_behalf_of(client, user, service="service:evals"))
    editor = JobsClient.from_client(as_user(client, unique_email("editor"), groups=[group]))
    controller = JobsClient.from_client(as_user(client, "service:jobs"))
    name = short_unique_name("eval")
    request = _job(name)
    request.service_attributes = {"result_publish": {"result_type": result_type}}
    job = evals.create_job(workspace=workspace, body=request).data()
    if edit_spec:
        # The editor replaces the Job's identity. The failed attempt still carries the grant.
        editor.update_job(
            workspace=workspace,
            name=name,
            body=UpdateHelixJobRequest(spec={"revision": 2}, platform_spec=request.platform_spec),
        )
    [step] = controller.list_steps(name=name, workspace=workspace).items()
    _fail_step(controller, step)

    with pytest.raises(ConflictError, match="Submit a new evaluation through Evals"):
        editor.rerun_job(workspace=workspace, job=name)
    [original] = editor.list_job_attempts(workspace=workspace, job=name).items()
    assert original.is_current and original.id == job.attempt_id and original.status == HelixJobStatus.ERROR


def test_a_rerun_drops_the_service_grant(client: NemoClient, group_workspace: tuple[str, str]) -> None:
    workspace, group = group_workspace
    email = unique_email("creator")
    user = Principal(id=email, email=email, groups=[group], authz_aliases=[email])
    name = short_unique_name("rerun")
    grant = {"task_image_build": {"task": "quick", "attempt": 1, "record_id": "build-1"}}
    service = JobsClient.from_client(_on_behalf_of(client, user))
    controller = JobsClient.from_client(as_user(client, "service:jobs"))

    service.create_job(workspace=workspace, body=_job(name).model_copy(update={"service_attributes": grant}))
    [failed] = controller.list_steps(name=name, workspace=workspace).items()
    assert failed.auth_context is not None
    assert failed.auth_context.service_attributes == {"integration-test": grant}
    _fail_step(controller, failed)

    service.rerun_job(workspace=workspace, job=name)

    rerun_steps = [
        step
        for step in controller.list_steps(name=name, workspace=workspace).items()
        if step.attempt_id != failed.attempt_id
    ]
    assert rerun_steps
    for step in rerun_steps:
        assert step.auth_context is not None
        assert step.auth_context.service_attributes == {}
