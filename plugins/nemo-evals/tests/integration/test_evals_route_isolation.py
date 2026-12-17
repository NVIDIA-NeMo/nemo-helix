# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Evals job isolation against an auth-enabled local Jobs service."""

from uuid import uuid4

import httpx
import pytest
from nemo_evals.job_sources import AGENT_EVAL_JOB_SOURCE, EVALUATE_JOB_SOURCE
from nemo_evals.service import RETRIEVE_EVAL_JOB_SOURCE
from nemo_evals.shared.metric_bundles.bundles import bundle_metric
from nemo_evals.shared.metric_bundles.inline import InlineMetricBundlePackager
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.providers import SubprocessExecutionProvider
from nemo_helix_plugin.jobs.spec import HelixJobSpec, HelixJobStepSpec
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest, HelixJobResponse
from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceMemberRequest, CreateWorkspaceRequest
from nhx.testing.e2e import wait_for_platform_job
from nhx_evals_sdk.metrics.exact_match import ExactMatchMetric


def _create_workspace(base_url: str, owner: str) -> str:
    """Leave service principals unbound so Jobs and Evals retain their normal service roles."""
    workspace = f"job-kinds-{uuid4().hex[:8]}"
    admin = "service:platform"
    headers = {"X-NHX-Principal-Id": admin, "X-NHX-Actor-Aliases": admin, "X-NHX-Internal": "true"}
    with WorkspacesClient(base_url=base_url, default_headers=headers) as workspaces:
        workspaces.create_workspace(body=CreateWorkspaceRequest(name=workspace)).data()
        workspaces.create_workspace_member(
            workspace=workspace,
            body=CreateWorkspaceMemberRequest(principal=owner, roles=["Admin"]),
            query_params={"wait_role_propagation": True},
        ).data()
        workspaces.delete_workspace_member(
            workspace=workspace, principal_id=admin, query_params={"wait_role_propagation": True}
        )
    return workspace


def _create_jobs(client: NemoClient, workspace: str) -> dict[str, HelixJobResponse]:
    """Persist real Jobs with renderable Evals specs and a local step that stays cancellable."""
    metric = bundle_metric(
        ExactMatchMetric(reference="{{item.expected}}", candidate="{{item.output}}"), InlineMetricBundlePackager()
    )
    row = {"metrics": [metric.model_dump(mode="json")], "dataset": [{"expected": "1", "output": "1"}]}
    retrieval = {
        "dataset": f"{workspace}/beir",
        "target": {"embeddings": {"url": "https://example.test/v1", "name": "embed"}},
    }
    executor = SubprocessExecutionProvider(
        provider="subprocess", profile="default", command=["python", "-c", "import time; time.sleep(180)"]
    )
    platform_spec = HelixJobSpec(steps=[HelixJobStepSpec(name="sleep", executor=executor)])
    jobs_client = JobsClient.from_client(client)

    def create(name: str, source: str, spec: dict) -> HelixJobResponse:
        body = CreateHelixJobRequest(name=name, source=source, spec=spec, platform_spec=platform_spec)
        return jobs_client.create_job(workspace=workspace, body=body).data()

    return {
        "evaluate": create("rows", EVALUATE_JOB_SOURCE, row),
        "agent-evaluate": create("agent", AGENT_EVAL_JOB_SOURCE, {"task_count": 2}),
        "retrieve-eval": create("retrieval", RETRIEVE_EVAL_JOB_SOURCE, retrieval),
    }


@pytest.mark.integration
@pytest.mark.timeout(240)
def test_mixed_workspace_write_only_access(auth_subprocess_platform: str) -> None:
    """A write-only scope permits mutations within a collection and reveals no sibling jobs."""
    owner = "owner@example.com"
    workspace = _create_workspace(auth_subprocess_platform, owner)
    headers = {"X-NHX-Principal-Id": owner, "X-NHX-Actor-Aliases": owner, "X-NHX-Principal-Email": owner}
    write = {"X-NHX-Scopes": "platform:write"}
    base = f"/apis/evals/v2/workspaces/{workspace}"
    with (
        NemoClient(base_url=auth_subprocess_platform, default_headers=headers) as client,
        httpx.Client(base_url=auth_subprocess_platform, headers=headers, timeout=30) as http,
    ):
        records = _create_jobs(client, workspace)
        jobs_client = JobsClient.from_client(client)
        for kind, job in records.items():
            own = f"{base}/{kind}/jobs/{job.name}"
            core = f"/apis/jobs/v2/workspaces/{workspace}/jobs/{job.name}"
            assert http.get(own, headers=write).status_code == 403
            assert http.get(core, headers=write).status_code == 403

            for other in records.keys() - {kind}:
                for key in (job.name, job.id):
                    wrong = f"{base}/{other}/jobs/{key}"
                    assert http.post(f"{wrong}/cancel", headers=write).status_code == 404
                    assert http.patch(wrong, json={"description": "wrong"}, headers=write).status_code == 404

            current = jobs_client.get_job(workspace=workspace, name=job.id).data()
            assert current.description is None
            assert current.status not in {"cancelling", "cancelled"}
            for path in ["", "/status", "/logs", "/attempts", "/attempts/current", "/results"]:
                read = http.get(own + path)
                assert read.status_code == 200, (own, path, read.text)

            updated = http.patch(own, json={"description": "changed"}, headers=write)
            assert updated.status_code == 200, updated.text
            assert jobs_client.get_job(workspace=workspace, name=job.id).data().description == "changed"
            cancelled = http.post(f"{own}/cancel", headers=write)
            assert cancelled.status_code == 200, cancelled.text

        # Only a terminal job is actually deletable. A wrong-kind delete must leave it available.
        for kind, job in records.items():
            assert wait_for_platform_job(client, job.id, workspace, timeout=90).status == "cancelled"
            for other in records.keys() - {kind}:
                for key in (job.name, job.id):
                    assert http.delete(f"{base}/{other}/jobs/{key}", headers=write).status_code == 404
            # Jobs accepts repeated deletes while deletion is pending, so a later 204 alone proves too little.
            assert jobs_client.get_job(workspace=workspace, name=job.id).data().status == "cancelled"
            deleted = http.delete(f"{base}/{kind}/jobs/{job.id}", headers=write)
            assert deleted.status_code == 204, deleted.text
