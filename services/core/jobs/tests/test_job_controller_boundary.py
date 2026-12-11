# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import ast
import asyncio
import inspect
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_helix_plugin.client.errors import ConflictError
from nemo_helix_plugin.jobs.client import JobsClient
from nhx.common.auth import AuthClient, Principal, get_auth_client
from nhx.common.config import AuthConfig
from nhx.core.jobs.api.v2.job_groups import endpoints
from nhx.core.jobs.controllers import job_group_admission, job_groups
from nhx.core.jobs.controllers.reconciler import JobReconciler
from nhx.core.jobs.entities import HelixJob
from nhx.core.jobs.job_groups import HelixJobGroup, JobGroupControllerState, JobGroupMember, JobGroupSubmission


@pytest.mark.parametrize(
    "detail",
    [
        "unknown conflict",
        {"code": "concurrent_update", "message": "retry"},
        {"code": "unknown", "message": "retry"},
        {"code": "operation_conflict"},
    ],
)
def test_unknown_or_concurrent_attempt_conflicts_are_retryable(detail):
    error = ConflictError(httpx.Response(409, json={"detail": detail}))
    assert job_groups.operation_failure(error) is None


def test_explicit_attempt_operation_refusal_is_terminal():
    error = ConflictError(httpx.Response(409, json={"detail": {"code": "operation_conflict", "message": "reclaimed"}}))
    assert job_groups.operation_failure(error) == "reclaimed"


def test_controllers_do_not_import_dispatcher():
    root = Path(job_groups.__file__).parent
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").endswith("app.dispatcher"), path
                assert all(alias.name != "JobDispatcher" for alias in node.names), path
            elif isinstance(node, ast.Import):
                assert all(not alias.name.endswith("app.dispatcher") for alias in node.names), path
            elif isinstance(node, ast.Name):
                assert node.id != "JobDispatcher", path


def test_group_controller_writers_only_read_the_entity_store():
    # Deliberately not a global store-write ban: shared recovery/storage/delegation
    # fences remain in the Jobs reconciler. These are the group-record writer seams.
    for source in (
        inspect.getsource(job_groups),
        inspect.getsource(job_group_admission),
        inspect.getsource(JobReconciler._preserve_recoverable_group_setup),
    ):
        tree = ast.parse(textwrap.dedent(source))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in ("update", "create", "delete", "delete_by_id"), ast.unparse(node)


@pytest.mark.parametrize("refuse", [False, True])
async def test_abandoned_member_cleanup_uses_report_api_and_gates_refusals(
    mock_store, sample_platform_job_request, backend_registry, mock_nemo_client, refuse
):
    group = await mock_store.create(
        HelixJobGroup(
            workspace="default",
            name="abandoned",
            controller_state=JobGroupControllerState(),
            submission=JobGroupSubmission(
                source="test", template=sample_platform_job_request.platform_spec, members=[JobGroupMember()]
            ),
        )
    )
    group.controller_state.claim_member(0, "reserved")
    group = await mock_store.update(group)
    job = await mock_store.create(
        HelixJob(
            workspace=group.workspace,
            name=group.member_job_name(0),
            source="test",
            fileset="unallocated",
            platform_spec=group.submission.template,
        ).with_group_parent(group.id)
    )
    observed = group.model_copy(deep=True)
    if refuse:
        # Concurrent advancement makes the abandoned-setup observation stale.
        group.controller_state.record_job(0, job.id)
        group.controller_state.record_attempt(0, job.id, "new-attempt")
        await mock_store.update(group)
    app = FastAPI()
    app.include_router(endpoints.router, prefix="/apis/jobs")
    app.dependency_overrides[endpoints.get_job_group_store] = lambda: mock_store
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="service:jobs"), config=AuthConfig(enabled=True)
    )
    reads = MagicMock()
    reads.get_by_id.return_value = observed
    reconciler = JobReconciler(backend_registry, mock_nemo_client, system_entity_client=reads)

    def run_cleanup():
        with TestClient(app) as api:

            def request(req):
                response = api.request(req.method, str(req.url), content=req.content, headers=dict(req.headers))
                return httpx.Response(response.status_code, content=response.content, headers=response.headers)

            with httpx.Client(transport=httpx.MockTransport(request)) as http:
                reconciler._jobs = JobsClient(base_url="http://testserver", http_client=http)
                return reconciler._preserve_recoverable_group_setup(job)

    assert await asyncio.to_thread(run_cleanup) is refuse
    reads.update.assert_not_called()
    saved = await mock_store.get_by_id(HelixJobGroup, group.id)
    if refuse:
        assert saved.member_state(0).attempt_id == "new-attempt"
        assert saved.member_state(0).reason is None
    else:
        assert saved.member_state(0).job_id == job.id
        assert "deadline" in saved.member_state(0).reason
