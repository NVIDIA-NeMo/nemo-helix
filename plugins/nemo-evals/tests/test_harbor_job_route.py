# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise HTTP submission through the real transformer and compiler."""

import hashlib
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_evals.api.schemas import HarborTaskDefinition, TaskRef
from nemo_evals.api.task_definitions.harbor import HarborArchiveSource, HarborTaskHash
from nemo_evals.entities import TaskEntity, TaskRevisionEntity, TasksetEntity, TasksetRevisionEntity
from nemo_evals.gateway.tokens import EVALS_SERVICE
from nemo_evals.jobs.agent_evaluate import AgentEvalJob
from nemo_evals.jobs.attempt_tasks import TASKS_DIGEST_KEY
from nemo_evals.revisions import publish_revision
from nemo_evals.taskset_runs.plan_storage import StoredPlan
from nemo_helix_plugin.dependencies import get_entity_client, get_nemo_client
from nemo_helix_plugin.jobs.api_factory import JobRouteOption
from nemo_helix_plugin.jobs.execution_profiles import SubprocessJobExecutionProfile
from nemo_helix_plugin.jobs.routes import add_job_routes
from nhx_evals_sdk.agent_eval.tasks import SemanticView


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize(
    "invalid",
    [
        None,
        "missing-member",
        "missing-revision",
        "duplicate-metric",
        "invalid-view",
        "reserved-name",
        "fabric-telemetry",
    ],
)
async def test_post_snapshots_tasks_before_creating_job(entity_store, monkeypatch, direct, invalid):
    """Exercise the HTTP submission route, ensuring invalid selections fail and valid jobs embed snapshots
    without downloads.
    """
    task = TaskEntity(
        name="checkout",
        workspace="default",
        spec=HarborTaskDefinition(
            kind="harbor",
            native_task_id="task",
            harbor_hash=HarborTaskHash(digest="b" * 64, harbor_version="0.20.0"),
            source=HarborArchiveSource(
                fileset_ref="default/files#v1/task/files",
                files_hash="a" * 64,
            ),
        ),
    )
    if invalid in {"duplicate-metric", "invalid-view"}:
        from nemo_evals.jobs.metric_resolution import to_inline
        from nemo_evals.shared.metric_bundles.bundles import bundle_metric
        from nemo_evals.shared.metric_bundles.cloudpickle import CloudpickleMetricBundlePackager
        from nhx_evals_sdk.metrics.runner_rewards import HarborRewardMetric

        if invalid == "duplicate-metric":
            task.spec.metrics = [to_inline(bundle_metric(HarborRewardMetric(), CloudpickleMetricBundlePackager()))]
        else:
            task.spec.views = {
                "bad": SemanticView.model_validate(
                    {"reducer": "mean", "signals": [{"metric": "harbor_reward", "output": "missing"}]}
                )
            }
    await entity_store.create(task)
    revision, _, _ = await publish_revision(entity_store, entity_store, task, TaskRevisionEntity)
    suite = TasksetEntity(
        name="suite", workspace="default", tasks=[TaskRef(f"default/checkout#{revision.content_hash}")]
    )
    await entity_store.create(suite)
    await publish_revision(entity_store, entity_store, suite, TasksetRevisionEntity)
    if invalid == "missing-member":
        await entity_store.delete_by_id(TaskEntity, task.id, expected_db_version=task.db_version)
    elif invalid == "missing-revision":
        await entity_store.delete_by_id(TaskRevisionEntity, revision.id, expected_db_version=revision.db_version)
    captured = []

    class Jobs:
        retry_policies = []

        def with_retry(self, policy):
            self.retry_policies.append(policy)
            return self

        async def get_execution_profiles(self):
            response = MagicMock()
            response.data.return_value = [SubprocessJobExecutionProfile(provider="subprocess", profile="harbor-test")]
            return response

        async def create_job(self, *, workspace, body):
            captured.append(body)
            response = MagicMock()
            response.data.return_value = SimpleNamespace(
                id="job-1",
                attempt_id="attempt-1",
                name="harbor-job",
                workspace=workspace,
                description=None,
                project=None,
                created_at=datetime(2026, 1, 1),
                updated_at=datetime(2026, 1, 1),
                spec=body.spec,
                status="created",
                status_details=None,
                error_details=None,
                ownership=None,
                custom_fields=None,
                control=None,
            )
            return response

    def forbidden(*args, **kwargs):
        pytest.fail("Submission attempted Harbor archive download")

    from nemo_helix_plugin.files.client import AsyncFilesClient, FilesClient

    monkeypatch.setattr(AsyncFilesClient, "download_file", forbidden)
    monkeypatch.setattr(FilesClient, "download_file", forbidden)

    written = []

    async def store_tasks_file(files_client, **kwargs):
        del files_client
        written.append(kwargs)
        ref = f"{kwargs['workspace']}/{kwargs['name']}#{kwargs['path']}"
        return StoredPlan(ref=ref, digest=hashlib.sha256(kwargs["body"]).hexdigest(), fileset_id="fileset-1")

    monkeypatch.setattr("nemo_evals.jobs.attempt_tasks.store_in_new_fileset", store_tasks_file)
    jobs = Jobs()
    monkeypatch.setattr("nemo_helix_plugin.jobs.api_factory.AsyncJobsClient.from_client", lambda *args: jobs)
    monkeypatch.setattr("nemo_evals.jobs.agent_evaluate.client_from_platform", lambda *args: jobs)
    app = FastAPI()
    routes = add_job_routes(
        AgentEvalJob, route_options=[JobRouteOption.CORE, JobRouteOption.DRY_RUN], acting_service=EVALS_SERVICE
    )
    app.include_router(routes, prefix="/apis/evals/v2/workspaces/{workspace}")
    app.dependency_overrides[get_entity_client] = lambda: entity_store
    app.dependency_overrides[get_nemo_client] = lambda: MagicMock()
    public_tasks = ["default/checkout"] if direct else "default/suite"
    request = {
        "profile": "harbor-test",
        "spec": {"tasks": public_tasks, "target": {"kind": "harbor", "source": {"name": "oracle"}}},
    }
    if invalid == "fabric-telemetry":
        request["spec"]["target"] = {
            "kind": "harbor",
            "source": {"agent": "registered-agent"},
            "agent_kwargs": {"fabric_telemetry": "relay"},
        }
    if invalid == "reserved-name":
        # A taskset run's name: the Job's record would be refused after it ran, so the dry run refuses it too.
        request["name"] = "run-0123456789abcdef"
        dry_run = TestClient(app).post(
            "/apis/evals/v2/workspaces/default/agent-evaluate/jobs?dry_run=true", json=request
        )
        assert dry_run.status_code == 422 and "reserved for a taskset run" in dry_run.text, dry_run.text
    response = TestClient(app).post("/apis/evals/v2/workspaces/default/agent-evaluate/jobs", json=request)
    if invalid:
        assert response.status_code == 422, response.text
        if invalid == "fabric-telemetry":
            message = response.json()["detail"][0]["msg"]
            assert "agent_kwargs.fabric_telemetry" in message and "telemetry.enabled" in message
        assert captured == written == []
        return
    assert response.status_code == 201, response.text
    body = captured[0]
    # The grant that lets the Job publish its own record: only a Job Evals submitted carries one.
    assert body.service_attributes == {"result_publish": {"result_type": "agent_eval"}}
    assert isinstance(task.spec, HarborTaskDefinition)
    expected = [
        {
            "id": task.spec.native_task_id,
            "spec": {
                **task.spec.model_dump(mode="json"),
                "provenance": {"entity_name": "default/checkout", "revision_digest": revision.content_hash},
            },
            "metadata": [],
        }
    ]
    # The create is resent only after a try the Jobs service can't have acted on, so a refusal can safely undo the file.
    [policy] = jobs.retry_policies
    assert policy.retryable_status_codes == (429,)
    assert not policy.retry_all_server_errors and not policy.resend_after_body_sent
    # The job keeps its tasks in a file, and its record and reply only count them.
    [tasks_file] = written
    assert json.loads(tasks_file["body"])["tasks"] == expected
    assert "tasks" not in body.spec and body.spec["task_count"] == 1
    assert response.json()["spec"].get("tasks") is None and response.json()["spec"]["task_count"] == 1
    # The step config pins the file's exact bytes; the worker reads them back through its attempt's pointer.
    assert "tasks" not in body.platform_spec.steps[0].config
    digest = body.spec["frozen_tasks"]["digest"]
    assert body.platform_spec.steps[0].config[TASKS_DIGEST_KEY] == f"sha256-v1:{digest}"
    assert body.platform_spec.steps[0].executor.provider == "subprocess"
    assert body.platform_spec.steps[0].executor.profile == "harbor-test"
