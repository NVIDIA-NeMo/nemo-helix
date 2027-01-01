# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""E2E tests for platform jobs running with KAI Scheduler.

These tests verify that platform jobs can be configured to run with KAI Scheduler.
"""

import json
import os
import subprocess
import time
from collections.abc import Callable

import pytest
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.jobs.api_factory import (
    ContainerSpec,
    CPUExecutionProviderSpec,
    DistributedGPUExecutionProviderSpec,
    HelixJobSpec,
    HelixJobStep,
    ResourcesSpec,
)
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest
from nhx.testing.e2e import wait_for_platform_job

from e2e.utils import kube_target_from_env

pytestmark = [pytest.mark.timeout(600), pytest.mark.platform("kubernetes")]


@pytest.mark.feature("kai-scheduler")
def test_job_config_is_readable_with_kai_scheduler(client: NemoClient, workspace: str, image: Callable[[str], str]):
    """Test that a job can read its configuration correctly with KAI Scheduler."""

    jobs = JobsClient.from_client(client)
    job = jobs.create_job(
        workspace=workspace,
        body=CreateHelixJobRequest(
            source="e2e-test-jobs-kai-scheduler",
            spec={"test": "value"},
            platform_spec=HelixJobSpec(
                steps=[
                    HelixJobStep(
                        name="echo-step",
                        executor=CPUExecutionProviderSpec(
                            provider="cpu",
                            container=ContainerSpec(
                                image=image("nhx-tasks"),
                                command=["sh", "-c", "echo 'Step config:'; cat $NEMO_JOB_STEP_CONFIG_FILE_PATH;"],
                            ),
                        ),
                        config={
                            "message": "Hello from job config!",
                        },
                    ),
                ],
            ),
        ),
    ).data()

    # Wait for job to complete
    completed_job = wait_for_platform_job(client, job.name, workspace)
    assert completed_job.status == "completed", f"Job failed with status: {completed_job.status}"

    # Get the job logs to verify the step read its config
    step_logs = list(jobs.list_job_logs(workspace=workspace, name=job.name).items())
    assert len(step_logs) == 2, "Expected two step logs"
    assert "Hello from job config!" in step_logs[1].message, "Step logs do not show config was read"


STEP_NAME = "multi-node"

_LEADER_SCRIPT = """
import os, socket, time
print(f"RANK={os.environ['RANK']} WORLD_SIZE={os.environ['WORLD_SIZE']}", flush=True)
print("MASTER_ADDR resolves to", socket.gethostbyname(os.environ["MASTER_ADDR"]), flush=True)
# The job completes when the leader exits; a worker never ends on its own.
time.sleep(45 if os.environ["RANK"] == "0" else 3600)
"""


def _create_multi_node_job(jobs: JobsClient, workspace: str, image: str, *, nodes: int, gpus: int, command: str):
    return jobs.create_job(
        workspace=workspace,
        body=CreateHelixJobRequest(
            source="e2e-test-jobs-kai-multi-node",
            spec={"test": "multi-node"},
            platform_spec=HelixJobSpec(
                steps=[
                    HelixJobStep(
                        name=STEP_NAME,
                        executor=DistributedGPUExecutionProviderSpec(
                            provider="gpu_distributed",
                            container=ContainerSpec(image=image, command=["python3", "-c", command]),
                            resources=ResourcesSpec(num_nodes=nodes, num_gpus=gpus),
                        ),
                    ),
                ],
            ),
        ),
    ).data()


def _kubectl_items(context: str, namespace: str, *args: str) -> list[dict]:
    result = subprocess.run(
        ["kubectl", "--context", context, "-n", namespace, "get", *args, "-o", "json"],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(result.stdout)["items"]


@pytest.mark.feature("kai-scheduler")
def test_multi_node_job_is_gang_scheduled_and_completes_with_its_leader(
    client: NemoClient, workspace: str, image: Callable[[str], str]
):
    """A 2-node job runs as an indexed Job: KAI gangs both pods, and the leader finishing completes the job."""
    context, namespace = kube_target_from_env()
    jobs = JobsClient.from_client(client)
    job = _create_multi_node_job(jobs, workspace, image("nhx-tasks"), nodes=2, gpus=0, command=_LEADER_SCRIPT)

    # KAI reconciles the group and then annotates each pod. Wait for both ranks, not just a group of size two.
    selector = f"nhx.nvidia.com/job_id={job.name},nhx.nvidia.com/job_step_name={STEP_NAME}"
    deadline = time.monotonic() + 120
    groups, memberships = {}, []
    while time.monotonic() < deadline:
        job_uids = {item["metadata"]["uid"] for item in _kubectl_items(context, namespace, "jobs", "-l", selector)}
        groups = {
            group["metadata"]["name"]: group["spec"]["minMember"]
            for group in _kubectl_items(context, namespace, "podgroups.scheduling.run.ai")
            if any(owner["uid"] in job_uids for owner in group["metadata"].get("ownerReferences", []))
        }
        memberships = [
            pod["metadata"].get("annotations", {}).get("pod-group-name")
            for pod in _kubectl_items(context, namespace, "pods", "-l", selector)
        ]
        if list(groups.values()) == [2] and len(memberships) == 2 and set(memberships) == set(groups):
            break
        time.sleep(2)
    else:
        pytest.fail(f"Expected both pods in one Job-owned PodGroup with minMember 2; got {groups=}, {memberships=}")

    completed_job = wait_for_platform_job(client, job.name, workspace)
    assert completed_job.status == "completed", f"Job failed with status: {completed_job.status}"
    messages = [log.message for log in jobs.list_job_logs(workspace=workspace, name=job.name).items()]
    assert any("RANK=0 WORLD_SIZE=2" in message for message in messages)


@pytest.mark.timeout(3 * 3600)
@pytest.mark.feature("kai-autoscaling")
def test_multi_node_job_waits_for_nodes_and_runs_when_they_arrive(
    client: NemoClient, workspace: str, image: Callable[[str], str]
):
    """A gang larger than the free capacity makes KAI mark its pods unschedulable, which a node autoscaler answers.

    Needs GPU nodes, a node autoscaler, and a platform installed with ``scheduling.scheduler: kai`` and a
    ``scheduling.kai.waitForCapacitySeconds`` that covers node provisioning. Set ``NHX_E2E_AUTOSCALE_NUM_NODES``
    above the free GPU nodes and ``NHX_E2E_AUTOSCALE_GPUS_PER_NODE`` (default 1) to the GPUs each node needs.
    """
    num_nodes = int(os.environ.get("NHX_E2E_AUTOSCALE_NUM_NODES", "0"))
    if num_nodes < 2:
        pytest.skip("NHX_E2E_AUTOSCALE_NUM_NODES must exceed the cluster's free GPU nodes (at least 2)")
    gpus_per_node = int(os.environ.get("NHX_E2E_AUTOSCALE_GPUS_PER_NODE", "1"))
    jobs = JobsClient.from_client(client)
    command = "import os; print('rank', os.environ['RANK'])"
    job = _create_multi_node_job(
        jobs, workspace, image("nhx-tasks"), nodes=num_nodes, gpus=gpus_per_node, command=command
    )

    def step():
        return jobs.get_job_step(workspace=workspace, job=job.name, name=STEP_NAME).data()

    # The step reports that it waits for capacity, so the cluster has been asked for nodes.
    deadline = time.monotonic() + 300
    while not (step().status_details or {}).get("waiting_for_capacity"):
        assert time.monotonic() < deadline, f"The step never reported waiting for capacity: {step().status_details}"
        time.sleep(15)
    assert "gang" in step().status_details["scheduling_message"].lower()

    # The autoscaler adds nodes, the whole gang schedules, and the job completes.
    deadline = time.monotonic() + 2 * 3600
    while (final := jobs.get_job(workspace=workspace, name=job.name).data()).status not in {"completed", "error"}:
        assert time.monotonic() < deadline, "The job did not finish within 2 hours"
        time.sleep(15)
    assert final.status == "completed", f"Job ended {final.status}: {step().status_details}, {step().error_details}"
