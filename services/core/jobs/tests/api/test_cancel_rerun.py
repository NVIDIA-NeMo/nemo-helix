# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from httpx import AsyncClient
from nhx.core.jobs.api.v2.jobs.schemas import CreateHelixJobRequest
from nhx.core.jobs.app.schemas import HelixJobSpec, HelixJobStepSpec, StepLifecycle
from nhx.core.jobs.app.test_helpers import TestConstants


@pytest.mark.asyncio
async def test_cancelled_job_has_no_active_public_child_tasks(test_client: AsyncClient):
    request = CreateHelixJobRequest(
        name="cancel-with-public-task",
        source="test-source",
        spec={},
        platform_spec=HelixJobSpec(
            steps=[HelixJobStepSpec(name="training", executor=TestConstants.TEST_EXECUTOR, config={})]
        ),
    )
    base = f"/apis/jobs/v2/workspaces/default/jobs/{request.name}"
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=request.model_dump())
    assert response.status_code == 201
    response = await test_client.patch(f"{base}/steps/training/status", json={"status": "active"})
    assert response.status_code == 200
    response = await test_client.put(
        f"{base}/attempts/current/steps/training/tasks/pod-task", json={"status": "active"}
    )
    assert response.status_code == 200

    response = await test_client.post(f"{base}/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelling"
    response = await test_client.get(f"{base}/attempts/current/steps/training/tasks/pod-task")
    assert response.json()["status"] == "active"
    response = await test_client.patch(f"{base}/steps/training/status", json={"status": "cancelled"})
    assert response.status_code == 200

    for task_name in ["pod-task", "late-task"]:
        response = await test_client.put(
            f"{base}/attempts/current/steps/training/tasks/{task_name}",
            json={"status": "active", "status_details": {"step": 100}},
        )
        assert response.status_code == 200
        assert response.json()["status"] == "cancelled"

    response = await test_client.get(f"{base}/status")
    assert response.status_code == 200
    status = response.json()
    assert status["status"] == "cancelled"
    assert status["steps"][0]["status"] == "cancelled"
    assert len(status["steps"][0]["tasks"]) == 2
    assert all(task["status"] == "cancelled" for task in status["steps"][0]["tasks"])


@pytest.mark.asyncio
async def test_job_cancel_functionality(test_client: AsyncClient):
    """Test cancelling a job that is currently active."""
    req = CreateHelixJobRequest(
        name="test-job-cancel",
        source="test-source",
        spec={"param1": "value1"},
        platform_spec=HelixJobSpec(
            steps=[
                HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={}),
            ]
        ),
    )

    # Create job
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())
    assert response.status_code == 201
    job_data = response.json()
    job_name = job_data["name"]  # API URLs use job name, not ID
    assert job_data["status"] == "created"

    # Move job to active state first
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "active"}
    )
    assert response.status_code == 200

    # Verify job is active
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    job_data = response.json()
    assert job_data["status"] == "active"
    current_attempt = job_data["attempt_id"]

    # Cancel the job
    response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/cancel")
    assert response.status_code == 200
    cancelled_job_data = response.json()

    # Verify the job was cancelled (status should be "cancelling" initially)
    assert cancelled_job_data["status"] == "cancelling"

    # Check that the step status was updated to cancelling
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["status"] == "cancelling"

    # verify the job is still on the same attempt
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    job_data = response.json()
    assert job_data["status"] == "cancelling"
    assert current_attempt == job_data["attempt_id"]


@pytest.mark.asyncio
async def test_cancel_if_current_rejects_replacement(test_client: AsyncClient):
    request = CreateHelixJobRequest(
        name="conditional-cancel",
        source="test-source",
        spec={},
        platform_spec=HelixJobSpec(
            steps=[HelixJobStepSpec(name="training", executor=TestConstants.TEST_EXECUTOR, config={})]
        ),
    )
    jobs = "/apis/jobs/v2/workspaces/default/jobs"
    created = await test_client.post(jobs, json=request.model_dump())
    assert created.status_code == 201
    job = created.json()
    base = f"{jobs}/{job['id']}"
    assert (await test_client.patch(f"{base}/steps/training/status", json={"status": "error"})).status_code == 200
    rerun = await test_client.post(f"{base}/rerun")
    assert rerun.status_code == 200
    attempt = rerun.json()["attempt_id"]
    assert attempt != job["attempt_id"]

    assert (await test_client.post(f"{base}/cancel-if-current/{job['attempt_id']}")).status_code == 409
    assert (await test_client.post(f"{base}/cancel-if-current/current")).status_code == 409
    assert (await test_client.post(f"{jobs}/{request.name}/cancel-if-current/{attempt}")).status_code == 404
    other = base.replace("/default/", "/other/")
    assert (await test_client.post(f"{other}/cancel-if-current/{attempt}")).status_code == 404
    current = (await test_client.get(base)).json()
    assert current["attempt_id"] == attempt
    assert current["status"] == "created"
    step = (await test_client.get(f"{base}/steps/training")).json()
    assert step["attempt_id"] == attempt
    assert step["status"] == "created"

    cancelled = await test_client.post(f"{base}/cancel-if-current/{attempt}")
    assert cancelled.status_code == 200
    assert cancelled.json()["attempt_id"] == attempt
    assert cancelled.json()["status"] == "cancelled"


@pytest.mark.asyncio
async def test_terminal_cleanup_from_old_attempt_cannot_stop_rerun(test_client: AsyncClient):
    # Rerun applies only to a job that ended in error.
    terminal_status = "error"
    request = CreateHelixJobRequest(
        name="stale-terminal-cleanup",
        source="test-source",
        spec={},
        platform_spec=HelixJobSpec(
            steps=[HelixJobStepSpec(name="training", executor=TestConstants.TEST_EXECUTOR, config={})]
        ),
    )
    base = f"/apis/jobs/v2/workspaces/default/jobs/{request.name}"
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=request.model_dump())
    assert response.status_code == 201
    response = await test_client.patch(f"{base}/steps/training/status", json={"status": terminal_status})
    assert response.status_code == 200
    old_step_id = response.json()["id"]
    response = await test_client.post(f"{base}/rerun")
    assert response.status_code == 200
    assert response.json()["status"] == "created"

    response = await test_client.patch(
        f"{base}/steps/training/status",
        json={"status": terminal_status, "expected_step_id": old_step_id},
    )
    assert response.status_code == 409
    response = await test_client.get(base)
    assert response.status_code == 200
    assert response.json()["status"] == "created"


@pytest.mark.asyncio
async def test_job_rerun_functionality(test_client: AsyncClient):
    """Test rerunning a job that has completed."""
    req = CreateHelixJobRequest(
        name="test-job-rerun",
        source="test-source",
        spec={"param1": "value1"},
        platform_spec=HelixJobSpec(
            steps=[
                HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={}),
            ]
        ),
    )

    # Create job
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())
    assert response.status_code == 201
    job_data = response.json()
    job_name = job_data["name"]  # API URLs use job name, not ID
    original_attempt_id = job_data["attempt_id"]

    # Move job through lifecycle to error. Rerun applies only to failed jobs.
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "active"}
    )
    assert response.status_code == 200

    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/attempts/current/status-details",
        json={"percentage_done": 40, "resumable": True},
    )
    assert response.status_code == 200
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status",
        json={"status": "error"},
    )
    assert response.status_code == 200

    # Verify job is failed
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    job_data = response.json()
    assert job_data["status"] == "error"

    # Rerun the job
    response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/rerun")
    assert response.status_code == 200
    rerun_job_data = response.json()

    # Verify a new attempt was created and kept the previous progress.
    assert rerun_job_data["attempt_id"] != original_attempt_id
    assert rerun_job_data["status"] == "created"
    assert rerun_job_data["status_details"]["percentage_done"] == 40

    # Verify that the new attempt has a fresh first step created
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1")
    assert response.status_code == 200
    step_data = response.json()

    # The step should belong to the new attempt and be in created status
    assert step_data["attempt_id"] == rerun_job_data["attempt_id"]
    assert step_data["name"] == "step1"
    assert step_data["status"] == "created"


@pytest.mark.asyncio
async def test_job_cancel_rerun_lifecycle(test_client: AsyncClient):
    """Test complete cancel-rerun lifecycle of a job."""
    req = CreateHelixJobRequest(
        name="test-job-cancel-rerun",
        source="test-source",
        spec={"param1": "value1"},
        platform_spec=HelixJobSpec(
            steps=[
                HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={}),
                HelixJobStepSpec(name="step2", executor=TestConstants.TEST_EXECUTOR, config={}),
            ]
        ),
    )

    # Create job
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())
    assert response.status_code == 201
    job_data = response.json()
    job_name = job_data["name"]  # API URLs use job name, not ID
    original_attempt_id = job_data["attempt_id"]

    # Move first step to active
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "active"}
    )
    assert response.status_code == 200

    # Verify job is active
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    assert response.json()["status"] == "active"

    # Cancel the job while step1 is active
    response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelling"

    # Simulate step transitioning to cancelled
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "cancelled"}
    )
    assert response.status_code == 200

    # Verify job is now cancelled
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"

    # A cancelled job cannot be rerun.
    response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/rerun")
    assert response.status_code == 409
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.json()["attempt_id"] == original_attempt_id
    assert response.json()["status"] == "cancelled"

    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1")
    assert response.status_code == 200
    step_data = response.json()
    assert step_data["attempt_id"] == original_attempt_id
    assert step_data["name"] == "step1"
    assert step_data["status"] == "cancelled"


@pytest.mark.asyncio
async def test_job_cancel_while_resuming(test_client: AsyncClient):
    """Test cancelling a job immediately after resuming returns 200, not 500.

    Regression test for: cancel while in RESUMING state raises StateTransitionConflictError
    because RESUMING -> CANCELLING is not in the valid state machine transitions.
    """
    req = CreateHelixJobRequest(
        name="test-job-cancel-resuming",
        source="test-source",
        spec={"param1": "value1"},
        platform_spec=HelixJobSpec(
            steps=[
                HelixJobStepSpec(
                    name="step1",
                    executor=TestConstants.TEST_EXECUTOR,
                    config={},
                    lifecycle=StepLifecycle(pause_deadline_seconds=3600),
                ),
            ]
        ),
    )

    # Create job and advance to active
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())
    assert response.status_code == 201
    job_name = response.json()["name"]

    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "active"}
    )
    assert response.status_code == 200

    # Pause, then simulate step reaching paused
    response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/pause")
    assert response.status_code == 200

    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "paused"}
    )
    assert response.status_code == 200

    # Resume (job is now in RESUMING state)
    response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/resume")
    assert response.status_code == 200
    assert response.json()["status"] == "resuming"

    # Cancel immediately while still in RESUMING — should NOT return 500
    response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/cancel")
    assert response.status_code in (200, 202, 409), f"Expected 200/202/409, got {response.status_code}"


@pytest.mark.asyncio
async def test_job_cancel_while_pausing(test_client: AsyncClient):
    """Cancel pre-empts an in-flight pause."""
    req = CreateHelixJobRequest(
        name="test-job-cancel-pausing",
        source="test-source",
        spec={"param1": "value1"},
        platform_spec=HelixJobSpec(
            steps=[
                HelixJobStepSpec(
                    name="step1",
                    executor=TestConstants.TEST_EXECUTOR,
                    config={},
                    lifecycle=StepLifecycle(pause_deadline_seconds=3600),
                ),
            ]
        ),
    )
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())
    assert response.status_code == 201
    job_name = response.json()["name"]
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "active"}
    )
    assert response.status_code == 200
    response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/pause")
    assert response.status_code == 200
    assert response.json()["status"] == "pausing"

    response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelling"


@pytest.mark.asyncio
async def test_job_cancel_nonexistent_job(test_client: AsyncClient):
    """Test cancelling a job that doesn't exist returns 404."""
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs/nonexistent-job-id/cancel")
    assert response.status_code == 404
    error_data = response.json()
    assert error_data["detail"] == "Job 'nonexistent-job-id' not found in workspace 'default'."


@pytest.mark.asyncio
async def test_job_rerun_nonexistent_job(test_client: AsyncClient):
    """Test rerunning a job that doesn't exist returns 404."""
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs/nonexistent-job-id/rerun")
    assert response.status_code == 404
    error_data = response.json()
    assert error_data["detail"] == "Job not found"


@pytest.mark.asyncio
async def test_job_cancel_no_active_steps(test_client: AsyncClient):
    """Test cancelling a job with no active steps (should handle gracefully)."""
    req = CreateHelixJobRequest(
        name="test-job-cancel-no-active",
        source="test-source",
        spec={"param1": "value1"},
        platform_spec=HelixJobSpec(
            steps=[
                HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={}),
            ]
        ),
    )

    # Create job (status: created)
    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())
    assert response.status_code == 201
    job_data = response.json()
    job_name = job_data["name"]  # API URLs use job name, not ID

    # Try to cancel a job that's still in created state (no active steps)
    response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/cancel")
    assert response.status_code == 200

    # The job should transition directly to cancelled if no active steps
    # This is different from pause which only affects active jobs
    response = await test_client.get(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}")
    assert response.status_code == 200
    job_data = response.json()
    assert job_data["status"] == "cancelled"


@pytest.mark.asyncio
async def test_job_rerun_active_job(test_client: AsyncClient):
    """Rerun is rejected while a job is still running and accepted after it fails."""
    req = CreateHelixJobRequest(
        name="test-job-rerun-active",
        source="test-source",
        spec={"param1": "value1"},
        platform_spec=HelixJobSpec(
            steps=[
                HelixJobStepSpec(name="step1", executor=TestConstants.TEST_EXECUTOR, config={}),
            ]
        ),
    )

    response = await test_client.post("/apis/jobs/v2/workspaces/default/jobs", json=req.model_dump())
    assert response.status_code == 201
    job_data = response.json()
    job_name = job_data["name"]
    original_attempt_id = job_data["attempt_id"]

    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status", json={"status": "active"}
    )
    assert response.status_code == 200

    response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/rerun")
    assert response.status_code == 409

    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/attempts/current/status-details",
        json={"resumable": False, "non_resumable_reason": "out of memory"},
    )
    assert response.status_code == 200
    response = await test_client.patch(
        f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/steps/step1/status",
        json={"status": "error"},
    )
    assert response.status_code == 200

    response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{job_name}/rerun")
    assert response.status_code == 200
    rerun_job_data = response.json()
    assert rerun_job_data["attempt_id"] != original_attempt_id
    assert rerun_job_data["status"] == "created"
    assert rerun_job_data["status_details"]["rerun_warning"] == "out of memory"


@pytest.mark.asyncio
async def test_rerun_existing_job_without_attempt_returns_conflict(test_client: AsyncClient, mock_store):
    from nhx.common.jobs.schemas import HelixJobStatus
    from nhx.core.jobs.entities import HelixJob

    owner = await mock_store.create(
        HelixJob(
            name="not-run",
            workspace="default",
            source="test",
            fileset="outputs",
            output_location="outputs",
            status=HelixJobStatus.CREATED,
            platform_spec=TestConstants.PLATFORM_SPEC,
        )
    )
    response = await test_client.post(f"/apis/jobs/v2/workspaces/default/jobs/{owner.id}/rerun")
    assert response.status_code == 409
    assert "has not run yet" in response.json()["detail"]
    missing = await test_client.post("/apis/jobs/v2/workspaces/default/jobs/missing/rerun")
    assert missing.status_code == 404
